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


class TestContinuousKeepalive(unittest.TestCase):
    def test_keepalive_reexports_scheduler_helpers(self):
        self.assertIs(instabox_keepalive.restart_and_boot_relay, instabox_scheduler.restart_and_boot_relay)
        self.assertIs(instabox_keepalive.get_machine, instabox_scheduler.get_machine)
        self.assertIs(instabox_keepalive.exec_cmd, instabox_scheduler.exec_cmd)
        self.assertIs(instabox_keepalive.post_lifecycle, instabox_scheduler.post_lifecycle)
        self.assertIs(instabox_keepalive.wait_for_state, instabox_scheduler.wait_for_state)
        self.assertIs(instabox_keepalive.build_remote_start_command, instabox_scheduler.build_remote_start_command)
        self.assertIs(instabox_keepalive._parse_iso, instabox_scheduler._parse_iso)
        self.assertEqual(instabox_keepalive.API_BASE, instabox_scheduler.API_BASE)
        self.assertEqual(
            instabox_keepalive.DEFAULT_MAX_COOLDOWN_WAIT,
            instabox_scheduler.DEFAULT_MAX_COOLDOWN_WAIT,
        )

    def test_run_keepalive_step_pings_on_interval_and_idles_between(self):
        import os
        from datetime import timedelta
        from unittest import mock

        now_utc = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        machine = {
            "id": "m_test",
            "state": "running",
            "runtime": {"ready": True},
            "runStartedAt": (now_utc - timedelta(minutes=10)).isoformat(),
            "maxRunMinutes": 480,
        }
        tracker: dict = {}

        with (
            mock.patch.dict(
                os.environ,
                {"RELAY_PROXY_URL": "", "INSTABOX_REMOTE_START_CMD": "", "KEEPALIVE_REMOTE_START_CMD": ""},
                clear=False,
            ),
            mock.patch.object(instabox_keepalive, "PROXY_URL", None),
            mock.patch.object(
                instabox_keepalive,
                "exec_cmd",
                return_value={"exitCode": 0, "stdout": "ALIVE\n"},
            ) as mock_exec,
            mock.patch.object(
                instabox_keepalive, "ping_public", return_value=True
            ) as mock_ping,
            httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))) as client,
        ):
            r1 = instabox_keepalive.run_keepalive_step(
                client,
                machine,
                tracker,
                api_base="https://api.instabox.sh",
                api_key="ibk_real_key",
                machine_id="m_test",
                ping_url="https://relay.example.com/health",
                ping_interval=600,
                renew_before=360,
                now_mono=1000.0,
                now_utc=now_utc,
            )
            self.assertEqual(r1["action"], "pinged")
            self.assertEqual(r1["state"], "running")
            self.assertEqual(mock_exec.call_count, 1)
            self.assertIn("start.sh", mock_exec.call_args.args[4])
            mock_ping.assert_called_once_with(
                "https://relay.example.com/health", proxy_url=None
            )

            # Within ping_interval -> idle, no exec/ping
            r2 = instabox_keepalive.run_keepalive_step(
                client,
                machine,
                tracker,
                api_base="https://api.instabox.sh",
                api_key="ibk_real_key",
                machine_id="m_test",
                ping_url="https://relay.example.com/health",
                ping_interval=600,
                renew_before=360,
                now_mono=1300.0,
                now_utc=now_utc + timedelta(seconds=300),
            )
            self.assertEqual(r2["action"], "idle")
            self.assertEqual(mock_exec.call_count, 1)
            self.assertEqual(mock_ping.call_count, 1)

            # Reaching ping_interval -> ping again
            r3 = instabox_keepalive.run_keepalive_step(
                client,
                machine,
                tracker,
                api_base="https://api.instabox.sh",
                api_key="ibk_real_key",
                machine_id="m_test",
                ping_url="https://relay.example.com/health",
                ping_interval=600,
                renew_before=360,
                now_mono=1600.0,
                now_utc=now_utc + timedelta(seconds=600),
            )
            self.assertEqual(r3["action"], "pinged")
            self.assertEqual(mock_exec.call_count, 2)
            self.assertEqual(mock_ping.call_count, 2)

    def test_run_keepalive_step_renews_when_remaining_within_renew_before(self):
        import json
        from datetime import timedelta
        from unittest import mock

        now_utc = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        machine = {
            "id": "m_test",
            "state": "running",
            "runtime": {"ready": True},
            "runStartedAt": (now_utc - timedelta(minutes=475)).isoformat(),
            "maxRunMinutes": 480,
        }
        calls: list[tuple[str, str]] = []
        exec_cmds: list[str] = []
        states = [("paused", False), ("running", True)]
        idx = {"i": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path))
            if request.method == "GET":
                pos = min(idx["i"], len(states) - 1)
                idx["i"] += 1
                st, rdy = states[pos]
                return httpx.Response(
                    200,
                    json={
                        "machine": {
                            "id": "m_test",
                            "state": st,
                            "runtime": {"ready": rdy},
                            "runStartedAt": now_utc.isoformat(),
                            "maxRunMinutes": 480,
                        }
                    },
                )
            if request.url.path.endswith("/exec"):
                payload = json.loads(request.content.decode("utf-8"))
                exec_cmds.append(payload.get("cmd", ""))
                return httpx.Response(200, json={"exitCode": 0, "stdout": "STARTED\n"})
            return httpx.Response(200, json={"ok": True})

        with (
            mock.patch("time.sleep", return_value=None),
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
        ):
            res = instabox_keepalive.run_keepalive_step(
                client,
                machine,
                {},
                api_base="https://api.instabox.sh",
                api_key="ibk_real_key",
                machine_id="m_test",
                renew_before=360,
                remote_dir="/data/relay",
                now_mono=2000.0,
                now_utc=now_utc,
            )

        self.assertEqual(res["action"], "renewed")
        self.assertEqual(res["state"], "running")
        self.assertEqual(
            calls,
            [
                ("POST", "/v1/machines/m_test/pause"),
                ("GET", "/v1/machines/m_test"),
                ("POST", "/v1/machines/m_test/resume"),
                ("GET", "/v1/machines/m_test"),
                ("POST", "/v1/machines/m_test/exec"),
            ],
        )
        self.assertEqual(len(exec_cmds), 1)
        self.assertIn("start.sh", exec_cmds[0])

    def test_run_keepalive_step_resumes_when_suspended_or_not_ready(self):
        import json
        from unittest import mock

        # 1) suspended -> resume -> exec start.sh
        calls_susp: list[tuple[str, str]] = []
        exec_cmds_susp: list[str] = []

        def handler_susp(request: httpx.Request) -> httpx.Response:
            calls_susp.append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={"machine": {"id": "m_test", "state": "running", "runtime": {"ready": True}}},
                )
            if request.url.path.endswith("/exec"):
                payload = json.loads(request.content.decode("utf-8"))
                exec_cmds_susp.append(payload.get("cmd", ""))
                return httpx.Response(200, json={"exitCode": 0, "stdout": "STARTED\n"})
            return httpx.Response(200, json={"ok": True})

        with (
            mock.patch("time.sleep", return_value=None),
            httpx.Client(transport=httpx.MockTransport(handler_susp)) as client,
        ):
            res_susp = instabox_keepalive.run_keepalive_step(
                client,
                {"id": "m_test", "state": "suspended", "runtime": {"ready": False}},
                {},
                api_base="https://api.instabox.sh",
                api_key="ibk_real_key",
                machine_id="m_test",
                remote_dir="/data/relay",
                now_mono=3000.0,
            )

        self.assertEqual(res_susp["action"], "renewed")
        self.assertEqual(
            calls_susp,
            [
                ("POST", "/v1/machines/m_test/resume"),
                ("GET", "/v1/machines/m_test"),
                ("POST", "/v1/machines/m_test/exec"),
            ],
        )
        self.assertTrue(exec_cmds_susp and "start.sh" in exec_cmds_susp[0])

        # 2) running but not ready -> pause -> resume -> exec start.sh
        calls_nr: list[tuple[str, str]] = []
        exec_cmds_nr: list[str] = []
        nr_states = [("paused", False), ("running", True)]
        nr_idx = {"i": 0}

        def handler_nr(request: httpx.Request) -> httpx.Response:
            calls_nr.append((request.method, request.url.path))
            if request.method == "GET":
                pos = min(nr_idx["i"], len(nr_states) - 1)
                nr_idx["i"] += 1
                st, rdy = nr_states[pos]
                return httpx.Response(
                    200,
                    json={"machine": {"id": "m_test", "state": st, "runtime": {"ready": rdy}}},
                )
            if request.url.path.endswith("/exec"):
                payload = json.loads(request.content.decode("utf-8"))
                exec_cmds_nr.append(payload.get("cmd", ""))
                return httpx.Response(200, json={"exitCode": 0, "stdout": "STARTED\n"})
            return httpx.Response(200, json={"ok": True})

        with (
            mock.patch("time.sleep", return_value=None),
            httpx.Client(transport=httpx.MockTransport(handler_nr)) as client,
        ):
            res_nr = instabox_keepalive.run_keepalive_step(
                client,
                {"id": "m_test", "state": "running", "runtime": {"ready": False}},
                {},
                api_base="https://api.instabox.sh",
                api_key="ibk_real_key",
                machine_id="m_test",
                remote_dir="/data/relay",
                now_mono=3100.0,
            )

        self.assertEqual(res_nr["action"], "renewed")
        self.assertIn(("POST", "/v1/machines/m_test/resume"), calls_nr)
        self.assertIn(("POST", "/v1/machines/m_test/exec"), calls_nr)
        self.assertTrue(exec_cmds_nr and "start.sh" in exec_cmds_nr[0])

    def test_keepalive_main_disabled_exits_without_requests(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("INSTABOX_SCHEDULER_ENABLED", None)
            with mock.patch.object(instabox_keepalive.httpx, "Client") as mock_cli:
                instabox_keepalive.main([])
                mock_cli.assert_not_called()

    def test_keepalive_main_once_calls_run_keepalive_once(self):
        import os
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            env = {
                "INSTABOX_API_KEY": "ibk_real_key",
                "INSTABOX_MACHINE_ID": "m_test",
                "INSTABOX_SCHEDULER_ENABLED": "0",
                "RELAY_PROXY_URL": "",
                "KEEPALIVE_LOG_PATH": str(Path(tmpdir) / "keepalive.log"),
            }
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch.object(instabox_keepalive, "PROXY_URL", None),
                mock.patch.object(
                    instabox_keepalive,
                    "run_keepalive_once",
                    return_value={"action": "pinged", "state": "running"},
                ) as mock_once,
            ):
                instabox_keepalive.main(
                    ["--once", "--ping-url", "https://relay.example.com/health", "--renew-before", "420"]
                )
            for h in list(instabox_keepalive.log.handlers):
                if hasattr(h, "baseFilename"):
                    instabox_keepalive.log.removeHandler(h)
                    h.close()

        mock_once.assert_called_once()
        _, kwargs = mock_once.call_args
        self.assertEqual(kwargs["api_key"], "ibk_real_key")
        self.assertEqual(kwargs["machine_id"], "m_test")
        self.assertEqual(kwargs["ping_url"], "https://relay.example.com/health")
        self.assertEqual(kwargs["renew_before"], 420)

    def test_scheduler_mode_keepalive_delegates_to_keepalive_main(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("INSTABOX_SCHEDULER_ENABLED", None)
            with mock.patch.object(instabox_keepalive, "main") as mock_ka_main:
                # Disabled without --once/--force -> exits without delegating
                instabox_scheduler.main(["--mode", "keepalive"])
                mock_ka_main.assert_not_called()

                # With --once -> delegates to instabox_keepalive.main(["--once"])
                instabox_scheduler.main(["--mode", "keepalive", "--once"])
                mock_ka_main.assert_called_once_with(["--once"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
