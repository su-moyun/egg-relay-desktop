"""Channel B: embedded WebView2 login window (runs in its own subprocess).

The parent process never passes secrets on the command line. It writes a
protected temporary JSON parameter file (owner-only ACL via
:func:`secrets_mgr.write_private_text`), launches
``worker_entry --login-window --params-file <path>`` and waits for the child
to write a result JSON file and exit.

Inside the child, the login window:
    * uses an isolated ``storage_path`` with ``private_mode=False``;
    * sets ``WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--proxy-server=...`` before
      creating the WebView2 control when a non-direct proxy is configured;
    * collects cookies from all three Google domains via pythonnet on the
      WinForms UI thread (``CoreWebView2.CookieManager.GetCookiesAsync``),
      falling back to ``window.get_cookies()`` when needed;
    * polls every 2 seconds for a logged-in AI Studio page + credentials,
      imports into aistudio-api and writes the account summary to the result
      file, then closes the window.

The login window is intended for interactive Google sign-in, so it runs in the
foreground subprocess and is assigned to the parent's :class:`ProcessGuard`
job object.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets as _secrets
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .config_init import build_worker_base_env
from .constants import GOOGLE_COOKIE_URLS
from .cookie_capture import (
    AI_STUDIO_URL,
    DEFAULT_NAME_PREFIX,
    collect_cookies_by_source,
    filter_cookies,
    format_cookie,
    has_login_credentials,
    import_cookies_to_aistudio,
    is_aistudio_logged_in_url,
    is_login_redirect_url,
)
from .error_messages import format_error, humanize_error
from .paths import AppPaths, is_frozen, resolve_app_paths
from .process_guard import ProcessGuard
from .proxy import normalize_proxy_url
from .secrets_mgr import write_private_text

_LOGGER = logging.getLogger(__name__)

LOGIN_PARAMS_ENV = "EGG_RELAY_LOGIN_PARAMS"
LOGIN_PARAMS_PREFIX = "login-params-"
LOGIN_RESULT_PREFIX = "login-result-"
DEFAULT_LOGIN_TIMEOUT = 600.0
DEFAULT_SILENT_LOGIN_TIMEOUT = 45.0
SILENT_LOAD_WAIT_SECONDS = 12.0
SILENT_REFRESH_WAIT_SECONDS = 2.0
SILENT_FLUSH_WAIT_SECONDS = 0.5
ROTATE_COOKIES_PAGE_URL = (
    "https://accounts.google.com/RotateCookiesPage?origin=https://aistudio.google.com&yt_pid=1"
)
ADD_SESSION_URL = (
    "https://accounts.google.com/AddSession?continue=https://aistudio.google.com/"
)
LOGIN_POLL_INTERVAL = 2.0
LOGIN_WINDOW_TITLE = "登录 Google AI Studio（支持多账号） - Egg Relay"
_WEBVIEW_PROXY_ENV = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"
_DIRECT_PROXY_TOKENS = frozenset({"", "direct", "none", "off"})


def _is_stale_probe_error(message: str) -> bool:
    """Return True when probe-import failed with HTTP 400 stale/invalid cookies."""
    text = str(message or "")
    low = text.lower()
    has_400 = "400" in low or "未探测到有效已登录" in text
    has_hint = (
        "未探测到有效已登录" in text
        or "cookie" in low
        or "失效" in text
        or "过期" in text
    )
    return bool(has_400 and has_hint)


# ---------------------------------------------------------------------------
# WebView2 / pywebview cookie normalization helpers (pure, unit-testable)
# ---------------------------------------------------------------------------


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _normalize_same_site_webview(raw: Any) -> str:
    if raw is None:
        return "unspecified"
    if isinstance(raw, (int, float)):
        # CoreWebView2CookieSameSiteKind: 0=None/unset, 1=Lax, 2=Strict.
        value = int(raw)
        if value == 1:
            return "lax"
        if value == 2:
            return "strict"
        return "unspecified"
    text = str(raw).strip().lower()
    if text in ("1", "lax"):
        return "lax"
    if text in ("2", "strict"):
        return "strict"
    if text in ("none", "no_restriction", "no_restriction"):
        return "no_restriction"
    return "unspecified"


def _extract_expires_value(raw: Any) -> Any:
    """Normalize a .NET/WebView2 expiry (DateTime, epoch or string) for the parser."""
    if raw is None:
        return None
    if isinstance(raw, (int, float, str)):
        return raw
    try:
        year = int(getattr(raw, "Year"))
        if year <= 1:
            return "0001-01-01T00:00:00Z"
        text = raw.ToUniversalTime().ToString("o")
        return str(text)
    except Exception:  # noqa: BLE001 - fall back to string representation
        return str(raw)


def _morsel_to_raw(morsel: Any, fallback_name: str = "") -> dict[str, Any]:
    """Convert a ``SimpleCookie`` Morsel (or dict) into a raw cookie mapping."""
    has_morsel_attrs = hasattr(morsel, "key") and hasattr(morsel, "value")
    if not has_morsel_attrs and isinstance(morsel, Mapping):
        return dict(morsel)

    def _attr(key: str) -> str:
        try:
            return str(morsel[key])
        except Exception:  # noqa: BLE001
            return ""

    name = str(getattr(morsel, "key", "") or fallback_name)
    value = str(getattr(morsel, "value", ""))
    return {
        "name": name,
        "value": value,
        "domain": _attr("domain"),
        "path": _attr("path") or "/",
        "expires": _attr("expires"),
        "secure": _truthy(_attr("secure")),
        "httpOnly": _truthy(_attr("httponly")),
        "sameSite": _attr("samesite"),
    }


def normalize_window_get_cookies(raw_cookies: Any) -> list[dict[str, Any]]:
    """Normalize ``window.get_cookies()`` output (SimpleCookie/Morsel/dict list).

    pywebview returns a list of ``http.cookies.SimpleCookie`` objects (each
    mapping a single cookie name to a Morsel) or dicts on other backends.
    """
    if raw_cookies is None:
        return []
    if isinstance(raw_cookies, Mapping):
        raw_cookies = [raw_cookies]
    if not isinstance(raw_cookies, (list, tuple)):
        raw_cookies = [raw_cookies]

    normalized: list[dict[str, Any]] = []
    for item in raw_cookies:
        if item is None:
            continue
        if hasattr(item, "key") and hasattr(item, "value"):
            normalized.append(_morsel_to_raw(item, str(getattr(item, "key", ""))))
            continue
        if isinstance(item, Mapping):
            if "name" in item:
                normalized.append(dict(item))
                continue
            # Mapping of name -> Morsel / value.
            for name, value in item.items():
                if hasattr(value, "value") and hasattr(value, "key"):
                    normalized.append(_morsel_to_raw(value, str(name)))
                else:
                    normalized.append(
                        {"name": str(name), "value": str(value or "")}
                    )
            continue
        values = getattr(item, "values", None)
        if callable(values):
            try:
                for morsel in item.values():
                    normalized.append(
                        _morsel_to_raw(
                            morsel, str(getattr(morsel, "key", "") or "")
                        )
                    )
                continue
            except Exception:  # noqa: BLE001
                pass
        if hasattr(item, "key") and hasattr(item, "value"):
            normalized.append(_morsel_to_raw(item, str(getattr(item, "key", ""))))
    return normalized


# ---------------------------------------------------------------------------
# Startup params / result files
# ---------------------------------------------------------------------------


def build_login_params(
    *,
    ai_url: str,
    web_password: str,
    proxy: str | None = None,
    storage_dir: Path | str,
    result_file: Path | str,
    start_url: str = AI_STUDIO_URL,
    timeout: float | None = None,
    name_prefix: str = DEFAULT_NAME_PREFIX,
    silent: bool = False,
    pre_refresh: bool = False,
    auto_import: bool = False,
) -> dict[str, Any]:
    """Build the JSON-serializable startup parameter mapping."""
    is_silent = bool(silent)
    effective_timeout = (
        float(timeout)
        if timeout is not None
        else (DEFAULT_SILENT_LOGIN_TIMEOUT if is_silent else DEFAULT_LOGIN_TIMEOUT)
    )
    return {
        "ai_url": str(ai_url or "").strip(),
        "web_password": str(web_password or "").strip(),
        "proxy": (str(proxy).strip() if proxy else ""),
        "storage_dir": str(storage_dir),
        "result_file": str(result_file),
        "start_url": str(start_url or AI_STUDIO_URL),
        "timeout": effective_timeout,
        "name_prefix": str(name_prefix or DEFAULT_NAME_PREFIX),
        "silent": is_silent,
        "pre_refresh": bool(pre_refresh),
        "auto_import": bool(auto_import),
    }


def load_login_params_file(params_file: Path | str) -> dict[str, Any]:
    """Read and immediately delete the protected login params JSON file."""
    path = Path(params_file)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取登录参数文件: {exc}") from exc
    finally:
        with contextlib.suppress(OSError):
            path.unlink()
    if not isinstance(data, dict):
        raise ValueError("登录参数文件格式无效")
    return data


def write_login_result(result_file: Path | str | None, result: Mapping[str, Any]) -> Path | None:
    """Persist the login result JSON with owner-only permissions."""
    if not result_file:
        return None
    target = Path(result_file)
    payload = dict(result)
    payload.setdefault(
        "timestamp", datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    )
    try:
        return write_private_text(
            target, json.dumps(payload, ensure_ascii=False, indent=2)
        )
    except OSError as exc:
        _LOGGER.warning("写入登录结果文件失败: %s", exc)
        return None


def _effective_pythonpath(paths: AppPaths) -> str:
    parts: list[str] = []
    desktop_src = Path(__file__).resolve().parent.parent  # desktop/src
    if not is_frozen() and desktop_src.is_dir():
        parts.append(str(desktop_src))
    existing = str(os.environ.get("PYTHONPATH") or "")
    for item in existing.split(os.pathsep):
        if item and item not in parts:
            parts.append(item)
    return os.pathsep.join(parts)


def _login_window_command(params_file: Path, python_executable: str) -> list[str]:
    if is_frozen():
        return [
            python_executable,
            "--login-window",
            "--params-file",
            str(params_file),
        ]
    return [
        python_executable,
        "-m",
        "egg_relay_desktop.worker_entry",
        "--login-window",
        "--params-file",
        str(params_file),
    ]


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        with contextlib.suppress(Exception):
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
    else:
        with contextlib.suppress(Exception):
            import signal

            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    with contextlib.suppress(Exception):
        proc.wait(timeout=5.0)
    if proc.poll() is None:
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=3.0)


def launch_login_window(
    paths: AppPaths | None = None,
    *,
    ai_base_url: str,
    web_password: str,
    proxy_url: str | None = None,
    storage_dir: Path | str | None = None,
    timeout: float | None = None,
    name_prefix: str = DEFAULT_NAME_PREFIX,
    guard: ProcessGuard | None = None,
    python_executable: str | None = None,
    base_env: Mapping[str, str] | None = None,
    result_file: Path | str | None = None,
    params_file: Path | str | None = None,
    start_url: str = AI_STUDIO_URL,
    silent: bool = False,
    pre_refresh: bool = False,
    auto_import: bool = False,
) -> dict[str, Any]:
    """Spawn the ``--login-window`` subprocess and wait for its result.

    Secrets are written to a protected temp JSON file and removed after use.
    The spawned process is assigned to ``guard`` (a temporary
    :class:`ProcessGuard` is created when none is supplied). Waiting is bounded
    by ``timeout``; on timeout the whole process tree is terminated.
    """
    resolved = paths or resolve_app_paths()
    resolved.ensure_user_dirs()

    ai_url = str(ai_base_url or "").strip().rstrip("/")
    password = str(web_password or "").strip()
    if not ai_url:
        raise ValueError("ai_base_url 不能为空")
    if not password:
        raise ValueError("web_password 不能为空")

    is_silent = bool(silent)
    effective_timeout = (
        float(timeout)
        if timeout is not None
        else (DEFAULT_SILENT_LOGIN_TIMEOUT if is_silent else DEFAULT_LOGIN_TIMEOUT)
    )

    token = _secrets.token_hex(8)
    params_path = (
        Path(params_file)
        if params_file is not None
        else resolved.tmp_dir / f"{LOGIN_PARAMS_PREFIX}{token}.json"
    )
    result_path = (
        Path(result_file)
        if result_file is not None
        else resolved.tmp_dir / f"{LOGIN_RESULT_PREFIX}{token}.json"
    )
    with contextlib.suppress(OSError):
        result_path.unlink()

    profile_dir = (
        Path(storage_dir)
        if storage_dir is not None
        else resolved.browser_profiles_dir / "webview_login"
    )
    params = build_login_params(
        ai_url=ai_url,
        web_password=password,
        proxy=proxy_url,
        storage_dir=profile_dir,
        result_file=result_path,
        start_url=start_url,
        timeout=effective_timeout,
        name_prefix=name_prefix,
        silent=is_silent,
        pre_refresh=bool(pre_refresh),
        auto_import=bool(auto_import),
    )
    write_private_text(
        params_path, json.dumps(params, ensure_ascii=False, indent=2)
    )

    env = dict(base_env) if base_env is not None else build_worker_base_env()
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    pythonpath = _effective_pythonpath(resolved)
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    env.pop(LOGIN_PARAMS_ENV, None)

    command = _login_window_command(
        params_path, python_executable or sys.executable
    )
    popen_kwargs: dict[str, Any] = {
        "env": env,
        "cwd": str(resolved.user_data_dir),
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )
    else:
        popen_kwargs["start_new_session"] = True

    owns_guard = guard is None
    active_guard = guard if guard is not None else ProcessGuard()
    proc: subprocess.Popen[bytes] | None = None
    timed_out = False
    try:
        log_path = resolved.logs_dir / "login-window.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = log_path.open("ab")
        popen_kwargs["stdout"] = log_handle
        popen_kwargs["stderr"] = log_handle
        try:
            proc = subprocess.Popen(command, **popen_kwargs)
            active_guard.assign_process(proc)
            deadline = time.monotonic() + max(5.0, float(effective_timeout))
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.2)
            if proc.poll() is None:
                timed_out = True
                _kill_process_tree(proc)
        finally:
            with contextlib.suppress(Exception):
                log_handle.close()
        returncode = proc.poll() if proc is not None else -1
    except Exception as exc:  # noqa: BLE001 - surface as structured result
        with contextlib.suppress(Exception):
            if proc is not None:
                _kill_process_tree(proc)
        return {
            "ok": False,
            "status": "error",
            "message": f"启动内嵌登录窗口失败: {exc}",
            "accounts": [],
            "imported_count": 0,
            "exit_code": -1,
        }
    finally:
        with contextlib.suppress(OSError):
            params_path.unlink()
        if owns_guard:
            with contextlib.suppress(Exception):
                active_guard.close()

    if timed_out:
        with contextlib.suppress(OSError):
            result_path.unlink()
        return {
            "ok": False,
            "status": "timeout",
            "message": (
                "后台静默刷新 Cookie 等待超时"
                if is_silent
                else "内嵌登录窗口等待超时"
            ),
            "accounts": [],
            "imported_count": 0,
            "exit_code": returncode,
        }

    result: dict[str, Any] = {}
    if result_path.is_file():
        try:
            decoded = json.loads(result_path.read_text(encoding="utf-8"))
            if isinstance(decoded, dict):
                result = decoded
        except (OSError, ValueError, json.JSONDecodeError):
            result = {}
    with contextlib.suppress(OSError):
        result_path.unlink()

    if not result:
        if returncode == 0:
            result = {
                "ok": True,
                "status": "success",
                "message": "内嵌登录窗口已完成",
                "accounts": [],
                "imported_count": 0,
            }
        elif returncode == 3:
            result = {
                "ok": False,
                "status": "logged_out",
                "logged_out": True,
                "message": format_error(
                    "内置浏览器 Google 登录态已退出",
                    "请点击「添加 Google 账号（内嵌登录）」重新登录一次",
                ),
                "accounts": [],
                "imported_count": 0,
            }
        elif returncode == 2:
            result = {
                "ok": False,
                "status": "cancelled",
                "message": "已关闭登录窗口，未导入账号",
                "accounts": [],
                "imported_count": 0,
            }
        else:
            result = {
                "ok": False,
                "status": "error",
                "message": f"内嵌登录窗口异常退出 (exit={returncode})",
                "accounts": [],
                "imported_count": 0,
            }
    result["exit_code"] = returncode
    return result


# ---------------------------------------------------------------------------
# Worker side: login window controller
# ---------------------------------------------------------------------------


def _apply_webview2_proxy_env(proxy: str | None) -> str:
    """Set ``WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`` for non-direct proxies."""
    raw = str(proxy or "").strip()
    if raw.lower() in _DIRECT_PROXY_TOKENS:
        return ""
    normalized = normalize_proxy_url(raw)
    if not normalized:
        return ""
    if normalized.startswith("socks5h://"):
        normalized = "socks5://" + normalized[len("socks5h://") :]
    flag = f"--proxy-server={normalized}"
    existing = str(os.environ.get(_WEBVIEW_PROXY_ENV) or "").strip()
    if flag not in existing.split():
        os.environ[_WEBVIEW_PROXY_ENV] = (
            f"{existing} {flag}".strip() if existing else flag
        )
    return normalized


def _menu_classes(webview_module: Any) -> tuple[Any, Any, Any] | None:
    menu_mod = getattr(webview_module, "menu", None)
    if menu_mod is None:
        return None
    menu_cls = getattr(menu_mod, "Menu", None)
    action_cls = getattr(menu_mod, "MenuAction", None) or getattr(
        menu_mod, "MenuItem", None
    )
    separator_cls = getattr(menu_mod, "MenuSeparator", None) or getattr(
        menu_mod, "Separator", None
    )
    if menu_cls is None or action_cls is None:
        return None
    return menu_cls, action_cls, separator_cls


class _LoginApi:
    """JS bridge exposed as ``window.pywebview.api`` inside the login window."""

    def __init__(self, controller: LoginWindowController) -> None:
        self._controller = controller

    def sync_now(self) -> dict[str, Any]:
        self._controller.request_manual_sync()
        return {
            "ok": True,
            "message": "正在提取全部账号 Cookie，请稍候...",
            "state": self._controller.banner_state(),
        }

    def add_account(self) -> dict[str, Any]:
        state = self._controller.request_add_account()
        return {
            "ok": True,
            "message": "正在跳转到 Google 添加账号页面...",
            "state": state,
        }

    def set_auto_import(self, enabled: bool) -> dict[str, Any]:
        state = self._controller.set_auto_import(bool(enabled))
        return {
            "ok": True,
            "auto_import": bool(state["auto_import"]),
            "state": state,
        }

    def get_state(self) -> dict[str, Any]:
        return self._controller.banner_state()


class LoginWindowController:
    """Owns the embedded WebView2 login window and its cookie polling loop."""

    def __init__(self, params: Mapping[str, Any]) -> None:
        self.ai_url = str(params.get("ai_url") or "").strip().rstrip("/")
        self.web_password = str(params.get("web_password") or "").strip()
        self.proxy = str(params.get("proxy") or "").strip()
        self.storage_dir = Path(str(params.get("storage_dir") or "")).expanduser()
        self.result_file = params.get("result_file")
        self.start_url = str(params.get("start_url") or AI_STUDIO_URL)
        self.silent = bool(params.get("silent", False))
        self.pre_refresh = bool(params.get("pre_refresh", False))
        self._auto_import_enabled = bool(params.get("auto_import", False))
        default_timeout = (
            DEFAULT_SILENT_LOGIN_TIMEOUT if self.silent else DEFAULT_LOGIN_TIMEOUT
        )
        self.timeout = float(params.get("timeout") or default_timeout)
        self.name_prefix = str(
            params.get("name_prefix") or DEFAULT_NAME_PREFIX
        )
        self._poll_interval = float(
            params.get("poll_interval") or LOGIN_POLL_INTERVAL
        )
        self._silent_load_wait = float(
            params.get("silent_load_wait") or SILENT_LOAD_WAIT_SECONDS
        )
        self._silent_refresh_wait = float(
            params.get("silent_refresh_wait") or SILENT_REFRESH_WAIT_SECONDS
        )
        raw_flush_wait = params.get("silent_flush_wait")
        self._silent_flush_wait = (
            SILENT_FLUSH_WAIT_SECONDS
            if raw_flush_wait is None
            else max(0.0, float(raw_flush_wait))
        )
        if not self.ai_url:
            raise ValueError("ai_url 不能为空")
        if not self.web_password:
            raise ValueError("web_password 不能为空")
        if self.proxy.lower() not in _DIRECT_PROXY_TOKENS:
            # Validate early so bad config fails before opening the window.
            self.proxy = normalize_proxy_url(self.proxy) or ""

        self._window: Any = None
        self._stop_event = threading.Event()
        self._done_event = threading.Event()
        self._loaded_event = threading.Event()
        self._manual_sync_event = threading.Event()
        self._state_lock = threading.Lock()
        self._last_cookie_count = 0
        self._last_attempt_fingerprint = ""
        self._last_attempt_at = 0.0
        self._last_message = ""
        self._detected_logged_in = False
        self._importing_now = False
        self._last_error = ""
        self._result: dict[str, Any] = {
            "ok": False,
            "status": "cancelled",
            "message": "登录窗口已关闭，未导入账号",
            "accounts": [],
            "imported_count": 0,
            "cookie_count": 0,
        }

    # ------------------------------------------------------------------ properties

    @property
    def result(self) -> dict[str, Any]:
        with self._state_lock:
            return dict(self._result)

    @property
    def window(self) -> Any:
        return self._window

    def banner_state(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot for the floating multi-account bar."""
        with self._state_lock:
            ready = bool(self._detected_logged_in)
            cookie_count = int(self._last_cookie_count)
            auto_import = bool(self._auto_import_enabled)
            importing = bool(self._importing_now)
            last_error = str(self._last_error or "")
            last_message = str(self._last_message or "")

        if importing:
            status_text = "正在探测并提取全部已登录 Google 账号，请稍候..."
        elif last_error:
            status_text = last_error
        elif ready:
            if auto_import:
                status_text = "已检测到登录！正在自动提取全部账号并导入..."
            else:
                status_text = (
                    "已检测到登录！可继续点『+ 添加其他账号』添加更多账号，"
                    "全部登完后点『提取全部账号并完成』"
                )
        elif last_message:
            status_text = last_message
        else:
            status_text = (
                "请在页面中登录 Google 账号，支持点『+ 添加其他账号』连续登录多个账号"
            )
        return {
            "ready": ready,
            "cookie_count": cookie_count,
            "auto_import": auto_import,
            "importing": importing,
            "status_text": status_text,
            "last_error": last_error,
            "add_session_url": ADD_SESSION_URL,
        }

    # ------------------------------------------------------------------ lifecycle

    def request_manual_sync(self) -> None:
        """Trigger an immediate cookie extraction (from JS bridge/menu)."""
        self._manual_sync_event.set()

    def request_add_account(self) -> dict[str, Any]:
        """Switch to Google AddSession so the user can add another account."""
        with self._state_lock:
            self._auto_import_enabled = False
            self._last_attempt_fingerprint = ""
            self._last_attempt_at = 0.0
            self._last_error = ""
            self._last_message = (
                "已切换到 Google 添加账号页面，全部登完后点『提取全部账号并完成』"
            )
        window = self._window
        if window is not None:
            loader = getattr(window, "load_url", None)
            if callable(loader):
                with contextlib.suppress(Exception):
                    loader(ADD_SESSION_URL)
            else:
                evaluator = getattr(window, "evaluate_js", None)
                if callable(evaluator):
                    target_js = json.dumps(ADD_SESSION_URL)
                    with contextlib.suppress(Exception):
                        evaluator(f"window.location.href = {target_js};")
        self._refresh_login_banner()
        return self.banner_state()

    def set_auto_import(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable automatic import + window close upon login detection."""
        with self._state_lock:
            self._auto_import_enabled = bool(enabled)
        self._refresh_login_banner()
        return self.banner_state()

    def toggle_auto_import(self) -> dict[str, Any]:
        """Toggle automatic import + window close mode."""
        with self._state_lock:
            self._auto_import_enabled = not self._auto_import_enabled
        self._refresh_login_banner()
        return self.banner_state()

    def request_stop(self) -> None:
        self._stop_event.set()

    def _close_window(self) -> None:
        window = self._window
        if window is None:
            return
        for action in ("destroy", "hide"):
            method = getattr(window, action, None)
            if callable(method):
                try:
                    method()
                    break
                except Exception:  # noqa: BLE001
                    continue

    def run(self) -> dict[str, Any]:
        """Create the WebView2 window, run pywebview and return the result."""
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        _apply_webview2_proxy_env(self.proxy)

        import webview  # imported lazily so tests/headless can import module

        icon_path = ""
        paths = resolve_app_paths()
        for candidate in (paths.icon_ico, paths.icon_png):
            if candidate is not None and candidate.is_file():
                icon_path = str(candidate)
                break

        api = _LoginApi(self)
        menu = None
        if not self.silent:
            classes = _menu_classes(webview)
            if classes is not None:
                menu_cls, action_cls, separator_cls = classes
                items: list[Any] = [
                    action_cls("我已登录，立即提取全部账号", self.request_manual_sync),
                    action_cls("+ 添加其他账号", self.request_add_account),
                    action_cls("开启/关闭自动导入关窗", self.toggle_auto_import),
                    action_cls("取消登录并关闭窗口", self._request_cancel),
                ]
                if separator_cls is not None:
                    items.insert(3, separator_cls())
                with contextlib.suppress(Exception):
                    menu = [menu_cls("工具", items)]

        create_kwargs: dict[str, Any] = {
            "title": LOGIN_WINDOW_TITLE,
            "url": self.start_url,
            "js_api": api,
            "width": 1000,
            "height": 780,
            "min_size": (780, 560),
            "confirm_close": False,
            "text_select": True,
            "background_color": "#FFFFFF",
        }
        if self.silent:
            create_kwargs["hidden"] = True
        window = None
        try:
            if menu is not None:
                window = webview.create_window(menu=menu, **create_kwargs)
            else:
                window = webview.create_window(**create_kwargs)
        except TypeError:
            # Older pywebview without create_window(menu=...) or hidden=... support.
            fallback_kwargs = dict(create_kwargs)
            fallback_kwargs.pop("hidden", None)
            window = webview.create_window(**fallback_kwargs)
        self._window = window
        window.events.loaded += self._on_loaded
        window.events.closed += self._on_closed

        poll_target = self._run_silent_poll_loop if self.silent else self._poll_loop
        poll_thread = threading.Thread(
            target=poll_target,
            name="egg-relay-login-poll",
            daemon=True,
        )
        poll_thread.start()

        start_kwargs: dict[str, Any] = {
            "private_mode": False,
            "storage_path": str(self.storage_dir),
        }
        if icon_path and not self.silent:
            start_kwargs["icon"] = icon_path
        try:
            webview.start(**start_kwargs)
        finally:
            self._stop_event.set()
            self._done_event.set()
            poll_thread.join(timeout=2.0)
        return self.result

    def _request_cancel(self) -> None:
        with self._state_lock:
            if self._result.get("status") != "success":
                self._result = {
                    "ok": False,
                    "status": "cancelled",
                    "message": "已取消登录并关闭窗口",
                    "accounts": [],
                    "imported_count": 0,
                    "cookie_count": self._last_cookie_count,
                }
        self._stop_event.set()
        self._close_window()

    def _on_closed(self) -> None:
        self._stop_event.set()
        self._done_event.set()

    def _on_loaded(self) -> None:
        self._loaded_event.set()
        if not self.silent:
            self._inject_login_banner()
            self._refresh_login_banner()

    # ------------------------------------------------------------------ UI helpers

    def _refresh_login_banner(self) -> None:
        """Push current multi-account login bar state into the page."""
        window = self._window
        if window is None or self.silent:
            return
        evaluator = getattr(window, "evaluate_js", None)
        if not callable(evaluator):
            return
        payload = json.dumps(self.banner_state(), ensure_ascii=False)
        refresh_js = (
            "(function(state){"
            "try{if(typeof window.__eggUpdateLoginBar==='function'){"
            "window.__eggUpdateLoginBar(state);}}catch(e){}"
            f"}})({payload});"
        )
        with contextlib.suppress(Exception):
            evaluator(refresh_js)

    def _inject_login_banner(self) -> None:
        """Inject the floating multi-account login control bar."""
        window = self._window
        if window is None:
            return
        evaluator = getattr(window, "evaluate_js", None)
        if not callable(evaluator):
            return
        initial_state_js = json.dumps(self.banner_state(), ensure_ascii=False)
        add_session_js = json.dumps(ADD_SESSION_URL, ensure_ascii=False)
        banner_js = f"""
(function(initialState, defaultAddSessionUrl) {{
  try {{
    var currentAddUrl = defaultAddSessionUrl;
    window.__eggUpdateLoginBar = function(state) {{
      try {{
        var s = state || {{}};
        if (s.add_session_url) currentAddUrl = s.add_session_url;
        var statusEl = document.getElementById('egg-relay-login-status');
        var syncBtn = document.getElementById('egg-relay-btn-sync');
        var addBtn = document.getElementById('egg-relay-btn-add');
        var autoChk = document.getElementById('egg-relay-chk-auto');
        if (statusEl) {{
          var text = s.status_text || (
            s.ready
              ? '已检测到登录！可继续点『+ 添加其他账号』添加更多账号，全部登完后点『提取全部账号并完成』'
              : '请在页面中登录 Google 账号，支持点『+ 添加其他账号』连续登录多个账号'
          );
          statusEl.textContent = text;
          statusEl.style.color = s.last_error ? '#fecaca' : (s.ready ? '#bbf7d0' : '#e2e8f0');
        }}
        if (syncBtn) {{
          syncBtn.disabled = Boolean(s.importing);
          if (s.importing) {{
            syncBtn.textContent = '正在提取全部账号...';
            syncBtn.style.background = '#475569';
          }} else if (s.ready) {{
            syncBtn.textContent = '提取全部账号并完成';
            syncBtn.style.background = '#16a34a';
          }} else {{
            syncBtn.textContent = '我已登录，立即提取全部账号';
            syncBtn.style.background = '#1d4ed8';
          }}
        }}
        if (addBtn) {{
          addBtn.disabled = Boolean(s.importing);
        }}
        if (autoChk) {{
          autoChk.checked = Boolean(s.auto_import);
        }}
      }} catch (e) {{}}
    }};

    var existing = document.getElementById('egg-relay-login-bar');
    if (existing) {{
      window.__eggUpdateLoginBar(initialState);
      return;
    }}

    var bar = document.createElement('div');
    bar.id = 'egg-relay-login-bar';
    bar.style.cssText = 'position:fixed;z-index:2147483647;left:50%;bottom:16px;' +
      'transform:translateX(-50%);max-width:94vw;padding:10px 14px;border-radius:14px;' +
      'background:rgba(15,23,42,0.95);color:#fff;font:13px/1.4 system-ui,sans-serif;' +
      'box-shadow:0 8px 28px rgba(0,0,0,.35);display:flex;flex-wrap:wrap;' +
      'align-items:center;gap:10px;border:1px solid rgba(148,163,184,0.35);';

    var statusEl = document.createElement('span');
    statusEl.id = 'egg-relay-login-status';
    statusEl.style.cssText = 'flex:1 1 260px;min-width:220px;color:#e2e8f0;';

    var syncBtn = document.createElement('button');
    syncBtn.id = 'egg-relay-btn-sync';
    syncBtn.type = 'button';
    syncBtn.textContent = '我已登录，立即提取全部账号';
    syncBtn.style.cssText = 'border:none;border-radius:999px;padding:7px 14px;' +
      'background:#1d4ed8;color:#fff;font:600 13px/1.2 system-ui,sans-serif;' +
      'cursor:pointer;white-space:nowrap;';
    syncBtn.onclick = function() {{
      try {{
        if (window.pywebview && window.pywebview.api && window.pywebview.api.sync_now) {{
          syncBtn.disabled = true;
          syncBtn.textContent = '正在提取全部账号...';
          window.pywebview.api.sync_now();
        }}
      }} catch (e) {{}}
    }};

    var addBtn = document.createElement('button');
    addBtn.id = 'egg-relay-btn-add';
    addBtn.type = 'button';
    addBtn.textContent = '+ 添加其他账号';
    addBtn.style.cssText = 'border:1px solid rgba(148,163,184,0.55);border-radius:999px;' +
      'padding:7px 12px;background:#334155;color:#fff;font:500 13px/1.2 system-ui,sans-serif;' +
      'cursor:pointer;white-space:nowrap;';
    addBtn.onclick = function() {{
      try {{
        if (window.pywebview && window.pywebview.api && window.pywebview.api.add_account) {{
          window.pywebview.api.add_account();
        }} else {{
          window.location.href = currentAddUrl;
        }}
      }} catch (e) {{
        window.location.href = currentAddUrl;
      }}
    }};

    var autoLabel = document.createElement('label');
    autoLabel.style.cssText = 'display:inline-flex;align-items:center;gap:5px;' +
      'color:#cbd5e1;font-size:12px;cursor:pointer;user-select:none;white-space:nowrap;';
    var autoChk = document.createElement('input');
    autoChk.id = 'egg-relay-chk-auto';
    autoChk.type = 'checkbox';
    autoChk.checked = false;
    autoChk.onchange = function() {{
      try {{
        if (window.pywebview && window.pywebview.api && window.pywebview.api.set_auto_import) {{
          window.pywebview.api.set_auto_import(Boolean(autoChk.checked));
        }}
      }} catch (e) {{}}
    }};
    var autoText = document.createElement('span');
    autoText.textContent = '自动提取关窗';
    autoLabel.appendChild(autoChk);
    autoLabel.appendChild(autoText);

    bar.appendChild(statusEl);
    bar.appendChild(syncBtn);
    bar.appendChild(addBtn);
    bar.appendChild(autoLabel);
    (document.body || document.documentElement).appendChild(bar);
    window.__eggUpdateLoginBar(initialState);
  }} catch (e) {{}}
}})({initial_state_js}, {add_session_js});
"""
        with contextlib.suppress(Exception):
            evaluator(banner_js)

    def _current_url(self) -> str:
        window = self._window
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
        try:
            url = window.evaluate_js("window.location.href")
            return str(url or "")
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------------ CookieManager

    @staticmethod
    def _find_core_webview(native: Any) -> Any:
        candidates = [
            getattr(native, "browser", None),
            getattr(native, "webview", None),
            getattr(native, "web_view", None),
            native,
        ]
        for obj in candidates:
            if obj is None:
                continue
            core = getattr(obj, "CoreWebView2", None)
            if core is not None:
                return core
            for attr in ("webview", "web_view", "browser"):
                nested = getattr(obj, attr, None)
                if nested is None:
                    continue
                core = getattr(nested, "CoreWebView2", None)
                if core is not None:
                    return core
        return None

    @staticmethod
    def _invoke_on_ui(native: Any, func: Any) -> None:
        """Run ``func`` on the WinForms UI thread, waiting briefly for completion."""
        invoke_required = bool(getattr(native, "InvokeRequired", False))
        if not invoke_required:
            func()
            return
        try:
            from System import Func, Type

            native.Invoke(Func[Type](func))
            return
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"无法在 UI 线程执行 Cookie 查询: {exc}") from exc

    @staticmethod
    def _core_cookie_to_raw(cookie: Any) -> dict[str, Any]:
        return {
            "name": str(getattr(cookie, "Name", "") or ""),
            "value": str(getattr(cookie, "Value", "") or ""),
            "domain": str(getattr(cookie, "Domain", "") or ""),
            "path": str(getattr(cookie, "Path", "/") or "/"),
            "expires": _extract_expires_value(getattr(cookie, "Expires", None)),
            "session": bool(getattr(cookie, "IsSession", False)),
            "secure": bool(getattr(cookie, "IsSecure", False)),
            "httpOnly": bool(getattr(cookie, "IsHttpOnly", False)),
            "sameSite": _normalize_same_site_webview(
                getattr(cookie, "SameSite", None)
            ),
        }

    def _collect_cookie_manager(self, url: str, timeout: float = 9.0) -> list[dict[str, Any]]:
        """Query ``CoreWebView2.CookieManager.GetCookiesAsync(url)`` on the UI thread."""
        window = self._window
        native = getattr(window, "native", None) if window is not None else None
        if native is None:
            raise RuntimeError("WebView2 窗口尚未就绪")

        holder: dict[str, Any] = {}

        def _on_ui() -> None:
            try:
                from System.Windows.Forms import Application

                core = self._find_core_webview(native)
                if core is None:
                    raise RuntimeError("未找到 WebView2 CoreWebView2 实例")
                manager = core.CookieManager
                task = manager.GetCookiesAsync(url)
                deadline = time.monotonic() + timeout
                while not bool(task.IsCompleted) and time.monotonic() < deadline:
                    Application.DoEvents()
                    time.sleep(0.01)
                if not bool(task.IsCompleted):
                    raise TimeoutError("GetCookiesAsync 超时")
                if bool(task.IsFaulted):
                    raise RuntimeError(f"GetCookiesAsync 失败: {task.Exception}")
                cookie_list = task.Result
                items: list[dict[str, Any]] = []
                count = int(getattr(cookie_list, "Count", 0) or 0)
                if count:
                    for index in range(count):
                        items.append(self._core_cookie_to_raw(cookie_list[index]))
                else:
                    try:
                        for cookie in cookie_list:
                            items.append(self._core_cookie_to_raw(cookie))
                    except Exception:  # noqa: BLE001
                        pass
                holder["items"] = items
            except Exception as exc:  # noqa: BLE001
                holder["error"] = exc

        self._invoke_on_ui(native, _on_ui)
        if "error" in holder:
            raise RuntimeError(str(holder["error"]))
        return list(holder.get("items") or [])

    def _collect_window_get_cookies(self) -> list[dict[str, Any]]:
        window = self._window
        if window is None:
            return []
        getter = getattr(window, "get_cookies", None)
        if not callable(getter):
            return []
        try:
            raw = getter()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("window.get_cookies() 兜底失败: %s", exc)
            return []
        return normalize_window_get_cookies(raw)

    def collect_cookies(self) -> list[dict[str, Any]]:
        """Collect filtered Google cookies from all three domains.

        Primary path: pythonnet CookieManager queries for each domain URL.
        Fallback path: ``window.get_cookies()`` merged when primary results
        are missing or lack login credentials.
        """
        buckets: dict[str, list[dict[str, Any]]] = {}
        errors: list[str] = []
        for url in GOOGLE_COOKIE_URLS:
            try:
                buckets[url] = self._collect_cookie_manager(url)
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
                buckets[url] = []
        if errors:
            _LOGGER.debug("CookieManager 部分查询失败: %s", errors)
        cookies = collect_cookies_by_source(buckets)

        if not has_login_credentials(cookies):
            fallback_raw = self._collect_window_get_cookies()
            if fallback_raw:
                try:
                    current_url = self._current_url()
                except Exception:  # noqa: BLE001
                    current_url = ""
                fallback_filtered = filter_cookies(
                    fallback_raw,
                    source_url=(
                        current_url
                        if current_url.startswith("http")
                        else None
                    ),
                    dedup="name",
                )
                seen = {
                    (
                        str(item.get("name") or ""),
                        str(item.get("domain") or "").lower(),
                        str(item.get("path") or "/"),
                    )
                    for item in cookies
                }
                for item in fallback_filtered:
                    key = (
                        str(item.get("name") or ""),
                        str(item.get("domain") or "").lower(),
                        str(item.get("path") or "/"),
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    cookies.append(item)
        return cookies

    # ------------------------------------------------------------------ polling / import

    def _do_import(self, cookies: Sequence[Mapping[str, Any]]) -> bool:
        with self._state_lock:
            self._importing_now = True
            self._last_error = ""
        self._refresh_login_banner()
        try:
            accounts = import_cookies_to_aistudio(
                self.ai_url,
                self.web_password,
                list(cookies),
                self.name_prefix,
            )
        except Exception as exc:  # noqa: BLE001 - keep window open for retry
            message = str(exc)
            _LOGGER.warning("内嵌登录窗口导入失败: %s", message)
            with self._state_lock:
                self._importing_now = False
                self._last_error = message
                self._last_message = message
                self._result = {
                    "ok": False,
                    "status": "error",
                    "message": message,
                    "accounts": [],
                    "imported_count": 0,
                    "cookie_count": len(cookies),
                }
            self._refresh_login_banner()
            return False
        imported_count = len(accounts)
        message = f"成功导入 {imported_count} 个 Google 账号"
        with self._state_lock:
            self._importing_now = False
            self._last_error = ""
            self._last_message = message
            self._result = {
                "ok": True,
                "status": "success",
                "message": message,
                "accounts": accounts,
                "imported_count": imported_count,
                "cookie_count": len(cookies),
            }
        self._refresh_login_banner()
        self._stop_event.set()
        self._done_event.set()
        with contextlib.suppress(Exception):
            write_login_result(self.result_file, self.result)
        self._close_window()
        return True

    def _cookie_fingerprint(self, cookies: Sequence[Mapping[str, Any]]) -> str:
        pairs = sorted(
            f"{item.get('name')}={item.get('value')}" for item in cookies
        )
        return "|".join(pairs)

    def _set_waiting_result(self, message: str, cookie_count: int) -> None:
        with self._state_lock:
            if self._result.get("status") == "success":
                return
            self._last_message = message
            self._result = {
                "ok": False,
                "status": "waiting",
                "message": message,
                "accounts": [],
                "imported_count": 0,
                "cookie_count": cookie_count,
            }

    def _wait_for_next_poll(self) -> bool:
        """Wait up to ``_poll_interval``; return True if stopped, wake early on manual sync."""
        deadline = time.monotonic() + max(0.001, self._poll_interval)
        while not self._stop_event.is_set():
            if self._manual_sync_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._stop_event.wait(min(0.1, remaining)):
                return True
        return True

    def _poll_loop(self) -> None:
        deadline = time.monotonic() + max(30.0, self.timeout)
        while not self._stop_event.is_set():
            if time.monotonic() >= deadline:
                with self._state_lock:
                    self._result = {
                        "ok": False,
                        "status": "timeout",
                        "message": "等待 Google 登录超时，请重新打开登录窗口",
                        "accounts": [],
                        "imported_count": 0,
                        "cookie_count": self._last_cookie_count,
                    }
                self._stop_event.set()
                self._close_window()
                return

            manual = self._manual_sync_event.is_set()
            if manual:
                self._manual_sync_event.clear()

            if not manual:
                current_url = self._current_url()
                if not is_aistudio_logged_in_url(current_url):
                    with self._state_lock:
                        detected = self._detected_logged_in
                        auto_import = self._auto_import_enabled
                    if detected:
                        message = (
                            "正在添加其他账号，登录完成后点底部『提取全部账号并完成』"
                        )
                    elif auto_import:
                        message = "请在窗口中完成 Google 登录（停留在 AI Studio 后自动采集）"
                    else:
                        message = (
                            "请在窗口中完成 Google 登录（支持点『+ 添加其他账号』添加多个账号，"
                            "全部登完后点『提取全部账号并完成』）"
                        )
                    self._set_waiting_result(message, self._last_cookie_count)
                    self._refresh_login_banner()
                    if self._wait_for_next_poll():
                        return
                    continue

            try:
                cookies = self.collect_cookies()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("登录窗口采集 Cookie 失败: %s", exc)
                err_msg = f"读取 Cookie 失败: {exc}"
                with self._state_lock:
                    self._last_error = err_msg
                self._set_waiting_result(err_msg, self._last_cookie_count)
                self._refresh_login_banner()
                if self._wait_for_next_poll():
                    return
                continue

            self._last_cookie_count = len(cookies)
            if not has_login_credentials(cookies):
                with self._state_lock:
                    self._detected_logged_in = False
                self._set_waiting_result(
                    "已检测到页面，但尚未拿到完整登录 Cookie，请确认已登录 Google 账号"
                    if manual
                    else "等待 Google 登录凭据...",
                    self._last_cookie_count,
                )
                self._refresh_login_banner()
                if self._wait_for_next_poll():
                    return
                continue

            with self._state_lock:
                self._detected_logged_in = True
                auto_import_enabled = bool(self._auto_import_enabled)

            if not manual and not auto_import_enabled:
                ready_message = (
                    "已检测到登录！可继续点『+ 添加其他账号』添加更多账号，"
                    "全部登完后点『提取全部账号并完成』"
                )
                self._set_waiting_result(ready_message, self._last_cookie_count)
                self._refresh_login_banner()
                if self._wait_for_next_poll():
                    return
                continue

            fingerprint = self._cookie_fingerprint(cookies)
            now = time.monotonic()
            if (
                not manual
                and fingerprint == self._last_attempt_fingerprint
                and now - self._last_attempt_at < 15.0
            ):
                if self._wait_for_next_poll():
                    return
                continue
            self._last_attempt_fingerprint = fingerprint
            self._last_attempt_at = now
            if self._do_import(cookies):
                return
            if self._wait_for_next_poll():
                return

    def _navigate_and_wait(self, url: str, *, wait_sec: float) -> bool:
        """Navigate WebView2 via ``load_url`` and wait until page load or timeout."""
        window = self._window
        if window is None:
            return False
        loader = getattr(window, "load_url", None)
        if not callable(loader):
            return False
        timeout = min(8.0, max(0.02, float(wait_sec)))
        self._loaded_event.clear()
        try:
            loader(url)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("WebView2 导航到 %s 失败: %s", url, exc)
            return False
        deadline = time.monotonic() + timeout
        while (
            not self._stop_event.is_set()
            and not self._loaded_event.is_set()
            and time.monotonic() < deadline
        ):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._loaded_event.wait(timeout=min(0.1, remaining))
        return not self._stop_event.is_set()

    def _trigger_in_page_refresh(
        self,
        *,
        load_wait: float | None = None,
        refresh_wait: float | None = None,
    ) -> bool:
        """Trigger same-origin Cookie/DBSC rotation via native WebView2 navigation."""
        window = self._window
        if window is None:
            return False
        effective_load_wait = (
            self._silent_load_wait if load_wait is None else load_wait
        )
        effective_refresh_wait = (
            self._silent_refresh_wait if refresh_wait is None else refresh_wait
        )
        nav_wait = min(8.0, max(0.02, float(effective_load_wait)))
        settle_wait = min(2.0, max(0.0, float(effective_refresh_wait)))

        loader = getattr(window, "load_url", None)
        if callable(loader):
            if not self._navigate_and_wait(ROTATE_COOKIES_PAGE_URL, wait_sec=nav_wait):
                return False
            if settle_wait > 0 and self._stop_event.wait(settle_wait):
                return False
            target_url = self.start_url or AI_STUDIO_URL
            return self._navigate_and_wait(target_url, wait_sec=nav_wait)

        # Fallback for legacy pywebview or minimal mocks without load_url.
        evaluator = getattr(window, "evaluate_js", None)
        if not callable(evaluator):
            return False
        try:
            fallback_js = (
                "(function(){try{"
                "if(typeof fetch==='function'){"
                "fetch('https://aistudio.google.com/',{method:'GET',credentials:'include',redirect:'manual'}).catch(function(){});"
                "}"
                "return true;}catch(e){return false;}})();"
            )
            return bool(evaluator(fallback_js))
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("静默页内刷新降级执行失败: %s", exc)
            return False

    def _make_logged_out_result(self, cookie_count: int = 0) -> dict[str, Any]:
        return {
            "ok": False,
            "status": "logged_out",
            "logged_out": True,
            "message": format_error(
                "内置浏览器 Google 登录态已退出",
                "请点击「添加 Google 账号（内嵌登录）」重新登录一次",
            ),
            "accounts": [],
            "imported_count": 0,
            "cookie_count": int(cookie_count),
        }

    def _finish_silent_result(
        self,
        payload: Mapping[str, Any],
        *,
        flush_before_close: bool = False,
    ) -> None:
        final = dict(payload)
        with self._state_lock:
            self._last_message = str(final.get("message") or "")
            self._result = final
        with contextlib.suppress(Exception):
            write_login_result(self.result_file, final)
        if flush_before_close and self._silent_flush_wait > 0:
            self._stop_event.wait(self._silent_flush_wait)
        self._stop_event.set()
        self._done_event.set()
        self._close_window()

    def _run_silent_poll_loop(self) -> None:
        """Background silent refresh & cookie recapture flow for keepalive."""
        load_wait = max(0.0, float(self._silent_load_wait))
        refresh_wait = max(0.0, float(self._silent_refresh_wait))
        load_deadline = time.monotonic() + load_wait
        while (
            not self._stop_event.is_set()
            and not self._loaded_event.is_set()
            and time.monotonic() < load_deadline
        ):
            remaining = load_deadline - time.monotonic()
            if remaining <= 0:
                break
            self._loaded_event.wait(timeout=min(0.1, remaining))
        if self._stop_event.is_set():
            return

        current_url = self._current_url()
        if is_login_redirect_url(current_url):
            retry_delay = min(1.5, refresh_wait)
            if retry_delay > 0 and self._stop_event.wait(retry_delay):
                return
            self._navigate_and_wait(
                self.start_url or AI_STUDIO_URL,
                wait_sec=min(8.0, max(0.02, load_wait)),
            )
            if self._stop_event.is_set():
                return
            current_url = self._current_url()
            if is_login_redirect_url(current_url):
                self._finish_silent_result(
                    self._make_logged_out_result(self._last_cookie_count)
                )
                return

        did_refresh = False
        if self.pre_refresh:
            did_refresh = True
            self._trigger_in_page_refresh(
                load_wait=load_wait,
                refresh_wait=refresh_wait,
            )
            if self._stop_event.is_set():
                return
            if refresh_wait > 0 and self._stop_event.wait(refresh_wait):
                return
            current_url = self._current_url()
            if is_login_redirect_url(current_url):
                self._finish_silent_result(
                    self._make_logged_out_result(self._last_cookie_count),
                    flush_before_close=did_refresh,
                )
                return

        try:
            cookies = self.collect_cookies()
        except Exception as exc:  # noqa: BLE001
            self._finish_silent_result(
                {
                    "ok": False,
                    "status": "error",
                    "logged_out": False,
                    "message": humanize_error(
                        exc, category="login", context="后台读取内置浏览器 Cookie 失败"
                    ),
                    "accounts": [],
                    "imported_count": 0,
                    "cookie_count": self._last_cookie_count,
                },
                flush_before_close=did_refresh,
            )
            return

        self._last_cookie_count = len(cookies)
        if not has_login_credentials(cookies):
            self._finish_silent_result(
                self._make_logged_out_result(self._last_cookie_count),
                flush_before_close=did_refresh,
            )
            return

        try:
            accounts = import_cookies_to_aistudio(
                self.ai_url,
                self.web_password,
                list(cookies),
                self.name_prefix,
            )
        except Exception as first_exc:  # noqa: BLE001
            if not _is_stale_probe_error(str(first_exc)):
                self._finish_silent_result(
                    {
                        "ok": False,
                        "status": "error",
                        "logged_out": False,
                        "message": humanize_error(
                            first_exc,
                            category="login",
                            context="后台重拉 Cookie 导入失败",
                        ),
                        "accounts": [],
                        "imported_count": 0,
                        "cookie_count": self._last_cookie_count,
                    },
                    flush_before_close=did_refresh,
                )
                return

            # One-shot native navigation rotation + recapture retry on HTTP 400 stale probe.
            did_refresh = True
            self._trigger_in_page_refresh(
                load_wait=load_wait,
                refresh_wait=refresh_wait,
            )
            if self._stop_event.is_set():
                return
            if refresh_wait > 0 and self._stop_event.wait(refresh_wait):
                return
            current_url = self._current_url()
            if is_login_redirect_url(current_url):
                self._finish_silent_result(
                    self._make_logged_out_result(self._last_cookie_count),
                    flush_before_close=did_refresh,
                )
                return
            try:
                cookies = self.collect_cookies()
            except Exception as collect_exc:  # noqa: BLE001
                self._finish_silent_result(
                    {
                        "ok": False,
                        "status": "error",
                        "logged_out": False,
                        "message": humanize_error(
                            collect_exc,
                            category="login",
                            context="后台重试读取内置浏览器 Cookie 失败",
                        ),
                        "accounts": [],
                        "imported_count": 0,
                        "cookie_count": self._last_cookie_count,
                    },
                    flush_before_close=did_refresh,
                )
                return
            self._last_cookie_count = len(cookies)
            if not has_login_credentials(cookies):
                self._finish_silent_result(
                    self._make_logged_out_result(self._last_cookie_count),
                    flush_before_close=did_refresh,
                )
                return
            try:
                accounts = import_cookies_to_aistudio(
                    self.ai_url,
                    self.web_password,
                    list(cookies),
                    self.name_prefix,
                )
            except Exception as retry_exc:  # noqa: BLE001
                if is_login_redirect_url(self._current_url()):
                    self._finish_silent_result(
                        self._make_logged_out_result(self._last_cookie_count),
                        flush_before_close=did_refresh,
                    )
                    return
                self._finish_silent_result(
                    {
                        "ok": False,
                        "status": "error",
                        "logged_out": False,
                        "message": humanize_error(
                            retry_exc,
                            category="login",
                            context="后台重拉 Cookie 导入失败",
                        ),
                        "accounts": [],
                        "imported_count": 0,
                        "cookie_count": self._last_cookie_count,
                    },
                    flush_before_close=did_refresh,
                )
                return

        imported_count = len(accounts)
        self._finish_silent_result(
            {
                "ok": True,
                "status": "success",
                "logged_out": False,
                "message": f"后台同步成功，已刷新 {imported_count} 个 Google 账号",
                "accounts": accounts,
                "imported_count": imported_count,
                "cookie_count": self._last_cookie_count,
            },
            flush_before_close=True,
        )

    def _request_cancel_from_menu(self) -> None:
        self._request_cancel()


# ---------------------------------------------------------------------------
# Worker entry
# ---------------------------------------------------------------------------


def _exit_code_for_result(result: Mapping[str, Any]) -> int:
    if result.get("ok") or result.get("status") == "success":
        return 0
    status = str(result.get("status") or "")
    if status == "logged_out" or result.get("logged_out"):
        return 3
    if status in ("cancelled", "closed", "timeout"):
        return 2
    return 1


def run_login_window(params_file: str | None = None) -> int:
    """Entry point for ``worker_entry --login-window``; returns a process code."""
    source = params_file or (os.environ.get(LOGIN_PARAMS_ENV) or "").strip()
    if not source:
        _LOGGER.error("缺少登录参数文件 (--params-file)")
        return 1
    try:
        params = load_login_params_file(source)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.error("读取登录参数失败: %s", exc)
        return 1

    result_file = params.get("result_file")
    controller: LoginWindowController | None = None
    try:
        controller = LoginWindowController(params)
        result = controller.run()
    except Exception as exc:  # noqa: BLE001
        if controller is not None:
            result = controller.result
        else:
            result = {
                "ok": False,
                "status": "error",
                "message": f"登录窗口启动失败: {exc}",
                "accounts": [],
                "imported_count": 0,
                "cookie_count": 0,
            }
        result = {
            **result,
            "ok": False,
            "status": "error",
            "message": str(exc),
        }
        write_login_result(result_file, result)
        return 1
    write_login_result(result_file, result)
    return _exit_code_for_result(result)
