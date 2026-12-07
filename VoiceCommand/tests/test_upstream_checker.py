import json
import os
import tempfile
import unittest
from unittest.mock import patch

from core import upstream_checker
from core.resource_manager import ResourceManager

SHA = "a" * 40
OLD_SHA = "b" * 40


def _payload(sha=SHA, message="Fix overlay\n\nBody text", date="2026-12-01T10:00:00Z"):
    return [
        {
            "sha": sha,
            "commit": {
                "message": message,
                "author": {"date": date},
                "committer": {"date": date},
            },
        }
    ]


def _read_state(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class UpstreamCheckerTests(unittest.TestCase):
    def _runtime_state(self, directory, initial_state=None):
        path = os.path.join(directory, "runtime_state.json")
        if initial_state is not None:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(initial_state, handle)
        return path

    def test_parse_latest_commit_builds_summary(self):
        commit = upstream_checker._parse_latest_commit(
            _payload(date="2026-12-01T12:30:00+02:00"),
            "DO0OG/Ari-VoiceCommand",
        )
        self.assertEqual(commit["sha"], SHA)
        self.assertEqual(commit["subject"], "Fix overlay")
        self.assertEqual(commit["date"], "2026-12-01T10:30:00Z")
        self.assertEqual(
            commit["url"],
            f"https://github.com/DO0OG/Ari-VoiceCommand/commit/{SHA}",
        )

    def test_parse_rejects_empty_and_malformed_payloads(self):
        cases = (
            [],
            {},
            [{"sha": "not-a-sha", "commit": {"message": "x"}}],
            [{"sha": SHA, "commit": "broken"}],
            [{"sha": SHA}],
        )
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    upstream_checker._parse_latest_commit(
                        payload, "DO0OG/Ari-VoiceCommand"
                    )

    def test_first_observation_is_stored_as_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._runtime_state(directory)
            with (
                patch.object(ResourceManager, "get_runtime_path", return_value=path),
                patch.object(upstream_checker.ConfigManager, "get", return_value=""),
                patch(
                    "core.upstream_checker._request_commit",
                    return_value=(200, {"etag": "tag-1"}, json.dumps(_payload()).encode()),
                ) as request,
            ):
                status = upstream_checker.check_upstream()

            state = _read_state(path)
            self.assertEqual(request.call_args.args[1], "")
            self.assertEqual(state["upstream_repository"], "DO0OG/Ari-VoiceCommand")
            self.assertEqual(state["upstream_commit"], SHA)
            self.assertEqual(state["upstream_commit_subject"], "Fix overlay")
            self.assertEqual(state["upstream_etag"], "tag-1")
            self.assertFalse(state["upstream_has_new_commits"])
            self.assertTrue(state["upstream_checked_at"])
            self.assertEqual(state["upstream_error"], "")
            self.assertFalse(status["upstream_has_new_commits"])

    def test_new_commit_after_previous_check_is_flagged(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._runtime_state(
                directory,
                {
                    "upstream_repository": "DO0OG/Ari-VoiceCommand",
                    "upstream_commit": OLD_SHA,
                    "upstream_etag": "tag-1",
                },
            )
            with (
                patch.object(ResourceManager, "get_runtime_path", return_value=path),
                patch.object(upstream_checker.ConfigManager, "get", return_value=""),
                patch(
                    "core.upstream_checker._request_commit",
                    return_value=(200, {"etag": "tag-2"}, json.dumps(_payload()).encode()),
                ) as request,
            ):
                status = upstream_checker.check_upstream()

            self.assertEqual(request.call_args.args[1], "tag-1")
            self.assertTrue(status["upstream_has_new_commits"])
            self.assertEqual(_read_state(path)["upstream_commit"], SHA)

    def test_etag_is_not_reused_across_repositories(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._runtime_state(
                directory,
                {
                    "upstream_repository": "Other/Repo",
                    "upstream_commit": OLD_SHA,
                    "upstream_etag": "other-tag",
                },
            )
            with (
                patch.object(ResourceManager, "get_runtime_path", return_value=path),
                patch.object(upstream_checker.ConfigManager, "get", return_value=""),
                patch(
                    "core.upstream_checker._request_commit",
                    return_value=(200, {}, json.dumps(_payload()).encode()),
                ) as request,
            ):
                status = upstream_checker.check_upstream()

            self.assertEqual(request.call_args.args[1], "")
            self.assertFalse(status["upstream_has_new_commits"])

    def test_not_modified_keeps_previous_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._runtime_state(
                directory,
                {
                    "upstream_repository": "DO0OG/Ari-VoiceCommand",
                    "upstream_commit": OLD_SHA,
                    "upstream_commit_subject": "Old subject",
                    "upstream_etag": "tag-1",
                },
            )
            with (
                patch.object(ResourceManager, "get_runtime_path", return_value=path),
                patch.object(upstream_checker.ConfigManager, "get", return_value=""),
                patch(
                    "core.upstream_checker._request_commit",
                    return_value=(304, {}, b""),
                ),
            ):
                status = upstream_checker.check_upstream()

            self.assertEqual(status["upstream_commit"], OLD_SHA)
            self.assertEqual(status["upstream_commit_subject"], "Old subject")
            self.assertEqual(status["upstream_error"], "")

    def test_failure_is_recorded_without_dropping_previous_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._runtime_state(
                directory,
                {
                    "upstream_repository": "DO0OG/Ari-VoiceCommand",
                    "upstream_commit": OLD_SHA,
                },
            )
            with (
                patch.object(ResourceManager, "get_runtime_path", return_value=path),
                patch.object(upstream_checker.ConfigManager, "get", return_value=""),
                patch(
                    "core.upstream_checker._request_commit",
                    side_effect=OSError("upstream server returned HTTP 403"),
                ),
                patch("core.upstream_checker.logging.debug") as log_debug,
            ):
                status = upstream_checker.check_upstream()

            state = _read_state(path)
            self.assertEqual(state["upstream_commit"], OLD_SHA)
            self.assertIn("403", state["upstream_error"])
            self.assertEqual(status["upstream_error"], state["upstream_error"])
            log_debug.assert_called_once()

    def test_invalid_repository_setting_falls_back_to_default(self):
        def fake_get(key, default=None):
            if key == "upstream_repository":
                return "not a repository"
            return default

        with patch.object(upstream_checker.ConfigManager, "get", side_effect=fake_get):
            self.assertEqual(
                upstream_checker._upstream_repository(), "DO0OG/Ari-VoiceCommand"
            )

        def fork_get(key, default=None):
            if key == "upstream_repository":
                return " IffyChan/Ari-VoiceCommand "
            return default

        with patch.object(upstream_checker.ConfigManager, "get", side_effect=fork_get):
            self.assertEqual(
                upstream_checker._upstream_repository(), "IffyChan/Ari-VoiceCommand"
            )

    def test_get_upstream_status_sanitizes_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._runtime_state(
                directory,
                {
                    "upstream_repository": 5,
                    "upstream_commit": None,
                    "upstream_commit_url": "http://example.com/commit",
                    "upstream_has_new_commits": "yes",
                },
            )
            with patch.object(ResourceManager, "get_runtime_path", return_value=path):
                status = upstream_checker.get_upstream_status()

            self.assertEqual(status["upstream_repository"], "")
            self.assertEqual(status["upstream_commit"], "")
            self.assertEqual(status["upstream_commit_url"], "")
            self.assertFalse(status["upstream_has_new_commits"])

    def test_get_upstream_status_returns_empty_dict_on_broken_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "runtime_state.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("[1, 2, 3]")
            with patch.object(ResourceManager, "get_runtime_path", return_value=path):
                self.assertEqual(upstream_checker.get_upstream_status(), {})


if __name__ == "__main__":
    unittest.main()
