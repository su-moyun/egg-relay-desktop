"""Background keepalive & auto-recapture daemon for embedded WebView2 sessions.

Adapts the Edge extension's watchdog/proactive-refresh/self-healing cookie pull
mechanism (``extension/edge-cookie-sync/src/shared.js`` + ``background.js``) to
the desktop app's embedded WebView2 login profile (``webview_login``).

Plain-text cookies are never persisted by this module; only SHA-256
fingerprints and non-sensitive operational metadata are written to
``<user_data>/webview_keepalive_state.json`` using ``write_private_text``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

import httpx

from .config_init import (
    DesktopSettings,
    WEBVIEW_PROACTIVE_REFRESH_DEFAULT,
    WEBVIEW_PROACTIVE_REFRESH_MAX,
    WEBVIEW_PROACTIVE_REFRESH_MIN,
    normalize_webview_proactive_refresh_minutes,
)
from .constants import CORE_SESSION_COOKIES
from .error_messages import format_error, humanize_error
from .login_window import launch_login_window
from .paths import AppPaths
from .process_guard import ProcessGuard
from .secrets_mgr import write_private_text

_LOGGER = logging.getLogger(__name__)

KEEPALIVE_STATE_FILE_NAME = "webview_keepalive_state.json"
WEBVIEW_PROFILE_DIR_NAME = "webview_login"
BACKOFF_BASE_SECONDS = 5 * 60
BACKOFF_MAX_SECONDS = 30 * 60


class CookieFingerprints(NamedTuple):
    """SHA-256 hex fingerprints of core session cookies and all kept cookies."""

    core: str
    full: str


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_cookie_fingerprints(
    cookies: Iterable[Mapping[str, Any]],
) -> CookieFingerprints:
    """Compute SHA-256 core and full cookie fingerprints matching ``shared.js``."""
    by_name: dict[str, str] = {}
    for item in cookies:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or item.get("Name") or "").strip()
        value = str(item.get("value") or item.get("Value") or "").strip()
        if not name or not value:
            continue
        if name not in by_name:
            by_name[name] = value

    core_pairs = [
        f"{name}={by_name[name]}"
        for name in CORE_SESSION_COOKIES
        if name in by_name
    ]
    all_pairs = [f"{name}={by_name[name]}" for name in sorted(by_name)]
    return CookieFingerprints(
        core=_sha256_hex(";".join(core_pairs)),
        full=_sha256_hex(";".join(all_pairs)),
    )


def _state_file_path(paths: AppPaths) -> Path:
    return paths.user_data_dir / KEEPALIVE_STATE_FILE_NAME


def _read_state_file(paths: AppPaths) -> dict[str, Any]:
    target = _state_file_path(paths)
    try:
        if target.is_file():
            decoded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(decoded, dict):
                return decoded
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return {}


def has_webview_profile(
    paths: AppPaths,
    state: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when the ``webview_login`` profile has data or state records a session."""
    profile_dir = paths.browser_profiles_dir / WEBVIEW_PROFILE_DIR_NAME
    try:
        if profile_dir.is_dir() and any(profile_dir.iterdir()):
            return True
    except OSError:
        pass
    state_map = state if isinstance(state, Mapping) else _read_state_file(paths)
    return bool(state_map.get("has_session"))


def _sanitize_account_summary(accounts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in accounts:
        if not isinstance(item, Mapping):
            continue
        cleaned.append(
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "email": str(item.get("email") or ""),
                "auth_user": str(item.get("auth_user") or "0"),
                "tier": str(item.get("tier") or "Free"),
            }
        )
    return cleaned


def _default_state() -> dict[str, Any]:
    return {
        "has_session": False,
        "last_sync_at": 0.0,
        "last_sync_ok": None,
        "last_sync_trigger": "",
        "last_sync_message": "",
        "last_sync_error": "",
        "last_imported_count": 0,
        "last_imported_accounts": [],
        "needs_manual_login": False,
        "consecutive_failures": 0,
        "backoff_until": 0.0,
        "last_check_at": 0.0,
        "last_reason": "",
    }


def _backoff_seconds_for_failures(consecutive_failures: int) -> int:
    """Exponential backoff: 5m -> 10m -> 20m, capped at 30m."""
    n = max(1, int(consecutive_failures))
    return min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** (n - 1)))


class WebViewKeepaliveManager:
    """Background watchdog & cookie refresh coordinator for embedded WebView2."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        settings_getter: Callable[[], DesktopSettings],
        ai_base_getter: Callable[[], str],
        web_password_getter: Callable[[], str],
        proxy_getter: Callable[[], str | None],
        status_getter: Callable[[], Mapping[str, Any]] | None = None,
        login_lock: threading.Lock | None = None,
        is_interactive_login_active: Callable[[], bool] | None = None,
        launch_fn: Callable[..., dict[str, Any]] | None = None,
        poll_interval: float = 60.0,
        now_fn: Callable[[], float] | None = None,
        http_client_factory: Callable[..., httpx.Client] | None = None,
    ) -> None:
        self.paths = paths
        self._settings_getter = settings_getter
        self._ai_base_getter = ai_base_getter
        self._web_password_getter = web_password_getter
        self._proxy_getter = proxy_getter
        self._status_getter = status_getter or (lambda: {})
        self._login_lock = login_lock if login_lock is not None else threading.Lock()
        self._is_interactive_login_active = is_interactive_login_active or (lambda: False)
        self._launch_fn = launch_fn or launch_login_window
        self._poll_interval = max(0.05, float(poll_interval))
        self._now_fn = now_fn or time.time
        self._http_client_factory = http_client_factory

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_guard: ProcessGuard | None = None
        self._running_sync = False
        self._cancelled_current = False

        self._state: dict[str, Any] = _default_state()
        loaded = _read_state_file(self.paths)
        if loaded:
            for key in self._state:
                if key in loaded:
                    self._state[key] = loaded[key]

    # ------------------------------------------------------------------ state IO

    @property
    def state_file(self) -> Path:
        return _state_file_path(self.paths)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return bool(self._thread is not None and self._thread.is_alive())

    @property
    def is_sync_active(self) -> bool:
        with self._lock:
            return bool(self._running_sync)

    def _save_state_locked(self) -> None:
        try:
            write_private_text(
                self.state_file,
                json.dumps(self._state, ensure_ascii=False, indent=2),
            )
        except OSError as exc:
            _LOGGER.warning("保存内置浏览器保活状态失败: %s", exc)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable status snapshot (never includes cookies/secrets)."""
        try:
            settings = self._settings_getter()
        except Exception:  # noqa: BLE001
            settings = DesktopSettings()
        enabled = bool(getattr(settings, "webview_keepalive_enabled", True))
        proactive_minutes = normalize_webview_proactive_refresh_minutes(
            getattr(
                settings,
                "webview_proactive_refresh_minutes",
                WEBVIEW_PROACTIVE_REFRESH_DEFAULT,
            )
        )
        with self._lock:
            st = dict(self._state)
            running_sync = bool(self._running_sync)
            daemon_running = bool(self._thread is not None and self._thread.is_alive())
        has_profile = has_webview_profile(self.paths, st)
        return {
            "enabled": enabled,
            "proactive_refresh_minutes": proactive_minutes,
            "has_profile": has_profile,
            "has_session": bool(st.get("has_session")),
            "running": running_sync,
            "daemon_running": daemon_running,
            "needs_manual_login": bool(st.get("needs_manual_login")),
            "last_sync_at": float(st.get("last_sync_at") or 0.0),
            "last_sync_ok": st.get("last_sync_ok"),
            "last_sync_trigger": str(st.get("last_sync_trigger") or ""),
            "last_sync_message": str(st.get("last_sync_message") or ""),
            "last_sync_error": str(st.get("last_sync_error") or ""),
            "last_imported_count": int(st.get("last_imported_count") or 0),
            "last_imported_accounts": list(st.get("last_imported_accounts") or []),
            "consecutive_failures": int(st.get("consecutive_failures") or 0),
            "backoff_until": float(st.get("backoff_until") or 0.0),
            "last_check_at": float(st.get("last_check_at") or 0.0),
            "last_reason": str(st.get("last_reason") or ""),
            "log_path": str(self.paths.logs_dir / "login-window.log"),
        }

    # ------------------------------------------------------------------ external hooks

    def record_interactive_login_success(
        self,
        accounts: Sequence[Mapping[str, Any]],
        imported_count: int | None = None,
    ) -> dict[str, Any]:
        """Clear logged-out/failure states after a foreground WebView2 sign-in succeeds."""
        cleaned = _sanitize_account_summary(accounts)
        count = int(imported_count) if imported_count is not None else len(cleaned)
        now = float(self._now_fn())
        with self._lock:
            self._state.update(
                {
                    "has_session": True,
                    "needs_manual_login": False,
                    "last_sync_at": now,
                    "last_sync_ok": True,
                    "last_sync_trigger": "interactive_login",
                    "last_sync_message": f"内嵌登录成功，已导入 {count} 个账号",
                    "last_sync_error": "",
                    "last_imported_count": count,
                    "last_imported_accounts": cleaned,
                    "consecutive_failures": 0,
                    "backoff_until": 0.0,
                    "last_reason": "interactive_login",
                }
            )
            self._save_state_locked()
        return self.snapshot()

    def cancel_active_run(self) -> bool:
        """Terminate any active silent WebView2 subprocess so foreground login can proceed."""
        with self._lock:
            guard = self._active_guard
            was_running = bool(self._running_sync or guard is not None)
            if was_running:
                self._cancelled_current = True
            self._active_guard = None
        if guard is not None:
            with contextlib.suppress(Exception):
                guard.close()
        return was_running

    # ------------------------------------------------------------------ daemon lifecycle

    def _loop(self) -> None:
        while not self._stop_event.wait(self._poll_interval):
            if self._stop_event.is_set():
                break
            try:
                self.run_once(trigger="periodic", force=False)
            except Exception:  # noqa: BLE001 - background thread must never crash
                _LOGGER.exception("内置浏览器保活巡检异常")

    def start(self) -> None:
        """Start the background keepalive daemon thread (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._loop,
                name="egg-relay-webview-keepalive",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the daemon thread immediately and terminate any active silent child."""
        self._stop_event.set()
        self.cancel_active_run()
        with self._lock:
            thread = self._thread
            self._thread = None
        if (
            thread is not None
            and thread is not threading.current_thread()
            and thread.is_alive()
        ):
            thread.join(timeout=max(0.2, float(timeout)))

    # ------------------------------------------------------------------ local status probe

    def _query_aistudio_status(self) -> dict[str, Any]:
        """Inspect local ``aistudio-api`` ``/api/accounts`` and ``/rotation``."""
        try:
            runtime_status = self._status_getter() or {}
        except Exception:  # noqa: BLE001
            runtime_status = {}
        if isinstance(runtime_status, Mapping):
            if runtime_status.get("running") is False or runtime_status.get("ai_healthy") is False:
                return {"online": False, "accounts": [], "rotation_accounts": {}}

        ai_base = str(self._ai_base_getter() or "").strip().rstrip("/")
        password = str(self._web_password_getter() or "").strip()
        if not ai_base or not password:
            return {"online": False, "accounts": [], "rotation_accounts": {}}

        base = ai_base if "://" in ai_base else f"http://{ai_base}"
        headers = {
            "Authorization": f"Bearer {password}",
            "Accept": "application/json",
        }
        try:
            if self._http_client_factory is not None:
                client_cm = self._http_client_factory()
            else:
                client_cm = httpx.Client(trust_env=False, timeout=5.0)
            with client_cm as client:
                acc_resp = client.get(f"{base}/api/accounts", headers=headers)
                if acc_resp.status_code >= 400:
                    return {"online": False, "accounts": [], "rotation_accounts": {}}
                raw_accounts = acc_resp.json()
                if isinstance(raw_accounts, list):
                    accounts = [item for item in raw_accounts if isinstance(item, Mapping)]
                elif isinstance(raw_accounts, Mapping) and isinstance(
                    raw_accounts.get("accounts"), list
                ):
                    accounts = [
                        item
                        for item in raw_accounts["accounts"]
                        if isinstance(item, Mapping)
                    ]
                else:
                    accounts = []

                rotation_accounts: dict[str, Any] = {}
                try:
                    rot_resp = client.get(f"{base}/rotation", headers=headers)
                    if rot_resp.status_code < 400:
                        raw_rot = rot_resp.json()
                        if isinstance(raw_rot, Mapping) and isinstance(
                            raw_rot.get("accounts"), Mapping
                        ):
                            rotation_accounts = dict(raw_rot["accounts"])
                except Exception:  # noqa: BLE001
                    rotation_accounts = {}

                return {
                    "online": True,
                    "accounts": accounts,
                    "rotation_accounts": rotation_accounts,
                }
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("查询本地 aistudio-api 状态失败: %s", exc)
            return {"online": False, "accounts": [], "rotation_accounts": {}}

    # ------------------------------------------------------------------ core watchdog

    def run_once(
        self,
        trigger: str = "auto",
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run one inspection cycle and silently refresh/re-import cookies when needed."""
        now = float(self._now_fn())
        settings = self._settings_getter()
        enabled = bool(getattr(settings, "webview_keepalive_enabled", True))
        interval_minutes = max(
            WEBVIEW_PROACTIVE_REFRESH_MIN,
            min(
                WEBVIEW_PROACTIVE_REFRESH_MAX,
                normalize_webview_proactive_refresh_minutes(
                    getattr(
                        settings,
                        "webview_proactive_refresh_minutes",
                        WEBVIEW_PROACTIVE_REFRESH_DEFAULT,
                    )
                ),
            ),
        )

        if not force and not enabled:
            return {
                "ok": True,
                "skipped": True,
                "reason": "disabled",
                "state": self.snapshot(),
            }

        with self._lock:
            state_copy = dict(self._state)

        if not has_webview_profile(self.paths, state_copy):
            if not force:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "no_webview_session",
                    "state": self.snapshot(),
                }
            msg = format_error(
                "尚未通过内置浏览器登录过 Google 账号",
                "请先点击「添加 Google 账号（内嵌登录）」完成一次登录，之后即可自动保活与后台重拉",
            )
            return {
                "ok": False,
                "skipped": False,
                "reason": "no_webview_session",
                "message": msg,
                "log_path": str(self.paths.logs_dir / "login-window.log"),
                "state": self.snapshot(),
            }

        if self._is_interactive_login_active():
            if force:
                msg = format_error(
                    "当前正在进行前台登录窗口操作",
                    "请先完成或关闭当前登录窗口后再执行后台重拉",
                )
                return {
                    "ok": False,
                    "skipped": True,
                    "busy": True,
                    "reason": "interactive_login_active",
                    "message": msg,
                    "log_path": str(self.paths.logs_dir / "login-window.log"),
                    "state": self.snapshot(),
                }
            return {
                "ok": True,
                "skipped": True,
                "reason": "interactive_login_active",
                "state": self.snapshot(),
            }

        if bool(state_copy.get("needs_manual_login")) and not force:
            return {
                "ok": True,
                "skipped": True,
                "reason": "needs_manual_login",
                "state": self.snapshot(),
            }

        if not self._login_lock.acquire(blocking=False):
            if force:
                msg = format_error(
                    "已有登录或后台同步任务正在进行",
                    "请稍候片刻等待当前任务结束后再试",
                )
                return {
                    "ok": False,
                    "skipped": True,
                    "busy": True,
                    "reason": "busy",
                    "message": msg,
                    "log_path": str(self.paths.logs_dir / "login-window.log"),
                    "state": self.snapshot(),
                }
            return {
                "ok": True,
                "skipped": True,
                "reason": "busy",
                "state": self.snapshot(),
            }

        try:
            if self._is_interactive_login_active():
                return {
                    "ok": not force,
                    "skipped": True,
                    "busy": bool(force),
                    "reason": "interactive_login_active",
                    "message": (
                        format_error(
                            "当前正在进行前台登录窗口操作",
                            "请先完成或关闭当前登录窗口后再试",
                        )
                        if force
                        else ""
                    ),
                    "state": self.snapshot(),
                }

            status = self._query_aistudio_status()
            if not status.get("online"):
                if force:
                    msg = format_error(
                        "本地 AI 服务尚未就绪或离线",
                        "请稍候数秒等待服务启动完成后再重试后台重拉",
                    )
                    return {
                        "ok": False,
                        "skipped": True,
                        "reason": "server_offline",
                        "message": msg,
                        "log_path": str(self.paths.logs_dir / "login-window.log"),
                        "state": self.snapshot(),
                    }
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "server_offline",
                    "state": self.snapshot(),
                }

            accounts = status.get("accounts") or []
            rotation_accounts = status.get("rotation_accounts") or {}
            rot_values = [
                st for st in rotation_accounts.values() if isinstance(st, Mapping)
            ]
            server_empty = len(accounts) == 0
            has_expired = any(bool(st.get("session_expired")) for st in rot_values)
            has_cooldown = any(
                float(st.get("cooldown_remaining") or 0) > 0 for st in rot_values
            )

            with self._lock:
                self._state["last_check_at"] = now
                last_sync_at = float(self._state.get("last_sync_at") or 0.0)
                last_sync_ok = self._state.get("last_sync_ok")
                needs_manual_login = bool(self._state.get("needs_manual_login"))
                backoff_until = float(self._state.get("backoff_until") or 0.0)

            proactive_due = (
                (not has_cooldown)
                and last_sync_at > 0
                and (now - last_sync_at >= interval_minutes * 60)
            )
            retry_due = (
                (last_sync_ok is False)
                and (not needs_manual_login)
                and (now >= backoff_until)
            )

            if not force:
                if needs_manual_login:
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": "needs_manual_login",
                        "state": self.snapshot(),
                    }
                if last_sync_ok is False and now < backoff_until:
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": "backoff",
                        "state": self.snapshot(),
                    }
                should_sync = bool(
                    has_expired or server_empty or proactive_due or retry_due
                )
                if not should_sync:
                    skip_reason = (
                        "cooldown_deferred"
                        if (
                            has_cooldown
                            and last_sync_at > 0
                            and (now - last_sync_at >= interval_minutes * 60)
                        )
                        else "up_to_date"
                    )
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": skip_reason,
                        "state": self.snapshot(),
                    }

            if force:
                sync_reason = trigger or "manual"
            elif has_expired:
                sync_reason = "session_expired"
            elif server_empty:
                sync_reason = "server_empty"
            elif proactive_due:
                sync_reason = "proactive"
            elif retry_due:
                sync_reason = "retry"
            else:
                sync_reason = trigger or "auto"

            pre_refresh = bool(proactive_due or has_expired or force)
            ai_base = str(self._ai_base_getter() or "").strip().rstrip("/")
            web_password = str(self._web_password_getter() or "").strip()
            proxy_url = self._proxy_getter()

            guard = ProcessGuard()
            with self._lock:
                self._active_guard = guard
                self._running_sync = True
                self._cancelled_current = False

            result: dict[str, Any]
            try:
                result = self._launch_fn(
                    self.paths,
                    ai_base_url=ai_base,
                    web_password=web_password,
                    proxy_url=proxy_url,
                    silent=True,
                    pre_refresh=pre_refresh,
                    guard=guard,
                )
            except Exception as exc:  # noqa: BLE001
                result = {
                    "ok": False,
                    "status": "error",
                    "logged_out": False,
                    "message": humanize_error(
                        exc,
                        category="login",
                        context="启动后台静默刷新失败",
                    ),
                    "accounts": [],
                    "imported_count": 0,
                }
            finally:
                with self._lock:
                    cancelled = bool(self._cancelled_current)
                    self._cancelled_current = False
                    self._running_sync = False
                    if self._active_guard is guard:
                        self._active_guard = None
                with contextlib.suppress(Exception):
                    guard.close()

            finish_now = float(self._now_fn())
            ok = bool(result.get("ok"))
            logged_out = bool(
                result.get("logged_out") or result.get("status") == "logged_out"
            )
            imported_accounts = result.get("accounts")
            if not isinstance(imported_accounts, list):
                imported_accounts = []
            cleaned_accounts = _sanitize_account_summary(imported_accounts)
            imported_count = int(
                result.get("imported_count") or len(cleaned_accounts)
            )
            raw_msg = str(result.get("message") or "").strip()

            if ok:
                summary_msg = (
                    raw_msg or f"后台同步成功，已刷新 {imported_count} 个 Google 账号"
                )
                with self._lock:
                    self._state.update(
                        {
                            "has_session": True,
                            "needs_manual_login": False,
                            "last_sync_at": finish_now,
                            "last_sync_ok": True,
                            "last_sync_trigger": sync_reason,
                            "last_sync_message": summary_msg,
                            "last_sync_error": "",
                            "last_imported_count": imported_count,
                            "last_imported_accounts": cleaned_accounts,
                            "consecutive_failures": 0,
                            "backoff_until": 0.0,
                            "last_reason": sync_reason,
                        }
                    )
                    self._save_state_locked()
                return {
                    "ok": True,
                    "skipped": False,
                    "logged_out": False,
                    "reason": sync_reason,
                    "pre_refresh": pre_refresh,
                    "accounts": cleaned_accounts,
                    "imported_count": imported_count,
                    "message": summary_msg,
                    "log_path": str(self.paths.logs_dir / "login-window.log"),
                    "state": self.snapshot(),
                }

            if cancelled:
                return {
                    "ok": False,
                    "skipped": True,
                    "logged_out": False,
                    "cancelled": True,
                    "reason": "cancelled",
                    "message": "后台同步已让位于前台登录窗口",
                    "log_path": str(self.paths.logs_dir / "login-window.log"),
                    "state": self.snapshot(),
                }

            if logged_out:
                err_msg = raw_msg or format_error(
                    "内置浏览器 Google 登录态已退出",
                    "请点击「添加 Google 账号（内嵌登录）」重新登录一次",
                )
                with self._lock:
                    self._state.update(
                        {
                            "needs_manual_login": True,
                            "last_sync_at": finish_now,
                            "last_sync_ok": False,
                            "last_sync_trigger": sync_reason,
                            "last_sync_message": err_msg,
                            "last_sync_error": err_msg,
                            "backoff_until": 0.0,
                            "last_reason": "logged_out",
                        }
                    )
                    self._save_state_locked()
                return {
                    "ok": False,
                    "skipped": False,
                    "logged_out": True,
                    "reason": "logged_out",
                    "pre_refresh": pre_refresh,
                    "message": err_msg,
                    "log_path": str(self.paths.logs_dir / "login-window.log"),
                    "state": self.snapshot(),
                }

            err_msg = humanize_error(
                raw_msg or "后台静默同步 Cookie 失败",
                category="login",
                context="后台静默同步 Cookie 失败",
            )
            with self._lock:
                failures = int(self._state.get("consecutive_failures") or 0) + 1
                backoff_sec = _backoff_seconds_for_failures(failures)
                self._state.update(
                    {
                        "last_sync_at": finish_now,
                        "last_sync_ok": False,
                        "last_sync_trigger": sync_reason,
                        "last_sync_message": err_msg,
                        "last_sync_error": err_msg,
                        "consecutive_failures": failures,
                        "backoff_until": finish_now + backoff_sec,
                        "last_reason": sync_reason,
                    }
                )
                self._save_state_locked()
            return {
                "ok": False,
                "skipped": False,
                "logged_out": False,
                "reason": sync_reason,
                "pre_refresh": pre_refresh,
                "message": err_msg,
                "backoff_seconds": backoff_sec,
                "log_path": str(self.paths.logs_dir / "login-window.log"),
                "state": self.snapshot(),
            }
        finally:
            self._login_lock.release()
