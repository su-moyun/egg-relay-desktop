"""Unit tests for keeper/instabox_scheduler.py (scheduled fixed-time restart)."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from keeper import instabox_keepalive, instabox_scheduler  # noqa: E402


class TestScheduleParsing(unittest.TestCase):
    def test_parse_restart_times_sorts_and_dedups(self):
        self.assertEqual(
            instabox_scheduler.parse_restart_times("20:00, 09:00, 14:30, 09:00"),
            [(9, 0), (14, 30), (20, 0)],
        )
        self.assertEqual(instabox_scheduler.parse_restart_times("  "), [])

    def test_parse_restart_times_rejects_invalid(self):
        for bad in ("25:00", "12:60", "abc", "9"):
            with self.assertRaises(ValueError):
                instabox_scheduler.parse_restart_times(bad)

    def test_parse_interval_seconds(self):
        self.assertIsNone(instabox_scheduler.parse_interval_seconds(""))
        self.assertEqual(instabox_scheduler.parse_interval_seconds("3600"), 3600)
        self.assertEqual(instabox_scheduler.parse_interval_seconds("120m"), 7200)
        self.assertEqual(instabox_scheduler.parse_interval_seconds("4h"), 14400)
        self.assertEqual(instabox_scheduler.parse_interval_seconds("1d"), 86400)

    def test_parse_interval_seconds_rejects_invalid(self):
        for bad in ("0", "-10m", "2w", "abc"):
            with self.assertRaises(ValueError):
                instabox_scheduler.parse_interval_seconds(bad)

    def test_compute_next_time_run_same_day_and_rollover(self):
        times = [(9, 0), (14, 0), (20, 0)]
        now1 = datetime(2026, 12, 17, 10, 30, tzinfo=timezone.utc)
        self.assertEqual(
            instabox_scheduler.compute_next_time_run(now1, times),
            datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc),
        )
        # Exact boundary strictly moves to the next slot
        now2 = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(
            instabox_scheduler.compute_next_time_run(now2, times),
            datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc),
        )


class TestRestartLifecycle(unittest.TestCase):
    def _mock_client(self, states_seq: list[tuple[str, bool]]):
        calls: list[tuple[str, str, dict | None]] = []
        idx = {"i": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            method = request.method
            calls.append((method, path, None))
            if method == "GET" and path.endswith("/v1/machines/m_test"):
                pos = min(idx["i"], len(states_seq) - 1)
                idx["i"] += 1
                st, rdy = states_seq[pos]
                return httpx.Response(
                    200,
                    json={
                        "machine": {
                            "id": "m_test",
                            "state": st,
                            "runtime": {"ready": rdy},
                            "runStartedAt": "2026-12-17T09:00:00Z",
                        }
                    },
                )
            if method == "POST" and path.endswith("/exec"):
                return httpx.Response(200, json={"exitCode": 0, "stdout": "STARTED\n"})
            if method == "POST":
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        return client, calls

    def test_running_machine_uses_pause_resume_and_boots_relay(self):
        orig_sleep = instabox_scheduler.time.sleep
        instabox_scheduler.time.sleep = lambda _s: None
        try:
            client, calls = self._mock_client(
                [
                    ("running", True),
                    ("paused", False),
                    ("running", True),
                ]
            )
            with client:
                instabox_scheduler.restart_and_boot_relay(
                    client,
                    api_base="https://api.instabox.sh",
                    api_key="ibk_real_key",
                    machine_id="m_test",
                    restart_action="pause_resume",
                )
            paths = [(m, p) for m, p, _ in calls]
            self.assertEqual(
                paths,
                [
                    ("GET", "/v1/machines/m_test"),
                    ("POST", "/v1/machines/m_test/pause"),
                    ("GET", "/v1/machines/m_test"),
                    ("POST", "/v1/machines/m_test/resume"),
                    ("GET", "/v1/machines/m_test"),
                    ("POST", "/v1/machines/m_test/exec"),
                ],
            )
        finally:
            instabox_scheduler.time.sleep = orig_sleep

    def test_stopped_machine_starts_directly_without_pause(self):
        orig_sleep = instabox_scheduler.time.sleep
        instabox_scheduler.time.sleep = lambda _s: None
        try:
            client, calls = self._mock_client(
                [
                    ("stopped", False),
                    ("running", True),
                ]
            )
            with client:
                instabox_scheduler.restart_and_boot_relay(
                    client,
                    api_base="https://api.instabox.sh",
                    api_key="ibk_real_key",
                    machine_id="m_test",
                )
            paths = [(m, p) for m, p, _ in calls]
            self.assertEqual(
                paths,
                [
                    ("GET", "/v1/machines/m_test"),
                    ("POST", "/v1/machines/m_test/start"),
                    ("GET", "/v1/machines/m_test"),
                    ("POST", "/v1/machines/m_test/exec"),
                ],
            )
        finally:
            instabox_scheduler.time.sleep = orig_sleep

    def test_restart_mode_falls_back_to_pause_resume_on_404(self):
        orig_sleep = instabox_scheduler.time.sleep
        instabox_scheduler.time.sleep = lambda _s: None
        calls: list[tuple[str, str]] = []
        states = [("running", True), ("paused", False), ("running", True)]
        idx = {"i": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path))
            if request.method == "GET":
                pos = min(idx["i"], len(states) - 1)
                idx["i"] += 1
                st, rdy = states[pos]
                return httpx.Response(200, json={"machine": {"state": st, "runtime": {"ready": rdy}}})
            if request.url.path.endswith("/restart"):
                return httpx.Response(404, json={"error": "not found"})
            if request.url.path.endswith("/exec"):
                return httpx.Response(200, json={"exitCode": 0, "stdout": "STARTED"})
            return httpx.Response(200, json={"ok": True})

        try:
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                instabox_scheduler.restart_and_boot_relay(
                    client,
                    api_base="https://api.instabox.sh",
                    api_key="ibk_real_key",
                    machine_id="m_test",
                    restart_action="restart",
                )
            self.assertIn(("POST", "/v1/machines/m_test/restart"), calls)
            self.assertIn(("POST", "/v1/machines/m_test/pause"), calls)
            self.assertIn(("POST", "/v1/machines/m_test/resume"), calls)
        finally:
            instabox_scheduler.time.sleep = orig_sleep

    def test_keepalive_shim_exports_scheduler(self):
        self.assertIs(instabox_keepalive.restart_and_boot_relay, instabox_scheduler.restart_and_boot_relay)

    def test_scheduler_disabled_by_default_and_long_cooldown_supported(self):
        import os
        from datetime import timedelta
        from unittest import mock

        self.assertEqual(instabox_scheduler.DEFAULT_RESTART_TIMES, "00:00,06:00,12:00,18:00")
        self.assertEqual(
            instabox_scheduler.parse_restart_times(instabox_scheduler.DEFAULT_RESTART_TIMES),
            [(0, 0), (6, 0), (12, 0), (18, 0)],
        )

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("INSTABOX_SCHEDULER_ENABLED", None)
            self.assertFalse(instabox_scheduler.is_scheduler_enabled())
            self.assertTrue(instabox_scheduler.is_scheduler_enabled("1"))
            self.assertTrue(instabox_scheduler.is_scheduler_enabled("true"))
            self.assertFalse(instabox_scheduler.is_scheduler_enabled("0"))
            # 默认关闭时直接退出、不请求 API
            with mock.patch.object(instabox_scheduler.httpx, "Client") as mock_cli:
                instabox_scheduler.main([])
                mock_cli.assert_not_called()

        # 冷却等待覆盖第 2/3 次 60~135 分钟 max-run 冷却（>300s 不再被截断在 300s）
        slept: list[float] = []
        orig_sleep = instabox_scheduler.time.sleep
        instabox_scheduler.time.sleep = lambda s: slept.append(s)
        calls: list[tuple[str, str]] = []
        idx = {"i": 0}
        future_cooldown = (datetime.now(timezone.utc) + timedelta(minutes=70)).isoformat()

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path))
            if request.method == "GET":
                i = idx["i"]
                idx["i"] += 1
                if i == 0:
                    return httpx.Response(
                        200,
                        json={
                            "machine": {
                                "state": "suspended",
                                "cooldownUntil": future_cooldown,
                                "runtime": {"ready": False},
                            }
                        },
                    )
                if i == 1:
                    return httpx.Response(200, json={"machine": {"state": "suspended", "runtime": {"ready": False}}})
                return httpx.Response(200, json={"machine": {"state": "running", "runtime": {"ready": True}}})
            if request.url.path.endswith("/exec"):
                return httpx.Response(200, json={"exitCode": 0, "stdout": "STARTED"})
            return httpx.Response(200, json={"ok": True})

        try:
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                instabox_scheduler.restart_and_boot_relay(
                    client,
                    api_base="https://api.instabox.sh",
                    api_key="ibk_real_key",
                    machine_id="m_test",
                )
            self.assertTrue(any(s > 3600 for s in slept), f"expected >3600s sleep for 70m cooldown, got {slept}")
        finally:
            instabox_scheduler.time.sleep = orig_sleep


if __name__ == "__main__":
    unittest.main(verbosity=2)
