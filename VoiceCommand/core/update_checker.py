"""릴리스 업데이트 확인과 알림을 담당한다."""

from datetime import datetime, timezone
import http.client
import json
import logging
import random
import re
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QSystemTrayIcon

from core.app_version import (
    compare_versions,
    get_build_info,
    get_version,
    is_release_build,
)
from core.atomic_io import write_json_atomic
from core.config_manager import ConfigManager
from core.resource_manager import ResourceManager
from i18n.translator import _


# 포크 빌드는 build_info.json의 repository를 쓰고, 정보가 없는 빌드는 원본을 따른다.
_DEFAULT_REPOSITORY = "DO0OG/Ari-VoiceCommand"
_GITHUB_HOST = "github.com"
_REPOSITORY_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$"
)
# 릴리스 자산 다운로드는 GitHub가 자산 전용 호스트로 리디렉트한다(예전 호스트 포함).
_REDIRECT_HOSTS = frozenset({
    _GITHUB_HOST,
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
})
_MAX_MANIFEST_BYTES = 64 * 1024
_CONNECT_TIMEOUT_SECONDS = 5
_TOTAL_TIMEOUT_SECONDS = 10
_CHECK_INTERVAL_SECONDS = 24 * 60 * 60
_UPSTREAM_INTERVAL_SECONDS = 24 * 60 * 60
_RNG = random.SystemRandom()
_RUNTIME_STATE_LOCK = threading.RLock()
_VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
_UTC_TIMESTAMP_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _normalize_repository(value: object) -> str:
    """'owner/name' 형식의 GitHub 저장소 이름만 통과시킨다."""
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    if _REPOSITORY_PATTERN.fullmatch(candidate) is None:
        return ""
    return candidate


def _release_base(repository: str) -> str:
    normalized = _normalize_repository(repository) or _DEFAULT_REPOSITORY
    return f"https://github.com/{normalized}/releases"


def _manifest_url(channel: str, repository: str | None = None) -> str:
    base = _release_base(repository or "")
    if channel == "beta":
        return f"{base}/download/beta-channel/update-beta.json"
    return f"{base}/latest/download/update.json"


_STABLE_MANIFEST_URL = _manifest_url("stable")
_BETA_MANIFEST_URL = _manifest_url("beta")


def _automatic_checks_enabled() -> bool:
    value = ConfigManager.get("update_check_enabled", True)
    return value if isinstance(value, bool) else True


def _update_repository() -> str:
    """업데이트 매니페스트를 받아올 저장소. 설정 → 빌드 정보 → 원본 저장소 순."""
    configured = _normalize_repository(ConfigManager.get("update_repository", ""))
    if configured:
        return configured
    built = _normalize_repository(get_build_info().get("repository", ""))
    return built or _DEFAULT_REPOSITORY


def get_update_repository() -> str:
    """설정 화면에서도 쓸 수 있게 현재 업데이트 저장소를 공개한다."""
    return _update_repository()


def _validate_github_url(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("manifest URL is missing")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.netloc != _GITHUB_HOST
        or parsed.hostname != _GITHUB_HOST
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("manifest URLs must use HTTPS on github.com")
    return value


def validate_manifest(manifest: object, repository: str | None = None) -> dict:
    """U2 manifest의 U3에서 쓰는 필드를 검증한다."""
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be an object")
    schema = manifest.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != 1:
        raise ValueError("unsupported manifest schema")

    version = manifest.get("version")
    minimum = manifest.get("min_updatable_from")
    if (
        not isinstance(version, str)
        or _VERSION_PATTERN.fullmatch(version) is None
        or not isinstance(minimum, str)
        or _VERSION_PATTERN.fullmatch(minimum) is None
    ):
        raise ValueError("manifest version is invalid")

    released_at = manifest.get("released_at")
    if (
        not isinstance(released_at, str)
        or _UTC_TIMESTAMP_PATTERN.fullmatch(released_at) is None
    ):
        raise ValueError("manifest release time is invalid")
    try:
        datetime.strptime(released_at, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as error:
        raise ValueError("manifest release time is invalid") from error

    installer = manifest.get("installer")
    if not isinstance(installer, dict):
        raise ValueError("manifest installer is missing")
    expected_name = f"Ari-Setup-{version}.exe"
    if installer.get("name") != expected_name:
        raise ValueError("manifest installer name is invalid")
    size = installer.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ValueError("manifest installer size is invalid")
    digest = installer.get("sha256")
    if not isinstance(digest, str) or _SHA256_PATTERN.fullmatch(digest) is None:
        raise ValueError("manifest installer hash is invalid")

    expected_base = _release_base(repository or "")
    installer_url = _validate_github_url(installer.get("url"))
    notes_url = _validate_github_url(manifest.get("notes_url"))
    if installer_url != f"{expected_base}/download/v{version}/{expected_name}":
        raise ValueError("manifest installer URL is invalid")
    if notes_url != f"{expected_base}/tag/v{version}":
        raise ValueError("manifest notes URL is invalid")

    return manifest


def _read_runtime_state() -> tuple[str, dict]:
    path = ResourceManager.get_runtime_path("runtime_state.json")
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict):
        raise ValueError("runtime state must be an object")
    return path, state


def _write_runtime_state(updates: dict) -> dict:
    with _RUNTIME_STATE_LOCK:
        path, state = _read_runtime_state()
        changes = dict(updates)
        pending_version = changes.get("pending_version")
        if pending_version and state.get("skipped_version") == pending_version:
            changes.update(
                {
                    "pending_version": "",
                    "pending_notes_url": "",
                    "pending_min_updatable_from": "",
                }
            )
        state.update(changes)
        write_json_atomic(path, state, ensure_ascii=False, indent=2)
    return state


def get_update_status() -> dict:
    """설정 화면에 표시할 업데이트 상태를 반환한다."""
    try:
        state = _read_runtime_state()[1]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        logging.debug("업데이트 상태를 읽지 못했습니다: %s", error)
        return {}
    status = {
        key: state.get(key)
        for key in (
            "pending_version",
            "pending_notes_url",
            "pending_min_updatable_from",
            "skipped_version",
            "last_checked_at",
            "notified_update_version",
            "last_update_bubble_date",
            "installed_update_pending",
        )
    }
    if not isinstance(status["pending_version"], str) or not _VERSION_PATTERN.fullmatch(
        status["pending_version"]
    ):
        status["pending_version"] = ""
    elif compare_versions(status["pending_version"], get_version()) <= 0:
        status["pending_version"] = ""
        status["pending_notes_url"] = ""
        status["pending_min_updatable_from"] = ""
    for key in ("pending_min_updatable_from",):
        value = status[key]
        if not isinstance(value, str) or not _VERSION_PATTERN.fullmatch(value):
            status[key] = ""
    try:
        status["pending_notes_url"] = _validate_github_url(status["pending_notes_url"])
    except ValueError:
        status["pending_notes_url"] = ""
    return status


def _request_manifest(url: str, headers: dict[str, str]) -> tuple[int, dict, bytes]:
    deadline = time.monotonic() + _TOTAL_TIMEOUT_SECONDS
    current_url = url
    for _redirect in range(5):
        parsed = urlsplit(current_url)
        allowed_hosts = _REDIRECT_HOSTS if _redirect else {_GITHUB_HOST}
        if (
            parsed.scheme != "https"
            or parsed.hostname not in allowed_hosts
            or parsed.netloc != parsed.hostname
        ):
            raise ValueError("update redirect host is not allowed")

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("update check timed out")
        connection = http.client.HTTPSConnection(
            parsed.hostname,
            timeout=min(_CONNECT_TIMEOUT_SECONDS, remaining),
            context=ssl.create_default_context(),
        )
        try:
            connection.connect()
            if connection.sock is None:
                raise OSError("update connection was closed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("update check timed out")
            connection.sock.settimeout(remaining)
            path = parsed.path or "/"
            if parsed.query:
                path += f"?{parsed.query}"
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            response_headers = {key.lower(): value for key, value in response.getheaders()}

            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                if not location:
                    raise ValueError("update redirect has no location")
                current_url = urljoin(current_url, location)
                redirected = urlsplit(current_url)
                if (
                    redirected.scheme != "https"
                    or redirected.hostname not in _REDIRECT_HOSTS
                    or redirected.netloc != redirected.hostname
                ):
                    raise ValueError("update redirect host is not allowed")
                continue
            if response.status not in {200, 304}:
                raise OSError(f"update server returned HTTP {response.status}")
            if response.status == 304:
                return 304, response_headers, b""

            body = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("update check timed out")
                connection.sock.settimeout(remaining)
                chunk = response.read(min(8192, _MAX_MANIFEST_BYTES + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > _MAX_MANIFEST_BYTES:
                    raise ValueError("update manifest exceeds the size limit")
            return 200, response_headers, bytes(body)
        finally:
            connection.close()
    raise ValueError("too many update redirects")


def _load_manifest(
    url: str, headers: dict[str, str], repository: str | None = None
) -> tuple[int, dict, dict | None]:
    status, response_headers, body = _request_manifest(url, headers)
    manifest = None
    if status == 200:
        manifest = validate_manifest(json.loads(body.decode("utf-8")), repository)
    return status, response_headers, manifest


def _record_failure() -> int:
    try:
        state = _read_runtime_state()[1]
        previous = state.get("update_check_failures", 0)
        failures = (
            previous + 1
            if isinstance(previous, int) and not isinstance(previous, bool) and previous >= 0
            else 1
        )
        _write_runtime_state(
            {
                "update_check_failures": failures,
                "last_check_attempt_at": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
        )
        return failures
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        logging.debug("업데이트 확인 실패 상태를 저장하지 못했습니다: %s", error)
        return 1


def _check_for_updates() -> tuple[int, int]:
    try:
        state = _read_runtime_state()[1]
        headers = {
            "User-Agent": f"Ari/{get_version()} (Windows)",
            "Accept": "application/json",
        }
        channel_setting = ConfigManager.get("update_channel", "stable")
        channel = "beta" if channel_setting == "beta" else "stable"
        repository = _update_repository()
        same_channel = (
            state.get("last_checked_channel") == channel
            and state.get("last_checked_repository", _DEFAULT_REPOSITORY) == repository
        )
        if same_channel and isinstance(state.get("etag"), str) and state["etag"]:
            headers["If-None-Match"] = state["etag"]
        if (
            same_channel
            and isinstance(state.get("last_modified"), str)
            and state["last_modified"]
        ):
            headers["If-Modified-Since"] = state["last_modified"]

        manifests = []
        status = 0
        cache_result = None
        if channel == "beta":
            beta_result = None
            beta_error = None
            try:
                beta_result = _load_manifest(
                    _manifest_url("beta", repository), headers, repository
                )
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                ValueError,
                TimeoutError,
                RecursionError,
                http.client.HTTPException,
            ) as error:
                beta_error = error

            stable_headers = {
                key: value
                for key, value in headers.items()
                if key not in {"If-None-Match", "If-Modified-Since"}
            }
            try:
                stable_result = _load_manifest(
                    _manifest_url("stable", repository), stable_headers, repository
                )
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                ValueError,
                TimeoutError,
                RecursionError,
                http.client.HTTPException,
            ):
                stable_result = None

            if beta_result is None and stable_result is None:
                raise beta_error
            if beta_result is not None:
                beta_status, _, beta_manifest = beta_result
                cache_result = beta_result
                status = beta_status
                if beta_manifest is not None:
                    manifests.append(beta_manifest)
            if stable_result is not None:
                stable_status, _, stable_manifest = stable_result
                if beta_result is None or stable_status == 200:
                    status = 200
                if stable_manifest is not None:
                    manifests.append(stable_manifest)
            if beta_result is not None and beta_result[0] == 304:
                pending_version = state.get("pending_version")
                if (
                    isinstance(pending_version, str)
                    and _VERSION_PATTERN.fullmatch(pending_version)
                ):
                    manifests.append(
                        {
                            "version": pending_version,
                            "notes_url": state.get("pending_notes_url", ""),
                            "min_updatable_from": state.get(
                                "pending_min_updatable_from", ""
                            ),
                        }
                    )
        else:
            cache_result = _load_manifest(
                _manifest_url(channel, repository), headers, repository
            )
            status, _, manifest = cache_result
            if manifest is not None:
                manifests.append(manifest)

        updates = {
            "last_checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_check_attempt_at": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "update_check_failures": 0,
            "last_checked_channel": channel,
            "last_checked_repository": repository,
        }
        if cache_result is not None:
            cache_status, cache_headers, _ = cache_result
            if "etag" in cache_headers:
                updates["etag"] = cache_headers["etag"]
            elif cache_status == 200:
                updates["etag"] = ""
            if "last-modified" in cache_headers:
                updates["last_modified"] = cache_headers["last-modified"]
            elif cache_status == 200:
                updates["last_modified"] = ""
        elif not same_channel:
            # 이 채널의 응답을 받지 못했으면 다른 채널에서 받은 캐시 검증값을 넘겨받지 않는다.
            updates["etag"] = ""
            updates["last_modified"] = ""

        if status == 200 or manifests:
            current_version = get_version()
            selected_manifest = None
            skipped = state.get("skipped_version")
            if not isinstance(skipped, str) or _VERSION_PATTERN.fullmatch(skipped) is None:
                skipped = ""
            for manifest in manifests:
                if compare_versions(manifest["version"], current_version) <= 0:
                    continue
                # 건너뛴 버전이 최고 버전이어도 다른 후보의 안내가 가려지지 않게 먼저 제외한다.
                if manifest["version"] == skipped:
                    continue
                # 정식판을 건너뛴 사용자에게 그보다 낮은 시험판을 권하지 않는다.
                if (
                    skipped
                    and "-" not in skipped
                    and "-" in manifest["version"]
                    and compare_versions(manifest["version"], skipped) < 0
                ):
                    continue
                if (
                    selected_manifest is None
                    or compare_versions(
                        manifest["version"], selected_manifest["version"]
                    ) > 0
                ):
                    selected_manifest = manifest
            if selected_manifest is not None:
                updates.update(
                    {
                        "pending_version": selected_manifest["version"],
                        "pending_notes_url": selected_manifest["notes_url"],
                        "pending_min_updatable_from": selected_manifest[
                            "min_updatable_from"
                        ],
                    }
                )
            else:
                updates.update(
                    {
                        "pending_version": "",
                        "pending_notes_url": "",
                        "pending_min_updatable_from": "",
                    }
                )
        _write_runtime_state(updates)
        return status, 0
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        TimeoutError,
        RecursionError,
        http.client.HTTPException,
    ) as error:
        logging.debug("업데이트 확인을 건너뜁니다: %s", error)
        return 0, _record_failure()


def _next_check_delay(failures: int) -> int:
    if failures <= 0:
        return _CHECK_INTERVAL_SECONDS
    return _CHECK_INTERVAL_SECONDS * min(2 ** min(failures, 3), 7)


def _initial_check_delay() -> int:
    try:
        state = _read_runtime_state()[1]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return _RNG.randint(60, 120)
    last_attempt = state.get("last_check_attempt_at")
    if not isinstance(last_attempt, str):
        return _RNG.randint(60, 120)
    try:
        attempted_at = datetime.strptime(last_attempt, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return _RNG.randint(60, 120)
    failures = state.get("update_check_failures", 0)
    failures = failures if isinstance(failures, int) and not isinstance(failures, bool) else 0
    due_at = attempted_at.timestamp() + _next_check_delay(failures)
    remaining = due_at - time.time()
    return int(remaining) if remaining > 0 else _RNG.randint(60, 120)


def _initial_upstream_delay() -> int:
    try:
        state = _read_runtime_state()[1]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return _RNG.randint(90, 150)
    checked_at = state.get("upstream_checked_at")
    if not isinstance(checked_at, str):
        return _RNG.randint(90, 150)
    try:
        checked = datetime.strptime(checked_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return _RNG.randint(90, 150)
    due_at = checked.timestamp() + _UPSTREAM_INTERVAL_SECONDS
    remaining = due_at - time.time()
    return int(remaining) if remaining > 0 else _RNG.randint(90, 150)


class UpdateChecker(QObject):
    """네트워크 확인을 백그라운드에서 실행하고 UI 알림을 예약한다."""

    _result_ready = Signal(object)
    status_changed = Signal(object)
    _upstream_result_ready = Signal(object)
    upstream_changed = Signal(object)

    def __init__(self, tray_icon=None, character_widget=None, is_busy=None, is_game_mode=None):
        super().__init__()
        self.tray_icon = tray_icon
        self.character_widget = character_widget
        self.is_busy = is_busy or (lambda: False)
        self.is_game_mode = is_game_mode or (lambda: False)
        self._checking = False
        self._checking_upstream = False
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.timeout.connect(self.check_now)
        self._upstream_timer = QTimer(self)
        self._upstream_timer.setSingleShot(True)
        self._upstream_timer.timeout.connect(self.check_upstream_now)
        self._notify_timer = QTimer(self)
        self._notify_timer.setSingleShot(True)
        self._notify_timer.timeout.connect(self._notify_pending)
        self._result_ready.connect(self._on_check_complete)
        self._upstream_result_ready.connect(self._on_upstream_complete)

    def start(self) -> None:
        if not is_release_build() or not _automatic_checks_enabled():
            return
        self._check_timer.start(_initial_check_delay() * 1000)
        self._upstream_timer.start(_initial_upstream_delay() * 1000)

    def check_now(self) -> None:
        if self._checking or not is_release_build():
            return
        if self.is_game_mode():
            self._check_timer.start(_CHECK_INTERVAL_SECONDS * 1000)
            return
        self._checking = True
        worker = threading.Thread(target=self._run_check, daemon=True, name="UpdateCheck")
        worker.start()

    def _run_check(self) -> None:
        try:
            status, failures = _check_for_updates()
        except Exception as error:
            logging.exception("업데이트 확인 중 예상하지 못한 오류가 발생했습니다: %s", error)
            status, failures = 0, _record_failure()
        self._result_ready.emit((status, failures))

    def _on_check_complete(self, value: object) -> None:
        self._checking = False
        status, failures = value
        delay = _CHECK_INTERVAL_SECONDS if status == 304 else _next_check_delay(failures)
        self._notify_pending()
        self.status_changed.emit(get_update_status())
        if _automatic_checks_enabled():
            self._check_timer.start(delay * 1000)

    def check_upstream_now(self) -> None:
        """원본 저장소의 최신 커밋을 확인한다. 개발 빌드에서도 수동으로 쓸 수 있다."""
        if self._checking_upstream:
            return
        if self.is_game_mode():
            self._upstream_timer.start(_UPSTREAM_INTERVAL_SECONDS * 1000)
            return
        self._checking_upstream = True
        worker = threading.Thread(
            target=self._run_upstream_check, daemon=True, name="UpstreamCheck"
        )
        worker.start()

    def _run_upstream_check(self) -> None:
        from core.upstream_checker import check_upstream, get_upstream_status

        try:
            status = check_upstream()
        except Exception as error:
            logging.exception("상류 저장소 확인 중 예상하지 못한 오류가 발생했습니다: %s", error)
            status = get_upstream_status()
        self._upstream_result_ready.emit(status)

    def _on_upstream_complete(self, status: object) -> None:
        self._checking_upstream = False
        self.upstream_changed.emit(status)
        if _automatic_checks_enabled() and is_release_build():
            self._upstream_timer.start(_UPSTREAM_INTERVAL_SECONDS * 1000)

    def _notify_pending(self) -> None:
        if self.is_game_mode() or self.is_busy():
            self._notify_timer.start(60_000)
            return
        status = get_update_status()
        current_version = get_version()
        installed_version = status.get("installed_update_pending")
        installed_notice = installed_version == current_version
        version = status.get("pending_version")
        has_update = (
            isinstance(version, str)
            and bool(version)
            and compare_versions(version, current_version) > 0
            and status.get("skipped_version") != version
        )
        if not installed_notice and not has_update:
            return

        installed_message = _("Ari {version}으로 업데이트됐어요.").format(
            version=current_version
        )
        quick_message = _("빠른 로컬 명령 처리를 사용할 수 있습니다.")
        update_message = _("Ari {version}을 사용할 수 있어요.").format(version=version)
        minimum = status.get("pending_min_updatable_from")
        if (
            has_update
            and isinstance(minimum, str)
            and minimum
            and compare_versions(current_version, minimum) < 0
        ):
            update_message = _("Ari {version}은 직접 설치해야 합니다.").format(
                version=version
            )

        tray_messages = []
        state_updates = {}
        if installed_notice:
            tray_messages.extend((installed_message, quick_message))
        if has_update and status.get("notified_update_version") != version:
            tray_messages.append(update_message)
            state_updates["notified_update_version"] = version
        if self.tray_icon is not None and tray_messages:
            self.tray_icon.showMessage(
                _("업데이트 확인") if has_update else _("업데이트 완료"),
                "\n".join(tray_messages),
                QSystemTrayIcon.Information,
                10_000,
            )

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        bubble_messages = []
        if installed_notice:
            bubble_messages.extend((installed_message, quick_message))
            state_updates["installed_update_pending"] = ""
        if has_update and status.get("last_update_bubble_date") != today:
            bubble_messages.append(update_message)
        if self.character_widget is not None and bubble_messages:
            self.character_widget.say("\n".join(bubble_messages), duration=8_000)
            state_updates["last_update_bubble_date"] = today
        elif installed_notice and self.tray_icon is not None and tray_messages:
            state_updates["installed_update_pending"] = ""

        if state_updates:
            try:
                _write_runtime_state(state_updates)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
                logging.debug("업데이트 알림 상태를 저장하지 못했습니다: %s", error)

    def notify_installed_update(self) -> None:
        self._notify_pending()

    def settings_changed(self) -> None:
        self._check_timer.stop()
        self._upstream_timer.stop()
        if _automatic_checks_enabled() and is_release_build():
            self._check_timer.start(1_000)
            self._upstream_timer.start(_UPSTREAM_INTERVAL_SECONDS * 1000)

    def skip_pending_version(self) -> None:
        status = get_update_status()
        version = status.get("pending_version")
        if isinstance(version, str) and version:
            try:
                _write_runtime_state(
                    {
                        "skipped_version": version,
                        "pending_version": "",
                        "pending_notes_url": "",
                        "pending_min_updatable_from": "",
                    }
                )
                self.status_changed.emit(get_update_status())
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
                logging.debug("건너뛴 업데이트를 저장하지 못했습니다: %s", error)

    def stop(self) -> None:
        self._check_timer.stop()
        self._upstream_timer.stop()
        self._notify_timer.stop()
