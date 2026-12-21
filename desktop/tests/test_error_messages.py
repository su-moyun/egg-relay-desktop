"""Unit tests for unified Chinese desktop error formatting across modules."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from egg_relay_desktop import cookie_capture as cc
from egg_relay_desktop import error_messages as em
from egg_relay_desktop import hub_server
from egg_relay_desktop import proxy as proxy_module
from egg_relay_desktop.config_init import DesktopSettings
from egg_relay_desktop.constants import UPDATE_PORTABLE_ASSET, UPDATE_REPO
from egg_relay_desktop.hub_server import HubServer
from egg_relay_desktop.paths import resolve_app_paths
from egg_relay_desktop.updater import UpdateManager, check_for_update, download_and_verify_update

_TOKEN = "test-err-token"
_AUTH = {"X-Egg-Desktop-Token": _TOKEN}


# ---------------------------------------------------------------------------
# error_messages.py core formatting & rules
# ---------------------------------------------------------------------------


def test_format_error_idempotency_redaction_and_html_cleaning():
    formatted = em.format_error(
        "网络连接失败。",
        "请检查代理设置。",
        raw="http://alice:supersecret@127.0.0.1:7890 connection refused",
    )
    assert formatted.startswith("网络连接失败；解决方案：请检查代理设置")
    assert "（原始信息：" in formatted
    assert "supersecret" not in formatted
    assert "http://***@127.0.0.1:7890" in formatted

    # Idempotent: calling humanize_error again does not double-wrap.
    assert em.is_humanized_error(formatted) is True
    assert em.humanize_error(formatted, category="proxy", context="额外上下文") == formatted

    # Same raw text as reason omits duplicate （原始信息：...）.
    no_dup = em.format_error("密钥名称不能为空", "请输入密钥名称", raw="密钥名称不能为空")
    assert no_dup == "密钥名称不能为空；解决方案：请输入密钥名称"
    assert "原始信息" not in no_dup

    # HTML error page is cleaned to its title instead of leaking raw tags.
    html_msg = em.humanize_error(
        "<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body>nginx</body></html>",
        status_code=502,
    )
    assert "；解决方案：" in html_msg
    assert "502 Bad Gateway" in html_msg
    assert "<!DOCTYPE" not in html_msg
    assert "<html" not in html_msg


def test_sanitize_error_raw_preserves_embedded_log_path_when_truncating():
    long_prefix = "gateway error: " + ("x" * 420)
    log_path = r"C:\Users\Admin\AppData\Local\EggRelay\cloudflared\quick-gw.log"
    raw = f"{long_prefix} 请查看日志: {log_path}"
    cleaned = em.sanitize_error_raw(raw, max_len=200)
    assert log_path in cleaned
    assert hub_server.extract_log_path_from_message(cleaned) == log_path


def test_humanize_error_exception_categories():
    proxy_msg = em.humanize_error(httpx.ProxyError("tunnel failed"), category="proxy")
    assert "代理连接失败" in proxy_msg
    assert "；解决方案：" in proxy_msg
    assert "（原始信息：" in proxy_msg
    assert "tunnel failed" in proxy_msg

    timeout_msg = em.humanize_error(httpx.ReadTimeout("read timed out"), category="aistudio")
    assert "超时" in timeout_msg
    assert "；解决方案：" in timeout_msg
    assert "read timed out" in timeout_msg

    connect_msg = em.humanize_error(
        httpx.ConnectError("[WinError 10061] Connection refused"), category="gateway"
    )
    assert "网络连接失败" in connect_msg
    assert "；解决方案：" in connect_msg
    assert "10061" in connect_msg

    tls_msg = em.humanize_error("TLS handshake timeout", category="tunnel")
    assert "TLS" in tls_msg
    assert "；解决方案：" in tls_msg
    assert "（原始信息：TLS handshake timeout）" in tls_msg

    quic_msg = em.humanize_error(
        "failed to dial to edge with quic: timeout: no recent network activity",
        category="tunnel",
    )
    assert "HTTP/2" in quic_msg
    assert "；解决方案：" in quic_msg
    assert "（原始信息：" in quic_msg


# ---------------------------------------------------------------------------
# proxy.py unified error messages
# ---------------------------------------------------------------------------


def test_proxy_errors_use_unified_chinese_format(monkeypatch):
    with pytest.raises(ValueError) as exc_info:
        proxy_module.normalize_proxy_url("ftp://127.0.0.1:21")
    err_str = str(exc_info.value)
    assert "不支持的代理协议" in err_str
    assert "；解决方案：" in err_str
    assert "（原始信息：ftp://127.0.0.1:21）" in err_str

    class _FailClient:
        def __init__(self, exc: Exception | None = None, status: int | None = None) -> None:
            self._exc = exc
            self._status = status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            if self._exc is not None:
                raise self._exc
            return type("_Resp", (), {"status_code": self._status, "url": url})()

    for exc, expected_type, expected_kw in (
        (httpx.TimeoutException("timed out"), "timeout", "超时"),
        (httpx.ProxyError("proxy down"), "proxy", "代理连接失败"),
        (httpx.ConnectError("conn refused"), "connect", "网络连接失败"),
    ):
        monkeypatch.setattr(
            proxy_module.httpx, "Client", lambda _e=exc, **kwargs: _FailClient(exc=_e)
        )
        res = proxy_module.test_google_connectivity("http://127.0.0.1:7890")
        assert res["ok"] is False
        assert res["error_type"] == expected_type
        assert expected_kw in res["error"]
        assert "；解决方案：" in res["error"]
        assert "（原始信息：" in res["error"]

    monkeypatch.setattr(
        proxy_module.httpx, "Client", lambda **kwargs: _FailClient(status=403)
    )
    res_403 = proxy_module.test_google_connectivity(None)
    assert res_403["ok"] is False
    assert res_403["error_type"] == "http_status"
    assert "HTTP 403" in res_403["error"]
    assert "；解决方案：" in res_403["error"]
    assert "（原始信息：HTTP 403）" in res_403["error"]


# ---------------------------------------------------------------------------
# cookie_capture.py unified error messages
# ---------------------------------------------------------------------------


def test_cookie_capture_errors_use_unified_chinese_format(monkeypatch, tmp_path):
    with pytest.raises(ValueError) as empty_exc:
        cc.import_cookies_to_aistudio("http://127.0.0.1:18080", "pw", [])
    assert "Cookie 列表为空" in str(empty_exc.value)
    assert "；解决方案：" in str(empty_exc.value)

    with pytest.raises(cc.CookieCaptureError) as cdp_exc:
        cc.parse_cdp_cookies_response(
            {"id": 1, "error": {"code": -32601, "message": "Method not found"}}
        )
    assert "；解决方案：" in str(cdp_exc.value)
    assert "（原始信息：Method not found）" in str(cdp_exc.value)

    class _TimeoutClient:
        def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("probe timed out")

    creds = [
        {"name": "SID", "value": "s", "domain": ".google.com"},
        {"name": "SAPISID", "value": "a", "domain": ".google.com"},
    ]
    with pytest.raises(RuntimeError) as timeout_exc:
        cc.import_cookies_to_aistudio(
            "http://127.0.0.1:18080",
            "pw",
            creds,
            client=_TimeoutClient(),  # type: ignore[arg-type]
        )
    assert "超时" in str(timeout_exc.value)
    assert "；解决方案：" in str(timeout_exc.value)
    assert "（原始信息：" in str(timeout_exc.value)

    monkeypatch.setattr(cc, "find_browser_executable", lambda prefer_edge=True: None)
    capture = cc.EdgeCdpCapture(
        resolve_app_paths(tmp_path / "root"),
        ai_base_url="http://127.0.0.1:18080",
        web_password="pw",
    )
    res = capture.run(timeout=5)
    assert res["ok"] is False
    assert "未找到" in res["message"]
    assert "；解决方案：" in res["message"]


# ---------------------------------------------------------------------------
# updater.py unified error messages
# ---------------------------------------------------------------------------


def test_updater_errors_use_unified_chinese_format(tmp_path: Path):
    api_url = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"

    class _FailClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            assert url == api_url
            raise httpx.ConnectError("github unreachable")

    with pytest.raises(RuntimeError) as chk_exc:
        check_for_update(
            current_version="0.1.3",
            install_mode="portable",
            proxies=[None],
            http_client_factory=lambda p, t: _FailClient(),  # type: ignore[arg-type]
        )
    chk_msg = str(chk_exc.value)
    assert "无法连接更新服务器" in chk_msg
    assert "；解决方案：" in chk_msg
    assert "（原始信息：" in chk_msg
    assert "github unreachable" in chk_msg

    with pytest.raises(ValueError) as dl_exc:
        download_and_verify_update(
            {
                "latest_version": "0.1.4",
                "install_mode": "portable",
                "asset_name": UPDATE_PORTABLE_ASSET,
                "download_url": "https://evil.example/bad.zip",
                "checksums_url": f"https://github.com/{UPDATE_REPO}/releases/download/v0.1.4/SHA256SUMS.txt",
            },
            tmp_path / "dl",
            proxies=[None],
        )
    assert "；解决方案：" in str(dl_exc.value)
    assert "（原始信息：https://evil.example/bad.zip）" in str(dl_exc.value)

    paths = resolve_app_paths(tmp_path / "upd-mgr")
    paths.ensure_user_dirs()
    mgr = UpdateManager(
        paths,
        settings_getter=DesktopSettings,
        current_version="0.1.3",
        install_mode="portable",
        check_fn=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("socket reset by peer")),
    )
    with pytest.raises(RuntimeError) as mgr_exc:
        mgr.check()
    assert "；解决方案：" in str(mgr_exc.value)
    assert "socket reset by peer" in str(mgr_exc.value)
    snap = mgr.snapshot()
    assert snap["status"] == "error"
    assert "；解决方案：" in snap["error"]
    assert snap["error"] == snap["message"]


# ---------------------------------------------------------------------------
# hub_server.py Python _json_error / routes & _HUB_HTML JS humanizeClientError
# ---------------------------------------------------------------------------


class _MiniSupervisor:
    def __init__(self) -> None:
        self.settings = DesktopSettings()
        self.ai_base_url = "http://127.0.0.1:18080"
        self.gateway_base_url = "http://127.0.0.1:13001"
        self.is_running = True

    def get_runtime_status(self) -> dict[str, Any]:
        return {"running": True, "ai_healthy": True, "gateway_healthy": True}

    def rotate_quick_tunnel(self, protocol=None):
        raise RuntimeError(
            r"gateway POST /__gateway/quick-url/rotate 失败: HTTP 504 "
            r"20 秒内没拿到新临时地址，请查看日志: C:\Users\Admin\AppData\Local\EggRelay\cloudflared\quick-gw.log"
        )

    def create_api_key(self, name: str, **kwargs):
        raise RuntimeError("upstream gateway connection refused (10061)")


def test_hub_json_error_routes_preserve_log_path_and_format_html(tmp_path: Path):
    paths = resolve_app_paths(tmp_path / "hub-err")
    paths.ensure_user_dirs()
    hub = HubServer(paths, _MiniSupervisor(), hub_token=_TOKEN)
    client = TestClient(hub.app, base_url=f"http://127.0.0.1:{hub.port}")
    try:
        # 1. Missing token 401 returns Chinese reason + solution.
        r_auth = client.get("/api/desktop/state")
        assert r_auth.status_code == 401
        auth_body = r_auth.json()
        assert auth_body["error"] == "missing_token"
        assert "；解决方案：" in auth_body["message"]

        # 2. Tunnel error formats message AND preserves exact extracted log_path.
        r_tunnel = client.post("/api/desktop/tunnel/start", headers=_AUTH, json={})
        assert r_tunnel.status_code == 500
        t_body = r_tunnel.json()
        assert t_body["error"] == "tunnel_error"
        assert "；解决方案：" in t_body["message"]
        assert "（原始信息：" in t_body["message"]
        assert (
            t_body["log_path"]
            == r"C:\Users\Admin\AppData\Local\EggRelay\cloudflared\quick-gw.log"
        )
        # Log path remains extractable from the formatted message as well.
        assert (
            hub_server.extract_log_path_from_message(t_body["message"])
            == r"C:\Users\Admin\AppData\Local\EggRelay\cloudflared\quick-gw.log"
        )

        # 3. Gateway key creation error translates connection refused & maps to gateway.log.
        r_key = client.post("/api/desktop/keys/create", headers=_AUTH, json={"name": "test"})
        assert r_key.status_code == 500
        k_body = r_key.json()
        assert "；解决方案：" in k_body["message"]
        assert "（原始信息：" in k_body["message"]
        assert "10061" in k_body["message"]
        assert k_body["log_path"] == str(paths.logs_dir / "gateway.log")

        # 4. Proxy validation error is not double-wrapped by _json_error.
        r_proxy = client.post(
            "/api/desktop/proxy",
            headers=_AUTH,
            json={"mode": "custom", "proxy_url": "ftp://127.0.0.1:21"},
        )
        assert r_proxy.status_code == 400
        p_msg = r_proxy.json()["message"]
        assert p_msg.count("；解决方案：") == 1
        assert "（原始信息：ftp://127.0.0.1:21）" in p_msg

        # 5. _HUB_HTML embeds JS humanizeClientError and wires it into api/toast/renderers.
        html = client.get("/").text
        assert "function humanizeClientError(errOrMsg, status)" in html
        assert "；解决方案：" in html
        assert "（原始信息：" in html
        assert re.search(r"const netErr = new Error\(humanizeClientError\(fetchErr, 0\)\);", html)
        assert "humanizeClientError(rawMsg, response.status)" in html
        assert "humanizeClientError(qtLastError)" in html
        assert "humanizeClientError(rawProxyErr)" in html
    finally:
        with contextlib.suppress(Exception):
            client.close()
        with contextlib.suppress(Exception):
            hub.stop()
