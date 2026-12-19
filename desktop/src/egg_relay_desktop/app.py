"""Egg Relay desktop main application.

Wires together :class:`AppPaths`, secrets, settings, :class:`RelaySupervisor`,
:class:`HubServer` and :class:`TrayController`, then shows the main pywebview
window (WebView2 on Windows) with a native menu bar.

Key behaviours:
    * First run or no imported account -> open the Hub wizard page.
    * Wizard completed + ``start_page == "admin"`` -> open gateway ``/admin``.
    * Landing on ``<gateway_base_url>/login`` auto-submits the locally stored
      admin password to ``/__gateway/login`` via same-origin fetch (bounded by
      an anti-loop attempt counter) so the gateway security boundary is kept.
    * Closing the window hides to tray when ``minimize_to_tray`` is enabled and
      the tray is running; explicit exit stops tray/hub/workers cleanly.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from .config_init import DesktopSettings, load_desktop_settings
from .constants import APP_NAME, APP_VERSION
from .hub_server import HubServer, open_folder_path
from .login_window import DEFAULT_LOGIN_TIMEOUT
from .paths import AppPaths, resolve_app_paths
from .secrets_mgr import SecretsBundle, ensure_secrets
from .single_instance import SingleInstanceGuard
from .supervisor import RelaySupervisor
from .tray import TrayController

_LOGGER = logging.getLogger(__name__)

_MAX_AUTO_LOGIN_ATTEMPTS = 3


def _configure_logging(paths: AppPaths) -> None:
    """Route desktop logs to ``<user_data>/logs/desktop.log`` (idempotent)."""
    try:
        paths.logs_dir.mkdir(parents=True, exist_ok=True)
        target = (paths.logs_dir / "desktop.log").resolve()
        package_logger = logging.getLogger("egg_relay_desktop")
        if package_logger.level == logging.NOTSET:
            package_logger.setLevel(logging.INFO)
        for handler in package_logger.handlers:
            if isinstance(handler, logging.FileHandler):
                with contextlib.suppress(Exception):
                    if Path(handler.baseFilename).resolve() == target:
                        return
        handler = logging.FileHandler(target, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        package_logger.addHandler(handler)
    except OSError:
        return


class EggRelayApp:
    """Owns the desktop shell lifecycle."""

    def __init__(
        self,
        paths: AppPaths | None = None,
        *,
        settings: DesktopSettings | None = None,
        secrets: SecretsBundle | None = None,
        supervisor: RelaySupervisor | None = None,
        hub: HubServer | None = None,
        tray: TrayController | None = None,
        single_instance: SingleInstanceGuard | Any | None = None,
    ) -> None:
        self.paths = paths or resolve_app_paths()
        self.paths.ensure_user_dirs()
        self.secrets = secrets or ensure_secrets(self.paths)
        self.settings = settings or load_desktop_settings(self.paths)
        self.supervisor = supervisor or RelaySupervisor(
            self.paths, settings=self.settings, secrets=self.secrets
        )
        self.hub = hub or HubServer(
            self.paths,
            self.supervisor,
            settings=self.settings,
            on_login_complete=self._on_login_complete,
            on_open_admin=self._on_open_admin_request,
            on_activate=self.activate_window,
            on_request_exit=self.request_exit,
        )
        self._single_instance = (
            single_instance
            if single_instance is not None
            else SingleInstanceGuard(self.paths)
        )
        self.tray = tray or TrayController(
            self.paths,
            on_open_hub=self.open_hub,
            on_open_admin=self.open_admin,
            on_login_webview=self.trigger_login_webview,
            on_login_edge=self.trigger_login_edge,
            on_toggle_tunnel=self.toggle_tunnel,
            on_open_data_folder=self.open_data_folder,
            on_exit=self.request_exit,
        )

        self._window: Any = None
        self._lock = threading.RLock()
        self._exiting = False
        self._exit_in_progress = False
        self._shutdown_done = False
        self._startup_error = ""
        self._auto_login_attempts = 0
        self._menu_via_start: list[Any] | None = None
        self._last_url = ""

    # ------------------------------------------------------------------ properties

    @property
    def window(self) -> Any:
        return self._window

    @property
    def exiting(self) -> bool:
        return self._exiting

    @property
    def startup_error(self) -> str:
        return self._startup_error

    # ------------------------------------------------------------------ startup

    def bootstrap(self) -> None:
        """Start the two backend workers, the Hub server and tray state."""
        starter = getattr(self.supervisor, "start", None)
        if callable(starter):
            try:
                starter()
            except Exception as exc:  # noqa: BLE001 - keep hub usable for diagnostics
                self._startup_error = str(exc)
                _LOGGER.warning("后台服务启动失败: %s", exc)
        self.hub.start()
        self._sync_tray_tunnel()

    def _sync_tray_tunnel(self) -> None:
        url = ""
        getter = getattr(self.supervisor, "get_quick_tunnel_url", None)
        if callable(getter):
            with contextlib.suppress(Exception):
                url = str(getter() or "")
        with contextlib.suppress(Exception):
            self.tray.set_tunnel_active(bool(url))

    def _has_accounts(self) -> bool:
        lister = getattr(self.supervisor, "list_google_accounts", None)
        if not callable(lister):
            return False
        try:
            accounts = lister()
        except Exception:  # noqa: BLE001
            return False
        return bool(accounts)

    def resolve_start_url(self) -> str:
        """Decide the initial page: Hub wizard or gateway ``/admin``."""
        hub_url = f"{self.hub.base_url}/"
        if not self.settings.wizard_completed or not self._has_accounts():
            return hub_url
        if self.settings.start_page == "admin":
            gateway = str(getattr(self.supervisor, "gateway_base_url", "") or "")
            if gateway:
                return f"{gateway}/admin"
        return hub_url

    def _icon_path(self) -> Path | None:
        for candidate in (self.paths.icon_ico, self.paths.icon_png):
            if candidate is not None:
                try:
                    if candidate.is_file():
                        return candidate
                except OSError:
                    continue
        return None

    def build_menu(self, webview_module: Any) -> list[Any]:
        """Build the native top menu bar using ``webview.menu.Menu``."""
        menu_mod = getattr(webview_module, "menu", None)
        if menu_mod is None:
            return []
        menu_cls = getattr(menu_mod, "Menu", None)
        action_cls = getattr(menu_mod, "MenuAction", None) or getattr(
            menu_mod, "MenuItem", None
        )
        separator_cls = getattr(menu_mod, "MenuSeparator", None)
        if menu_cls is None or action_cls is None:
            return []
        items: list[Any] = [
            action_cls("快捷主页", self.open_hub),
            action_cls("Web 控制台 (/admin)", self.open_admin),
        ]
        if separator_cls is not None:
            items.append(separator_cls())
        items.extend(
            [
                action_cls(
                    "添加 Google 账号（内嵌登录）", self.trigger_login_webview
                ),
                action_cls(
                    "添加 Google 账号（Edge 自动导入）", self.trigger_login_edge
                ),
            ]
        )
        if separator_cls is not None:
            items.append(separator_cls())
        items.append(action_cls("打开数据目录", self.open_data_folder))
        if separator_cls is not None:
            items.append(separator_cls())
        items.append(action_cls("退出软件", self.request_exit))
        return [menu_cls(APP_NAME, items)]

    def _create_window(self, webview_module: Any) -> Any:
        start_url = self.resolve_start_url()
        menu = self.build_menu(webview_module)
        common: dict[str, Any] = {
            "title": APP_NAME,
            "url": start_url,
            "width": 1200,
            "height": 840,
            "min_size": (940, 640),
            "resizable": True,
            "background_color": "#f2f5fb",
            "text_select": True,
        }
        try:
            return webview_module.create_window(menu=menu, **common)
        except TypeError:
            self._menu_via_start = menu
            return webview_module.create_window(**common)

    def _bind_window_events(self, window: Any) -> None:
        events = getattr(window, "events", None)
        if events is None:
            return
        loaded = getattr(events, "loaded", None)
        if loaded is not None:
            try:
                loaded += self._on_loaded
            except Exception:  # noqa: BLE001
                pass
        closing = getattr(events, "closing", None)
        if closing is not None:
            try:
                closing += self._on_closing
            except Exception:  # noqa: BLE001
                pass

    def _start_tray(self) -> None:
        try:
            started = bool(self.tray.start())
        except Exception:  # noqa: BLE001
            _LOGGER.exception("启动系统托盘失败")
            started = False
        if started:
            self._sync_tray_tunnel()

    def run(self) -> int:
        """Bootstrap services, show the main window and block until exit."""
        configure = _configure_logging
        configure(self.paths)
        guard = self._single_instance
        if guard is not None and not guard.acquire():
            _LOGGER.info("检测到已有 Egg Relay 实例在运行，正在唤醒已有窗口并退出")
            with contextlib.suppress(Exception):
                guard.notify_existing_instance()
            return 0
        try:
            try:
                import webview
            except ImportError as exc:
                _LOGGER.error("pywebview 不可用: %s", exc)
                return 1
            self.bootstrap()
            hub_port = getattr(self.hub, "port", None)
            hub_token = getattr(self.hub, "token", None)
            if guard is not None and hub_port and hub_token:
                with contextlib.suppress(Exception):
                    guard.publish_hub(int(hub_port), str(hub_token))
            window = self._create_window(webview)
            self._window = window
            self._bind_window_events(window)
            self._start_tray()

            profile_dir = self.paths.browser_profiles_dir / "main_window"
            profile_dir.mkdir(parents=True, exist_ok=True)
            start_kwargs: dict[str, Any] = {
                "private_mode": False,
                "storage_path": str(profile_dir),
            }
            icon = self._icon_path()
            if icon is not None:
                start_kwargs["icon"] = str(icon)
            if self._menu_via_start:
                start_kwargs["menu"] = self._menu_via_start
            webview.start(**start_kwargs)
        except Exception as exc:  # noqa: BLE001 - surface as process exit code
            _LOGGER.exception("Egg Relay 主程序启动失败")
            if not self._startup_error:
                self._startup_error = str(exc)
            return 1
        finally:
            self.shutdown()
            if guard is not None:
                with contextlib.suppress(Exception):
                    guard.release()
        return 0

    # ------------------------------------------------------------------ window events

    def _current_window_url(self, window: Any) -> str:
        if window is None:
            return ""
        getter = getattr(window, "get_current_url", None)
        if callable(getter):
            try:
                url = getter()
                if url:
                    return str(url)
            except Exception:  # noqa: BLE001
                pass
        for attr in ("real_url", "url"):
            value = getattr(window, attr, None)
            if isinstance(value, str) and value:
                return value
        try:
            url = window.evaluate_js("window.location.href")
            if url:
                return str(url)
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _on_loaded(self, *args: Any, **kwargs: Any) -> None:
        window = self._window
        url = self._current_window_url(window)
        if not url:
            return
        self._last_url = url
        self._maybe_auto_login(url, window)

    @staticmethod
    def _url_parts(url: str) -> tuple[str, str, int | None, str] | None:
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        try:
            port = parsed.port
        except ValueError:
            return None
        path = (parsed.path or "/").rstrip("/") or "/"
        return scheme, host, port, path

    def _is_gateway_login_url(self, url: str) -> bool:
        gateway = str(getattr(self.supervisor, "gateway_base_url", "") or "")
        if not gateway:
            return False
        expected = self._url_parts(f"{gateway.rstrip('/')}/login")
        actual = self._url_parts(url)
        return bool(expected and actual and actual == expected)

    def _is_gateway_admin_url(self, url: str) -> bool:
        gateway = str(getattr(self.supervisor, "gateway_base_url", "") or "")
        if not gateway:
            return False
        try:
            expected = urlsplit(gateway)
            actual = urlsplit(url)
        except ValueError:
            return False
        if (actual.scheme or "").lower() != (expected.scheme or "").lower():
            return False
        if (actual.netloc or "").lower() != (expected.netloc or "").lower():
            return False
        # /admin and its sub-pages all count as admin sessions.
        actual_path = actual.path or "/"
        return actual_path == "/admin" or actual_path.startswith("/admin/")

    def _maybe_auto_login(self, url: str, window: Any | None = None) -> bool:
        """Auto-submit the stored admin password when landing on gateway /login."""
        if self._is_gateway_admin_url(url):
            # Successful navigation: reset anti-loop counter for future logins.
            self._auto_login_attempts = 0
            return False
        if not self._is_gateway_login_url(url):
            return False
        if self._auto_login_attempts >= _MAX_AUTO_LOGIN_ATTEMPTS:
            _LOGGER.warning("自动登录已达到最大尝试次数，停止重试")
            return False
        target_window = window if window is not None else self._window
        if target_window is None:
            return False
        password = str(
            getattr(self.secrets, "admin_password", "")
            or getattr(getattr(self.supervisor, "secrets", None), "admin_password", "")
        )
        if not password:
            return False
        self._auto_login_attempts += 1
        password_js = json.dumps(password)
        script = (
            "(function(){try{"
            "if(window.__eggRelayAutoLoginPending){return 'pending';}"
            "window.__eggRelayAutoLoginPending=true;"
            "fetch('/__gateway/login',{method:'POST',credentials:'same-origin',"
            "headers:{'Content-Type':'application/json'},"
            f"body:JSON.stringify({{password:{password_js}}})}}"
            ").then(function(r){return r.json().catch(function(){return {};})"
            ".then(function(j){return {ok:r.ok,data:j};});})"
            ".then(function(res){"
            "if(res.ok&&res.data&&res.data.success){window.location.replace('/admin');}"
            "else{window.__eggRelayAutoLoginPending=false;}"
            "}).catch(function(){window.__eggRelayAutoLoginPending=false;});"
            "}catch(e){}return 'sent';})();"
        )
        try:
            target_window.evaluate_js(script)
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("自动登录脚本执行失败: %s", exc)
            return False

    def _on_closing(self, *args: Any, **kwargs: Any) -> bool:
        """Return False to cancel close and hide to tray when appropriate."""
        if self._exiting:
            return True
        minimize = bool(self.settings.minimize_to_tray)
        if minimize and bool(getattr(self.tray, "running", False)):
            window = self._window
            if window is not None:
                try:
                    window.hide()
                    with contextlib.suppress(Exception):
                        self.tray.notify("Egg Relay 已最小化到系统托盘，仍在后台运行")
                    return False
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.warning("隐藏窗口到托盘失败: %s", exc)
        # Not minimizing: treat as real exit; run() finally performs cleanup.
        with self._lock:
            self._exiting = True
        return True

    # ------------------------------------------------------------------ navigation / actions

    def _restore_windows_native_foreground(self) -> None:
        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        sw_restore = 9
        pid = os.getpid()
        hwnds: list[int] = []

        enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd: int, _lparam: int) -> bool:
            win_pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if int(win_pid.value) == pid and user32.IsWindowVisible(hwnd):
                hwnds.append(int(hwnd))
            return True

        user32.EnumWindows(enum_proc_t(_cb), 0)
        for hwnd in hwnds:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, sw_restore)
            with contextlib.suppress(Exception):
                user32.SetForegroundWindow(hwnd)

    def _restore_window(self) -> None:
        window = self._window
        if window is None:
            return
        try:
            window.show()
        except Exception:  # noqa: BLE001
            pass
        with contextlib.suppress(Exception):
            self._restore_windows_native_foreground()

    def activate_window(self) -> None:
        """Restore and raise the main window on duplicate-launch activation."""
        window = self._window
        if window is not None and getattr(window, "minimized", False):
            restorer = getattr(window, "restore", None)
            if callable(restorer):
                with contextlib.suppress(Exception):
                    restorer()
        self._restore_window()

    def _navigate(self, url: str) -> None:
        window = self._window
        if window is None:
            return
        try:
            window.load_url(url)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("窗口导航失败 (%s): %s", url, exc)

    def open_hub(self) -> None:
        self._restore_window()
        self._navigate(f"{self.hub.base_url}/")

    def open_admin(self) -> None:
        self._restore_window()
        gateway = str(getattr(self.supervisor, "gateway_base_url", "") or "")
        if gateway:
            self._navigate(f"{gateway}/admin")
        else:
            self._navigate(f"{self.hub.base_url}/")

    def _on_open_admin_request(self, url: str) -> None:
        """Callback from HubServer when the UI requests opening /admin."""
        self._restore_window()
        self._navigate(url)

    def trigger_login_webview(self) -> None:
        self._restore_window()
        self.open_hub()
        result = self.hub.trigger_webview_login()
        if not result.get("ok"):
            with contextlib.suppress(Exception):
                self.tray.notify(str(result.get("message") or "无法启动内嵌登录"))

    def trigger_login_edge(self) -> None:
        self._restore_window()
        self.open_hub()
        result = self.hub.trigger_edge_login()
        if not result.get("ok"):
            with contextlib.suppress(Exception):
                self.tray.notify(str(result.get("message") or "无法启动 Edge 自动导入"))

    def open_data_folder(self) -> None:
        try:
            open_folder_path(self.paths.user_data_dir)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("打开数据目录失败: %s", exc)
            with contextlib.suppress(Exception):
                self.tray.notify(f"打开数据目录失败: {exc}")

    def toggle_tunnel(self) -> None:
        thread = threading.Thread(
            target=self._toggle_tunnel_worker,
            name="egg-relay-tray-tunnel",
            daemon=True,
        )
        thread.start()

    def _toggle_tunnel_worker(self) -> None:
        current = ""
        getter = getattr(self.supervisor, "get_quick_tunnel_url", None)
        if callable(getter):
            with contextlib.suppress(Exception):
                current = str(getter() or "")
        try:
            if current:
                stopper = getattr(self.supervisor, "stop_quick_tunnel", None)
                if not callable(stopper):
                    raise RuntimeError("网关服务尚未就绪")
                stopper()
                self.tray.set_tunnel_active(False)
                with contextlib.suppress(Exception):
                    self.tray.notify("临时公网隧道已停止")
            else:
                rotator = getattr(self.supervisor, "rotate_quick_tunnel", None)
                if not callable(rotator):
                    raise RuntimeError("网关服务尚未就绪")
                result = rotator()
                url = ""
                if isinstance(result, Mapping):
                    url = str(result.get("url") or result.get("quick_url") or "")
                self.tray.set_tunnel_active(bool(url))
                with contextlib.suppress(Exception):
                    self.tray.notify(
                        f"临时公网隧道已开启: {url}" if url else "已请求开启临时公网隧道"
                    )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("切换公网隧道失败: %s", exc)
            with contextlib.suppress(Exception):
                self.tray.notify(f"公网隧道操作失败: {exc}")

    # ------------------------------------------------------------------ login notifications

    def _on_login_complete(self, result: Mapping[str, Any]) -> None:
        """Notify tray and refresh the visible page after a login import."""
        ok = bool(result.get("ok"))
        message = str(
            result.get("message")
            or ("已成功导入 Google 账号" if ok else "登录采集未完成")
        )
        with contextlib.suppress(Exception):
            self.tray.notify(message)
        window = self._window
        if window is None:
            return
        try:
            window.evaluate_js(
                "(function(){try{"
                "if(location.pathname.indexOf('/admin')===0){location.reload();}"
                "window.dispatchEvent(new CustomEvent('egg-relay-login-complete',{detail:"
                + json.dumps({"ok": ok, "message": message}, ensure_ascii=False)
                + "}));"
                "}catch(e){}return 'ok';})();"
            )
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ shutdown

    def request_exit(self) -> None:
        """Explicit exit: flag, stop tray, destroy window, stop hub & workers."""
        with self._lock:
            if self._shutdown_done or self._exit_in_progress:
                return
            self._exit_in_progress = True
            self._exiting = True
            window = self._window
        try:
            with contextlib.suppress(Exception):
                self.tray.stop()
            if window is not None:
                with contextlib.suppress(Exception):
                    window.destroy()
            with contextlib.suppress(Exception):
                self.hub.stop()
            with contextlib.suppress(Exception):
                self.supervisor.stop_all()
        finally:
            with self._lock:
                self._shutdown_done = True
                self._exit_in_progress = False

    def shutdown(self) -> None:
        """Idempotent cleanup invoked from ``run`` finally and explicit exit."""
        deadline = time.monotonic() + 25.0
        while True:
            with self._lock:
                if self._shutdown_done:
                    return
                if not self._exit_in_progress:
                    self._shutdown_done = True
                    self._exiting = True
                    break
            if time.monotonic() >= deadline:
                with self._lock:
                    if self._shutdown_done:
                        return
                    self._shutdown_done = True
                    self._exiting = True
                    break
            time.sleep(0.05)
        with contextlib.suppress(Exception):
            self.tray.stop()
        with contextlib.suppress(Exception):
            self.hub.stop()
        with contextlib.suppress(Exception):
            self.supervisor.stop_all()


def run_app() -> int:
    """Entry point used by ``worker_entry`` default GUI dispatch."""
    try:
        app = EggRelayApp()
        return int(app.run() or 0)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.exception("Egg Relay 启动失败: %s", exc)
        return 1
