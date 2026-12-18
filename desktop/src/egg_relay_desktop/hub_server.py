"""Local desktop wizard hub service (FastAPI + Uvicorn).

Serves a Chinese single-page wizard UI on ``127.0.0.1:<free_port>`` and exposes
``/api/desktop/*`` endpoints for the desktop shell. Security model:

* Bound to loopback only and every request must carry a loopback ``Host``.
* A random ``hub_token`` is generated on first request and embedded in the Hub
  HTML. All ``/api/desktop/*`` requests must present it via
  ``X-Egg-Desktop-Token`` (constant-time comparison), blocking CSRF/跨域 attacks
  from ordinary browser tabs.
* No wildcard CORS headers are ever emitted.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .config_init import (
    CLOUDFLARED_PROTOCOLS,
    DesktopSettings,
    load_desktop_settings,
    normalize_cloudflared_protocol,
    save_desktop_settings,
)
from .constants import APP_NAME, APP_SLUG, APP_VERSION
from .cookie_capture import (
    DEFAULT_NAME_PREFIX,
    EdgeCdpCapture,
    has_login_credentials,
    import_cookies_to_aistudio,
    prepare_cookie_list,
)
from .login_window import DEFAULT_LOGIN_TIMEOUT, launch_login_window
from .paths import AppPaths, resolve_app_paths
from .process_guard import ProcessGuard
from .proxy import (
    detect_system_proxy,
    normalize_proxy_url,
    probe_local_proxy_ports,
    test_google_connectivity,
)
from .supervisor import RelaySupervisor, find_free_port

_LOGGER = logging.getLogger(__name__)

HUB_TOKEN_HEADER = "X-Egg-Desktop-Token"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_PROXY_MODES = frozenset({"auto", "custom", "direct"})
_VALID_START_PAGES = frozenset({"hub", "admin"})
_TOOL_FOLDER_TARGETS = {
    "data": "data_dir",
    "logs": "logs_dir",
    "user_data": "user_data_dir",
    "user-data": "user_data_dir",
    "extension": "extension_dir",
    "extensions": "extension_dir",
    "extension_dir": "extension_dir",
}
_HTML_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data:"
)


def _host_name(host_header: str) -> str:
    text = str(host_header or "").strip().lower()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        if end > 0:
            return text[: end + 1]
    return text.split(":", 1)[0]


def is_loopback_host(host_header: str) -> bool:
    """Return True when the Host header names a loopback address."""
    return _host_name(host_header) in _LOOPBACK_HOSTS


def open_folder_path(path: Path | str) -> None:
    """Open a folder in the system file manager (Windows/macOS/Linux)."""
    target = Path(path)
    if not target.is_dir():
        raise FileNotFoundError(f"目录不存在: {target}")
    if sys.platform.startswith("win"):
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


def _now() -> float:
    return round(time.time(), 3)


class HubServer:
    """Owns the FastAPI app and its background Uvicorn server thread."""

    def __init__(
        self,
        paths: AppPaths | None = None,
        supervisor: RelaySupervisor | Any | None = None,
        *,
        host: str = "127.0.0.1",
        port: int | None = None,
        settings: DesktopSettings | None = None,
        hub_token: str | None = None,
        guard: ProcessGuard | None = None,
        on_login_complete: Callable[[dict[str, Any]], None] | None = None,
        on_open_admin: Callable[[str], None] | None = None,
        on_activate: Callable[[], None] | None = None,
        login_poll_interval: float = 2.0,
    ) -> None:
        self.paths = paths or resolve_app_paths()
        self.paths.ensure_user_dirs()
        self.supervisor = supervisor
        self.host = host if host in _LOOPBACK_HOSTS else "127.0.0.1"
        self.port = find_free_port(int(port) if port is not None else 0)
        self._settings = settings or load_desktop_settings(self.paths)
        self._token: str | None = str(hub_token) if hub_token else None
        self._token_lock = threading.Lock()
        self._owns_guard = guard is None
        self._guard = guard if guard is not None else ProcessGuard()
        self.on_login_complete = on_login_complete
        self.on_open_admin = on_open_admin
        self.on_activate = on_activate
        self.login_poll_interval = float(login_poll_interval)

        self._login_gate = threading.Lock()
        self._state_lock = threading.RLock()
        self._login_state: dict[str, Any] = {
            "status": "idle",
            "mode": "",
            "phase": "",
            "ok": False,
            "message": "尚未开始登录采集",
            "accounts": [],
            "imported_count": 0,
            "cookie_count": 0,
            "started_at": None,
            "finished_at": None,
        }
        self._login_thread: threading.Thread | None = None
        self._active_capture: EdgeCdpCapture | None = None

        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._app = self._build_app()

    # ------------------------------------------------------------------ token / app

    def ensure_token(self) -> str:
        """Lazily generate the random hub token (first request)."""
        with self._token_lock:
            if not self._token:
                self._token = secrets.token_urlsafe(24)
            return self._token

    @property
    def token(self) -> str:
        return self.ensure_token()

    @property
    def app(self) -> FastAPI:
        return self._app

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def is_running(self) -> bool:
        return bool(
            self._server is not None
            and self._thread is not None
            and self._thread.is_alive()
        )

    def _current_settings(self) -> DesktopSettings:
        settings = getattr(self.supervisor, "settings", None)
        if isinstance(settings, DesktopSettings):
            return settings
        return self._settings

    def _runtime_status(self) -> dict[str, Any]:
        getter = getattr(self.supervisor, "get_runtime_status", None)
        if not callable(getter):
            return {}
        return getter()

    def _gateway_base_url(self) -> str:
        return str(getattr(self.supervisor, "gateway_base_url", "") or "")

    def _ai_base_url(self) -> str:
        return str(getattr(self.supervisor, "ai_base_url", "") or "")

    def _web_password(self) -> str:
        bundle = getattr(self.supervisor, "secrets", None)
        return str(getattr(bundle, "web_password", "") or "")

    def _effective_proxy_or_none(self) -> str | None:
        settings = self._current_settings()
        if settings.proxy_mode == "direct":
            return None
        resolver = getattr(self.supervisor, "effective_proxy", None)
        value = ""
        if callable(resolver):
            try:
                value = str(resolver() or "")
            except Exception:  # noqa: BLE001
                value = ""
        if not value and settings.proxy_mode == "custom":
            try:
                value = normalize_proxy_url(settings.proxy_url) or ""
            except ValueError:
                value = ""
        if value.strip().lower() in ("", "direct", "none", "off"):
            return None
        return value

    def _ai_worker_ready(self) -> bool:
        if not self._ai_base_url():
            return False
        running = getattr(self.supervisor, "is_running", None)
        if isinstance(running, bool):
            return running
        return True

    # ------------------------------------------------------------------ state

    def build_state(self) -> dict[str, Any]:
        """Collect the full wizard-facing state snapshot (no secrets leaked)."""
        errors: dict[str, str] = {}
        status: dict[str, Any] = {}
        try:
            status = self._runtime_status() or {}
        except Exception as exc:  # noqa: BLE001
            errors["runtime"] = str(exc)
            status = {}

        settings = self._current_settings()
        effective_proxy: str | None = None
        resolver = getattr(self.supervisor, "effective_proxy", None)
        if callable(resolver):
            try:
                effective_proxy = str(resolver() or "")
            except Exception as exc:  # noqa: BLE001
                errors["proxy"] = str(exc)
        if effective_proxy is None:
            if settings.proxy_mode == "custom":
                effective_proxy = settings.proxy_url
            elif settings.proxy_mode == "direct":
                effective_proxy = "direct"
            else:
                effective_proxy = detect_system_proxy() or "direct"

        suggestions: list[str] = []
        try:
            suggestions = probe_local_proxy_ports()
        except Exception:  # noqa: BLE001
            suggestions = []
        try:
            system_proxy = detect_system_proxy()
        except Exception:  # noqa: BLE001
            system_proxy = None

        gateway_base = str(
            status.get("gateway_base_url") or self._gateway_base_url() or ""
        )
        ai_base = str(status.get("ai_base_url") or self._ai_base_url() or "")
        public_info = status.get("public_info")
        if not isinstance(public_info, Mapping):
            public_info = {}
        api_base_url = str(
            status.get("api_base_url")
            or public_info.get("api_base_url")
            or (f"{gateway_base}/v1" if gateway_base else "")
        )
        admin_url = str(
            public_info.get("admin_url")
            or (f"{gateway_base}/admin" if gateway_base else "")
        )
        quick_url = str(
            status.get("quick_tunnel_url")
            or public_info.get("quick_tunnel_url")
            or ""
        )
        raw_quick_status = status.get("quick_tunnel")
        if not quick_url and isinstance(raw_quick_status, Mapping):
            quick_url = str(
                raw_quick_status.get("url")
                or raw_quick_status.get("quick_url")
                or ""
            )
        configured_protocol = normalize_cloudflared_protocol(
            getattr(settings, "cloudflared_protocol", "auto")
        )
        quick_tunnel: dict[str, Any] = {
            "url": quick_url,
            "api_url": f"{quick_url}/v1" if quick_url else "",
            "running": bool(quick_url),
            "registered": bool(quick_url),
            "connections": 1 if quick_url else 0,
            "protocol": configured_protocol,
            "last_error": "",
        }
        if isinstance(raw_quick_status, Mapping):
            qt_url = str(
                raw_quick_status.get("url")
                or raw_quick_status.get("quick_url")
                or quick_url
            )
            qt_api_url = str(
                raw_quick_status.get("api_url")
                or (f"{qt_url}/v1" if qt_url else "")
            )
            raw_running = raw_quick_status.get("running")
            raw_registered = raw_quick_status.get("registered")
            raw_connections = raw_quick_status.get("connections")
            if raw_connections is None:
                connections = 1 if qt_url else 0
            elif isinstance(raw_connections, Mapping):
                connections = len(raw_connections)
            elif isinstance(raw_connections, (list, tuple, set)):
                connections = len(raw_connections)
            else:
                try:
                    connections = max(0, int(raw_connections))
                except (TypeError, ValueError):
                    connections = 1 if qt_url else 0
            quick_tunnel = {
                "url": qt_url,
                "api_url": qt_api_url,
                "running": (
                    bool(raw_running) if raw_running is not None else bool(qt_url)
                ),
                "registered": (
                    bool(raw_registered)
                    if raw_registered is not None
                    else bool(qt_url)
                ),
                "connections": connections,
                "protocol": normalize_cloudflared_protocol(
                    raw_quick_status.get("protocol") or configured_protocol
                ),
                "last_error": str(
                    raw_quick_status.get("last_error")
                    or raw_quick_status.get("error")
                    or ""
                ),
            }
            if qt_url:
                quick_url = qt_url
        accounts = status.get("google_accounts")
        if not isinstance(accounts, list):
            accounts = []
        api_keys = status.get("api_keys")
        if not isinstance(api_keys, list):
            api_keys = []
        status_errors = status.get("errors")
        if isinstance(status_errors, Mapping):
            for key, value in status_errors.items():
                errors.setdefault(str(key), str(value))
        extension_dir = self.paths.extension_dir

        return {
            "ok": True,
            "app": {
                "name": APP_NAME,
                "slug": APP_SLUG,
                "version": APP_VERSION,
            },
            "services": {
                "running": bool(status.get("running")),
                "ai_port": status.get("ai_port"),
                "gateway_port": status.get("gateway_port"),
                "ai_healthy": bool(status.get("ai_healthy")),
                "gateway_healthy": bool(status.get("gateway_healthy")),
                "ai_base_url": ai_base,
                "gateway_base_url": gateway_base,
            },
            "local_api_url": api_base_url,
            "admin_url": admin_url,
            "proxy": {
                "mode": settings.proxy_mode,
                "url": settings.proxy_url,
                "effective": effective_proxy,
                "system": system_proxy,
                "suggestions": suggestions,
            },
            "accounts": accounts,
            "api_keys": api_keys,
            "quick_tunnel_url": quick_url,
            "quick_tunnel": quick_tunnel,
            "cloudflared_protocol": configured_protocol,
            "tunnel_active": bool(quick_url),
            "wizard_completed": bool(settings.wizard_completed),
            "start_page": settings.start_page,
            "extension_dir": str(extension_dir) if extension_dir else "",
            "login": self.login_status(),
            "errors": errors,
        }

    # ------------------------------------------------------------------ proxy

    def save_proxy_config(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Validate/test/save proxy settings; optionally hot-restart worker."""
        mode = str(body.get("mode") or "").strip().lower()
        if mode not in _PROXY_MODES:
            raise ValueError("代理模式必须是 auto / custom / direct")
        raw_url = str(
            body.get("proxy_url") or body.get("url") or ""
        ).strip()
        normalized_url = ""
        if mode == "custom":
            normalized_url = normalize_proxy_url(raw_url) or ""
            if not normalized_url:
                raise ValueError("自定义代理地址不能为空")
        do_test = bool(body.get("test", True))
        do_save = bool(body.get("save", body.get("apply", True)))
        do_restart = bool(body.get("restart", True))

        if mode == "custom":
            candidate: str | None = normalized_url
        elif mode == "direct":
            candidate = None
        else:
            candidate = detect_system_proxy()

        connectivity: dict[str, Any] | None = None
        if do_test:
            try:
                timeout = float(body.get("timeout") or 8.0)
            except (TypeError, ValueError):
                timeout = 8.0
            connectivity = test_google_connectivity(candidate, timeout=timeout)

        saved = False
        restarted = False
        if do_save:
            settings = self._current_settings()
            worker_was_running = False
            pids = getattr(self.supervisor, "worker_pids", None)
            if isinstance(pids, Mapping) and "aistudio-api" in pids:
                worker_was_running = pids.get("aistudio-api") is not None
            updater = getattr(self.supervisor, "update_proxy", None)
            if callable(updater) and do_restart:
                updater(mode, normalized_url)
                saved = True
                restarted = worker_was_running
            else:
                settings.proxy_mode = mode
                settings.proxy_url = normalized_url
                save_desktop_settings(self.paths, settings)
                saved = True
                if callable(updater) and do_restart and worker_was_running:
                    restarter = getattr(self.supervisor, "restart_aistudio", None)
                    if callable(restarter):
                        restarter()
                        restarted = True
        effective = self._effective_proxy_or_none()
        return {
            "ok": True,
            "mode": mode,
            "proxy_url": normalized_url,
            "saved": saved,
            "restarted": restarted,
            "test": connectivity,
            "effective_proxy": effective,
            "message": "代理已保存并生效" if saved else "代理测通完成",
        }

    # ------------------------------------------------------------------ login

    def login_status(self) -> dict[str, Any]:
        with self._state_lock:
            state = dict(self._login_state)
        state["running"] = bool(self._login_gate.locked())
        return state

    def _update_login_state(self, **updates: Any) -> dict[str, Any]:
        with self._state_lock:
            self._login_state.update(updates)
            return dict(self._login_state)

    def _begin_login(self, mode: str) -> dict[str, Any] | None:
        """Try to acquire the login gate; return error payload when busy."""
        if not self._login_gate.acquire(blocking=False):
            return {
                "ok": False,
                "busy": True,
                "error": "login_busy",
                "message": "已有登录采集任务正在进行，请稍候",
                "state": self.login_status(),
            }
        if not self._ai_worker_ready():
            self._login_gate.release()
            return {
                "ok": False,
                "error": "worker_not_ready",
                "message": "本地 AI 服务尚未就绪，请稍后再试",
            }
        with self._state_lock:
            self._login_state.update(
                {
                    "status": "running",
                    "mode": mode,
                    "phase": "starting",
                    "ok": False,
                    "message": "正在启动登录采集...",
                    "accounts": [],
                    "imported_count": 0,
                    "cookie_count": 0,
                    "started_at": _now(),
                    "finished_at": None,
                }
            )
        return None

    def _finish_login(self, mode: str, result: Mapping[str, Any]) -> None:
        status = str(result.get("status") or "")
        if not status:
            status = "success" if result.get("ok") else "error"
        accounts = result.get("accounts")
        if not isinstance(accounts, list):
            accounts = []
        with self._state_lock:
            self._login_state.update(
                {
                    "status": status,
                    "mode": mode,
                    "phase": status,
                    "ok": bool(result.get("ok")),
                    "message": str(result.get("message") or ""),
                    "accounts": [a for a in accounts if isinstance(a, Mapping)],
                    "imported_count": int(
                        result.get("imported_count") or len(accounts)
                    ),
                    "cookie_count": int(result.get("cookie_count") or 0),
                    "finished_at": _now(),
                }
            )
        self._login_thread = None
        if self._login_gate.locked():
            with contextlib.suppress(RuntimeError):
                self._login_gate.release()
        callback = self.on_login_complete
        if callable(callback):
            with contextlib.suppress(Exception):
                callback(dict(result))

    def trigger_webview_login(
        self, *, name_prefix: str = DEFAULT_NAME_PREFIX, timeout: float | None = None
    ) -> dict[str, Any]:
        """Start Channel B in a background thread (non-blocking)."""
        busy = self._begin_login("webview")
        if busy is not None:
            return busy
        ai_base = self._ai_base_url()
        password = self._web_password()
        proxy = self._effective_proxy_or_none()
        budget = float(timeout or DEFAULT_LOGIN_TIMEOUT)

        def _worker() -> None:
            result: dict[str, Any]
            try:
                result = launch_login_window(
                    self.paths,
                    ai_base_url=ai_base,
                    web_password=password,
                    proxy_url=proxy,
                    timeout=budget,
                    name_prefix=name_prefix,
                    guard=self._guard,
                )
            except Exception as exc:  # noqa: BLE001
                result = {
                    "ok": False,
                    "status": "error",
                    "message": f"启动内嵌登录窗口失败: {exc}",
                    "accounts": [],
                    "imported_count": 0,
                    "cookie_count": 0,
                }
            self._finish_login("webview", result)

        thread = threading.Thread(
            target=_worker,
            name="egg-relay-hub-login-webview",
            daemon=True,
        )
        self._login_thread = thread
        thread.start()
        return {
            "ok": True,
            "started": True,
            "mode": "webview",
            "message": "内嵌登录窗口已启动，请在弹出的窗口中登录 Google AI Studio",
            "state": self.login_status(),
        }

    def trigger_edge_login(
        self, *, name_prefix: str = DEFAULT_NAME_PREFIX, timeout: float = 240.0
    ) -> dict[str, Any]:
        """Start Channel A (isolated Edge CDP) in a background thread."""
        busy = self._begin_login("edge")
        if busy is not None:
            return busy
        ai_base = self._ai_base_url()
        password = self._web_password()
        proxy = self._effective_proxy_or_none()

        def _on_progress(snapshot: Mapping[str, Any]) -> None:
            phase = str(snapshot.get("status") or "waiting_login")
            message = str(snapshot.get("message") or "")
            if phase == "success":
                message = message or "成功导入 Google 账号"
            with contextlib.suppress(Exception):
                self._update_login_state(
                    status="running",
                    mode="edge",
                    phase=phase,
                    message=message,
                    cookie_count=int(snapshot.get("cookie_count") or 0),
                    accounts=snapshot.get("accounts") or [],
                    imported_count=int(snapshot.get("imported_count") or 0),
                )

        def _worker() -> None:
            result: dict[str, Any]
            capture: EdgeCdpCapture | None = None
            try:
                capture = EdgeCdpCapture(
                    self.paths,
                    ai_base_url=ai_base,
                    web_password=password,
                    proxy_url=proxy,
                    name_prefix=name_prefix,
                    timeout=float(timeout),
                    poll_interval=max(0.2, self.login_poll_interval),
                    on_progress=_on_progress,
                )
                self._active_capture = capture
                result = capture.run()
            except Exception as exc:  # noqa: BLE001
                result = {
                    "ok": False,
                    "status": "error",
                    "message": f"Edge 自动采集失败: {exc}",
                    "accounts": [],
                    "imported_count": 0,
                    "cookie_count": 0,
                }
            finally:
                self._active_capture = None
            self._finish_login("edge", result)

        thread = threading.Thread(
            target=_worker,
            name="egg-relay-hub-login-edge",
            daemon=True,
        )
        self._login_thread = thread
        thread.start()
        return {
            "ok": True,
            "started": True,
            "mode": "edge",
            "message": "已启动独立 Edge 自动登录，请在打开的浏览器中登录 Google AI Studio",
            "state": self.login_status(),
        }

    # ------------------------------------------------------------------ import / tunnel / keys

    def import_json_cookies(
        self, body: Mapping[str, Any]
    ) -> dict[str, Any]:
        raw_cookies = body.get("cookies")
        if raw_cookies is None:
            raw_cookies = body.get("cookie_json") or body.get("json")
        cookies = prepare_cookie_list(raw_cookies)
        if not cookies:
            raise ValueError("请粘贴有效的 Cookie JSON")
        if not has_login_credentials(cookies):
            raise ValueError("Cookie 中缺少有效的 Google 登录凭据（SID 与 SAPISID 系列）")
        ai_base = self._ai_base_url()
        password = self._web_password()
        if not ai_base or not password:
            raise RuntimeError("本地 AI 服务尚未就绪")
        name_prefix = str(body.get("name_prefix") or DEFAULT_NAME_PREFIX).strip()
        accounts = import_cookies_to_aistudio(
            ai_base,
            password,
            cookies,
            name_prefix or DEFAULT_NAME_PREFIX,
        )
        return {
            "ok": True,
            "accounts": accounts,
            "imported_count": len(accounts),
            "cookie_count": len(cookies),
            "message": f"成功导入 {len(accounts)} 个 Google 账号",
        }

    def start_tunnel(self, protocol: str | None = None) -> dict[str, Any]:
        settings = self._current_settings()
        requested_protocol: str | None = None
        if protocol is not None and str(protocol).strip():
            text = str(protocol).strip().lower()
            if text not in CLOUDFLARED_PROTOCOLS:
                raise ValueError("隧道协议必须是 auto / quic / http2")
            requested_protocol = text
            settings.cloudflared_protocol = text
            save_desktop_settings(self.paths, settings)
        rotator = getattr(self.supervisor, "rotate_quick_tunnel", None)
        if not callable(rotator):
            raise RuntimeError("网关服务尚未就绪")
        result = (
            rotator(requested_protocol)
            if requested_protocol is not None
            else rotator()
        )
        url = ""
        if isinstance(result, Mapping):
            url = str(result.get("url") or result.get("quick_url") or "")
        quick_tunnel: dict[str, Any] = {}
        status_getter = getattr(self.supervisor, "get_quick_tunnel_status", None)
        if callable(status_getter):
            with contextlib.suppress(Exception):
                raw_status = status_getter()
                if isinstance(raw_status, Mapping):
                    quick_tunnel = dict(raw_status)
                    url = url or str(quick_tunnel.get("url") or "")
        if not url:
            getter = getattr(self.supervisor, "get_quick_tunnel_url", None)
            if callable(getter):
                with contextlib.suppress(Exception):
                    url = str(getter() or "")
        return {
            "ok": True,
            "url": url,
            "protocol": requested_protocol
            or normalize_cloudflared_protocol(
                getattr(settings, "cloudflared_protocol", "auto")
            ),
            "quick_tunnel": quick_tunnel,
            "message": "临时公网隧道已开启" if url else "已请求开启临时公网隧道",
        }

    def stop_tunnel(self) -> dict[str, Any]:
        stopper = getattr(self.supervisor, "stop_quick_tunnel", None)
        if not callable(stopper):
            raise RuntimeError("网关服务尚未就绪")
        result = stopper()
        return {
            "ok": True,
            "result": result if isinstance(result, Mapping) else {},
            "message": "临时公网隧道已停止",
        }

    def create_key(self, body: Mapping[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "").strip()
        if not name:
            raise ValueError("密钥名称不能为空")
        creator = getattr(self.supervisor, "create_api_key", None)
        if not callable(creator):
            raise RuntimeError("网关服务尚未就绪")
        item = creator(name)
        return {"ok": True, "key": item, "message": f"已创建密钥 {name}"}

    def toggle_key(self, body: Mapping[str, Any]) -> dict[str, Any]:
        raw_id = body.get("id")
        if raw_id is None:
            raw_id = body.get("token_id")
        try:
            token_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("缺少有效的密钥 ID") from exc
        toggler = getattr(self.supervisor, "toggle_api_key", None)
        if not callable(toggler):
            raise RuntimeError("网关服务尚未就绪")
        item = toggler(token_id)
        return {"ok": True, "key": item, "message": "密钥状态已更新"}

    # ------------------------------------------------------------------ actions

    def open_folder(self, target: str) -> dict[str, Any]:
        key = str(target or "").strip().lower()
        attr = _TOOL_FOLDER_TARGETS.get(key)
        if not attr:
            raise ValueError("未知的目录类型")
        folder = getattr(self.paths, attr, None)
        if folder is None:
            raise ValueError(
                "未找到浏览器扩展目录，请确认已从完整源码包运行"
                if attr == "extension_dir"
                else "目录不可用"
            )
        folder_path = Path(folder)
        if attr != "extension_dir":
            folder_path.mkdir(parents=True, exist_ok=True)
        if not folder_path.is_dir():
            raise FileNotFoundError(f"目录不存在: {folder_path}")
        open_folder_path(folder_path)
        return {
            "ok": True,
            "path": str(folder_path),
            "message": f"已打开目录: {folder_path.name}",
        }

    def mark_wizard_done(self, body: Mapping[str, Any]) -> dict[str, Any]:
        settings = self._current_settings()
        settings.wizard_completed = True
        start_page = str(body.get("start_page") or "").strip().lower()
        if start_page in _VALID_START_PAGES:
            settings.start_page = start_page
        save_desktop_settings(self.paths, settings)
        return {
            "ok": True,
            "wizard_completed": True,
            "start_page": settings.start_page,
            "message": "向导已完成",
        }

    def open_admin(self) -> dict[str, Any]:
        gateway = self._gateway_base_url()
        if not gateway:
            raise RuntimeError("网关服务尚未就绪")
        url = f"{gateway}/admin"
        handled = False
        callback = self.on_open_admin
        if callable(callback):
            try:
                callback(url)
                handled = True
            except Exception:  # noqa: BLE001
                handled = False
        return {
            "ok": True,
            "url": url,
            "admin_url": url,
            "login_url": f"{gateway}/login",
            "handled": handled,
            "message": "正在打开 Web 控制台",
        }

    def activate_window(self) -> dict[str, Any]:
        """Invoke the host desktop activation callback to show the main window."""
        handled = False
        callback = self.on_activate
        if callable(callback):
            try:
                callback()
                handled = True
            except Exception:  # noqa: BLE001
                handled = False
        return {
            "ok": True,
            "activated": handled,
            "message": "已唤醒主窗口",
        }

    # ------------------------------------------------------------------ FastAPI app

    @staticmethod
    def _json_error(
        message: str, *, status_code: int = 400, error: str = "bad_request", **extra: Any
    ) -> JSONResponse:
        payload: dict[str, Any] = {
            "ok": False,
            "error": error,
            "message": message,
        }
        payload.update(extra)
        return JSONResponse(payload, status_code=status_code)

    async def _read_json(self, request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise ValueError("请求体必须是有效的 JSON") from exc
        if data is None:
            return {}
        if not isinstance(data, Mapping):
            raise ValueError("请求体必须是 JSON 对象")
        return dict(data)

    def _build_app(self) -> FastAPI:
        app = FastAPI(
            title="Egg Relay Desktop Hub",
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )

        @app.middleware("http")
        async def _security_middleware(request: Request, call_next: Callable[..., Any]):
            host_header = request.headers.get("host") or ""
            if not is_loopback_host(host_header):
                return self._json_error(
                    "仅允许通过本机回环地址访问快捷助手",
                    status_code=403,
                    error="forbidden_host",
                )
            path = request.url.path or "/"
            if path.startswith("/api/desktop"):
                origin = request.headers.get("origin")
                if origin:
                    try:
                        parsed_origin = urlsplit(origin)
                        origin_netloc = parsed_origin.netloc.lower()
                    except ValueError:
                        origin_netloc = ""
                    if not origin_netloc or origin_netloc != host_header.strip().lower():
                        return self._json_error(
                            "拒绝跨站请求",
                            status_code=403,
                            error="forbidden_origin",
                        )
                provided = request.headers.get(HUB_TOKEN_HEADER) or ""
                expected = self.ensure_token()
                if not provided:
                    return self._json_error(
                        "缺少桌面助手令牌",
                        status_code=401,
                        error="missing_token",
                    )
                if not hmac.compare_digest(str(provided), str(expected)):
                    return self._json_error(
                        "桌面助手令牌无效",
                        status_code=403,
                        error="invalid_token",
                    )
            response = await call_next(request)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            if path.startswith("/api/") or path == "/":
                response.headers["Cache-Control"] = "no-store"
            return response

        @app.get("/")
        async def _index() -> HTMLResponse:
            token = self.ensure_token()
            html = _HUB_HTML.replace("__HUB_TOKEN__", token)
            return HTMLResponse(
                html,
                headers={
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": _HTML_CONTENT_SECURITY_POLICY,
                },
            )

        @app.get("/health")
        async def _health() -> dict[str, Any]:
            return {"ok": True, "app": APP_SLUG}

        @app.get("/api/desktop/state")
        async def _state() -> Any:
            try:
                return await run_in_threadpool(self.build_state)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    f"读取状态失败: {exc}",
                    status_code=500,
                    error="state_error",
                )

        @app.post("/api/desktop/proxy")
        async def _proxy(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(str(exc))
            try:
                return await run_in_threadpool(self.save_proxy_config, body)
            except ValueError as exc:
                return self._json_error(str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    f"保存代理失败: {exc}",
                    status_code=500,
                    error="proxy_error",
                )

        @app.post("/api/desktop/login/webview")
        async def _login_webview(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(str(exc))
            try:
                result = self.trigger_webview_login(
                    name_prefix=str(
                        body.get("name_prefix") or DEFAULT_NAME_PREFIX
                    ),
                    timeout=(
                        float(body["timeout"]) if body.get("timeout") else None
                    ),
                )
            except (TypeError, ValueError) as exc:
                return self._json_error(str(exc))
            if not result.get("ok"):
                status_code = 409 if result.get("busy") else 400
                return JSONResponse(result, status_code=status_code)
            return result

        @app.post("/api/desktop/login/edge")
        async def _login_edge(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(str(exc))
            try:
                timeout = float(body.get("timeout") or 240.0)
            except (TypeError, ValueError):
                timeout = 240.0
            try:
                result = self.trigger_edge_login(
                    name_prefix=str(
                        body.get("name_prefix") or DEFAULT_NAME_PREFIX
                    ),
                    timeout=timeout,
                )
            except ValueError as exc:
                return self._json_error(str(exc))
            if not result.get("ok"):
                status_code = 409 if result.get("busy") else 400
                return JSONResponse(result, status_code=status_code)
            return result

        @app.get("/api/desktop/login/status")
        async def _login_status() -> Any:
            return self.login_status()

        @app.post("/api/desktop/accounts/import-json")
        async def _import_json(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(str(exc))
            try:
                return await run_in_threadpool(self.import_json_cookies, body)
            except ValueError as exc:
                return self._json_error(str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    str(exc),
                    status_code=502,
                    error="import_error",
                )

        @app.post("/api/desktop/tunnel/start")
        async def _tunnel_start(request: Request) -> Any:
            raw_body = await request.body()
            body: dict[str, Any] = {}
            if raw_body.strip():
                try:
                    body = await self._read_json(request)
                except ValueError as exc:
                    return self._json_error(str(exc))
            protocol = body.get("protocol")
            if protocol is not None:
                protocol = str(protocol).strip().lower()
                if protocol and protocol not in CLOUDFLARED_PROTOCOLS:
                    return self._json_error("隧道协议必须是 auto / quic / http2")
                protocol = protocol or None
            try:
                return await run_in_threadpool(self.start_tunnel, protocol)
            except ValueError as exc:
                return self._json_error(str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    str(exc), status_code=500, error="tunnel_error"
                )

        @app.post("/api/desktop/tunnel/stop")
        async def _tunnel_stop() -> Any:
            try:
                return await run_in_threadpool(self.stop_tunnel)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    str(exc), status_code=500, error="tunnel_error"
                )

        @app.post("/api/desktop/keys/create")
        async def _key_create(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(str(exc))
            try:
                return await run_in_threadpool(self.create_key, body)
            except ValueError as exc:
                return self._json_error(str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    str(exc), status_code=500, error="key_error"
                )

        @app.post("/api/desktop/keys/toggle")
        async def _key_toggle(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(str(exc))
            try:
                return await run_in_threadpool(self.toggle_key, body)
            except ValueError as exc:
                return self._json_error(str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    str(exc), status_code=500, error="key_error"
                )

        @app.post("/api/desktop/actions/open-folder")
        async def _open_folder(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(str(exc))
            try:
                return await run_in_threadpool(
                    self.open_folder, str(body.get("target") or "")
                )
            except (ValueError, FileNotFoundError) as exc:
                return self._json_error(str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    f"打开目录失败: {exc}",
                    status_code=500,
                    error="open_folder_error",
                )

        @app.post("/api/desktop/actions/wizard-done")
        async def _wizard_done(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(str(exc))
            try:
                return await run_in_threadpool(self.mark_wizard_done, body)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    f"保存向导状态失败: {exc}",
                    status_code=500,
                    error="wizard_error",
                )

        @app.post("/api/desktop/actions/open-admin")
        async def _open_admin() -> Any:
            try:
                return await run_in_threadpool(self.open_admin)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    str(exc), status_code=400, error="open_admin_error"
                )

        @app.post("/api/desktop/activate")
        async def _activate() -> Any:
            try:
                return await run_in_threadpool(self.activate_window)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    str(exc), status_code=500, error="activate_error"
                )

        return app

    # ------------------------------------------------------------------ lifecycle

    def _run_server(self, server: uvicorn.Server) -> None:
        try:
            server.run()
        except Exception:  # noqa: BLE001 - background thread must not raise
            _LOGGER.exception("Hub Uvicorn 服务异常退出")

    def start(self, ready_timeout: float = 12.0) -> None:
        """Start Uvicorn in a daemon thread and wait until it responds."""
        if self._server is not None:
            return
        if not self.port:
            self.port = find_free_port(0)
        config = uvicorn.Config(
            self._app,
            host=self.host,
            port=int(self.port),
            log_level="warning",
            log_config=None,
            access_log=False,
            lifespan="off",
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(
            target=self._run_server,
            args=(server,),
            name="egg-relay-hub",
            daemon=True,
        )
        self._server = server
        self._thread = thread
        thread.start()
        deadline = time.monotonic() + max(2.0, float(ready_timeout))
        while time.monotonic() < deadline:
            if not thread.is_alive():
                self._server = None
                self._thread = None
                raise RuntimeError("Hub 服务线程提前退出")
            try:
                with httpx.Client(trust_env=False, timeout=0.6) as client:
                    response = client.get(f"{self.base_url}/health")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.15)
        self.stop()
        raise RuntimeError("Hub 服务启动超时")

    def stop(self, timeout: float = 8.0) -> None:
        """Signal Uvicorn to exit and join the thread; close owned guard."""
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            with contextlib.suppress(Exception):
                server.should_exit = True
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.5, float(timeout)))
        capture = self._active_capture
        if capture is not None:
            with contextlib.suppress(Exception):
                capture.cancel()
            with contextlib.suppress(Exception):
                capture.close()
        login_thread = self._login_thread
        if (
            login_thread is not None
            and login_thread is not threading.current_thread()
            and login_thread.is_alive()
        ):
            login_thread.join(timeout=2.0)
        if self._owns_guard:
            with contextlib.suppress(Exception):
                self._guard.close()

    def __enter__(self) -> HubServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.stop()
        return False


# ---------------------------------------------------------------------------
# Embedded Chinese wizard UI (self-contained, no external assets)
# ---------------------------------------------------------------------------

_HUB_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Egg Relay 快捷助手</title>
<style>
:root {
  color-scheme: light dark;
  --bg: #f2f5fb;
  --card: #ffffff;
  --text: #1f2937;
  --muted: #6b7280;
  --border: #e5e7eb;
  --primary: #2563eb;
  --primary-ink: #ffffff;
  --ok: #059669;
  --warn: #d97706;
  --err: #dc2626;
  --soft: #eef2ff;
  --shadow: 0 8px 30px rgba(15, 23, 42, .07);
  --radius: 16px;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b1220;
    --card: #111b2e;
    --text: #e5edf9;
    --muted: #94a3b8;
    --border: #24324a;
    --primary: #60a5fa;
    --primary-ink: #0b1220;
    --soft: #17233a;
    --shadow: 0 8px 30px rgba(0, 0, 0, .35);
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: system-ui, -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
  background: radial-gradient(circle at 0% 0%, var(--soft), transparent 45%), var(--bg);
  color: var(--text);
  min-height: 100vh;
}
.wrap { max-width: 1080px; margin: 0 auto; padding: 28px 20px 48px; }
.hero { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; margin-bottom: 22px; }
.brand { display: flex; align-items: center; gap: 12px; }
.logo {
  width: 42px; height: 42px; border-radius: 12px; display: grid; place-items: center;
  background: linear-gradient(135deg, #4f8ef7, #1d4ed8); color: #fff; font-size: 22px;
  box-shadow: 0 6px 18px rgba(37, 99, 235, .35);
}
h1 { font-size: 22px; margin: 0; letter-spacing: .3px; }
.sub { margin: 6px 0 0; color: var(--muted); font-size: 14px; }
.hero-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; justify-content: flex-end; }
.pill { padding: 7px 12px; border-radius: 999px; font-size: 13px; font-weight: 600; background: var(--soft); color: var(--muted); white-space: nowrap; }
.pill.ok { background: rgba(5, 150, 105, .14); color: var(--ok); }
.pill.warn { background: rgba(217, 119, 6, .14); color: var(--warn); }
.grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; }
@media (max-width: 820px) { .grid { grid-template-columns: 1fr; } .span2 { grid-column: span 1 !important; } }
.card { background: var(--card); border: 1px solid var(--border); border-radius: var(--radius); padding: 20px; box-shadow: var(--shadow); min-width: 0; }
.span2 { grid-column: span 2; }
.card-head { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; margin-bottom: 14px; }
.card-head h2 { margin: 0; font-size: 17px; }
.hint { color: var(--muted); font-size: 12.5px; }
.kv { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.kv-row { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 9px 12px; background: var(--soft); border-radius: 10px; font-size: 14px; min-width: 0; }
.kv-row span { color: var(--muted); flex: 0 0 auto; }
.kv-row b { min-width: 0; max-width: 100%; font-weight: 600; overflow-wrap: anywhere; word-break: break-all; text-align: right; }
.mono { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12.5px; }
.small { font-size: 11.5px; color: var(--muted); }
.row-actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 14px; }
.btn {
  border: 1px solid var(--border); background: var(--card); color: var(--text);
  padding: 9px 14px; border-radius: 10px; font-size: 13.5px; font-weight: 600; cursor: pointer;
  transition: transform .08s ease, box-shadow .15s ease, background .15s ease;
}
.btn:hover { transform: translateY(-1px); box-shadow: 0 5px 14px rgba(15, 23, 42, .12); }
.btn.primary { background: linear-gradient(135deg, #3b82f6, #1d4ed8); border-color: transparent; color: #fff; }
.btn.ghost { background: transparent; }
.btn.danger { color: var(--err); border-color: rgba(220, 38, 38, .35); }
.btn:disabled { opacity: .55; cursor: not-allowed; transform: none; }
.list-item { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 10px; margin-bottom: 8px; }
.list-item .sub-line { display: block; color: var(--muted); font-size: 12px; margin-top: 2px; }
.tag { font-size: 11.5px; padding: 3px 8px; border-radius: 999px; background: var(--soft); color: var(--muted); white-space: nowrap; }
.tag.ok { background: rgba(5, 150, 105, .14); color: var(--ok); }
.key-value { font-family: ui-monospace, Consolas, monospace; font-size: 12px; word-break: break-all; }
.empty { padding: 16px; border: 1px dashed var(--border); border-radius: 10px; color: var(--muted); font-size: 13.5px; text-align: center; }
.progress { margin-top: 12px; padding: 11px 13px; border-radius: 10px; background: var(--soft); font-size: 13.5px; line-height: 1.5; }
.progress.running { border-left: 3px solid var(--primary); }
.hidden { display: none !important; }
details.manual { margin-top: 14px; border-top: 1px dashed var(--border); padding-top: 12px; }
details.manual summary { cursor: pointer; color: var(--muted); font-size: 13px; }
textarea, input, select {
  width: 100%; border: 1px solid var(--border); background: var(--card); color: var(--text);
  border-radius: 9px; padding: 9px 10px; font-size: 13px; font-family: inherit; margin-top: 8px;
}
textarea { resize: vertical; font-family: ui-monospace, Consolas, monospace; }
.form-row { margin-bottom: 10px; }
.form-row label { font-size: 13px; color: var(--muted); }
.inline-form { display: flex; gap: 8px; align-items: center; margin-top: 10px; }
.inline-form input { margin-top: 0; flex: 1; }
.inline-form .btn { white-space: nowrap; }
.result { margin-top: 12px; padding: 10px 12px; border-radius: 10px; font-size: 13px; }
.result.ok { background: rgba(5, 150, 105, .14); color: var(--ok); }
.result.err { background: rgba(220, 38, 38, .12); color: var(--err); }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.chip { font-size: 12px; padding: 4px 9px; border-radius: 999px; background: var(--soft); border: 1px solid var(--border); cursor: pointer; }
.toast {
  position: fixed; left: 50%; bottom: 24px; transform: translate(-50%, 20px);
  background: #111827; color: #fff; padding: 10px 18px; border-radius: 999px; font-size: 13.5px;
  opacity: 0; pointer-events: none; transition: all .2s ease; z-index: 99; max-width: 86vw;
}
.toast.show { opacity: 1; transform: translate(-50%, 0); }
.toast.ok { background: #065f46; }
.toast.err { background: #991b1b; }
footer { text-align: center; color: var(--muted); font-size: 12px; margin-top: 26px; }
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div>
      <div class="brand"><span class="logo">🥚</span><h1>Egg Relay 快捷助手</h1></div>
      <p class="sub">几步完成 Google 账号接入、网络代理设置与朋友密钥分发，无需懂技术。</p>
    </div>
    <div class="hero-actions">
      <span id="svc-pill" class="pill">正在读取状态...</span>
      <button class="btn ghost" onclick="refreshState()">刷新状态</button>
    </div>
  </header>

  <main class="grid">
    <section class="card span2">
      <div class="card-head"><h2>服务状态</h2><span class="hint">本地 AI 服务与网关运行情况</span></div>
      <div id="status-body" class="kv"></div>
      <div class="form-row" style="margin-top: 12px">
        <label for="tunnel-protocol">临时公网隧道协议</label>
        <select id="tunnel-protocol">
          <option value="auto">自动（auto）</option>
          <option value="quic">QUIC（推荐 TUN 代理）</option>
          <option value="http2">HTTP/2</option>
        </select>
        <div class="hint">Clash Verge TUN 等虚拟网卡环境若 HTTP/2 出现 TLS handshake timeout / EOF 连接失败，请选择 QUIC。</div>
      </div>
      <div class="row-actions">
        <button class="btn primary" onclick="openAdmin()">打开统一 Web 控制台</button>
        <button class="btn" id="tunnel-btn" onclick="toggleTunnel()">开启临时公网隧道</button>
        <button class="btn" onclick="openFolder('data')">打开数据目录</button>
        <button class="btn" onclick="openFolder('logs')">打开日志目录</button>
      </div>
    </section>

    <section class="card span2">
      <div class="card-head"><h2>Google 账号</h2><span class="hint">登录后自动导入 AI Studio 账号池</span></div>
      <div id="accounts-body"></div>
      <div class="row-actions">
        <button class="btn primary" id="btn-login-webview" onclick="startLogin('webview')">添加 Google 账号（内嵌登录）</button>
        <button class="btn" id="btn-login-edge" onclick="startLogin('edge')">添加 Google 账号（Edge 自动导入）</button>
      </div>
      <div id="login-progress" class="progress hidden"></div>
      <details class="manual">
        <summary>手动粘贴 Cookie JSON（备用方式）</summary>
        <textarea id="cookie-json" rows="5" placeholder="粘贴 Cookie-Editor 导出的 JSON 数组，例如：[{&quot;name&quot;:&quot;SID&quot;,&quot;value&quot;:&quot;...&quot;}]"></textarea>
        <div class="inline-form">
          <input id="name-prefix" value="Google Account" placeholder="账号名前缀">
          <button class="btn" onclick="importJson()">导入 Cookie</button>
        </div>
      </details>
    </section>

    <section class="card">
      <div class="card-head"><h2>网络代理</h2><span class="hint">访问 Google AI Studio 的网络方式</span></div>
      <div class="form-row">
        <label for="proxy-mode">代理模式</label>
        <select id="proxy-mode" onchange="onProxyModeChange()">
          <option value="auto">自动（跟随系统代理）</option>
          <option value="custom">自定义代理</option>
          <option value="direct">直连（不使用代理）</option>
        </select>
      </div>
      <div class="form-row">
        <label for="proxy-url">代理地址</label>
        <input id="proxy-url" placeholder="http://127.0.0.1:7890">
      </div>
      <div id="proxy-hint" class="hint"></div>
      <div class="row-actions">
        <button class="btn primary" onclick="saveProxy(true, true)">测通并保存</button>
        <button class="btn" onclick="saveProxy(true, false)">仅测通</button>
      </div>
      <div id="proxy-result" class="result hidden"></div>
    </section>

    <section class="card">
      <div class="card-head"><h2>朋友分发密钥</h2><span class="hint">发给朋友使用的 sk- 密钥</span></div>
      <div id="keys-body"></div>
      <div class="inline-form">
        <input id="key-name" placeholder="备注名称，例如：小明">
        <button class="btn primary" onclick="createKey()">创建密钥</button>
      </div>
    </section>

    <section class="card span2">
      <div class="card-head"><h2>常用工具</h2><span class="hint">浏览器扩展与向导</span></div>
      <div class="row-actions">
        <button class="btn" onclick="openFolder('extension')">打开 Edge Cookie 同步扩展目录</button>
        <button class="btn" onclick="openFolder('user_data')">打开用户数据总目录</button>
        <button class="btn primary" onclick="markWizardDone()">向导已完成</button>
      </div>
    </section>
  </main>
  <footer>Egg Relay 桌面快捷助手 · 所有设置仅保存在本机</footer>
</div>
<div id="toast" class="toast"></div>
<script>
const HUB_TOKEN = "__HUB_TOKEN__";
const pageState = { data: null, login: null, loginTimer: null, loginWasRunning: false, lastSuccessShown: false };

function $(id) { return document.getElementById(id); }
function esc(value) {
  return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
    return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c];
  });
}
function toast(message, kind) {
  const el = $("toast");
  el.textContent = message;
  el.className = "toast show" + (kind ? " " + kind : "");
  clearTimeout(el._timer);
  el._timer = setTimeout(function () { el.className = "toast"; }, 3400);
}
async function api(path, body) {
  const headers = { "X-Egg-Desktop-Token": HUB_TOKEN };
  const options = { method: body === undefined ? "GET" : "POST", headers: headers, cache: "no-store" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  let data = {};
  try { data = await response.json(); } catch (err) { data = {}; }
  if (!response.ok) {
    const error = new Error(data.message || data.error || ("请求失败 (HTTP " + response.status + ")"));
    error.status = response.status;
    error.payload = data;
    throw error;
  }
  return data;
}

async function refreshState() {
  try {
    const data = await api("/api/desktop/state");
    pageState.data = data;
    renderState(data);
  } catch (err) {
    toast(err.message, "err");
  }
}

function renderState(data) {
  const svc = data.services || {};
  const pill = $("svc-pill");
  pill.textContent = svc.running ? "服务运行中" : "服务未就绪";
  pill.className = "pill " + (svc.running ? "ok" : "warn");

  const errors = data.errors || {};
  const errorKeys = Object.keys(errors);
  const qt = data.quick_tunnel || {};
  const qtUrl = qt.url || data.quick_tunnel_url || "";
  const qtRegistered = Boolean(qt.registered);
  const qtConnections = Number(qt.connections || 0);
  const qtProtocol = qt.protocol || data.cloudflared_protocol || "auto";
  const qtLastError = qt.last_error || "";
  const tunnelStateLabel = qtUrl
    ? (qtRegistered ? "已注册连接" : "未连接/未注册")
    : "未开启";
  $("status-body").innerHTML =
    '<div class="kv-row"><span>上游 AI 服务</span><b>' + (svc.ai_healthy ? "正常" : "未连接") +
      (svc.ai_port ? " · 端口 " + esc(svc.ai_port) : "") + '</b></div>' +
    '<div class="kv-row"><span>网关服务</span><b>' + (svc.gateway_healthy ? "正常" : "未连接") +
      (svc.gateway_port ? " · 端口 " + esc(svc.gateway_port) : "") + '</b></div>' +
    '<div class="kv-row"><span>本机 API 地址</span><b class="mono">' +
      esc(data.local_api_url || "尚未就绪") + '</b></div>' +
    '<div class="kv-row"><span>临时公网隧道</span><b>' +
      (qtUrl ? esc(qtUrl) : "未开启") + '</b></div>' +
    '<div class="kv-row"><span>隧道连接状态</span><b>' + esc(tunnelStateLabel) +
      (qtUrl ? " · 连接数 " + esc(qtConnections) + " · 协议 " + esc(String(qtProtocol).toUpperCase()) : "") +
      '</b></div>' +
    (qtLastError ? '<div class="kv-row"><span>隧道最近错误</span><b class="small">' +
      esc(qtLastError) + '</b></div>' : "") +
    '<div class="kv-row"><span>扩展目录</span><b class="mono small">' +
      esc(data.extension_dir || "未找到") + '</b></div>' +
    (data.wizard_completed ? '<div class="kv-row"><span>向导状态</span><b>已完成</b></div>' : "") +
    (errorKeys.length ? '<div class="kv-row"><span>提示</span><b class="small">' +
      esc(errorKeys.map(function (k) { return errors[k]; }).join("；")) + '</b></div>' : "");

  $("tunnel-btn").textContent = data.tunnel_active ? "停止临时公网隧道" : "开启临时公网隧道";
  const protocolSelect = $("tunnel-protocol");
  if (protocolSelect) {
    protocolSelect.value = data.cloudflared_protocol || qtProtocol || "auto";
  }

  const accounts = Array.isArray(data.accounts) ? data.accounts : [];
  $("accounts-body").innerHTML = accounts.length
    ? accounts.map(function (account) {
        return '<div class="list-item"><div><b>' + esc(account.name || "Google 账号") + '</b>' +
          '<span class="sub-line">' + esc(account.email || "") + " · " + esc(account.tier || "Free") +
          '</span></div><span class="tag ok">已导入</span></div>';
      }).join("")
    : '<div class="empty">还没有导入 Google 账号，请点击下方按钮登录添加。</div>';

  const keys = Array.isArray(data.api_keys) ? data.api_keys : [];
  $("keys-body").innerHTML = keys.length
    ? keys.map(function (key, index) {
        const disabled = Number(key.status) === 2;
        const kid = Number(key.id);
        return '<div class="list-item"><div><b>' + esc(key.name || "API Key") + '</b>' +
          '<span class="sub-line key-value">' + esc(key.key || "") + '</span></div>' +
          '<div class="row-actions" style="margin-top:0">' +
          '<button class="btn ghost" onclick="copyKey(' + index + ')">复制</button>' +
          '<button class="btn" onclick="toggleKey(' + kid + ')">' + (disabled ? "启用" : "停用") +
          '</button></div></div>';
      }).join("")
    : '<div class="empty">还没有分发密钥，输入名称后点击“创建密钥”。</div>';

  const proxy = data.proxy || {};
  $("proxy-mode").value = proxy.mode || "auto";
  if (proxy.mode === "custom") { $("proxy-url").value = proxy.url || ""; }
  const suggestions = Array.isArray(proxy.suggestions) ? proxy.suggestions : [];
  $("proxy-hint").innerHTML =
    "系统检测到的代理：" + esc(proxy.system || "无") +
    " · 当前生效：" + esc(proxy.effective || "直连") +
    (suggestions.length
      ? '<div class="chips">' + suggestions.map(function (item, index) {
          return '<span class="chip" onclick="useSuggestion(' + index + ')">' + esc(item) + '</span>';
        }).join("") + '</div>'
      : "");
  onProxyModeChange();
}

function onProxyModeChange() {
  const mode = $("proxy-mode").value;
  const input = $("proxy-url");
  input.disabled = mode !== "custom";
  if (mode !== "custom") { input.value = ""; }
}
function useSuggestion(index) {
  const suggestions = (pageState.data && pageState.data.proxy && pageState.data.proxy.suggestions) || [];
  if (suggestions[index]) {
    $("proxy-mode").value = "custom";
    $("proxy-url").disabled = false;
    $("proxy-url").value = suggestions[index];
  }
}

async function saveProxy(doTest, doSave) {
  const mode = $("proxy-mode").value;
  const proxyUrl = $("proxy-url").value.trim();
  if (mode === "custom" && !proxyUrl) { toast("请填写自定义代理地址", "err"); return; }
  const body = { mode: mode, proxy_url: mode === "custom" ? proxyUrl : "", test: Boolean(doTest), save: Boolean(doSave), restart: true };
  try {
    const result = await api("/api/desktop/proxy", body);
    renderProxyResult(result);
    toast(result.message || "完成", "ok");
    await refreshState();
  } catch (err) {
    toast(err.message, "err");
  }
}
function renderProxyResult(result) {
  const el = $("proxy-result");
  const test = result && result.test;
  if (!test) { el.className = "result hidden"; return; }
  el.className = "result " + (test.ok ? "ok" : "err");
  el.textContent = test.ok
    ? "连接 Google AI Studio 成功" + (test.latency_ms ? "（" + test.latency_ms + " ms）" : "")
    : "测通失败：" + (test.error || "未知错误");
}

async function startLogin(mode) {
  try {
    const result = await api("/api/desktop/login/" + mode, {});
    toast(result.message || "已开始登录采集", "ok");
    pollLogin();
  } catch (err) {
    if (err.payload && err.payload.busy) {
      toast("已有登录任务进行中", "err");
      pollLogin();
    } else {
      toast(err.message, "err");
    }
  }
}
function pollLogin() {
  if (pageState.loginTimer) { clearInterval(pageState.loginTimer); }
  pageState.loginTimer = setInterval(loadLoginStatus, 2000);
  loadLoginStatus();
}
function renderLogin(status) {
  const el = $("login-progress");
  if (!status || (status.status === "idle" && !status.running)) {
    el.className = "progress hidden";
    return;
  }
  const labelMap = {
    running: "进行中", success: "导入成功", error: "失败", cancelled: "已取消", timeout: "超时", waiting: "等待登录"
  };
  const label = labelMap[status.status] || status.status || "";
  const parts = [];
  parts.push("<b>" + esc(label) + "</b>");
  if (status.mode) { parts.push(status.mode === "edge" ? "Edge 自动导入" : "内嵌登录窗口"); }
  if (status.phase && status.phase !== status.status) { parts.push(esc(status.phase)); }
  if (status.message) { parts.push(esc(status.message)); }
  if (status.cookie_count) { parts.push("已读取 Cookie：" + esc(status.cookie_count)); }
  if (status.imported_count) { parts.push("已导入账号：" + esc(status.imported_count)); }
  el.innerHTML = parts.join(" · ");
  el.className = "progress " + (status.running ? "running" : "");
  $("btn-login-webview").disabled = Boolean(status.running);
  $("btn-login-edge").disabled = Boolean(status.running);
}
async function loadLoginStatus() {
  try {
    const status = await api("/api/desktop/login/status");
    pageState.login = status;
    renderLogin(status);
    if (status.running) {
      pageState.loginWasRunning = true;
      if (!pageState.loginTimer) { pageState.loginTimer = setInterval(loadLoginStatus, 2000); }
      return;
    }
    if (pageState.loginWasRunning) {
      pageState.loginWasRunning = false;
      if (pageState.loginTimer) { clearInterval(pageState.loginTimer); pageState.loginTimer = null; }
      if (status.status === "success") {
        toast(status.message || "登录导入成功", "ok");
      } else if (status.status && status.status !== "idle") {
        toast(status.message || "登录采集未完成", "err");
      }
      await refreshState();
    }
  } catch (err) {
    // Transient polling errors are ignored.
  }
}

async function importJson() {
  const textarea = $("cookie-json");
  const text = textarea.value.trim();
  if (!text) { toast("请先粘贴 Cookie JSON", "err"); return; }
  const prefix = $("name-prefix").value.trim() || "Google Account";
  try {
    const result = await api("/api/desktop/accounts/import-json", { cookies: text, name_prefix: prefix });
    toast(result.message || "导入成功", "ok");
    textarea.value = "";
    await refreshState();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function createKey() {
  const input = $("key-name");
  const name = input.value.trim();
  if (!name) { toast("请填写密钥名称", "err"); return; }
  try {
    const result = await api("/api/desktop/keys/create", { name: name });
    input.value = "";
    toast(result.message || "密钥已创建", "ok");
    await refreshState();
  } catch (err) {
    toast(err.message, "err");
  }
}
async function toggleKey(id) {
  try {
    const result = await api("/api/desktop/keys/toggle", { id: id });
    toast(result.message || "已更新", "ok");
    await refreshState();
  } catch (err) {
    toast(err.message, "err");
  }
}
function copyKey(index) {
  const keys = (pageState.data && pageState.data.api_keys) || [];
  if (!keys[index]) { return; }
  copyText(keys[index].key || "");
}
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制到剪贴板", "ok");
  } catch (err) {
    toast("复制失败，请手动复制", "err");
  }
}

async function toggleTunnel() {
  const active = Boolean(pageState.data && pageState.data.tunnel_active);
  const protocolEl = $("tunnel-protocol");
  const protocol = protocolEl ? protocolEl.value : "auto";
  try {
    const body = active ? {} : { protocol: protocol };
    const result = await api(active ? "/api/desktop/tunnel/stop" : "/api/desktop/tunnel/start", body);
    toast(result.message || (active ? "已停止" : "已开启"), "ok");
    await refreshState();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function openFolder(target) {
  try {
    const result = await api("/api/desktop/actions/open-folder", { target: target });
    toast(result.message || "已打开目录", "ok");
  } catch (err) {
    toast(err.message, "err");
  }
}
async function markWizardDone() {
  try {
    const result = await api("/api/desktop/actions/wizard-done", {});
    toast(result.message || "向导已完成", "ok");
    await refreshState();
  } catch (err) {
    toast(err.message, "err");
  }
}
async function openAdmin() {
  try {
    const result = await api("/api/desktop/actions/open-admin", {});
    if (!result.handled && result.url) {
      window.location.href = result.url;
    } else {
      toast("已在主窗口打开统一 Web 控制台", "ok");
    }
  } catch (err) {
    toast(err.message, "err");
  }
}

refreshState();
loadLoginStatus();
setInterval(function () {
  if (!pageState.loginWasRunning) { refreshState(); }
}, 8000);
</script>
</body>
</html>
"""
