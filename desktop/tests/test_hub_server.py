"""Unit tests for the local desktop wizard Hub server API and security."""

from __future__ import annotations

import contextlib
import json
import re
import threading
import time

import pytest
from fastapi.testclient import TestClient

from egg_relay_desktop import hub_server
from egg_relay_desktop.config_init import DesktopSettings
from egg_relay_desktop.hub_server import HubServer
from egg_relay_desktop.paths import resolve_app_paths
from egg_relay_desktop.secrets_mgr import SecretsBundle

_TOKEN = "test-hub-token"
_AUTH = {"X-Egg-Desktop-Token": _TOKEN}


class FakeSupervisor:
    """Duck-typed supervisor for Hub tests (no real worker processes)."""

    def __init__(self) -> None:
        self.settings = DesktopSettings(
            proxy_mode="custom",
            proxy_url="http://127.0.0.1:7890",
            wizard_completed=False,
            start_page="hub",
            minimize_to_tray=True,
        )
        self.secrets = SecretsBundle(
            web_password="web-pw",
            admin_password="admin-pw",
            upstream_api_key="sk-aistudio-test",
            admin_secret="a" * 64,
            admin_portal_token="b" * 16,
        )
        self.ai_base_url = "http://127.0.0.1:18080"
        self.gateway_base_url = "http://127.0.0.1:13001"
        self.is_running = True
        self.worker_pids = {"aistudio-api": 1234, "gateway": 5678}
        self.accounts = [
            {"id": "acc-1", "name": "Google Account 1", "email": "a@example.com", "tier": "Free"}
        ]
        self.keys = [
            {"id": 7, "name": "friend-a", "key": "sk-friend-a", "status": 1}
        ]
        self.quick_url = ""
        self.quick_registered = False
        self.quick_connections = 0
        self.quick_protocol = "auto"
        self.quick_last_error = ""
        self.calls: list[tuple] = []

    def get_quick_tunnel_status(self):
        url = self.quick_url
        return {
            "url": url,
            "api_url": f"{url}/v1" if url else "",
            "running": bool(url),
            "registered": bool(self.quick_registered),
            "connections": int(self.quick_connections),
            "protocol": self.quick_protocol,
            "last_error": self.quick_last_error,
        }

    def get_runtime_status(self):
        quick_status = self.get_quick_tunnel_status()
        return {
            "running": bool(self.is_running),
            "ai_port": 18080,
            "gateway_port": 13001,
            "ai_base_url": self.ai_base_url,
            "gateway_base_url": self.gateway_base_url,
            "api_base_url": f"{self.gateway_base_url}/v1",
            "ai_pid": self.worker_pids.get("aistudio-api"),
            "gateway_pid": self.worker_pids.get("gateway"),
            "ai_healthy": True,
            "gateway_healthy": True,
            "proxy_mode": self.settings.proxy_mode,
            "proxy_url": self.settings.proxy_url,
            "effective_proxy": self.effective_proxy(),
            "public_info": {
                "gateway_url": self.gateway_base_url,
                "api_base_url": f"{self.gateway_base_url}/v1",
                "admin_url": f"{self.gateway_base_url}/admin",
                "quick_tunnel_url": self.quick_url,
            },
            "google_accounts": list(self.accounts),
            "quick_tunnel_url": self.quick_url,
            "quick_tunnel": quick_status,
            "api_keys": list(self.keys),
            "errors": {},
        }

    def effective_proxy(self):
        if self.settings.proxy_mode == "direct":
            return "direct"
        if self.settings.proxy_mode == "custom":
            return self.settings.proxy_url
        return "http://sys-proxy:8080"

    def update_proxy(self, proxy_mode: str, proxy_url: str = ""):
        self.calls.append(("update_proxy", proxy_mode, proxy_url))
        self.settings.proxy_mode = proxy_mode
        self.settings.proxy_url = proxy_url

    def restart_aistudio(self):
        self.calls.append(("restart_aistudio",))

    def create_api_key(self, name: str, **kwargs):
        new_id = max((int(item["id"]) for item in self.keys), default=0) + 1
        item = {
            "id": new_id,
            "name": name,
            "key": f"sk-{name}-{new_id}",
            "status": 1,
        }
        item.update(kwargs)
        self.keys.append(item)
        if kwargs:
            self.calls.append(("create_api_key", name, dict(kwargs)))
        else:
            self.calls.append(("create_api_key", name))
        return dict(item)

    def toggle_api_key(self, token_id: int):
        for item in self.keys:
            if int(item["id"]) == int(token_id):
                item["status"] = 2 if item.get("status") != 2 else 1
                self.calls.append(("toggle_api_key", int(token_id)))
                return dict(item)
        raise RuntimeError("密钥不存在")

    def update_api_key(self, token_id: int, **kwargs):
        for item in self.keys:
            if int(item["id"]) == int(token_id):
                item.update(kwargs)
                self.calls.append(("update_api_key", int(token_id), dict(kwargs)))
                return dict(item)
        raise RuntimeError("密钥不存在")

    def list_known_models(self, *, refresh: bool = False):
        self.calls.append(("list_known_models", bool(refresh)))
        return ["gemini-3.8-flash", "gemini-4-helium"]

    def delete_api_key(self, token_id: int) -> bool:
        for idx, item in enumerate(self.keys):
            if int(item["id"]) == int(token_id):
                del self.keys[idx]
                self.calls.append(("delete_api_key", int(token_id)))
                return True
        return False

    def rotate_quick_tunnel(self, protocol=None):
        self.quick_url = "https://demo-quick.trycloudflare.com"
        self.quick_registered = True
        self.quick_connections = 1
        self.quick_protocol = protocol or self.settings.cloudflared_protocol or "auto"
        self.quick_last_error = ""
        self.calls.append(
            ("rotate_quick_tunnel", protocol) if protocol else ("rotate_quick_tunnel",)
        )
        return {"success": True, "url": self.quick_url}

    def stop_quick_tunnel(self):
        self.quick_url = ""
        self.quick_registered = False
        self.quick_connections = 0
        self.quick_last_error = ""
        self.calls.append(("stop_quick_tunnel",))
        return {"success": True}

    def get_quick_tunnel_url(self):
        return self.quick_url

    def list_google_accounts(self):
        return list(self.accounts)


@pytest.fixture
def hub_env(tmp_path):
    paths = resolve_app_paths(tmp_path / "hub-data")
    paths.ensure_user_dirs()
    fake = FakeSupervisor()
    opened: list[str] = []
    hub = HubServer(
        paths,
        fake,
        hub_token=_TOKEN,
        on_open_admin=lambda url: opened.append(url),
    )
    client = TestClient(hub.app, base_url=f"http://127.0.0.1:{hub.port}")
    try:
        yield hub, fake, paths, client, opened
    finally:
        with contextlib.suppress(Exception):
            client.close()
        with contextlib.suppress(Exception):
            hub.stop()


def test_hub_security_token_host_origin_and_html(hub_env):
    hub, fake, paths, client, opened = hub_env

    # Missing/invalid token and non-loopback Host are rejected.
    r = client.get("/api/desktop/state")
    assert r.status_code == 401
    assert r.json()["error"] == "missing_token"
    assert client.get(
        "/api/desktop/state", headers={"X-Egg-Desktop-Token": "wrong-token"}
    ).status_code == 403
    assert "access-control-allow-origin" not in {
        key.lower() for key in r.headers
    }
    r_host = client.get("/api/desktop/state", headers={**_AUTH, "Host": "evil.example"})
    assert r_host.status_code == 403
    assert r_host.json()["error"] == "forbidden_host"
    r_origin = client.get(
        "/api/desktop/state", headers={**_AUTH, "Origin": "http://evil.example"}
    )
    assert r_origin.status_code == 403
    assert r_origin.json()["error"] == "forbidden_origin"

    # Same-origin with a valid token succeeds.
    r_ok = client.get(
        "/api/desktop/state",
        headers={**_AUTH, "Origin": f"http://127.0.0.1:{hub.port}"},
    )
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["ok"] is True
    # Secrets are never exposed through state.
    assert "web-pw" not in r_ok.text
    assert "admin-pw" not in r_ok.text
    assert "sk-aistudio-test" not in r_ok.text

    # HTML embeds the token, has a CSP and no wildcard CORS headers.
    r_html = client.get("/")
    assert r_html.status_code == 200
    assert "Egg Relay 快捷助手" in r_html.text
    assert f'const HUB_TOKEN = "{_TOKEN}";' in r_html.text
    assert "QUIC（推荐 TUN 代理）" in r_html.text
    assert "隧道连接状态" in r_html.text
    assert "已注册连接" in r_html.text
    assert "未连接/未注册" in r_html.text
    kv_b = re.search(r"\.kv-row b \{([^}]*)\}", r_html.text)
    assert kv_b is not None
    kv_rule = kv_b.group(1)
    for expected_prop in (
        "min-width: 0",
        "overflow-wrap: anywhere",
        "word-break: break-all",
        "text-align: right",
    ):
        assert expected_prop in kv_rule
    assert "content-security-policy" in {k.lower() for k in r_html.headers}
    assert "access-control-allow-origin" not in {
        k.lower() for k in r_html.headers
    }
    assert r_html.headers.get("cache-control") == "no-store"
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 403
    assert client.get("/health").status_code == 200

    # Preflight does not get CORS approval.
    r_options = client.options("/api/desktop/state")
    assert r_options.status_code in (401, 403, 405)
    assert "access-control-allow-origin" not in {
        k.lower() for k in r_options.headers
    }

    # Lazy random token generation (not the test override).
    hub2 = HubServer(paths, fake)
    try:
        token_a = hub2.token
        assert len(token_a) >= 24
        assert hub2.token == token_a
        hub3 = HubServer(paths, fake)
        try:
            assert hub3.token != token_a
        finally:
            hub3.stop()
    finally:
        hub2.stop()


def test_hub_state_and_proxy_validation(hub_env, monkeypatch):
    hub, fake, paths, client, opened = hub_env

    state = client.get("/api/desktop/state", headers=_AUTH).json()
    assert state["services"]["running"] is True
    assert state["services"]["ai_port"] == 18080
    assert state["services"]["gateway_port"] == 13001
    assert state["services"]["ai_healthy"] is True
    assert state["services"]["gateway_healthy"] is True
    assert state["local_api_url"] == "http://127.0.0.1:13001/v1"
    assert state["admin_url"] == "http://127.0.0.1:13001/admin"
    assert state["accounts"] == fake.accounts
    assert state["api_keys"] == fake.keys
    assert state["quick_tunnel_url"] == ""
    assert state["tunnel_active"] is False
    assert state["cloudflared_protocol"] == "auto"
    assert state["quick_tunnel"] == {
        "url": "",
        "api_url": "",
        "running": False,
        "registered": False,
        "connections": 0,
        "protocol": "auto",
        "last_error": "",
    }
    assert state["wizard_completed"] is False
    assert state["proxy"]["mode"] == "custom"
    assert state["proxy"]["url"] == "http://127.0.0.1:7890"
    assert state["proxy"]["effective"] == "http://127.0.0.1:7890"
    assert "suggestions" in state["proxy"]
    assert state["login"]["status"] == "idle"
    assert isinstance(state["extension_dir"], str)

    for payload in (
        {"mode": "nonsense"},
        {"mode": "custom", "proxy_url": "   "},
        {"mode": "custom", "proxy_url": "ftp://127.0.0.1:21"},
        {"mode": "custom", "proxy_url": "http://bad host:1"},
    ):
        r = client.post("/api/desktop/proxy", headers=_AUTH, json=payload)
        assert r.status_code == 400, payload

    tested: list[str | None] = []

    def fake_connectivity(proxy_url, timeout=8.0):
        tested.append(proxy_url)
        return {
            "ok": True,
            "status": 200,
            "latency_ms": 12.5,
            "proxy_url": proxy_url,
            "final_url": "https://aistudio.google.com/",
            "error": "",
            "error_type": "",
        }

    monkeypatch.setattr(hub_server, "test_google_connectivity", fake_connectivity)
    monkeypatch.setattr(
        hub_server, "detect_system_proxy", lambda: "http://sys-proxy:8080"
    )

    # Test + save without restart: settings persisted, update_proxy not called.
    r = client.post(
        "/api/desktop/proxy",
        headers=_AUTH,
        json={
            "mode": "custom",
            "proxy_url": "127.0.0.1:7890",
            "test": True,
            "save": True,
            "restart": False,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["saved"] is True
    assert body["restarted"] is False
    assert body["proxy_url"] == "http://127.0.0.1:7890"
    assert body["test"]["ok"] is True
    assert tested[-1] == "http://127.0.0.1:7890"
    assert fake.calls == []
    saved = json.loads(paths.desktop_settings_file.read_text(encoding="utf-8"))
    assert saved["proxy_mode"] == "custom"
    assert saved["proxy_url"] == "http://127.0.0.1:7890"

    # Test-only auto mode probes the detected system proxy, doesn't save.
    r = client.post(
        "/api/desktop/proxy",
        headers=_AUTH,
        json={"mode": "auto", "test": True, "save": False},
    )
    assert r.status_code == 200
    assert r.json()["saved"] is False
    assert tested[-1] == "http://sys-proxy:8080"

    # Direct mode tests with None (no proxy) and saves + restarts if requested.
    r = client.post(
        "/api/desktop/proxy",
        headers=_AUTH,
        json={"mode": "direct", "test": True, "save": True, "restart": True},
    )
    assert r.status_code == 200
    assert tested[-1] is None
    assert ("update_proxy", "direct", "") in fake.calls
    assert r.json()["restarted"] is True

    # Custom save with restart hot-restarts via supervisor.update_proxy.
    r = client.post(
        "/api/desktop/proxy",
        headers=_AUTH,
        json={
            "mode": "custom",
            "proxy_url": "http://127.0.0.1:7897",
            "test": False,
            "save": True,
            "restart": True,
        },
    )
    assert r.status_code == 200
    assert ("update_proxy", "custom", "http://127.0.0.1:7897") in fake.calls
    assert r.json()["restarted"] is True

    state = client.get("/api/desktop/state", headers=_AUTH).json()
    assert state["proxy"]["mode"] == "custom"
    assert state["proxy"]["url"] == "http://127.0.0.1:7897"


def test_hub_keys_tunnel_wizard_and_tool_actions(hub_env, monkeypatch):
    hub, fake, paths, client, opened = hub_env

    r = client.post(
        "/api/desktop/keys/create", headers=_AUTH, json={"name": "小明"}
    )
    assert r.status_code == 200
    created = r.json()["key"]
    assert created["name"] == "小明"
    assert created["key"].startswith("sk-")
    assert ("create_api_key", "小明") in fake.calls
    assert client.post(
        "/api/desktop/keys/create", headers=_AUTH, json={"name": "  "}
    ).status_code == 400

    r = client.post(
        "/api/desktop/keys/toggle", headers=_AUTH, json={"id": created["id"]}
    )
    assert r.status_code == 200
    assert r.json()["key"]["status"] == 2
    assert ("toggle_api_key", int(created["id"])) in fake.calls
    assert client.post(
        "/api/desktop/keys/toggle", headers=_AUTH, json={"id": "bad"}
    ).status_code == 400
    assert client.post(
        "/api/desktop/keys/toggle", headers=_AUTH, json={"id": True}
    ).status_code == 400

    r = client.post(
        "/api/desktop/keys/update",
        headers=_AUTH,
        json={
            "id": created["id"],
            "name": "小红",
            "allow_web_search": False,
            "model_mode": "whitelist",
            "allowed_models": ["gemini-3.8-flash"],
        },
    )
    assert r.status_code == 200
    assert r.json()["key"]["name"] == "小红"
    assert r.json()["key"]["allow_web_search"] is False
    assert r.json()["key"]["model_mode"] == "whitelist"
    assert r.json()["key"]["allowed_models"] == ["gemini-3.8-flash"]
    assert (
        "update_api_key",
        int(created["id"]),
        {
            "name": "小红",
            "allow_web_search": False,
            "model_mode": "whitelist",
            "allowed_models": ["gemini-3.8-flash"],
        },
    ) in fake.calls
    assert client.post(
        "/api/desktop/keys/update",
        headers=_AUTH,
        json={"id": created["id"], "model_mode": "invalid"},
    ).status_code == 400
    r_km = client.get("/api/desktop/keys/known-models?refresh=true", headers=_AUTH)
    assert r_km.status_code == 200
    assert r_km.json()["models"] == ["gemini-3.8-flash", "gemini-4-helium"]
    assert ("list_known_models", True) in fake.calls
    assert client.post(
        "/api/desktop/keys/update", headers=_AUTH, json={"id": created["id"], "name": "  "}
    ).status_code == 400
    assert client.post(
        "/api/desktop/keys/update", headers=_AUTH, json={"id": created["id"]}
    ).status_code == 400
    assert client.post(
        "/api/desktop/keys/update",
        headers=_AUTH,
        json={"id": created["id"], "allow_web_search": "yes"},
    ).status_code == 400
    assert client.post(
        "/api/desktop/keys/update",
        headers=_AUTH,
        json={"id": created["id"], "status": True},
    ).status_code == 400

    r = client.post(
        "/api/desktop/keys/delete", headers=_AUTH, json={"id": created["id"]}
    )
    assert r.status_code == 200
    assert r.json()["id"] == int(created["id"])
    assert ("delete_api_key", int(created["id"])) in fake.calls
    assert client.post(
        "/api/desktop/keys/delete", headers=_AUTH, json={"id": created["id"]}
    ).status_code == 404
    assert client.post(
        "/api/desktop/keys/delete", headers=_AUTH, json={"id": 0}
    ).status_code == 400

    # Hub HTML exposes inline edit/delete controls and sk- prefix formatting.
    html = client.get("/").text
    assert "/api/desktop/keys/update" in html
    assert "/api/desktop/keys/delete" in html
    assert "function formatApiKey(" in html
    assert "startEditKey(" in html
    assert "askDeleteKey(" in html
    assert "confirmDeleteKey(" in html
    assert "/api/desktop/keys/known-models" in html
    assert "onEditKeyModelModeChange(" in html
    assert "edit-key-error-cooldown-" in html
    assert "错误过多冷却" in html
    assert "免错误冷却" in html
    assert "错误冷却:开启" in html
    assert "错误冷却:关闭" in html
    assert "🥚" not in html
    assert 'src="/icon.png"' in html
    icon_resp = client.get("/icon.png")
    assert icon_resp.status_code == 200
    assert icon_resp.headers["content-type"].startswith("image/png")

    # Tunnel start/stop delegates to supervisor and reflects in state.
    r = client.post("/api/desktop/tunnel/start", headers=_AUTH, json={})
    assert r.status_code == 200
    assert r.json()["url"] == "https://demo-quick.trycloudflare.com"
    assert ("rotate_quick_tunnel",) in fake.calls
    state = client.get("/api/desktop/state", headers=_AUTH).json()
    assert state["tunnel_active"] is True
    assert state["quick_tunnel_url"] == "https://demo-quick.trycloudflare.com"
    assert state["quick_tunnel"]["registered"] is True
    assert state["quick_tunnel"]["connections"] == 1

    # Tunnel start with protocol & proxy_mode validates, persists and forwards them.
    r = client.post(
        "/api/desktop/tunnel/start",
        headers=_AUTH,
        json={"protocol": "quic", "proxy_mode": "follow"},
    )
    assert r.status_code == 200
    assert r.json()["protocol"] == "quic"
    assert r.json()["cloudflared_proxy_mode"] == "follow"
    assert ("rotate_quick_tunnel", "quic") in fake.calls
    assert fake.settings.cloudflared_protocol == "quic"
    assert fake.settings.cloudflared_proxy_mode == "follow"
    saved = json.loads(paths.desktop_settings_file.read_text(encoding="utf-8"))
    assert saved["cloudflared_protocol"] == "quic"
    assert saved["cloudflared_proxy_mode"] == "follow"
    state = client.get("/api/desktop/state", headers=_AUTH).json()
    assert state["cloudflared_protocol"] == "quic"
    assert state["cloudflared_proxy_mode"] == "follow"
    assert state["quick_tunnel"]["protocol"] == "quic"
    assert state["quick_tunnel"]["registered"] is True

    # Invalid protocols / proxy_mode are rejected with 400.
    for bad_protocol in ("bogus", "h2mux"):
        r_bad = client.post(
            "/api/desktop/tunnel/start",
            headers=_AUTH,
            json={"protocol": bad_protocol},
        )
        assert r_bad.status_code == 400
    assert (
        client.post(
            "/api/desktop/tunnel/start",
            headers=_AUTH,
            json={"proxy_mode": "invalid"},
        ).status_code
        == 400
    )
    html_text = client.get("/").text
    assert "tunnel-proxy-mode" in html_text
    assert "跟随桌面网络代理" in html_text
    # Empty body remains accepted (optional protocol).
    r_empty = client.post("/api/desktop/tunnel/start", headers=_AUTH)
    assert r_empty.status_code == 200

    # Last error surfaces through state for diagnostics.
    fake.quick_last_error = "TLS handshake timeout"
    fake.quick_registered = False
    state = client.get("/api/desktop/state", headers=_AUTH).json()
    assert state["quick_tunnel"]["registered"] is False
    assert state["quick_tunnel"]["last_error"] == "TLS handshake timeout"

    r = client.post("/api/desktop/tunnel/stop", headers=_AUTH, json={})
    assert r.status_code == 200
    assert ("stop_quick_tunnel",) in fake.calls
    state = client.get("/api/desktop/state", headers=_AUTH).json()
    assert state["tunnel_active"] is False
    assert state["quick_tunnel_url"] == ""
    assert state["quick_tunnel"]["registered"] is False

    # Wizard completion persists settings and honors start_page.
    r = client.post(
        "/api/desktop/actions/wizard-done",
        headers=_AUTH,
        json={"start_page": "admin"},
    )
    assert r.status_code == 200
    assert r.json()["wizard_completed"] is True
    assert r.json()["start_page"] == "admin"
    saved = json.loads(paths.desktop_settings_file.read_text(encoding="utf-8"))
    assert saved["wizard_completed"] is True
    assert saved["start_page"] == "admin"

    # Open admin notifies the desktop callback.
    r = client.post("/api/desktop/actions/open-admin", headers=_AUTH, json={})
    assert r.status_code == 200
    body = r.json()
    assert body["url"] == "http://127.0.0.1:13001/admin"
    assert body["handled"] is True
    assert opened == ["http://127.0.0.1:13001/admin"]

    # Open-folder validates targets and uses the platform opener.
    opened_paths: list[str] = []
    monkeypatch.setattr(
        hub_server, "open_folder_path", lambda target: opened_paths.append(str(target))
    )
    r = client.post(
        "/api/desktop/actions/open-folder",
        headers=_AUTH,
        json={"target": "data"},
    )
    assert r.status_code == 200
    assert r.json()["path"] == str(paths.data_dir)
    assert opened_paths == [str(paths.data_dir)]
    r = client.post(
        "/api/desktop/actions/open-folder",
        headers=_AUTH,
        json={"target": "logs"},
    )
    assert r.status_code == 200
    assert opened_paths[-1] == str(paths.logs_dir)
    assert client.post(
        "/api/desktop/actions/open-folder",
        headers=_AUTH,
        json={"target": "unknown"},
    ).status_code == 400


def test_hub_key_error_cooldown_toggle_and_validation(hub_env):
    hub, fake, paths, client, opened = hub_env

    html = client.get("/").text
    assert "edit-key-error-cooldown-" in html
    assert "错误过多冷却" in html
    assert "免错误冷却" in html
    assert "错误冷却:开启" in html
    assert "错误冷却:关闭" in html

    r = client.post(
        "/api/desktop/keys/create",
        headers=_AUTH,
        json={"name": "冷却关闭测试", "error_cooldown": False},
    )
    assert r.status_code == 200
    created = r.json()["key"]
    assert created["error_cooldown"] is False
    assert ("create_api_key", "冷却关闭测试", {"error_cooldown": False}) in fake.calls

    for bad_value in ("false", 0, 1, None):
        r_bad = client.post(
            "/api/desktop/keys/create",
            headers=_AUTH,
            json={"name": "坏值测试", "error_cooldown": bad_value},
        )
        assert r_bad.status_code == 400

    r = client.post(
        "/api/desktop/keys/update",
        headers=_AUTH,
        json={"id": created["id"], "error_cooldown": False},
    )
    assert r.status_code == 200
    assert r.json()["key"]["error_cooldown"] is False
    assert (
        "update_api_key",
        int(created["id"]),
        {"error_cooldown": False},
    ) in fake.calls

    for bad_value in ("false", 0, 1, None):
        r_bad = client.post(
            "/api/desktop/keys/update",
            headers=_AUTH,
            json={"id": created["id"], "error_cooldown": bad_value},
        )
        assert r_bad.status_code == 400


def test_hub_import_json_cookie_flow(hub_env, monkeypatch):
    hub, fake, paths, client, opened = hub_env
    captured: dict = {}

    def fake_import(ai_base_url, web_password, cookies, name_prefix):
        captured.update(
            ai_base_url=ai_base_url,
            web_password=web_password,
            cookies=cookies,
            name_prefix=name_prefix,
        )
        return [
            {"id": "acc-new", "name": f"{name_prefix} 1", "email": "x@example.com"},
            {"id": "acc-new-2", "name": f"{name_prefix} 2", "email": "y@example.com"},
        ]

    monkeypatch.setattr(hub_server, "import_cookies_to_aistudio", fake_import)
    cookies = [
        {"name": "SID", "value": "sid", "domain": ".google.com"},
        {"name": "SAPISID", "value": "sapi", "domain": ".google.com"},
        {"name": "__Secure-1PSID", "value": "psid", "domain": ".google.com"},
        {"name": "NID", "value": "discard", "domain": ".google.com"},
    ]
    r = client.post(
        "/api/desktop/accounts/import-json",
        headers=_AUTH,
        json={"cookies": cookies, "name_prefix": "粘贴前缀"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["imported_count"] == 2
    assert body["cookie_count"] == 3
    assert captured["ai_base_url"] == "http://127.0.0.1:18080"
    assert captured["web_password"] == "web-pw"
    assert captured["name_prefix"] == "粘贴前缀"
    assert {c["name"] for c in captured["cookies"]} == {
        "SID",
        "SAPISID",
        "__Secure-1PSID",
    }
    assert all("session" in c and "expirationDate" in c for c in captured["cookies"])

    # JSON string paste is also accepted.
    r = client.post(
        "/api/desktop/accounts/import-json",
        headers=_AUTH,
        json={"cookies": json.dumps(cookies)},
    )
    assert r.status_code == 200
    assert captured["name_prefix"] == "Google Account"

    # Invalid JSON and cookies without credentials are rejected.
    assert client.post(
        "/api/desktop/accounts/import-json",
        headers=_AUTH,
        json={"cookies": "not json at all"},
    ).status_code == 400
    assert client.post(
        "/api/desktop/accounts/import-json",
        headers=_AUTH,
        json={"cookies": [{"name": "SID", "value": "only"}]},
    ).status_code == 400


def test_hub_login_webview_concurrency_and_completion(hub_env, monkeypatch):
    hub, fake, paths, client, opened = hub_env
    gate = threading.Event()
    started = threading.Event()
    captured: dict = {}
    callbacks: list[dict] = []

    def fake_launch(launch_paths, **kwargs):
        captured["paths"] = launch_paths
        captured.update(kwargs)
        started.set()
        gate.wait(timeout=5)
        return {
            "ok": True,
            "status": "success",
            "message": "成功导入 1 个 Google 账号",
            "accounts": [{"id": "acc-1-new", "name": "Google Account 1"}],
            "imported_count": 1,
            "cookie_count": 6,
        }

    monkeypatch.setattr(hub_server, "launch_login_window", fake_launch)
    hub.on_login_complete = lambda result: callbacks.append(dict(result))

    r = client.post("/api/desktop/login/webview", headers=_AUTH, json={})
    assert r.status_code == 200
    assert r.json()["started"] is True
    assert started.wait(3.0)

    # Concurrent re-entry from either channel is rejected with 409.
    r_busy = client.post("/api/desktop/login/edge", headers=_AUTH, json={})
    assert r_busy.status_code == 409
    assert r_busy.json()["error"] == "login_busy"

    status = client.get("/api/desktop/login/status", headers=_AUTH).json()
    assert status["running"] is True
    assert status["status"] == "running"
    assert status["mode"] == "webview"

    gate.set()
    deadline = time.time() + 5.0
    while time.time() < deadline:
        status = client.get("/api/desktop/login/status", headers=_AUTH).json()
        if not status["running"]:
            break
        time.sleep(0.05)
    assert status["running"] is False
    assert status["status"] == "success"
    assert status["ok"] is True
    assert status["imported_count"] == 1
    assert status["cookie_count"] == 6
    assert status["accounts"][0]["id"] == "acc-1-new"
    assert callbacks and callbacks[-1]["ok"] is True
    assert captured["ai_base_url"] == "http://127.0.0.1:18080"
    assert captured["web_password"] == "web-pw"
    assert captured["proxy_url"] == "http://127.0.0.1:7890"
    assert captured["paths"] == paths


def test_hub_login_edge_channel_and_worker_not_ready(hub_env, monkeypatch):
    hub, fake, paths, client, opened = hub_env
    captured: dict = {}

    class FakeCapture:
        def __init__(self, capture_paths, **kwargs):
            captured["paths"] = capture_paths
            captured.update(kwargs)

        def run(self, timeout=None):
            progress = captured.get("on_progress")
            if callable(progress):
                progress(
                    {
                        "status": "waiting_login",
                        "message": "请在浏览器中登录",
                        "cookie_count": 3,
                    }
                )
            return {
                "ok": True,
                "status": "success",
                "message": "成功导入 1 个 Google 账号",
                "accounts": [{"id": "acc-edge"}],
                "imported_count": 1,
                "cookie_count": 3,
            }

        def cancel(self):
            return None

    monkeypatch.setattr(hub_server, "EdgeCdpCapture", FakeCapture)
    r = client.post("/api/desktop/login/edge", headers=_AUTH, json={})
    assert r.status_code == 200
    assert r.json()["started"] is True
    deadline = time.time() + 5.0
    status = {}
    while time.time() < deadline:
        status = client.get("/api/desktop/login/status", headers=_AUTH).json()
        if not status["running"]:
            break
        time.sleep(0.05)
    assert status["running"] is False
    assert status["status"] == "success"
    assert status["mode"] == "edge"
    assert status["imported_count"] == 1
    assert captured["paths"] == paths
    assert captured["ai_base_url"] == "http://127.0.0.1:18080"
    assert captured["web_password"] == "web-pw"
    assert captured["proxy_url"] == "http://127.0.0.1:7890"

    # Worker down -> login trigger returns 400 and releases the gate.
    fake.is_running = False
    r = client.post("/api/desktop/login/webview", headers=_AUTH, json={})
    assert r.status_code == 400
    assert r.json()["error"] == "worker_not_ready"
    assert client.get("/api/desktop/login/status", headers=_AUTH).json()["running"] is False
    fake.is_running = True


def test_hub_error_log_path_extraction_and_copy_action(hub_env, monkeypatch):
    hub, fake, paths, client, opened = hub_env

    # 1. Pure path extractor handles escaped Windows, unescaped spaces/Unicode, and POSIX paths.
    escaped_msg = (
        r'gateway POST /__gateway/quick-url/rotate 失败: HTTP 504 '
        r'{"success":false,"message":"20 秒内没拿到新临时地址，请查看日志: '
        r'C:\\Users\\Admin\\AppData\\Local\\EggRelay\\cloudflared\\quick-gw.log"}'
    )
    assert (
        hub_server.extract_log_path_from_message(escaped_msg)
        == r"C:\Users\Admin\AppData\Local\EggRelay\cloudflared\quick-gw.log"
    )
    assert (
        hub_server.extract_log_path_from_message(
            r"请查看日志: D:\Egg Relay\测试目录\logs\desktop.log）"
        )
        == r"D:\Egg Relay\测试目录\logs\desktop.log"
    )
    assert (
        hub_server.extract_log_path_from_message(
            "See /var/log/egg-relay/gateway.log for details"
        )
        == "/var/log/egg-relay/gateway.log"
    )
    assert hub_server.extract_log_path_from_message("https://example.com/v1/chat") == ""

    # 2. /api/desktop/state exposes desktop log paths without secrets.
    state = client.get("/api/desktop/state", headers=_AUTH).json()
    assert state["paths"]["logs_dir"] == str(paths.logs_dir)
    assert state["paths"]["quick_gw_log"] == str(paths.cloudflared_dir / "quick-gw.log")
    assert state["paths"]["named_gw_log"] == str(paths.cloudflared_dir / "named-gw.log")
    assert state["paths"]["gateway_log"] == str(paths.logs_dir / "gateway.log")
    assert state["paths"]["aistudio_log"] == str(paths.logs_dir / "aistudio-api.log")
    assert state["paths"]["desktop_log"] == str(paths.logs_dir / "desktop.log")
    assert state["paths"]["supervisor_log"] == str(paths.logs_dir / "supervisor.log")

    # Named tunnel / fixed-domain errors resolve to named_gw_log ahead of quick_gw_log.
    for msg in (
        "named-gw 启动失败",
        "cf_tunnel 连接超时（隧道）",
        "POST /__gateway/fixed-domain 失败",
        "固定域名隧道未注册",
    ):
        assert hub_server.resolve_error_log_path(
            msg, paths, category="tunnel"
        ) == str(paths.cloudflared_dir / "named-gw.log")

    # 3. Error responses embed extracted log_path or fallback log_path.
    def fail_tunnel(*_args, **_kwargs):
        raise RuntimeError(
            r"gateway POST /__gateway/quick-url/rotate 失败: HTTP 504 "
            r"20 秒内没拿到新临时地址，请查看日志: C:\Users\Admin\AppData\Local\EggRelay\cloudflared\quick-gw.log"
        )

    monkeypatch.setattr(fake, "rotate_quick_tunnel", fail_tunnel)
    r_tunnel = client.post("/api/desktop/tunnel/start", headers=_AUTH, json={})
    assert r_tunnel.status_code == 500
    err_body = r_tunnel.json()
    assert err_body["log_path"] == r"C:\Users\Admin\AppData\Local\EggRelay\cloudflared\quick-gw.log"
    assert err_body["logs_dir"] == str(paths.logs_dir)

    r_key_err = client.post("/api/desktop/keys/create", headers=_AUTH, json={"name": "  "})
    assert r_key_err.status_code == 400
    assert r_key_err.json()["log_path"] == str(paths.logs_dir / "gateway.log")

    # 4. Rendered HTML wires click-to-copy error toast and inline error handlers.
    html = client.get("/").text
    assert "resolveErrorLogPath" in html
    assert "bindCopyableError" in html
    assert "点击此报错直接复制日志路径：" in html
    assert "/api/desktop/actions/copy-text" in html

    # 5. Native clipboard fallback endpoint validates input and copies text.
    copied: list[str] = []
    monkeypatch.setattr(
        hub_server, "copy_text_to_clipboard", lambda value: copied.append(value)
    )
    assert (
        client.post(
            "/api/desktop/actions/copy-text", headers=_AUTH, json={"text": "   "}
        ).status_code
        == 400
    )
    r_copy = client.post(
        "/api/desktop/actions/copy-text",
        headers=_AUTH,
        json={"text": str(paths.cloudflared_dir / "quick-gw.log")},
    )
    assert r_copy.status_code == 200
    assert r_copy.json()["copied"] is True
    assert copied == [str(paths.cloudflared_dir / "quick-gw.log")]


def test_hub_diagnostic_export_sanitization_and_discord_txt(hub_env, tmp_path, monkeypatch):
    hub, fake, paths, client, opened = hub_env

    # Write sample logs containing secrets/cookies that must be redacted.
    quick_log = paths.cloudflared_dir / "quick-gw.log"
    quick_log.parent.mkdir(parents=True, exist_ok=True)
    quick_log.write_text(
        '{"level":"info","message":"Requesting new quick Tunnel on trycloudflare.com..."}\n'
        'Cookie: SID=secret-sid-123; SAPISID=secret-sapi-456\n'
        'Authorization: Bearer my-secret-bearer-token\n'
        'url=https://127.0.0.1/portal-bbbbbbbbbbbbbbbb?key=secret-query-val\n'
        'leak=sk-friend-secret-123456 web=web-pw admin=admin-pw\n',
        encoding="utf-8",
    )
    gw_log = paths.logs_dir / "gateway.log"
    gw_log.write_text("gateway started ok\n", encoding="utf-8")
    named_log = paths.cloudflared_dir / "named-gw.log"
    named_log.write_text(
        '{"level":"info","message":"named tunnel ready","tunnel_token":"eyJzdXBlci1zZWNyZXQtdG9rZW4ifQ=="}\n'
        'TUNNEL_TOKEN=cf-env-secret-999 token=cf-kv-secret-888\n',
        encoding="utf-8",
    )
    fake.get_fixed_domain_status = lambda: {
        "url": "https://api.myfixed.example.com",
        "api_url": "https://api.myfixed.example.com/v1",
        "mode": "cf_tunnel",
        "has_tunnel_token": True,
        "last_check": {"ok": True, "latency_ms": 42},
    }

    # Outside file must never be read even if passed as log_path.
    outside_secret = tmp_path / "outside-secret.log"
    outside_secret.write_text("TOP_SECRET_OUTSIDE_DATA\n", encoding="utf-8")

    revealed_files: list[str] = []
    copied_reports: list[str] = []
    monkeypatch.setattr(
        hub_server, "reveal_file_in_explorer", lambda p: revealed_files.append(str(p))
    )
    monkeypatch.setattr(
        hub_server, "copy_text_to_clipboard", lambda txt: copied_reports.append(txt)
    )

    # 1. File export generates a .txt report in logs_dir, reveals it, and redacts secrets.
    r_file = client.post(
        "/api/desktop/diagnostics/export",
        headers=_AUTH,
        json={
            "mode": "file",
            "error_message": f"请查看日志: {quick_log}",
            "log_path": str(outside_secret),
            "reveal": True,
        },
    )
    assert r_file.status_code == 200
    body = r_file.json()
    assert body["ok"] is True
    assert body["mode"] == "file"
    assert body["filename"].startswith("egg-relay-diagnostic-")
    assert body["filename"].endswith(".txt")
    assert body["revealed"] is True
    assert revealed_files == [body["path"]]

    exported_text = (paths.logs_dir / body["filename"]).read_text(encoding="utf-8")
    assert exported_text == body["content"]
    assert "Requesting new quick Tunnel on trycloudflare.com" in exported_text
    assert "gateway started ok" in exported_text
    assert "cloudflared/named-gw.log" in exported_text
    assert "named tunnel ready" in exported_text
    assert (
        "固定域名连接: url=https://api.myfixed.example.com, mode=cf_tunnel, has_token=True, last_check.ok=True"
        in exported_text
    )
    # Secrets, cookies, tokens, and outside files must never appear.
    for forbidden in (
        "TOP_SECRET_OUTSIDE_DATA",
        "secret-sid-123",
        "secret-sapi-456",
        "my-secret-bearer-token",
        "bbbbbbbbbbbbbbbb",
        "eyJzdXBlci1zZWNyZXQtdG9rZW4ifQ==",
        "cf-env-secret-999",
        "cf-kv-secret-888",
        "sk-friend-secret-123456",
        "secret-query-val",
        "web-pw",
        "admin-pw",
        "sk-aistudio-test",
    ):
        assert forbidden not in exported_text
    assert "[REDACTED]" in exported_text
    # Email is masked rather than printed in full.
    assert "a@example.com" not in exported_text
    assert "a***@example.com" in exported_text

    # 2. Clipboard mode writes sanitized text directly to clipboard.
    r_clip = client.post(
        "/api/desktop/diagnostics/export",
        headers=_AUTH,
        json={"mode": "clipboard", "log_path": str(quick_log)},
    )
    assert r_clip.status_code == 200
    clip_body = r_clip.json()
    assert clip_body["mode"] == "clipboard"
    assert copied_reports and copied_reports[-1] == clip_body["content"]
    assert "Requesting new quick Tunnel on trycloudflare.com" in copied_reports[-1]
    assert "cloudflared 不读取 HTTP_PROXY 环境变量" in exported_text

    # Diagnostic report enriches JSON QUIC errors and suggests HTTP/2 when gateway last_error is blank.
    quick_log.write_text(
        '{"level":"error","error":"failed to dial to edge with quic: timeout: no recent network activity","message":"Failed to dial a quic connection"}\n'
        '{"level":"info","hard_fail":false,"suggested_protocol":"http2","message":"precheck complete"}\n',
        encoding="utf-8",
    )
    fake.quick_last_error = ""
    r_quic_diag = client.post(
        "/api/desktop/diagnostics/export",
        headers=_AUTH,
        json={"mode": "clipboard"},
    )
    assert r_quic_diag.status_code == 200
    diag_content = r_quic_diag.json()["content"]
    assert "Failed to dial a quic connection" in diag_content
    assert "协议切换为 HTTP/2" in diag_content

    # 3. Invalid mode rejected and UI exposes export controls.
    assert (
        client.post(
            "/api/desktop/diagnostics/export",
            headers=_AUTH,
            json={"mode": "zip"},
        ).status_code
        == 400
    )
    html = client.get("/").text
    assert "/api/desktop/diagnostics/export" in html
    assert "导出 .txt 发群" in html
    assert "复制脱敏日志" in html
    assert "导出诊断报告 (.txt)" in html


def test_hub_activate_endpoint_requires_auth_and_triggers_callback(tmp_path):
    paths = resolve_app_paths(tmp_path / "activate-hub")
    paths.ensure_user_dirs()
    activated: list[bool] = []
    hub = HubServer(
        paths,
        FakeSupervisor(),
        hub_token=_TOKEN,
        on_activate=lambda: activated.append(True),
    )
    client = TestClient(hub.app, base_url=f"http://127.0.0.1:{hub.port}")
    try:
        assert client.post("/api/desktop/activate", json={}).status_code == 401
        assert (
            client.post(
                "/api/desktop/activate",
                headers={"X-Egg-Desktop-Token": "wrong"},
                json={},
            ).status_code
            == 403
        )
        r = client.post("/api/desktop/activate", headers=_AUTH, json={})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["activated"] is True
        assert activated == [True]
    finally:
        client.close()
        hub.stop()


def test_hub_appearance_api_and_initial_html_sync(hub_env):
    hub, fake, paths, client, opened = hub_env

    # Initial page includes dark-mode toggle and empty initial appearance.
    html0 = client.get("/").text
    assert "btn-hub-theme" in html0
    assert "window.__INITIAL_APPEARANCE__ = {};" in html0

    # Hub toggle persists dark mode and flags pending sync for /admin.
    r = client.post(
        "/api/desktop/appearance",
        headers=_AUTH,
        json={"mode": "dark", "source": "hub"},
    )
    assert r.status_code == 200
    assert r.json()["appearance"]["mode"] == "dark"
    assert fake.settings.appearance["mode"] == "dark"
    assert fake.settings.appearance["pending_admin_sync"] is True

    state = client.get("/api/desktop/state", headers=_AUTH).json()
    assert state["appearance"]["mode"] == "dark"
    assert "pending_admin_sync" not in state["appearance"]

    html_dark = client.get("/").text
    assert '"mode": "dark"' in html_dark

    # Admin sync clears pending_admin_sync while preserving custom appearance.
    res_admin = hub.save_appearance(
        {"mode": "light", "brandColor": "#16a34a", "bgMode": "solid", "bgColor": "#f8fafc"},
        source="admin",
    )
    assert res_admin["appearance"]["mode"] == "light"
    assert res_admin["appearance"]["brandColor"] == "#16a34a"
    assert "pending_admin_sync" not in fake.settings.appearance


def test_hub_key_metadata_rotate_and_copy_info(hub_env):
    hub, fake, paths, client, opened = hub_env

    # Extend stub supervisor with copy-info & rotate hooks cleanly for this test.
    fake.quick_url = "https://demo-quick.trycloudflare.com"
    fake.get_fixed_slug_url = lambda: "https://fixed-demo.example.com/v1"
    fake.get_key_quota = lambda k: {
        "default": 20,
        "rows": [{"model": "gemini-4-helium", "quota": 50, "used": 2, "personal": True}],
    }

    def fake_rotate(token_id: int):
        for item in fake.keys:
            if int(item["id"]) == int(token_id):
                item["key"] = f"sk-rotated-{token_id}"
                return dict(item)
        raise RuntimeError("密钥不存在")

    fake.rotate_api_key = fake_rotate
    kid = int(fake.keys[0]["id"])

    # Update existing key with expiry + concurrency/rate limits.
    r_upd = client.post(
        "/api/desktop/keys/update",
        headers=_AUTH,
        json={
            "id": kid,
            "ttl_seconds": 86400,
            "expire_action": "rotate_key",
            "max_concurrency": 3,
            "rate_limit_count": 30,
            "rate_limit_window": 60,
            "reset_timer": True,
        },
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["key"]["ttl_seconds"] == 86400
    assert r_upd.json()["key"]["expire_action"] == "rotate_key"
    assert r_upd.json()["key"]["max_concurrency"] == 3
    assert r_upd.json()["key"]["rate_limit_count"] == 30

    # purpose on update is trimmed/normalized.
    r_purpose = client.post(
        "/api/desktop/keys/update",
        headers=_AUTH,
        json={"id": kid, "purpose": "  朋友A酒馆专用  "},
    )
    assert r_purpose.status_code == 200
    assert r_purpose.json()["key"]["purpose"] == "朋友A酒馆专用"
    assert ("update_api_key", kid, {"purpose": "朋友A酒馆专用"}) in fake.calls

    # Copy info merges quick tunnel, fixed slug, local URL, and live quota.
    r_copy = client.get(
        "/api/desktop/keys/copy-info?key=sk-test",
        headers=_AUTH,
    )
    assert r_copy.status_code == 200
    copy_body = r_copy.json()
    values = [u["value"] for u in copy_body["urls"]]
    assert values == [
        "https://fixed-demo.example.com/v1",
        "https://demo-quick.trycloudflare.com/v1",
        "http://127.0.0.1:13001/v1",
    ]
    assert copy_body["quota"]["default"] == 20

    # When supervisor provides get_slug_urls(), ordering matches Web /admin copy modal:
    # fixed domain -> quick tunnel -> slug domain (if distinct) -> local gateway.
    fake.get_slug_urls = lambda: {
        "fixed_domain_url": "https://own-fixed.example.com/v1",
        "slug_url": "https://slug-demo.example.com/v1",
    }
    r_copy_slugs = client.get(
        "/api/desktop/keys/copy-info?key=sk-test",
        headers=_AUTH,
    )
    assert r_copy_slugs.status_code == 200
    slug_urls = r_copy_slugs.json()["urls"]
    assert [u["value"] for u in slug_urls] == [
        "https://own-fixed.example.com/v1",
        "https://demo-quick.trycloudflare.com/v1",
        "https://slug-demo.example.com/v1",
        "http://127.0.0.1:13001/v1",
    ]
    assert slug_urls[0]["label"].startswith("固定域名地址:")
    assert slug_urls[1]["label"].startswith("临时隧道地址:")
    assert slug_urls[2]["label"].startswith("前缀域名地址:")
    assert slug_urls[3]["label"].startswith("本机地址:")

    # Rotate endpoint updates the key cleanly.
    r_rot = client.post("/api/desktop/keys/rotate", headers=_AUTH, json={"id": kid})
    assert r_rot.status_code == 200
    assert r_rot.json()["key"]["key"] == f"sk-rotated-{kid}"

    # Invalid expire_action rejected with 400.
    assert (
        client.post(
            "/api/desktop/keys/update",
            headers=_AUTH,
            json={"id": kid, "expire_action": "bad"},
        ).status_code
        == 400
    )

    html = client.get("/").text
    assert "hub-copy-modal" in html
    assert "自助查额度 (/my) 与用法" in html
    assert "立即换新密钥" in html
    assert "/api/desktop/keys/copy-info" in html
    assert "/api/desktop/keys/rotate" in html
    assert "自有固定域名连接口" in html
    assert "/__gateway/guide/cf-worker" in html
    assert "CF_WORKER_FIXED_URL_GUIDE.md" in html
    assert "固定域名入口" in html
    assert 'id="quick-local-card"' in html
    assert "本机快速接入" in html
    assert "copyHubApiUrl()" in html
    assert "createHubSelfKey()" in html
    assert "copyHubUrlAndKey()" in html
    assert "随机上游端口仅作底层调试兜底" in html

    # Hub HTML includes purpose inputs for create and edit forms.
    assert 'id="key-purpose"' in html
    assert "edit-key-purpose-" in html

    # New-key expire action only offers delete / rotate_key (no renew_quota).
    create_expire_select = re.search(
        r'<select id="create-key-expire-action">(.*?)</select>', html, re.S
    )
    assert create_expire_select is not None
    create_expire_html = create_expire_select.group(1)
    assert re.findall(r'value="([^"]+)"', create_expire_html) == [
        "delete",
        "rotate_key",
    ]
    assert "renew_quota" not in create_expire_html

    # Edit form keeps legacy renew_quota option only for old saved settings.
    assert re.search(
        r'\(expAct === "renew_quota" \? \'<option value="renew_quota" selected>兼容旧设置',
        html,
    )

    # Copy info includes quota refresh rule and updated /my usage wording.
    assert re.search(r'"额度刷新: "\s*\+\s*fmtHubRefreshRuleText\(', html)
    assert "自助查额度与用法:" in html

    # Creating with purpose uses kwargs; legacy name-only signature stays supported.
    original_create = fake.create_api_key

    def create_with_purpose(name, **kwargs):
        new_id = max((int(item["id"]) for item in fake.keys), default=0) + 1
        item = {
            "id": new_id,
            "name": name,
            "key": f"sk-{name}-{new_id}",
            "status": 1,
            **kwargs,
        }
        fake.keys.append(item)
        fake.calls.append(("create_api_key", name, dict(kwargs)))
        return dict(item)

    fake.create_api_key = create_with_purpose
    try:
        r_create = client.post(
            "/api/desktop/keys/create",
            headers=_AUTH,
            json={"name": "朋友B", "purpose": "  朋友A酒馆专用  "},
        )
        assert r_create.status_code == 200
        assert r_create.json()["key"]["purpose"] == "朋友A酒馆专用"
        assert (
            "create_api_key",
            "朋友B",
            {"purpose": "朋友A酒馆专用"},
        ) in fake.calls
    finally:
        fake.create_api_key = original_create

    r_legacy_create = client.post(
        "/api/desktop/keys/create",
        headers=_AUTH,
        json={"name": "旧签名兼容"},
    )
    assert r_legacy_create.status_code == 200
    assert ("create_api_key", "旧签名兼容") in fake.calls
