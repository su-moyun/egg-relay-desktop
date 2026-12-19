"""Unit tests for app.py flow control (start URL, auto-login, exit, tray)."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import pytest

from egg_relay_desktop import app as app_module
from egg_relay_desktop.config_init import DesktopSettings
from egg_relay_desktop.paths import resolve_app_paths
from egg_relay_desktop.secrets_mgr import SecretsBundle
from egg_relay_desktop.tray import TrayController


class _FakeSupervisor:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.settings = DesktopSettings(
            proxy_mode="direct", wizard_completed=False, start_page="hub"
        )
        self.secrets = SecretsBundle(
            web_password="web-pw",
            admin_password="admin-pw",
            upstream_api_key="sk-aistudio-test",
            admin_secret="a" * 64,
            admin_portal_token="b" * 16,
        )
        self.ai_base_url = "http://127.0.0.1:8080"
        self.gateway_base_url = "http://127.0.0.1:3001"
        self.accounts: list[dict[str, Any]] = []
        self.quick_url = ""

    def start(self) -> None:
        self.events.append("supervisor.start")

    def stop_all(self) -> None:
        self.events.append("supervisor.stop_all")

    def list_google_accounts(self):
        return list(self.accounts)

    def get_quick_tunnel_url(self):
        return self.quick_url

    def stop_quick_tunnel(self):
        self.quick_url = ""
        return {"success": True}

    def rotate_quick_tunnel(self):
        self.quick_url = "https://quick.trycloudflare.com"
        return {"success": True, "url": self.quick_url}


class _FakeHub:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.base_url = "http://127.0.0.1:5599"
        self.started = False
        self.stopped = False
        self.triggered: list[str] = []

    def start(self) -> None:
        self.started = True
        self.events.append("hub.start")

    def stop(self) -> None:
        self.stopped = True
        self.events.append("hub.stop")

    def trigger_webview_login(self):
        self.triggered.append("webview")
        return {"ok": True, "message": "started"}

    def trigger_edge_login(self):
        self.triggered.append("edge")
        return {"ok": True, "message": "started"}


class _FakeTray:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.running = True
        self.started = False
        self.stopped = False
        self.tunnel_active = False
        self.notifications: list[str] = []

    def start(self) -> bool:
        self.started = True
        return True

    def stop(self) -> None:
        self.stopped = True
        self.events.append("tray.stop")

    def set_tunnel_active(self, active: bool) -> None:
        self.tunnel_active = bool(active)

    def notify(self, message: str, title: str = "Egg Relay") -> None:
        self.notifications.append(message)


class _FakeWindow:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.hidden = False
        self.destroyed = False
        self.shown = False
        self.loaded_urls: list[str] = []
        self.scripts: list[str] = []

    def show(self) -> None:
        self.shown = True
        self.events.append("window.show")

    def load_url(self, url: str) -> None:
        self.loaded_urls.append(url)
        self.events.append(f"window.load_url:{url}")

    def hide(self) -> None:
        self.hidden = True
        self.events.append("window.hide")

    def destroy(self) -> None:
        self.destroyed = True
        self.events.append("window.destroy")

    def evaluate_js(self, script: str):
        self.scripts.append(script)
        return "ok"


def _make_app(tmp_path):
    paths = resolve_app_paths(tmp_path / "app-data")
    events: list[str] = []
    secrets = SecretsBundle(
        web_password="web-pw",
        admin_password="admin-pw",
        upstream_api_key="sk-aistudio-test",
        admin_secret="a" * 64,
        admin_portal_token="b" * 16,
    )
    supervisor = _FakeSupervisor(events)
    hub = _FakeHub(events)
    tray = _FakeTray(events)
    app = app_module.EggRelayApp(
        paths,
        settings=supervisor.settings,
        secrets=secrets,
        supervisor=supervisor,
        hub=hub,
        tray=tray,
    )
    return app, supervisor, hub, tray, events


def test_app_resolve_start_url_follows_wizard_and_accounts(tmp_path):
    app, supervisor, hub, tray, events = _make_app(tmp_path)
    # First run / wizard incomplete -> hub.
    assert app.resolve_start_url() == f"{hub.base_url}/"

    supervisor.settings.wizard_completed = True
    # No imported accounts yet -> hub.
    assert app.resolve_start_url() == f"{hub.base_url}/"

    supervisor.accounts.append({"id": "acc-1", "name": "Google Account"})
    supervisor.settings.start_page = "hub"
    assert app.resolve_start_url() == f"{hub.base_url}/"

    supervisor.settings.start_page = "admin"
    assert app.resolve_start_url() == "http://127.0.0.1:3001/admin"

    supervisor.gateway_base_url = ""
    assert app.resolve_start_url() == f"{hub.base_url}/"


def test_app_auto_login_only_on_gateway_login_with_loop_guard(tmp_path):
    app, supervisor, hub, tray, events = _make_app(tmp_path)
    window = _FakeWindow(events)
    app._window = window

    assert app._maybe_auto_login("http://127.0.0.1:3001/login", window) is True
    assert len(window.scripts) == 1
    script = window.scripts[0]
    assert "/__gateway/login" in script
    assert "admin-pw" in script
    assert "location.replace('/admin')" in script

    assert app._maybe_auto_login("https://evil.example/login", window) is False
    assert app._maybe_auto_login("http://127.0.0.1:9999/login", window) is False
    assert len(window.scripts) == 1

    # Loop guard: max 3 attempts for the same login page.
    assert app._maybe_auto_login("http://127.0.0.1:3001/login", window) is True
    assert app._maybe_auto_login("http://127.0.0.1:3001/login", window) is True
    assert app._maybe_auto_login("http://127.0.0.1:3001/login", window) is False
    assert len(window.scripts) == 3

    # Reaching /admin resets the counter for a future logout/login cycle.
    assert app._maybe_auto_login("http://127.0.0.1:3001/admin", window) is False
    assert app._maybe_auto_login("http://127.0.0.1:3001/login", window) is True
    assert len(window.scripts) == 4


def test_app_admin_url_matches_admin_root_and_subpaths(tmp_path):
    app, supervisor, hub, tray, events = _make_app(tmp_path)
    supervisor.gateway_base_url = "http://127.0.0.1:3001"

    assert app._is_gateway_admin_url("http://127.0.0.1:3001/admin") is True
    assert app._is_gateway_admin_url("http://127.0.0.1:3001/admin/") is True
    assert app._is_gateway_admin_url("http://127.0.0.1:3001/admin/settings") is True
    assert app._is_gateway_admin_url("http://127.0.0.1:3001/login") is False
    assert app._is_gateway_admin_url("http://127.0.0.1:3001/admin2") is False
    assert app._is_gateway_admin_url("https://127.0.0.1:3001/admin") is False
    assert app._is_gateway_admin_url("http://127.0.0.1:9999/admin") is False
    assert app._is_gateway_admin_url("https://evil.example/admin") is False


def test_app_closing_minimizes_to_tray_and_request_exit_order(tmp_path):
    app, supervisor, hub, tray, events = _make_app(tmp_path)
    window = _FakeWindow(events)
    app._window = window
    supervisor.settings.minimize_to_tray = True
    tray.running = True

    # Close button -> cancel close and hide to tray.
    assert app._on_closing() is False
    assert window.hidden is True
    assert window.destroyed is False
    assert app.exiting is False
    assert tray.notifications

    # When minimize_to_tray is disabled, close is allowed (real exit).
    supervisor.settings.minimize_to_tray = False
    assert app._on_closing() is True
    assert app.exiting is True

    # Reset for explicit tray exit ordering test.
    events.clear()
    app._exiting = False
    app._shutdown_done = False
    app._exit_in_progress = False
    window.hidden = False
    window.destroyed = False
    app.request_exit()
    assert events == [
        "tray.stop",
        "window.destroy",
        "hub.stop",
        "supervisor.stop_all",
    ]
    assert tray.stopped and hub.stopped and window.destroyed
    # Idempotent: second call does nothing.
    events.clear()
    app.request_exit()
    assert events == []
    app.shutdown()
    assert events == []


def test_tray_menu_labels_and_callback_dispatch(tmp_path, monkeypatch):
    actions: list[str] = []
    tray = TrayController(
        resolve_app_paths(tmp_path / "tray-data"),
        on_open_hub=lambda: actions.append("hub"),
        on_open_admin=lambda: actions.append("admin"),
        on_login_webview=lambda: actions.append("webview"),
        on_login_edge=lambda: actions.append("edge"),
        on_toggle_tunnel=lambda: actions.append("tunnel"),
        on_open_data_folder=lambda: actions.append("folder"),
        on_exit=lambda: actions.append("exit"),
    )
    assert tray.tunnel_active is False
    assert tray._tunnel_label() == "开启公网隧道"
    tray.set_tunnel_active(True)
    assert tray._tunnel_label() == "停止公网隧道"

    image = tray._load_image()
    assert getattr(image, "size", (0, 0)) == (256, 256) or image.size[0] > 0

    try:
        menu = tray.build_menu()
    except Exception as exc:
        if not sys.platform.startswith("linux") or os.environ.get("DISPLAY"):
            raise
        if "Display" not in type(exc).__name__ and "display" not in str(exc).lower():
            raise
        import types

        class _StubMenuItem:
            def __init__(self, text, action=None, default=False):
                self.text = text
                self._action = action
                self.default = default

            def __call__(self, icon=None):
                if callable(self._action):
                    self._action(icon, self)

        class _StubMenu:
            SEPARATOR = object()

            def __init__(self, *items):
                self.items = items

        monkeypatch.setitem(
            sys.modules,
            "pystray",
            types.SimpleNamespace(Menu=_StubMenu, MenuItem=_StubMenuItem),
        )
        menu = tray.build_menu()
    items = list(menu.items)
    texts: list[str] = []
    for item in items:
        if item is menu.SEPARATOR:
            continue
        text = item.text
        if callable(text):
            text = text(item)
        texts.append(str(text))
    for expected in (
        "打开快捷助手主页",
        "打开统一 Web 控制台 (/admin)",
        "添加 Google 账号（内嵌登录）",
        "添加 Google 账号（Edge 自动导入）",
        "停止公网隧道",
        "打开数据与日志目录",
        "彻底退出 Egg Relay",
    ):
        assert expected in texts, expected

    # Menu action dispatch invokes the injected callback safely.
    hub_item = next(
        item
        for item in items
        if item is not menu.SEPARATOR and item.text == "打开快捷助手主页"
    )
    hub_item(None)
    assert actions == ["hub"]
    assert tray.running is False  # never started in this unit test


def test_app_single_instance_wakes_existing_without_starting_tray(tmp_path):
    class _BusyGuard:
        def __init__(self) -> None:
            self.notified = 0
            self.released = 0

        def acquire(self) -> bool:
            return False

        def notify_existing_instance(self) -> bool:
            self.notified += 1
            return True

        def publish_hub(self, *_args) -> None:
            raise AssertionError("duplicate instance must not publish hub")

        def release(self) -> None:
            self.released += 1

    paths = resolve_app_paths(tmp_path / "dup-app")
    events: list[str] = []
    secrets = SecretsBundle(
        web_password="web-pw",
        admin_password="admin-pw",
        upstream_api_key="sk-aistudio-test",
        admin_secret="a" * 64,
        admin_portal_token="b" * 16,
    )
    supervisor = _FakeSupervisor(events)
    hub = _FakeHub(events)
    tray = _FakeTray(events)
    guard = _BusyGuard()
    app = app_module.EggRelayApp(
        paths,
        settings=supervisor.settings,
        secrets=secrets,
        supervisor=supervisor,
        hub=hub,
        tray=tray,
        single_instance=guard,
    )

    import logging

    pkg_logger = logging.getLogger("egg_relay_desktop")
    prev_level = pkg_logger.level
    prev_handlers = list(pkg_logger.handlers)
    try:
        assert app.run() == 0
    finally:
        for handler in list(pkg_logger.handlers):
            if handler not in prev_handlers:
                pkg_logger.removeHandler(handler)
                handler.close()
        pkg_logger.setLevel(prev_level)
    assert guard.notified == 1
    assert guard.released == 0
    assert tray.started is False
    assert hub.started is False
    assert events == []


def test_app_concurrent_request_exit_and_shutdown_only_stops_once(tmp_path):
    import threading
    import time

    app, supervisor, hub, tray, events = _make_app(tmp_path)

    orig_stop_all = supervisor.stop_all
    entered_stop = threading.Event()
    allow_finish = threading.Event()

    def slow_stop_all() -> None:
        entered_stop.set()
        allow_finish.wait(timeout=2.0)
        orig_stop_all()

    supervisor.stop_all = slow_stop_all  # type: ignore[method-assign]

    t1 = threading.Thread(target=app.request_exit, daemon=True)
    t1.start()
    assert entered_stop.wait(timeout=1.5) is True

    t2 = threading.Thread(target=app.shutdown, daemon=True)
    t2.start()
    time.sleep(0.1)
    # shutdown() must wait for request_exit() instead of calling stop_all() twice.
    assert events.count("supervisor.stop_all") == 0

    allow_finish.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert events.count("supervisor.stop_all") == 1
    assert events.count("hub.stop") == 1
    assert events.count("tray.stop") == 1


def test_app_build_menu_exposes_top_level_quick_switch_actions(tmp_path, monkeypatch):
    import types

    app, supervisor, hub, tray, events = _make_app(tmp_path)
    window = _FakeWindow(events)
    app._window = window

    class _StubMenu:
        def __init__(self, title: str, items: list[Any]) -> None:
            self.title = title
            self.items = items

    class _StubMenuAction:
        def __init__(self, title: str, function: Any) -> None:
            self.title = title
            self.function = function

    class _StubMenuSeparator:
        pass

    fake_webview = types.SimpleNamespace(
        menu=types.SimpleNamespace(
            Menu=_StubMenu,
            MenuAction=_StubMenuAction,
            MenuSeparator=_StubMenuSeparator,
        )
    )
    monkeypatch.setattr(sys, "platform", "win32")
    menus = app.build_menu(fake_webview)

    assert len(menus) == 3
    assert isinstance(menus[0], _StubMenu)
    assert isinstance(menus[1], _StubMenuAction)
    assert isinstance(menus[2], _StubMenuAction)
    assert menus[1].title == "← 快捷助手"
    assert menus[2].title == "Web 控制台"

    menus[2].function()
    menus[1].function()
    assert window.loaded_urls == [
        "http://127.0.0.1:3001/admin",
        f"{hub.base_url}/",
    ]


def test_app_inject_admin_back_button_targets_gateway_admin_only(tmp_path):
    app, supervisor, hub, tray, events = _make_app(tmp_path)
    window = _FakeWindow(events)
    app._window = window

    assert app._inject_admin_back_button(f"{hub.base_url}/", window) is False
    assert app._inject_admin_back_button("http://127.0.0.1:3001/login", window) is False
    assert app._inject_admin_back_button("https://evil.example/admin", window) is False
    assert window.scripts == []

    assert app._inject_admin_back_button("http://127.0.0.1:3001/admin", window) is True
    assert len(window.scripts) == 1
    script = window.scripts[0]
    assert "egg-desktop-back-hub-btn" in script
    assert f"{hub.base_url}/" in script
    assert "window.location.assign" in script


def test_app_syncs_appearance_both_ways_with_admin(tmp_path):
    app, supervisor, hub, tray, events = _make_app(tmp_path)
    saved_calls: list[tuple[Any, str]] = []

    def fake_save_appearance(raw, *, source="hub"):
        saved_calls.append((raw, source))
        supervisor.settings.appearance = (
            json.loads(raw) if isinstance(raw, str) else dict(raw)
        )
        return {"ok": True, "appearance": supervisor.settings.appearance}

    hub._current_settings = lambda: supervisor.settings  # type: ignore[attr-defined]
    hub.save_appearance = fake_save_appearance  # type: ignore[attr-defined]

    class _SyncWindow(_FakeWindow):
        def __init__(self, current_url: str, eval_result: Any = "") -> None:
            super().__init__(events)
            self.current_url = current_url
            self.eval_result = eval_result

        def get_current_url(self) -> str:
            return self.current_url

        def evaluate_js(self, script: str):
            self.scripts.append(script)
            return self.eval_result

    # 1. Leaving /admin via open_hub reads localStorage and persists to Hub.
    win_admin = _SyncWindow(
        "http://127.0.0.1:3001/admin",
        '{"mode":"dark","brandColor":"#2563eb"}',
    )
    app._window = win_admin
    app.open_hub()
    assert any("egg_admin_appearance_v1" in s for s in win_admin.scripts)
    assert supervisor.settings.appearance["mode"] == "dark"
    assert win_admin.loaded_urls[-1] == f"{hub.base_url}/"

    # 2. Switching to /admin when Hub changed theme pushes pending_admin_sync.
    supervisor.settings.appearance = {"mode": "light", "pending_admin_sync": True}
    win_sync = _SyncWindow(
        "http://127.0.0.1:3001/admin",
        'applied:{"mode":"light"}',
    )
    app._window = win_sync
    assert app._sync_admin_appearance("http://127.0.0.1:3001/admin", win_sync) is True
    assert "var pending=true;" in win_sync.scripts[-1]
    assert saved_calls[-1] == ('{"mode":"light"}', "admin")

    # 3. js_api.open_hub persists admin JSON and navigates without re-reading window.
    bridge = app._build_js_api()
    win_admin.scripts.clear()
    bridge.open_hub('{"mode":"dark","bgMode":"solid","bgColor":"#0f172a"}')
    assert supervisor.settings.appearance["mode"] == "dark"
    assert win_admin.scripts == []
    assert win_admin.loaded_urls[-1] == f"{hub.base_url}/"
