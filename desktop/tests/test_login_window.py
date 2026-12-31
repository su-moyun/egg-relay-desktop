"""Tests for multi-account embedded login window behavior and error compatibility."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from egg_relay_desktop import error_messages
from egg_relay_desktop import login_window as lw


class _FakeWindow:
    def __init__(self, url: str = "https://aistudio.google.com/prompts/new_chat") -> None:
        self.url = url
        self.loaded_urls: list[str] = []
        self.js_calls: list[str] = []
        self.destroyed = False

    def get_current_url(self) -> str:
        return self.url

    def load_url(self, url: str) -> None:
        self.loaded_urls.append(url)
        self.url = url

    def evaluate_js(self, script: str) -> None:
        self.js_calls.append(script)

    def destroy(self) -> None:
        self.destroyed = True


class _FakeWindowNoLoadUrl:
    def __init__(self, url: str = "https://aistudio.google.com/") -> None:
        self.url = url
        self.js_calls: list[str] = []
        self.destroyed = False

    def get_current_url(self) -> str:
        return self.url

    def evaluate_js(self, script: str) -> None:
        self.js_calls.append(script)

    def destroy(self) -> None:
        self.destroyed = True


def _sample_cookies() -> list[dict[str, Any]]:
    return [
        {"name": "SID", "value": "sid-token-1", "domain": ".google.com", "path": "/"},
        {
            "name": "SAPISID",
            "value": "sapisid-token-1",
            "domain": ".google.com",
            "path": "/",
        },
        {
            "name": "__Secure-1PSID",
            "value": "psid-token-1",
            "domain": ".google.com",
            "path": "/",
        },
        {
            "name": "__Secure-1PAPISID",
            "value": "papisid-token-1",
            "domain": ".google.com",
            "path": "/",
        },
    ]


def _make_params(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    params = lw.build_login_params(
        ai_url="http://127.0.0.1:18080",
        web_password="secret-password",
        storage_dir=tmp_path / "profile",
        result_file=tmp_path / "result.json",
        timeout=30.0,
    )
    params["poll_interval"] = 0.02
    params.update(overrides)
    return params


def test_build_login_params_defaults_auto_import_false(tmp_path: Path) -> None:
    params = lw.build_login_params(
        ai_url="http://127.0.0.1:18080",
        web_password="pw",
        storage_dir=tmp_path / "profile",
        result_file=tmp_path / "result.json",
    )
    assert params["auto_import"] is False
    assert lw.LOGIN_WINDOW_TITLE == "登录 Google AI Studio（支持多账号） - Egg Relay"
    assert lw.ADD_SESSION_URL == (
        "https://accounts.google.com/AddSession?continue=https://aistudio.google.com/"
    )

    params_auto = lw.build_login_params(
        ai_url="http://127.0.0.1:18080",
        web_password="pw",
        storage_dir=tmp_path / "profile",
        result_file=tmp_path / "result.json",
        auto_import=True,
    )
    assert params_auto["auto_import"] is True


def test_poll_loop_default_auto_import_false_stays_waiting(
    tmp_path: Path, monkeypatch
) -> None:
    ctrl = lw.LoginWindowController(_make_params(tmp_path))
    win = _FakeWindow("https://aistudio.google.com/prompts/new_chat")
    ctrl._window = win

    import_calls: list[Any] = []
    monkeypatch.setattr(ctrl, "collect_cookies", _sample_cookies)
    monkeypatch.setattr(
        ctrl,
        "_do_import",
        lambda cookies: (import_calls.append(cookies) or True),
    )

    t = threading.Thread(target=ctrl._poll_loop, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not ctrl.banner_state()["ready"]:
            time.sleep(0.01)
        # Wait a few extra poll cycles to confirm it stays waiting and never auto-closes.
        time.sleep(0.1)

        state = ctrl.banner_state()
        assert state["ready"] is True
        assert state["auto_import"] is False
        assert state["cookie_count"] == len(_sample_cookies())
        assert "+ 添加其他账号" in state["status_text"]
        assert "提取全部账号并完成" in state["status_text"]
        assert import_calls == []
        assert win.destroyed is False
        assert ctrl.result["status"] == "waiting"
        assert t.is_alive() is True
    finally:
        ctrl.request_stop()
        t.join(timeout=2.0)


def test_request_add_account_disables_auto_import_clears_fingerprint_and_navigates(
    tmp_path: Path,
) -> None:
    ctrl = lw.LoginWindowController(_make_params(tmp_path, auto_import=True))
    win = _FakeWindow("https://aistudio.google.com/prompts/new_chat")
    ctrl._window = win
    ctrl._last_attempt_fingerprint = "old-fp"
    ctrl._last_attempt_at = 12345.0

    state = ctrl.request_add_account()

    assert ctrl._auto_import_enabled is False
    assert state["auto_import"] is False
    assert state["add_session_url"] == lw.ADD_SESSION_URL
    assert ctrl._last_attempt_fingerprint == ""
    assert ctrl._last_attempt_at == 0.0
    assert win.loaded_urls == [lw.ADD_SESSION_URL]
    assert any("__eggUpdateLoginBar" in js for js in win.js_calls)

    # Fallback to evaluate_js when window has no load_url method.
    ctrl_fb = lw.LoginWindowController(_make_params(tmp_path, auto_import=True))
    win_fb = _FakeWindowNoLoadUrl("https://aistudio.google.com/")
    ctrl_fb._window = win_fb
    ctrl_fb.request_add_account()
    assert any(
        "window.location.href" in js and "AddSession" in js for js in win_fb.js_calls
    )


def test_request_manual_sync_imports_multiple_accounts_and_closes_window(
    tmp_path: Path, monkeypatch
) -> None:
    ctrl = lw.LoginWindowController(_make_params(tmp_path))
    win = _FakeWindow("https://aistudio.google.com/prompts/new_chat")
    ctrl._window = win

    imported_accounts = [
        {"id": "acc-1", "name": "Google Account 1"},
        {"id": "acc-2", "name": "Google Account 2"},
    ]
    monkeypatch.setattr(ctrl, "collect_cookies", _sample_cookies)
    monkeypatch.setattr(
        lw,
        "import_cookies_to_aistudio",
        lambda ai_url, pw, cookies, prefix: imported_accounts,
    )

    t = threading.Thread(target=ctrl._poll_loop, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not ctrl.banner_state()["ready"]:
            time.sleep(0.01)
        assert win.destroyed is False

        ctrl.request_manual_sync()
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert win.destroyed is True
        res = ctrl.result
        assert res["ok"] is True
        assert res["status"] == "success"
        assert res["imported_count"] == 2
        assert res["accounts"] == imported_accounts
    finally:
        ctrl.request_stop()
        t.join(timeout=1.0)


def test_set_auto_import_true_imports_and_closes_window(
    tmp_path: Path, monkeypatch
) -> None:
    ctrl = lw.LoginWindowController(_make_params(tmp_path))
    win = _FakeWindow("https://aistudio.google.com/prompts/new_chat")
    ctrl._window = win

    imported_accounts = [{"id": "acc-auto", "name": "Google Account Auto"}]
    monkeypatch.setattr(ctrl, "collect_cookies", _sample_cookies)
    monkeypatch.setattr(
        lw,
        "import_cookies_to_aistudio",
        lambda ai_url, pw, cookies, prefix: imported_accounts,
    )

    t = threading.Thread(target=ctrl._poll_loop, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not ctrl.banner_state()["ready"]:
            time.sleep(0.01)
        assert win.destroyed is False

        updated = ctrl.set_auto_import(True)
        assert updated["auto_import"] is True

        t.join(timeout=2.0)
        assert not t.is_alive()
        assert win.destroyed is True
        assert ctrl.result["ok"] is True
        assert ctrl.result["imported_count"] == 1
    finally:
        ctrl.request_stop()
        t.join(timeout=1.0)


def test_inject_login_banner_contains_multi_account_controls_and_add_session(
    tmp_path: Path,
) -> None:
    ctrl = lw.LoginWindowController(_make_params(tmp_path))
    win = _FakeWindow("https://aistudio.google.com/prompts/new_chat")
    ctrl._window = win

    ctrl._inject_login_banner()

    assert len(win.js_calls) == 1
    js = win.js_calls[0]
    assert "egg-relay-login-bar" in js
    assert "window.__eggUpdateLoginBar" in js
    assert "+ 添加其他账号" in js
    assert "提取全部账号" in js
    assert "自动提取关窗" in js
    assert "AddSession" in js

    # _on_loaded injects banner and pushes state refresh immediately.
    win.js_calls.clear()
    ctrl._on_loaded()
    assert len(win.js_calls) == 2
    assert "window.__eggUpdateLoginBar" in win.js_calls[1]


def test_error_messages_and_stale_probe_preserve_detailed_reason() -> None:
    detailed = "未探测到有效已登录 Google 账号（HTTP 401 Unauthorized / 代理超时 10s）"
    humanized = error_messages.humanize_error(detailed, category="login")
    assert "未探测到有效已登录 Google 账号" in humanized
    assert "解决方案：" in humanized
    assert "HTTP 401 Unauthorized" in humanized
    assert "代理超时 10s" in humanized
    assert lw._is_stale_probe_error(detailed) is True

    # Relaxed substring matching also covers variants without "Google 账号".
    short_variant = "未探测到有效已登录账号（HTTP 401 / 代理连接超时）"
    humanized_short = error_messages.humanize_error(short_variant, category="login")
    assert "未探测到有效已登录 Google 账号" in humanized_short
    assert "HTTP 401" in humanized_short
    assert "代理连接超时" in humanized_short
    assert lw._is_stale_probe_error(short_variant) is True
