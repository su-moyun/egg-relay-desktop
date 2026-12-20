"""Lifecycle test for RelaySupervisor with real aistudio-api + gateway workers."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import httpx
import pytest

import yaml

from egg_relay_desktop.config_init import DesktopSettings
from egg_relay_desktop.paths import resolve_app_paths
from egg_relay_desktop.secrets_mgr import SecretsBundle
from egg_relay_desktop.supervisor import RelaySupervisor, find_free_port

REPO_ROOT = Path(__file__).resolve().parents[2]

_PRUNED_DIR_NAMES = {
    ".git",
    ".pytest_cache",
    ".mcp-trash",
    ".deps",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
}


def _repo_snapshot(root: Path) -> set[str]:
    """Return all repo files except VCS/third-party caches we never touch."""
    snapshot: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in _PRUNED_DIR_NAMES and not name.startswith(".venv")
        ]
        for filename in filenames:
            full = Path(dirpath) / filename
            snapshot.add(full.relative_to(root).as_posix())
    return snapshot


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        raw_handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not raw_handle:
            return False
        handle = ctypes.c_void_p(raw_handle)
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _cim_processes(
    marker: str,
    *,
    name_equals: str | None = None,
    name_in: tuple[str, ...] | None = None,
) -> list[str]:
    """List Windows processes whose command line contains ``marker``."""
    if os.name != "nt":
        return []
    conditions = ["$_.CommandLine", "$_.CommandLine.Contains($env:EGG_TEST_MARKER)"]
    if name_equals:
        conditions.append(f"$_.Name -eq '{name_equals}'")
    if name_in:
        joined = ",".join(f"'{name}'" for name in name_in)
        conditions.append(f"@({joined}) -contains $_.Name")
    script = (
        "Get-CimInstance Win32_Process | Where-Object { "
        + " -and ".join(conditions)
        + " } | ForEach-Object { \"$($_.ProcessId)|$($_.Name)\" }"
    )
    env = os.environ.copy()
    env["EGG_TEST_MARKER"] = marker
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=25,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
    )
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def _wait_until_absent(check, timeout: float = 8.0) -> list[str]:
    deadline = time.monotonic() + timeout
    remaining: list[str] = []
    while time.monotonic() < deadline:
        remaining = check()
        if not remaining:
            return []
        time.sleep(0.25)
    return remaining


def test_find_free_port_prefers_free_port_and_avoids_busy(monkeypatch):
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = int(occupied.getsockname()[1])
        alternative = find_free_port(busy_port)
        assert alternative != busy_port
        assert 0 < alternative < 65536

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as freed:
        freed.bind(("127.0.0.1", 0))
        free_port = int(freed.getsockname()[1])
    assert find_free_port(free_port) == free_port


def _dummy_secrets() -> SecretsBundle:
    return SecretsBundle(
        web_password="web-secret",
        admin_password="admin-secret",
        upstream_api_key="sk-aistudio-supervisor-test",
        admin_secret="a" * 64,
        admin_portal_token="b" * 16,
    )


def test_gateway_env_includes_cloudflared_protocol(tmp_path):
    paths = resolve_app_paths(tmp_path / "root")
    supervisor = RelaySupervisor(
        paths,
        settings=DesktopSettings(proxy_mode="direct", cloudflared_protocol="quic"),
        secrets=_dummy_secrets(),
    )
    env = supervisor.gateway_env(13001)
    assert env["GATEWAY_CLOUDFLARED_PROTOCOL"] == "quic"

    default_supervisor = RelaySupervisor(
        paths,
        settings=DesktopSettings(proxy_mode="direct"),
        secrets=_dummy_secrets(),
    )
    assert default_supervisor.gateway_env(13001)["GATEWAY_CLOUDFLARED_PROTOCOL"] == "auto"


def test_api_key_error_cooldown_passthrough(tmp_path, monkeypatch):
    paths = resolve_app_paths(tmp_path / "root")
    supervisor = RelaySupervisor(
        paths,
        settings=DesktopSettings(proxy_mode="direct"),
        secrets=_dummy_secrets(),
    )
    captured: list[tuple[str, str, dict]] = []

    def fake_gateway_json(method, path, **kwargs):
        captured.append((method, path, kwargs))
        body = kwargs.get("json_body") or {}
        return {"success": True, "data": {"id": 1, **body}}

    monkeypatch.setattr(supervisor, "_gateway_json", fake_gateway_json)

    created = supervisor.create_api_key("cooldown-off", error_cooldown=False)
    assert created.get("error_cooldown") is False
    method, path, kwargs = captured[-1]
    assert method == "POST"
    assert path == "/api/token/"
    assert kwargs["json_body"]["error_cooldown"] is False

    updated = supervisor.update_api_key(1, error_cooldown=False)
    assert updated.get("error_cooldown") is False
    method, path, kwargs = captured[-1]
    assert method == "PUT"
    assert path == "/api/token/1"
    assert kwargs["json_body"] == {"error_cooldown": False}

    # Existing parameter shapes stay unchanged when the flag is omitted.
    supervisor.create_api_key("plain")
    assert "error_cooldown" not in captured[-1][2]["json_body"]
    supervisor.update_api_key(1, name="plain-renamed")
    assert captured[-1][2]["json_body"] == {"name": "plain-renamed"}


def test_get_quick_tunnel_status_new_and_legacy_gateway(tmp_path, monkeypatch):
    paths = resolve_app_paths(tmp_path / "root")
    supervisor = RelaySupervisor(
        paths,
        settings=DesktopSettings(proxy_mode="direct", cloudflared_protocol="quic"),
        secrets=_dummy_secrets(),
    )
    fixture = {
        "response": {
            "success": True,
            "url": "https://legacy.trycloudflare.com",
            "api_url": "https://legacy.trycloudflare.com/v1",
        }
    }

    def fake_gateway_json(method, path, **kwargs):
        if path == "/__gateway/quick-url/rotate":
            return {"success": True, "url": "https://rotated.trycloudflare.com"}
        return dict(fixture["response"])

    monkeypatch.setattr(supervisor, "_gateway_json", fake_gateway_json)

    # Legacy gateway only returns url/api_url: remaining fields are inferred.
    legacy = supervisor.get_quick_tunnel_status()
    assert legacy == {
        "url": "https://legacy.trycloudflare.com",
        "api_url": "https://legacy.trycloudflare.com/v1",
        "running": True,
        "registered": True,
        "connections": 1,
        "protocol": "",
        "last_error": "",
    }

    # New gateway returns full status fields.
    fixture["response"] = {
        "success": True,
        "url": "https://new.trycloudflare.com",
        "api_url": "https://new.trycloudflare.com/v1",
        "running": True,
        "registered": False,
        "connections": 0,
        "protocol": "quic",
        "last_error": "TLS handshake timeout",
    }
    new_status = supervisor.get_quick_tunnel_status()
    assert new_status == {
        "url": "https://new.trycloudflare.com",
        "api_url": "https://new.trycloudflare.com/v1",
        "running": True,
        "registered": False,
        "connections": 0,
        "protocol": "quic",
        "last_error": "TLS handshake timeout",
    }

    # List-style connections are counted; rotate forwards optional protocol.
    fixture["response"] = {
        "success": True,
        "url": "https://counted.trycloudflare.com",
        "running": True,
        "registered": True,
        "connections": [0, 1, 2],
        "protocol": "quic",
    }
    counted = supervisor.get_quick_tunnel_status()
    assert counted["connections"] == 3
    assert counted["api_url"] == "https://counted.trycloudflare.com/v1"

    captured: list[tuple[str, str, dict]] = []

    def capture_gateway_json(method, path, **kwargs):
        captured.append((method, path, kwargs))
        return {"success": True, "url": "https://rotated.trycloudflare.com"}

    monkeypatch.setattr(supervisor, "_gateway_json", capture_gateway_json)
    rotated = supervisor.rotate_quick_tunnel("quic")
    assert rotated["url"] == "https://rotated.trycloudflare.com"
    method, path, kwargs = captured[-1]
    assert method == "POST"
    assert path == "/__gateway/quick-url/rotate"
    assert kwargs["json_body"] == {"protocol": "quic"}
    assert kwargs["params"] == {"protocol": "quic"}

    # No protocol keeps the old request shape.
    supervisor.rotate_quick_tunnel()
    assert captured[-1][2]["json_body"] is None
    assert captured[-1][2]["params"] is None

    with pytest.raises(ValueError):
        supervisor.rotate_quick_tunnel("bogus")


def test_format_http_error_preserves_long_log_path():
    import httpx
    from egg_relay_desktop.supervisor import _format_http_error

    long_path = (
        r"C:\Users\VeryLongWindowsUserName\AppData\Local\EggRelay"
        r"\PortableBundleWithLongDirectoryName\cloudflared\quick-gw.log"
    )
    resp = httpx.Response(
        504,
        json={
            "success": False,
            "message": f"20 秒内没拿到新临时地址，请查看日志: {long_path}",
        },
    )
    formatted = _format_http_error("gateway POST /__gateway/quick-url/rotate 失败", resp)
    assert "HTTP 504" in formatted
    assert long_path in formatted
    assert "{" not in formatted


def test_runtime_status_includes_quick_tunnel_object(tmp_path, monkeypatch):
    paths = resolve_app_paths(tmp_path / "root")
    supervisor = RelaySupervisor(
        paths,
        settings=DesktopSettings(proxy_mode="direct", cloudflared_protocol="quic"),
        secrets=_dummy_secrets(),
    )
    supervisor._ai_port = 18080
    supervisor._gateway_port = 13001
    quick_status = {
        "url": "https://quick.trycloudflare.com",
        "api_url": "https://quick.trycloudflare.com/v1",
        "running": True,
        "registered": True,
        "connections": 2,
        "protocol": "quic",
        "last_error": "",
    }
    monkeypatch.setattr(supervisor, "effective_proxy", lambda: "direct")
    monkeypatch.setattr(
        supervisor,
        "get_gateway_admin_info",
        lambda: {"success": True, "quick_url": "https://quick.trycloudflare.com"},
    )
    monkeypatch.setattr(supervisor, "get_quick_tunnel_status", lambda: dict(quick_status))
    monkeypatch.setattr(supervisor, "list_google_accounts", lambda: [])
    monkeypatch.setattr(supervisor, "list_api_keys", lambda: [])
    monkeypatch.setattr(supervisor, "_health_ok", lambda port, timeout=1.0: True)

    status = supervisor.get_runtime_status()
    assert status["quick_tunnel"] == quick_status
    assert status["quick_tunnel_url"] == "https://quick.trycloudflare.com"
    assert status["quick_url"] == "https://quick.trycloudflare.com"
    assert status["quick_api_url"] == "https://quick.trycloudflare.com/v1"
    assert status["public_info"]["quick_tunnel_url"] == (
        "https://quick.trycloudflare.com"
    )
    assert status["errors"] == {}


def test_supervisor_lifecycle_real_workers(tmp_path, monkeypatch):
    data_root = tmp_path / f"egg-relay-data-{uuid.uuid4().hex[:8]}"
    marker = data_root.name
    monkeypatch.setenv("EGG_RELAY_DATA_DIR", str(data_root))

    app_paths = resolve_app_paths()
    assert app_paths.user_data_dir == data_root

    waa_signer = app_paths.waa_signer_exe
    assert waa_signer is not None
    assert waa_signer.is_file()
    assert waa_signer.resolve() == (
        REPO_ROOT / "aistudio-api" / "waa-signer" / "bin" / "waa-signer.exe"
    ).resolve()

    repo_before = _repo_snapshot(REPO_ROOT)
    supervisor = RelaySupervisor(
        app_paths,
        settings=DesktopSettings(proxy_mode="direct"),
        startup_timeout=45.0,
    )
    final_workers: dict[str, object] = {}
    try:
        supervisor.start()
        assert supervisor.is_running
        assert supervisor.ai_port and supervisor.gateway_port
        assert supervisor.secrets.upstream_api_key != supervisor.secrets.web_password

        # Real HTTP /health checks via isolated client
        with httpx.Client(trust_env=False, timeout=4.0) as client:
            ai_health = client.get(f"{supervisor.ai_base_url}/health")
            gw_health = client.get(f"{supervisor.gateway_base_url}/health")
        assert ai_health.status_code == 200
        assert ai_health.json().get("status") == "ok"
        assert gw_health.status_code == 200
        assert gw_health.json().get("ok") is True

        # All runtime artifacts live under the temporary EGG_RELAY_DATA_DIR
        for secret_name in (
            "web_password",
            "admin_password",
            "upstream_api_key",
            "admin_secret",
            "admin_portal_token",
        ):
            secret_file = app_paths.secrets_dir / secret_name
            assert secret_file.is_file()
            assert secret_file.read_text(encoding="utf-8").strip()
        assert app_paths.aistudio_config_file.is_file()
        config_doc = yaml.safe_load(
            app_paths.aistudio_config_file.read_text(encoding="utf-8")
        )
        gateway_entries = [
            item
            for item in config_doc["api_keys"]
            if item.get("name") == "egg-gateway-desktop"
        ]
        assert len(gateway_entries) == 1
        assert gateway_entries[0]["key"] == supervisor.secrets.upstream_api_key
        assert (app_paths.logs_dir / "aistudio-api.log").is_file()
        assert (app_paths.logs_dir / "gateway.log").is_file()
        assert (app_paths.logs_dir / "supervisor.log").is_file()

        # Dynamic runtime status from live gateway/admin APIs
        status = supervisor.get_runtime_status()
        assert status["running"] is True
        assert status["ai_healthy"] is True
        assert status["gateway_healthy"] is True
        assert status["errors"] == {}
        assert status["gateway_admin"].get("success") is True
        assert status["gateway_admin"].get("port") == supervisor.gateway_port
        assert status["google_accounts"] == []
        assert status["quick_tunnel_url"] == ""
        assert status["quick_url"] == ""
        assert status["quick_api_url"] == ""
        assert status["quick_tunnel"] == {
            "url": "",
            "api_url": "",
            "running": False,
            "registered": False,
            "connections": 0,
            "protocol": "auto",
            "last_error": "",
        }
        assert status["api_keys"] == []
        assert status["public_info"]["gateway_url"] == supervisor.gateway_base_url
        assert status["public_info"]["api_base_url"] == (
            f"{supervisor.gateway_base_url}/v1"
        )

        # Outbound API key management through gateway admin API
        created = supervisor.create_api_key("friend-a")
        assert created.get("id")
        assert created.get("name") == "friend-a"
        assert created.get("key")
        listed = supervisor.list_api_keys()
        assert [item.get("id") for item in listed] == [created["id"]]
        purpose_created = supervisor.create_api_key(
            "friend-with-purpose",
            purpose="  Cherry Studio 专用  ",
        )
        assert purpose_created.get("id")
        assert purpose_created.get("purpose") == "Cherry Studio 专用"
        purpose_updated = supervisor.update_api_key(
            int(purpose_created["id"]),
            purpose="测试用途",
        )
        assert purpose_updated.get("purpose") == "测试用途"
        assert supervisor.delete_api_key(int(purpose_created["id"])) is True
        toggled = supervisor.toggle_api_key(int(created["id"]))
        assert toggled.get("status") == 2
        updated = supervisor.update_api_key(
            int(created["id"]),
            name="friend-renamed",
            allow_web_search=False,
            ttl_seconds=86400,
            expire_action="renew_quota",
            max_concurrency=5,
            rate_limit_count=20,
            rate_limit_window=60,
            model_mode="whitelist",
            allowed_models=["gemini-3.8-flash"],
        )
        assert updated.get("name") == "friend-renamed"
        assert updated.get("allow_web_search") is False
        assert updated.get("ttl_seconds") == 86400
        assert updated.get("expire_action") == "renew_quota"
        assert updated.get("max_concurrency") == 5
        assert updated.get("rate_limit_count") == 20
        assert updated.get("model_mode") == "whitelist"
        assert updated.get("allowed_models") == ["gemini-3.8-flash"]
        quota_info = supervisor.get_key_quota(f"sk-{updated['key']}")
        assert quota_info.get("success") is True
        rotated = supervisor.rotate_api_key(int(created["id"]))
        assert rotated.get("key") and rotated.get("key") != created.get("key")
        known_models = supervisor.list_known_models()
        assert isinstance(known_models, list)
        assert supervisor.delete_api_key(int(created["id"])) is True
        assert supervisor.list_api_keys() == []
        assert (app_paths.gateway_dir / "tokens.json").is_file()

        # Stop quick tunnel endpoint (also clears QUICK_URL_FILE)
        quick_url_file = app_paths.cloudflared_dir / "current-url.txt"
        quick_url_file.parent.mkdir(parents=True, exist_ok=True)
        quick_url_file.write_text("stale", encoding="utf-8")
        stopped_quick = supervisor.stop_quick_tunnel()
        assert stopped_quick.get("success") is True
        assert not quick_url_file.exists()

        # Hot proxy update restarts only the aistudio-api worker
        old_ai_pid = supervisor.worker_pids["aistudio-api"]
        old_gateway_pid = supervisor.worker_pids["gateway"]
        supervisor.update_proxy("custom", "127.0.0.1:3128")
        assert supervisor.settings.proxy_mode == "custom"
        assert supervisor.settings.proxy_url == "http://127.0.0.1:3128"
        saved_settings = json.loads(
            app_paths.desktop_settings_file.read_text(encoding="utf-8")
        )
        assert saved_settings["proxy_mode"] == "custom"
        assert saved_settings["proxy_url"] == "http://127.0.0.1:3128"
        assert supervisor.worker_pids["aistudio-api"] != old_ai_pid
        assert supervisor.worker_pids["gateway"] == old_gateway_pid
        assert supervisor.is_running
        with httpx.Client(trust_env=False, timeout=4.0) as client:
            assert (
                client.get(f"{supervisor.ai_base_url}/health").status_code == 200
            )
            assert (
                client.get(f"{supervisor.gateway_base_url}/health").status_code
                == 200
            )

        # Record log offset and live process handles before graceful shutdown
        ai_log_path = app_paths.logs_dir / "aistudio-api.log"
        log_offset = ai_log_path.stat().st_size
        worker_pids = {
            name: pid
            for name, pid in supervisor.worker_pids.items()
            if pid is not None
        }
        final_workers = dict(supervisor._workers)  # noqa: SLF001 - test inspection
    finally:
        if supervisor.is_running or supervisor._workers:  # noqa: SLF001
            supervisor.stop_all()

    # Graceful shutdown assertions
    assert not supervisor.is_running
    assert supervisor.worker_pids == {}
    with contextlib.suppress(KeyError):
        for state in final_workers.values():
            proc = getattr(state, "proc", None)
            if proc is not None:
                assert proc.returncode == 0

    ai_log_tail = ai_log_path.read_bytes()[log_offset:].decode(
        "utf-8", errors="replace"
    )
    assert "正在关闭服务" in ai_log_tail

    # No leftover processes: worker pids, python worker entry or temp-dir children
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        alive_pids = [pid for pid in worker_pids.values() if _pid_alive(pid)]
        if alive_pids:
            time.sleep(0.25)
            continue
        break
    assert [pid for pid in worker_pids.values() if _pid_alive(pid)] == []

    if os.name == "nt":
        leftover_marker = _wait_until_absent(
            lambda: _cim_processes(marker, name_equals="waa-signer.exe")
        )
        assert leftover_marker == [], f"waa-signer still alive: {leftover_marker}"
        leftover_workers = _wait_until_absent(
            lambda: _cim_processes(
                "egg_relay_desktop.worker_entry",
                name_in=("python.exe", "pythonw.exe"),
            )
        )
        assert leftover_workers == [], f"worker still alive: {leftover_workers}"

    # Repository must contain zero new runtime files
    repo_after = _repo_snapshot(REPO_ROOT)
    new_files = sorted(repo_after - repo_before)
    assert new_files == [], f"unexpected new runtime files in repo: {new_files}"


def test_supervisor_cloudflared_proxy_mode_env_and_restart(tmp_path, monkeypatch):
    from egg_relay_desktop.constants import WORKER_GATEWAY

    paths = resolve_app_paths(tmp_path / "root")
    supervisor = RelaySupervisor(
        paths,
        settings=DesktopSettings(
            proxy_mode="custom",
            proxy_url="http://127.0.0.1:7897",
            cloudflared_proxy_mode="direct",
        ),
        secrets=_dummy_secrets(),
    )
    supervisor._ai_port = 18080
    supervisor._gateway_port = 13001

    env_direct = supervisor.gateway_env(13001)
    assert env_direct["GATEWAY_LOGS_DIR"] == str(paths.logs_dir)
    assert "GATEWAY_CLOUDFLARED_PROXY" not in env_direct

    supervisor.settings.cloudflared_proxy_mode = "follow"
    env_follow = supervisor.gateway_env(13001)
    assert env_follow["GATEWAY_CLOUDFLARED_PROXY"] == "http://127.0.0.1:7897"

    # Follow with direct desktop proxy resolves back to direct (unset).
    supervisor.settings.proxy_mode = "direct"
    assert supervisor.resolved_cloudflared_proxy() == ""

    # Changing cloudflared_proxy_mode restarts running gateway when effective proxy differs.
    supervisor.settings.proxy_mode = "custom"
    supervisor.settings.cloudflared_proxy_mode = "direct"
    supervisor._gateway_cloudflared_proxy = ""
    restarted: list[str] = []

    class _FakeAliveWorker:
        def alive(self) -> bool:
            return True

    supervisor._workers[WORKER_GATEWAY] = _FakeAliveWorker()  # type: ignore[assignment]
    monkeypatch.setattr(supervisor, "restart_gateway", lambda: restarted.append("gw"))

    assert supervisor.update_cloudflared_proxy_mode("direct") is False
    assert restarted == []
    assert supervisor.update_cloudflared_proxy_mode("follow") is True
    assert restarted == ["gw"]


def test_quick_tunnel_json_log_inspection_and_auto_http2_fallback(tmp_path, monkeypatch):
    from egg_relay_desktop.supervisor import inspect_quick_tunnel_log

    paths = resolve_app_paths(tmp_path / "qt-fallback")
    paths.ensure_user_dirs()
    quick_log = paths.cloudflared_dir / "quick-gw.log"
    quick_log.write_text(
        "\n".join(
            [
                '{"level":"info","time":"2026-12-18T18:49:09Z","message":"Requesting new quick Tunnel on trycloudflare.com..."}',
                '{"level":"info","time":"2026-12-18T18:49:12Z","message":"|  https://ranges-dod-scanning-theta.trycloudflare.com  |"}',
                '{"level":"error","event":0,"ip":"198.18.0.59","connIndex":0,"error":"failed to dial to edge with quic: timeout: no recent network activity","time":"2026-12-18T18:49:17Z","message":"Failed to dial a quic connection"}',
                '{"level":"info","component":"UDP Connectivity","status":"fail","details":"QUIC connection failed","message":"precheck"}',
                '{"level":"info","component":"TCP Connectivity","status":"pass","details":"HTTP/2 connection successful","message":"precheck"}',
                '{"level":"info","hard_fail":false,"suggested_protocol":"http2","message":"precheck complete"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    parsed = inspect_quick_tunnel_log(paths.cloudflared_dir)
    assert parsed["url"] == "https://ranges-dod-scanning-theta.trycloudflare.com"
    assert parsed["registered"] is False
    assert parsed["suggested_protocol"] == "http2"
    assert parsed["stalled_at_request"] is False
    assert "Failed to dial a quic connection" in parsed["last_error"]
    assert "no recent network activity" in parsed["last_error"]

    supervisor = RelaySupervisor(
        paths,
        settings=DesktopSettings(proxy_mode="direct", cloudflared_protocol="auto"),
        secrets=_dummy_secrets(),
    )
    supervisor._ai_port = 18080
    supervisor._gateway_port = 13001

    calls: list[tuple[str, str, dict]] = []

    def fake_gateway_json(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path == "/__gateway/quick-url":
            return {
                "success": True,
                "url": "",
                "running": False,
                "registered": False,
                "connections": 0,
                "protocol": "",
                "last_error": "",
            }
        if path == "/__gateway/quick-url/rotate":
            if len([c for c in calls if c[1] == "/__gateway/quick-url/rotate"]) == 1:
                raise RuntimeError(
                    "gateway POST /__gateway/quick-url/rotate 失败: HTTP 504 "
                    "20 秒内未完成临时隧道连接注册"
                )
            return {
                "success": True,
                "url": "https://recovered-http2.trycloudflare.com",
                "api_url": "https://recovered-http2.trycloudflare.com/v1",
                "protocol": "http2",
            }
        return {}

    monkeypatch.setattr(supervisor, "_gateway_json", fake_gateway_json)

    # get_quick_tunnel_status enriches empty gateway last_error from local quick-gw.log.
    status = supervisor.get_quick_tunnel_status()
    assert "Failed to dial a quic connection" in status["last_error"]
    assert status["suggested_protocol"] == "http2"

    # rotate_quick_tunnel() detects QUIC failure and automatically retries with http2.
    rotated = supervisor.rotate_quick_tunnel("auto")
    assert rotated["url"] == "https://recovered-http2.trycloudflare.com"
    assert rotated["protocol"] == "http2"
    rotate_calls = [c for c in calls if c[1] == "/__gateway/quick-url/rotate"]
    assert len(rotate_calls) == 2
    assert rotate_calls[0][2]["timeout"] == 50.0
    assert rotate_calls[0][2]["json_body"] == {"protocol": "auto"}
    assert rotate_calls[1][2]["json_body"] == {"protocol": "http2"}

    # Stalled Requesting new quick Tunnel log emits Clash/TUN guidance when rotate fails.
    quick_log.write_text(
        '{"level":"info","time":"2026-12-18T18:53:05Z","message":"Thank you for trying Cloudflare Tunnel."}\n'
        '{"level":"info","time":"2026-12-18T18:53:05Z","message":"Requesting new quick Tunnel on trycloudflare.com..."}\n',
        encoding="utf-8",
    )
    stalled = inspect_quick_tunnel_log(paths.cloudflared_dir)
    assert stalled["stalled_at_request"] is True

    def fail_stalled(method, path, **kwargs):
        raise RuntimeError(
            "gateway POST /__gateway/quick-url/rotate 失败: HTTP 504 20 秒内没拿到新临时地址"
        )

    monkeypatch.setattr(supervisor, "_gateway_json", fail_stalled)
    with pytest.raises(RuntimeError, match="PROCESS-NAME,cloudflared\\.exe,DIRECT"):
        supervisor.rotate_quick_tunnel("auto")

    # Rate-limited (429/1015) error must skip automatic protocol retry.
    rate_calls: list[dict] = []

    def fail_rate_limit(method, path, **kwargs):
        rate_calls.append({"method": method, "path": path, **kwargs})
        raise RuntimeError("gateway POST /__gateway/quick-url/rotate 失败: HTTP 502 error 1015 429 Too Many Requests")

    monkeypatch.setattr(supervisor, "_gateway_json", fail_rate_limit)
    with pytest.raises(RuntimeError, match="429/1015"):
        supervisor.rotate_quick_tunnel("auto")
    assert len(rate_calls) == 1


def test_supervisor_fixed_domain_and_slug_url_helpers(tmp_path, monkeypatch):
    monkeypatch.setenv("EGG_RELAY_DATA_DIR", str(tmp_path / "data"))
    paths = resolve_app_paths()
    supervisor = RelaySupervisor(paths, settings=DesktopSettings(proxy_mode="direct"))

    # 1. get_fixed_domain_status returns gateway payload or {} on error.
    fd_payload = {
        "success": True,
        "url": "https://api.example.org",
        "api_url": "https://api.example.org/v1",
        "mode": "cf_tunnel",
        "has_tunnel_token": True,
        "last_check": {"ok": True, "latency_ms": 35},
    }
    monkeypatch.setattr(
        supervisor,
        "_gateway_json",
        lambda method, path, **kwargs: fd_payload if path == "/__gateway/fixed-domain" else {},
    )
    assert supervisor.get_fixed_domain_status() == fd_payload

    def _boom(*_args, **_kwargs):
        raise RuntimeError("gateway offline")

    monkeypatch.setattr(supervisor, "_gateway_json", _boom)
    assert supervisor.get_fixed_domain_status() == {}
    assert supervisor.get_slug_urls() == {"fixed_domain_url": "", "slug_url": ""}
    assert supervisor.get_fixed_slug_url() == ""

    # 2. get_slug_urls and get_fixed_slug_url prefer fixed_domain_url over legacy slug url.
    monkeypatch.setattr(
        supervisor,
        "_gateway_json",
        lambda method, path, **kwargs: {
            "fixed_domain_url": "  https://fixed.example.org/v1  ",
            "url": "  https://slug.example.org/v1  ",
        },
    )
    assert supervisor.get_slug_urls() == {
        "fixed_domain_url": "https://fixed.example.org/v1",
        "slug_url": "https://slug.example.org/v1",
    }
    assert supervisor.get_fixed_slug_url() == "https://fixed.example.org/v1"

    # 3. get_fixed_slug_url falls back to url when fixed_domain_url is empty.
    monkeypatch.setattr(
        supervisor,
        "_gateway_json",
        lambda method, path, **kwargs: {
            "fixed_domain_url": "",
            "url": "https://fallback-slug.example.org/v1",
        },
    )
    assert supervisor.get_fixed_slug_url() == "https://fallback-slug.example.org/v1"

