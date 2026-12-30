"""Unit tests for embedded WebView2 silent refresh, keepalive daemon and Hub UI."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
import threading
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from egg_relay_desktop import config_init, hub_server, login_window as lw
from egg_relay_desktop.config_init import (
    DesktopSettings,
    normalize_webview_proactive_refresh_minutes,
)
from egg_relay_desktop.hub_server import HubServer
from egg_relay_desktop.paths import resolve_app_paths
from egg_relay_desktop.secrets_mgr import SecretsBundle
from egg_relay_desktop.webview_keepalive import (
    KEEPALIVE_STATE_FILE_NAME,
    WEBVIEW_PROFILE_DIR_NAME,
    WebViewKeepaliveManager,
    compute_cookie_fingerprints,
    has_webview_profile,
)

_TOKEN = "keepalive-test-token"
_AUTH = {"X-Egg-Desktop-Token": _TOKEN}


class _FakeEvents:
    def __init__(self) -> None:
        self.loaded = _EventSlot()
        self.closed = _EventSlot()


class _EventSlot:
    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, fn: Any) -> _EventSlot:
        self.handlers.append(fn)
        return self

    def fire(self) -> None:
        for fn in list(self.handlers):
            fn()


class _FakeWindow:
    def __init__(
        self,
        url: str = "https://aistudio.google.com/prompts/new_chat",
        *,
        on_load_url: Any = None,
    ) -> None:
        self.url = url
        self.events = _FakeEvents()
        self.eval_calls: list[str] = []
        self.load_urls: list[str] = []
        self.destroyed = False
        self.destroyed_at: float | None = None
        self._on_load_url = on_load_url

    def get_current_url(self) -> str:
        return self.url

    def load_url(self, url: str) -> None:
        self.load_urls.append(url)
        if callable(self._on_load_url):
            next_url = self._on_load_url(url, self)
            if isinstance(next_url, str) and next_url:
                self.url = next_url
        else:
            self.url = url
        self.events.loaded.fire()

    def evaluate_js(self, script: str) -> Any:
        self.eval_calls.append(script)
        return True

    def destroy(self) -> None:
        self.destroyed = True
        self.destroyed_at = time.monotonic()


class _FakeWindowNoLoadUrl:
    def __init__(
        self,
        url: str = "https://aistudio.google.com/prompts/new_chat",
        *,
        eval_error: Exception | None = None,
    ) -> None:
        self.url = url
        self.events = _FakeEvents()
        self.eval_calls: list[str] = []
        self.destroyed = False
        self._eval_error = eval_error

    def get_current_url(self) -> str:
        return self.url

    def evaluate_js(self, script: str) -> Any:
        self.eval_calls.append(script)
        if self._eval_error is not None:
            raise self._eval_error
        return True

    def destroy(self) -> None:
        self.destroyed = True


class _FakeSupervisor:
    def __init__(self) -> None:
        self.settings = DesktopSettings()
        self.secrets = SecretsBundle(
            web_password="web-pw-keepalive",
            admin_password="admin-pw-keepalive",
            upstream_api_key="sk-aistudio-keepalive-test",
            admin_secret="a" * 64,
            admin_portal_token="b" * 16,
        )
        self.ai_base_url = "http://127.0.0.1:18080"
        self.gateway_base_url = "http://127.0.0.1:13001"
        self.is_running = True
        self.accounts = [
            {"id": "acc-1", "name": "Google Account 1", "email": "u@example.com", "tier": "Free"}
        ]
        self.keys = []

    def get_runtime_status(self) -> dict[str, Any]:
        return {
            "running": True,
            "ai_port": 18080,
            "gateway_port": 13001,
            "ai_base_url": self.ai_base_url,
            "gateway_base_url": self.gateway_base_url,
            "ai_healthy": True,
            "gateway_healthy": True,
            "proxy_mode": self.settings.proxy_mode,
            "proxy_url": self.settings.proxy_url,
            "effective_proxy": "direct",
            "google_accounts": list(self.accounts),
            "api_keys": list(self.keys),
            "errors": {},
        }

    def effective_proxy(self) -> str:
        return "direct"


def _make_mock_http_factory(
    accounts: list[dict[str, Any]],
    rotation_accounts: dict[str, dict[str, Any]] | None = None,
    *,
    online: bool = True,
):
    def _handler(request: httpx.Request) -> httpx.Response:
        if not online:
            raise httpx.ConnectError("connection refused")
        if request.url.path == "/api/accounts":
            return httpx.Response(200, json=accounts)
        if request.url.path == "/rotation":
            return httpx.Response(200, json={"accounts": rotation_accounts or {}})
        return httpx.Response(404, json={"detail": "not found"})

    def _factory() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(_handler))

    return _factory


def _seed_webview_profile(paths) -> Path:
    profile = paths.browser_profiles_dir / WEBVIEW_PROFILE_DIR_NAME
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "EBWebView.marker").write_text("ok", encoding="utf-8")
    return profile


# ---------------------------------------------------------------------------
# 1. config_init normalization & persistence
# ---------------------------------------------------------------------------


def test_config_init_webview_keepalive_normalization_and_roundtrip(tmp_path):
    assert normalize_webview_proactive_refresh_minutes(None) == 25
    assert normalize_webview_proactive_refresh_minutes(True) == 25
    assert normalize_webview_proactive_refresh_minutes(False) == 25
    assert normalize_webview_proactive_refresh_minutes("abc") == 25
    assert normalize_webview_proactive_refresh_minutes(45.5) == 25
    assert normalize_webview_proactive_refresh_minutes(5) == 10
    assert normalize_webview_proactive_refresh_minutes("9") == 10
    assert normalize_webview_proactive_refresh_minutes(10) == 10
    assert normalize_webview_proactive_refresh_minutes(30) == 30
    assert normalize_webview_proactive_refresh_minutes("120") == 120
    assert normalize_webview_proactive_refresh_minutes(999) == 720

    app_paths = resolve_app_paths(tmp_path / "cfg")
    defaults = config_init.load_desktop_settings(app_paths)
    assert defaults.webview_keepalive_enabled is True
    assert defaults.webview_proactive_refresh_minutes == 25

    custom = DesktopSettings(
        webview_keepalive_enabled=False,
        webview_proactive_refresh_minutes=5,
    )
    config_init.save_desktop_settings(app_paths, custom)
    loaded = config_init.load_desktop_settings(app_paths)
    assert loaded.webview_keepalive_enabled is False
    assert loaded.webview_proactive_refresh_minutes == 10

    raw = json.loads(app_paths.desktop_settings_file.read_text(encoding="utf-8"))
    assert raw["webview_keepalive_enabled"] is False
    assert raw["webview_proactive_refresh_minutes"] == 10

    # Invalid stored value falls back cleanly to 25.
    raw["webview_proactive_refresh_minutes"] = "not-an-int"
    app_paths.desktop_settings_file.write_text(json.dumps(raw), encoding="utf-8")
    assert config_init.load_desktop_settings(app_paths).webview_proactive_refresh_minutes == 25


# ---------------------------------------------------------------------------
# 2. login_window silent + pre_refresh + logged_out + exit code 3
# ---------------------------------------------------------------------------


def test_login_window_params_and_exit_codes(tmp_path):
    normal = lw.build_login_params(
        ai_url="http://127.0.0.1:8080",
        web_password="pw",
        storage_dir=tmp_path / "p",
        result_file=tmp_path / "r.json",
    )
    assert normal["silent"] is False
    assert normal["pre_refresh"] is False
    assert normal["timeout"] == lw.DEFAULT_LOGIN_TIMEOUT

    silent = lw.build_login_params(
        ai_url="http://127.0.0.1:8080",
        web_password="pw",
        storage_dir=tmp_path / "p",
        result_file=tmp_path / "r.json",
        silent=True,
        pre_refresh=True,
    )
    assert silent["silent"] is True
    assert silent["pre_refresh"] is True
    assert silent["timeout"] == lw.DEFAULT_SILENT_LOGIN_TIMEOUT

    assert lw._exit_code_for_result({"ok": True, "status": "success"}) == 0
    assert lw._exit_code_for_result({"ok": False, "status": "logged_out", "logged_out": True}) == 3
    assert lw._exit_code_for_result({"ok": False, "status": "cancelled"}) == 2
    assert lw._exit_code_for_result({"ok": False, "status": "error"}) == 1


def test_login_window_silent_run_hidden_no_menu_no_banner(tmp_path, monkeypatch):
    create_calls: list[dict[str, Any]] = []
    fake_win = _FakeWindow("https://aistudio.google.com/prompts/new_chat")

    def fake_create_window(**kwargs):
        create_calls.append(dict(kwargs))
        if len(create_calls) == 1 and "hidden" in kwargs:
            # Verify TypeError fallback when pywebview lacks hidden=...
            raise TypeError("unexpected keyword argument 'hidden'")
        return fake_win

    def fake_start(**kwargs):
        fake_win.events.loaded.fire()
        # Wait briefly for silent poll loop to close window
        deadline = time.monotonic() + 3.0
        while not fake_win.destroyed and time.monotonic() < deadline:
            time.sleep(0.02)

    fake_webview = types.SimpleNamespace(
        create_window=fake_create_window,
        start=fake_start,
        menu=types.SimpleNamespace(Menu=lambda *a: a, MenuAction=lambda *a: a),
    )
    monkeypatch.setitem(__import__("sys").modules, "webview", fake_webview)

    params = lw.build_login_params(
        ai_url="http://127.0.0.1:8080",
        web_password="pw",
        storage_dir=tmp_path / "profile",
        result_file=tmp_path / "res.json",
        silent=True,
        pre_refresh=True,
    )
    params["silent_load_wait"] = 0.2
    params["silent_refresh_wait"] = 0.01
    params["silent_flush_wait"] = 0.01

    controller = lw.LoginWindowController(params)
    monkeypatch.setattr(
        controller,
        "collect_cookies",
        lambda: [
            {"name": "SID", "value": "sid-1", "domain": ".google.com"},
            {"name": "SAPISID", "value": "sapi-1", "domain": ".google.com"},
        ],
    )
    imported: list[Any] = []
    monkeypatch.setattr(
        lw,
        "import_cookies_to_aistudio",
        lambda url, pw, cookies, prefix: imported.append(cookies)
        or [{"id": "acc-1", "name": "Google Account 1", "email": "a@b.com"}],
    )

    result = controller.run()
    assert result["ok"] is True
    assert result["status"] == "success"
    assert result["imported_count"] == 1
    assert create_calls[0].get("hidden") is True
    assert "menu" not in create_calls[0]
    assert "hidden" not in create_calls[1]
    # No banner injected; native same-origin navigation refresh executed instead.
    assert all("egg-relay-login-bar" not in js for js in fake_win.eval_calls)
    assert fake_win.load_urls == [lw.ROTATE_COOKIES_PAGE_URL, lw.AI_STUDIO_URL]
    assert len(imported) == 1


def test_login_window_trigger_in_page_refresh_navigation_and_fallback(tmp_path):
    params = lw.build_login_params(
        ai_url="http://127.0.0.1:8080",
        web_password="pw",
        storage_dir=tmp_path / "p_nav",
        result_file=tmp_path / "r_nav.json",
        silent=True,
        pre_refresh=True,
    )
    params["silent_load_wait"] = 0.05
    params["silent_refresh_wait"] = 0.01

    # 1. Native load_url sequence: RotateCookiesPage -> AI Studio.
    ctrl = lw.LoginWindowController(params)
    win = _FakeWindow("https://aistudio.google.com/prompts/new_chat")
    win.events.loaded += ctrl._on_loaded
    ctrl._window = win
    assert ctrl._trigger_in_page_refresh() is True
    assert win.load_urls == [lw.ROTATE_COOKIES_PAGE_URL, lw.AI_STUDIO_URL]

    # 2. Legacy window without load_url falls back to evaluate_js safely.
    ctrl_fb = lw.LoginWindowController(params)
    win_fb = _FakeWindowNoLoadUrl("https://aistudio.google.com/")
    ctrl_fb._window = win_fb
    assert ctrl_fb._trigger_in_page_refresh() is True
    assert len(win_fb.eval_calls) == 1

    # 3. Fallback catches exceptions and returns False without raising.
    ctrl_err = lw.LoginWindowController(params)
    ctrl_err._window = _FakeWindowNoLoadUrl(
        "https://aistudio.google.com/",
        eval_error=RuntimeError("webview closed"),
    )
    assert ctrl_err._trigger_in_page_refresh() is False

    # 4. Window without load_url or evaluate_js returns False cleanly.
    ctrl_empty = lw.LoginWindowController(params)
    ctrl_empty._window = types.SimpleNamespace()
    assert ctrl_empty._trigger_in_page_refresh() is False


def test_login_window_silent_logged_out_and_stale_retry(tmp_path, monkeypatch):
    # Case A: redirected to ServiceLogin even after retry -> logged_out
    params = lw.build_login_params(
        ai_url="http://127.0.0.1:8080",
        web_password="pw",
        storage_dir=tmp_path / "p1",
        result_file=tmp_path / "r1.json",
        silent=True,
        pre_refresh=False,
    )
    params["silent_load_wait"] = 0.05
    params["silent_refresh_wait"] = 0.01
    params["silent_flush_wait"] = 0.0
    ctrl = lw.LoginWindowController(params)
    ctrl._window = _FakeWindow(
        "https://accounts.google.com/v3/signin/identifier",
        on_load_url=lambda url, w: "https://accounts.google.com/v3/signin/identifier",
    )
    ctrl._window.events.loaded += ctrl._on_loaded
    ctrl._loaded_event.set()
    ctrl._run_silent_poll_loop()
    assert ctrl._window.load_urls == [lw.AI_STUDIO_URL]
    assert ctrl.result["ok"] is False
    assert ctrl.result["status"] == "logged_out"
    assert ctrl.result["logged_out"] is True
    assert "内置浏览器 Google 登录态已退出" in ctrl.result["message"]
    assert lw._exit_code_for_result(ctrl.result) == 3

    # Case B: missing login credentials -> logged_out
    ctrl2 = lw.LoginWindowController(params)
    ctrl2._window = _FakeWindow("https://aistudio.google.com/")
    ctrl2._loaded_event.set()
    monkeypatch.setattr(ctrl2, "collect_cookies", lambda: [{"name": "PREF", "value": "1"}])
    ctrl2._run_silent_poll_loop()
    assert ctrl2.result["logged_out"] is True
    assert ctrl2.result["status"] == "logged_out"

    # Case C: HTTP 400 stale probe -> triggers native navigation refresh + recapture + succeeds
    ctrl3 = lw.LoginWindowController(params)
    fake_win3 = _FakeWindow("https://aistudio.google.com/prompts/new_chat")
    fake_win3.events.loaded += ctrl3._on_loaded
    ctrl3._window = fake_win3
    ctrl3._loaded_event.set()
    collect_count = {"n": 0}

    def fake_collect():
        collect_count["n"] += 1
        return [
            {"name": "SID", "value": f"sid-{collect_count['n']}"},
            {"name": "SAPISID", "value": f"sapi-{collect_count['n']}"},
        ]

    attempts = {"n": 0}

    def fake_import(url, pw, cookies, prefix):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("未探测到有效已登录 Google 账号（原始信息：HTTP 400 未探测到有效已登录）")
        return [{"id": "acc-recovered", "name": "Recovered"}]

    monkeypatch.setattr(ctrl3, "collect_cookies", fake_collect)
    monkeypatch.setattr(lw, "import_cookies_to_aistudio", fake_import)
    ctrl3._run_silent_poll_loop()
    assert ctrl3.result["ok"] is True
    assert ctrl3.result["imported_count"] == 1
    assert attempts["n"] == 2
    assert collect_count["n"] == 2
    assert fake_win3.load_urls == [lw.ROTATE_COOKIES_PAGE_URL, lw.AI_STUDIO_URL]


def test_login_window_silent_login_redirect_retry_and_flush_wait(tmp_path, monkeypatch):
    # 1. Transient first redirect to ServiceLogin recovers on AI Studio retry -> success (no false logged_out).
    params = lw.build_login_params(
        ai_url="http://127.0.0.1:8080",
        web_password="pw",
        storage_dir=tmp_path / "p_retry_ok",
        result_file=tmp_path / "r_retry_ok.json",
        silent=True,
        pre_refresh=False,
    )
    params["silent_load_wait"] = 0.05
    params["silent_refresh_wait"] = 0.01
    params["silent_flush_wait"] = 0.06

    ctrl_ok = lw.LoginWindowController(params)
    assert ctrl_ok._silent_flush_wait == pytest.approx(0.06)
    win_ok = _FakeWindow(
        "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Faistudio.google.com",
        on_load_url=lambda url, w: "https://aistudio.google.com/prompts/new_chat",
    )
    win_ok.events.loaded += ctrl_ok._on_loaded
    ctrl_ok._window = win_ok
    ctrl_ok._loaded_event.set()
    monkeypatch.setattr(
        ctrl_ok,
        "collect_cookies",
        lambda: [
            {"name": "SID", "value": "sid-ok"},
            {"name": "SAPISID", "value": "sapi-ok"},
        ],
    )
    import_finished_at: dict[str, float] = {}

    def fake_import(url, pw, cookies, prefix):
        import_finished_at["ts"] = time.monotonic()
        return [{"id": "acc-ok", "name": "Recovered Account"}]

    monkeypatch.setattr(lw, "import_cookies_to_aistudio", fake_import)
    ctrl_ok._run_silent_poll_loop()

    assert win_ok.load_urls == [lw.AI_STUDIO_URL]
    assert ctrl_ok.result["ok"] is True
    assert ctrl_ok.result["status"] == "success"
    assert ctrl_ok.result["logged_out"] is False
    assert ctrl_ok.result["imported_count"] == 1
    assert win_ok.destroyed is True
    assert win_ok.destroyed_at is not None
    assert win_ok.destroyed_at - import_finished_at["ts"] >= 0.04

    # 2. Persistent redirect on both checks -> logged_out and keepalive marks needs_manual_login=True.
    params_lo = lw.build_login_params(
        ai_url="http://127.0.0.1:8080",
        web_password="pw",
        storage_dir=tmp_path / "p_retry_lo",
        result_file=tmp_path / "r_retry_lo.json",
        silent=True,
        pre_refresh=False,
    )
    assert lw.LoginWindowController(params_lo)._silent_flush_wait == lw.SILENT_FLUSH_WAIT_SECONDS
    params_lo["silent_load_wait"] = 0.05
    params_lo["silent_refresh_wait"] = 0.01
    params_lo["silent_flush_wait"] = 0.0

    ctrl_lo = lw.LoginWindowController(params_lo)
    win_lo = _FakeWindow(
        "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Faistudio.google.com",
        on_load_url=lambda url, w: "https://accounts.google.com/ServiceLogin?still=1",
    )
    win_lo.events.loaded += ctrl_lo._on_loaded
    ctrl_lo._window = win_lo
    ctrl_lo._loaded_event.set()
    ctrl_lo._run_silent_poll_loop()

    assert win_lo.load_urls == [lw.AI_STUDIO_URL]
    assert ctrl_lo.result["ok"] is False
    assert ctrl_lo.result["status"] == "logged_out"
    assert ctrl_lo.result["logged_out"] is True

    # Feed this logged_out result into WebViewKeepaliveManager to confirm needs_manual_login=True.
    paths = resolve_app_paths(tmp_path / "ka-lo")
    paths.ensure_user_dirs()
    _seed_webview_profile(paths)
    mgr = WebViewKeepaliveManager(
        paths,
        settings_getter=lambda: DesktopSettings(),
        ai_base_getter=lambda: "http://127.0.0.1:18080",
        web_password_getter=lambda: "pw",
        proxy_getter=lambda: None,
        status_getter=lambda: {"running": True, "ai_healthy": True},
        launch_fn=lambda *a, **kw: dict(ctrl_lo.result),
        http_client_factory=_make_mock_http_factory([], {}),
    )
    ka_res = mgr.run_once(trigger="periodic", force=False)
    assert ka_res["ok"] is False
    assert ka_res["logged_out"] is True
    assert mgr.snapshot()["needs_manual_login"] is True


# ---------------------------------------------------------------------------
# 3. WebViewKeepaliveManager behaviors
# ---------------------------------------------------------------------------


def test_keepalive_fingerprints_and_profile_detection(tmp_path):
    paths = resolve_app_paths(tmp_path / "fp")
    paths.ensure_user_dirs()
    assert has_webview_profile(paths) is False

    fp1 = compute_cookie_fingerprints(
        [
            {"name": "SID", "value": "s1"},
            {"name": "SAPISID", "value": "a1"},
            {"name": "__Secure-1PSIDTS", "value": "ts1"},
        ]
    )
    fp2 = compute_cookie_fingerprints(
        [
            {"name": "SID", "value": "s1"},
            {"name": "SAPISID", "value": "a1"},
            {"name": "__Secure-1PSIDTS", "value": "ts2"},
        ]
    )
    assert len(fp1.core) == 64
    assert len(fp1.full) == 64
    assert fp1.core == fp2.core
    assert fp1.full != fp2.full

    _seed_webview_profile(paths)
    assert has_webview_profile(paths) is True


def test_keepalive_manager_skip_triggers_cooldown_proactive_logged_out_and_backoff(tmp_path):
    paths = resolve_app_paths(tmp_path / "ka")
    paths.ensure_user_dirs()
    settings = DesktopSettings(
        webview_keepalive_enabled=True,
        webview_proactive_refresh_minutes=25,
    )
    clock = {"now": 10_000.0}
    launch_calls: list[dict[str, Any]] = []
    launch_response: dict[str, Any] = {
        "ok": True,
        "status": "success",
        "accounts": [{"id": "acc-1", "name": "A1", "email": "a1@example.com"}],
        "imported_count": 1,
    }
    server_state = {
        "accounts": [{"id": "acc-1"}],
        "rotation": {"acc-1": {"session_expired": False, "cooldown_remaining": 0}},
        "online": True,
    }

    def fake_launch(p, **kwargs):
        launch_calls.append(dict(kwargs))
        return dict(launch_response)

    def http_factory():
        return _make_mock_http_factory(
            server_state["accounts"],
            server_state["rotation"],
            online=server_state["online"],
        )()

    mgr = WebViewKeepaliveManager(
        paths,
        settings_getter=lambda: settings,
        ai_base_getter=lambda: "http://127.0.0.1:18080",
        web_password_getter=lambda: "pw",
        proxy_getter=lambda: None,
        status_getter=lambda: {"running": True, "ai_healthy": True},
        launch_fn=fake_launch,
        poll_interval=60.0,
        now_fn=lambda: clock["now"],
        http_client_factory=http_factory,
    )

    # 1. No profile/session -> auto skipped, force returns clear error.
    res_no_sess = mgr.run_once(trigger="periodic", force=False)
    assert res_no_sess["skipped"] is True
    assert res_no_sess["reason"] == "no_webview_session"
    res_force_no_sess = mgr.run_once(trigger="manual", force=True)
    assert res_force_no_sess["ok"] is False
    assert res_force_no_sess["reason"] == "no_webview_session"

    # Seed profile.
    _seed_webview_profile(paths)

    # 2. Disabled -> skipped even when proactive due.
    settings.webview_keepalive_enabled = False
    res_disabled = mgr.run_once(trigger="periodic", force=False)
    assert res_disabled["skipped"] is True
    assert res_disabled["reason"] == "disabled"
    settings.webview_keepalive_enabled = True

    # 3. Empty server pool triggers silent sync.
    server_state["accounts"] = []
    res_empty = mgr.run_once(trigger="periodic", force=False)
    assert res_empty["ok"] is True
    assert res_empty["reason"] == "server_empty"
    assert len(launch_calls) == 1
    assert launch_calls[-1]["silent"] is True
    assert launch_calls[-1]["pre_refresh"] is False
    assert (paths.user_data_dir / KEEPALIVE_STATE_FILE_NAME).is_file()

    # 4. session_expired triggers silent sync with pre_refresh=True.
    server_state["accounts"] = [{"id": "acc-1"}]
    server_state["rotation"] = {"acc-1": {"session_expired": True, "cooldown_remaining": 0}}
    clock["now"] += 120
    res_exp = mgr.run_once(trigger="periodic", force=False)
    assert res_exp["ok"] is True
    assert res_exp["reason"] == "session_expired"
    assert launch_calls[-1]["pre_refresh"] is True

    # 5. Cooldown skips 25-minute proactive refresh.
    server_state["rotation"] = {"acc-1": {"session_expired": False, "cooldown_remaining": 300}}
    clock["now"] += 26 * 60
    res_cd = mgr.run_once(trigger="periodic", force=False)
    assert res_cd["skipped"] is True
    assert res_cd["reason"] == "cooldown_deferred"
    assert len(launch_calls) == 2

    # 6. No cooldown + >= 25m -> proactive refresh triggers with pre_refresh=True.
    server_state["rotation"] = {"acc-1": {"session_expired": False, "cooldown_remaining": 0}}
    res_pro = mgr.run_once(trigger="periodic", force=False)
    assert res_pro["ok"] is True
    assert res_pro["reason"] == "proactive"
    assert launch_calls[-1]["pre_refresh"] is True
    assert len(launch_calls) == 3

    # 7. Transient failures apply exponential backoff: 5m -> 10m -> 20m -> 30m cap.
    launch_response.clear()
    launch_response.update(
        {"ok": False, "status": "error", "logged_out": False, "message": "network timeout"}
    )
    server_state["rotation"] = {"acc-1": {"session_expired": True, "cooldown_remaining": 0}}
    expected_delays = [300, 600, 1200, 1800, 1800]
    for idx, expected_delay in enumerate(expected_delays, start=1):
        res_fail = mgr.run_once(trigger="periodic", force=False)
        assert res_fail["ok"] is False
        assert res_fail["backoff_seconds"] == expected_delay
        assert mgr.snapshot()["consecutive_failures"] == idx
        # Before backoff expires -> skipped.
        clock["now"] += expected_delay - 10
        res_wait = mgr.run_once(trigger="periodic", force=False)
        assert res_wait["skipped"] is True
        assert res_wait["reason"] == "backoff"
        # Advance past backoff for next retry.
        clock["now"] += 15

    # 8. Logged-out circuit breaker: stops background retries until interactive login.
    launch_response.clear()
    launch_response.update(
        {
            "ok": False,
            "status": "logged_out",
            "logged_out": True,
            "message": "内置浏览器 Google 登录态已退出；解决方案：请重新登录",
        }
    )
    res_lo = mgr.run_once(trigger="periodic", force=False)
    assert res_lo["ok"] is False
    assert res_lo["logged_out"] is True
    assert mgr.snapshot()["needs_manual_login"] is True
    calls_before = len(launch_calls)
    clock["now"] += 3600
    res_blocked = mgr.run_once(trigger="periodic", force=False)
    assert res_blocked["skipped"] is True
    assert res_blocked["reason"] == "needs_manual_login"
    assert len(launch_calls) == calls_before

    # 9. Interactive login clears logged_out & failure counters.
    snap = mgr.record_interactive_login_success(
        [{"id": "acc-2", "name": "Fresh", "email": "fresh@example.com"}],
        imported_count=1,
    )
    assert snap["needs_manual_login"] is False
    assert snap["last_sync_ok"] is True
    assert snap["consecutive_failures"] == 0
    assert snap["has_session"] is True

    # 10. start() and stop() exit immediately without hanging.
    mgr.start()
    assert mgr.is_running is True
    t0 = time.monotonic()
    mgr.stop()
    assert time.monotonic() - t0 < 1.0
    assert mgr.is_running is False


# ---------------------------------------------------------------------------
# 4. HubServer API, foreground/background coordination & _HUB_HTML UI/JS
# ---------------------------------------------------------------------------


def test_hub_webview_keepalive_endpoints_coordination_and_html(tmp_path, monkeypatch):
    paths = resolve_app_paths(tmp_path / "hub-ka")
    paths.ensure_user_dirs()
    _seed_webview_profile(paths)
    fake = _FakeSupervisor()
    hub = HubServer(
        paths,
        fake,
        hub_token=_TOKEN,
        keepalive_poll_interval=60.0,
    )
    hub._keepalive._http_client_factory = _make_mock_http_factory(
        [{"id": "acc-1"}],
        {"acc-1": {"session_expired": False, "cooldown_remaining": 0}},
    )
    client = TestClient(hub.app, base_url=f"http://127.0.0.1:{hub.port}")
    try:
        # 1. State exposes webview_keepalive and login_window_log path.
        state = client.get("/api/desktop/state", headers=_AUTH).json()
        assert "webview_keepalive" in state
        assert state["webview_keepalive"]["enabled"] is True
        assert state["webview_keepalive"]["proactive_refresh_minutes"] == 25
        assert state["paths"]["login_window_log"] == str(
            paths.logs_dir / "login-window.log"
        )

        # 2. POST /api/desktop/webview-keepalive/config persists & normalizes settings.
        r_cfg = client.post(
            "/api/desktop/webview-keepalive/config",
            headers=_AUTH,
            json={
                "webview_keepalive_enabled": False,
                "webview_proactive_refresh_minutes": 5,
            },
        )
        assert r_cfg.status_code == 200
        body_cfg = r_cfg.json()
        assert body_cfg["ok"] is True
        assert body_cfg["webview_keepalive"]["enabled"] is False
        assert body_cfg["webview_keepalive"]["proactive_refresh_minutes"] == 10
        persisted = config_init.load_desktop_settings(paths)
        assert persisted.webview_keepalive_enabled is False
        assert persisted.webview_proactive_refresh_minutes == 10

        # 3. POST /api/desktop/webview-keepalive/sync invokes silent pre_refresh launch.
        sync_calls: list[dict[str, Any]] = []

        def fake_launch(p, **kwargs):
            sync_calls.append(dict(kwargs))
            return {
                "ok": True,
                "status": "success",
                "message": "后台同步成功，已刷新 1 个 Google 账号",
                "accounts": [{"id": "acc-1", "name": "Google Account 1"}],
                "imported_count": 1,
            }

        monkeypatch.setattr(hub_server, "launch_login_window", fake_launch)
        r_sync = client.post("/api/desktop/webview-keepalive/sync", headers=_AUTH)
        assert r_sync.status_code == 200
        sync_body = r_sync.json()
        assert sync_body["ok"] is True
        assert sync_body["imported_count"] == 1
        assert sync_calls[-1]["silent"] is True
        assert sync_calls[-1]["pre_refresh"] is True

        # 4. trigger_webview_login cancels active keepalive run & clears logged_out on success.
        cancelled_flag = {"called": False}
        orig_cancel = hub._keepalive.cancel_active_run

        def spy_cancel():
            cancelled_flag["called"] = True
            return orig_cancel()

        monkeypatch.setattr(hub._keepalive, "cancel_active_run", spy_cancel)
        hub._keepalive._state["needs_manual_login"] = True

        r_login = client.post("/api/desktop/login/webview", headers=_AUTH, json={})
        assert r_login.status_code == 200
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not client.get("/api/desktop/login/status", headers=_AUTH).json()["running"]:
                break
            time.sleep(0.05)
        assert cancelled_flag["called"] is True
        assert hub._keepalive.snapshot()["needs_manual_login"] is False

        # 5. _HUB_HTML contains keepalive UI controls, compat note, and valid JS syntax.
        html = client.get("/").text
        for snippet in (
            "内置浏览器自动保活同步",
            'id="keepalive-enabled"',
            'id="keepalive-minutes"',
            'min="10" max="720" value="25"',
            'id="btn-keepalive-save"',
            'id="btn-keepalive-sync"',
            "立即后台重拉 Cookie",
            "/api/desktop/webview-keepalive/config",
            "/api/desktop/webview-keepalive/sync",
            "renderWebviewKeepalive",
            "saveKeepaliveConfig",
            "syncKeepaliveNow",
            "独立 Edge / 浏览器扩展同步",
        ):
            assert snippet in html

        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        assert scripts
        node_exe = shutil.which("node")
        if node_exe:
            for idx, script_body in enumerate(scripts):
                js_file = tmp_path / f"hub_script_{idx}.js"
                js_file.write_text(script_body, encoding="utf-8")
                proc = subprocess.run(
                    [node_exe, "--check", str(js_file)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                assert proc.returncode == 0, proc.stderr
    finally:
        with contextlib.suppress(Exception):
            client.close()
        with contextlib.suppress(Exception):
            hub.stop()
