"""원본(upstream) 저장소의 마지막 커밋을 확인해 포크 동기화 시점을 알려준다.

릴리스 업데이트(update_checker)와 달리 설치 파일을 받지 않는다. GitHub REST API로
커밋 한 건만 조회하고, 결과는 runtime_state.json에 남긴다.
"""

from datetime import datetime, timezone
import http.client
import json
import logging
import re
import ssl
import time
from urllib.parse import urlsplit

from core.app_version import get_version
from core.config_manager import ConfigManager
from core.update_checker import (
    _DEFAULT_REPOSITORY,
    _normalize_repository,
    _read_runtime_state,
    _write_runtime_state,
)

_API_HOST = "api.github.com"
_API_VERSION = "2022-11-28"
_MAX_RESPONSE_BYTES = 64 * 1024
_CONNECT_TIMEOUT_SECONDS = 5
_TOTAL_TIMEOUT_SECONDS = 10
_SHA_PATTERN = re.compile(r"^[0-9a-f]{7,40}$")
_SUBJECT_LIMIT = 200
_ERROR_LIMIT = 200
_STATUS_TEXT_KEYS = (
    "upstream_repository",
    "upstream_commit",
    "upstream_commit_date",
    "upstream_commit_subject",
    "upstream_commit_url",
    "upstream_checked_at",
    "upstream_error",
)


def _upstream_repository() -> str:
    """동기화를 확인할 원본 저장소. 설정이 없거나 잘못되면 기본 저장소."""
    configured = _normalize_repository(ConfigManager.get("upstream_repository", ""))
    return configured or _DEFAULT_REPOSITORY


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _request_commit(repository: str, etag: str = "") -> tuple[int, dict, bytes]:
    headers = {
        "User-Agent": f"Ari/{get_version()} (Windows)",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": _API_VERSION,
    }
    if etag:
        headers["If-None-Match"] = etag

    deadline = time.monotonic() + _TOTAL_TIMEOUT_SECONDS
    connection = http.client.HTTPSConnection(
        _API_HOST,
        timeout=_CONNECT_TIMEOUT_SECONDS,
        context=ssl.create_default_context(),
    )
    try:
        connection.connect()
        if connection.sock is None:
            raise OSError("upstream connection was closed")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("upstream check timed out")
        connection.sock.settimeout(remaining)
        connection.request(
            "GET", f"/repos/{repository}/commits?per_page=1", headers=headers
        )
        response = connection.getresponse()
        response_headers = {key.lower(): value for key, value in response.getheaders()}
        if response.status == 304:
            return 304, response_headers, b""
        if response.status != 200:
            raise OSError(f"upstream server returned HTTP {response.status}")

        body = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("upstream check timed out")
            connection.sock.settimeout(remaining)
            chunk = response.read(min(8192, _MAX_RESPONSE_BYTES + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ValueError("upstream response exceeds the size limit")
        return 200, response_headers, bytes(body)
    finally:
        connection.close()


def _normalize_timestamp(value: object) -> str:
    if not isinstance(value, str):
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_latest_commit(payload: object, repository: str) -> dict:
    if not isinstance(payload, list) or not payload:
        raise ValueError("upstream commit list is empty")
    entry = payload[0]
    if not isinstance(entry, dict):
        raise ValueError("upstream commit entry is invalid")

    sha = entry.get("sha")
    if not isinstance(sha, str) or _SHA_PATTERN.fullmatch(sha) is None:
        raise ValueError("upstream commit hash is invalid")

    commit = entry.get("commit")
    if not isinstance(commit, dict):
        raise ValueError("upstream commit payload is invalid")

    message = commit.get("message")
    subject = message.splitlines()[0].strip() if isinstance(message, str) else ""
    author = commit.get("committer")
    if not isinstance(author, dict):
        author = commit.get("author")
    committed_at = author.get("date") if isinstance(author, dict) else None

    return {
        "sha": sha,
        "subject": subject[:_SUBJECT_LIMIT],
        "date": _normalize_timestamp(committed_at),
        "url": f"https://github.com/{repository}/commit/{sha}",
    }


def _record_error(repository: str, error: Exception) -> None:
    message = str(error).strip() or error.__class__.__name__
    try:
        _write_runtime_state(
            {
                "upstream_repository": repository,
                "upstream_checked_at": _utc_now(),
                "upstream_error": message[:_ERROR_LIMIT],
            }
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as save_error:
        logging.debug("상류 확인 실패 상태를 저장하지 못했습니다: %s", save_error)


def check_upstream() -> dict:
    """원본 저장소의 마지막 커밋을 조회하고 상태를 저장한다."""
    repository = _upstream_repository()
    try:
        state = _read_runtime_state()[1]
        etag = ""
        if state.get("upstream_repository") == repository:
            cached = state.get("upstream_etag")
            etag = cached if isinstance(cached, str) else ""

        status, headers, body = _request_commit(repository, etag)
        checked_at = _utc_now()

        if status == 304:
            _write_runtime_state(
                {
                    "upstream_repository": repository,
                    "upstream_checked_at": checked_at,
                    "upstream_error": "",
                }
            )
            return get_upstream_status()

        commit = _parse_latest_commit(json.loads(body.decode("utf-8")), repository)
        previous_sha = ""
        if state.get("upstream_repository") == repository:
            cached_sha = state.get("upstream_commit")
            previous_sha = cached_sha if isinstance(cached_sha, str) else ""
        new_etag = headers.get("etag")

        _write_runtime_state(
            {
                "upstream_repository": repository,
                "upstream_commit": commit["sha"],
                "upstream_commit_date": commit["date"],
                "upstream_commit_subject": commit["subject"],
                "upstream_commit_url": commit["url"],
                # 첫 관측은 기준점만 저장하고 새 커밋으로 알리지 않는다.
                "upstream_has_new_commits": bool(previous_sha)
                and previous_sha != commit["sha"],
                "upstream_etag": new_etag if isinstance(new_etag, str) else "",
                "upstream_checked_at": checked_at,
                "upstream_error": "",
            }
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
        logging.debug("상류 저장소 확인을 건너뜁니다: %s", error)
        _record_error(repository, error)
    return get_upstream_status()


def get_upstream_status() -> dict:
    """설정 화면에 표시할 상류 확인 상태를 반환한다."""
    try:
        state = _read_runtime_state()[1]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        logging.debug("상류 확인 상태를 읽지 못했습니다: %s", error)
        return {}

    status = {key: state.get(key) for key in _STATUS_TEXT_KEYS}
    for key in _STATUS_TEXT_KEYS:
        if not isinstance(status[key], str):
            status[key] = ""
    cached_new = state.get("upstream_has_new_commits")
    status["upstream_has_new_commits"] = (
        cached_new if isinstance(cached_new, bool) else False
    )

    if not _is_github_link(status["upstream_commit_url"]):
        status["upstream_commit_url"] = ""
    return status


def _is_github_link(value: str) -> bool:
    if not value:
        return False
    parsed = urlsplit(value)
    return (
        parsed.scheme == "https"
        and parsed.netloc == "github.com"
        and not parsed.query
        and not parsed.fragment
    )
