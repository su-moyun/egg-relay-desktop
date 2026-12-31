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
import re
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .config_init import (
    CLOUDFLARED_PROTOCOLS,
    CLOUDFLARED_PROXY_MODES,
    DesktopSettings,
    load_desktop_settings,
    normalize_appearance,
    normalize_cloudflared_protocol,
    normalize_cloudflared_proxy_mode,
    normalize_webview_proactive_refresh_minutes,
    save_desktop_settings,
)
from .constants import APP_NAME, APP_SLUG, APP_VERSION
from .error_messages import format_error, humanize_error
from .updater import (
    UpdateManager,
    is_allowed_page_url,
    normalize_version_label,
)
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
from .supervisor import RelaySupervisor, find_free_port, inspect_quick_tunnel_log
from .webview_keepalive import WebViewKeepaliveManager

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
    "img-src 'self' https: data:"
)


def _public_appearance(raw: Any) -> dict[str, Any]:
    cleaned = normalize_appearance(raw)
    cleaned.pop("pending_admin_sync", None)
    return cleaned


_VALID_EXPIRE_ACTIONS = frozenset({"delete", "rotate_key", "renew_quota"})


def normalize_purpose(raw: Any) -> str:
    """Normalize optional API key purpose/note text (max 120 chars)."""
    if raw is None or isinstance(raw, bool):
        return ""
    return str(raw).strip()[:120]


def _parse_optional_positive_int(raw: Any, field_name: str) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} 必须是整数")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是整数") from exc
    if val <= 0:
        return None
    return val


def _parse_optional_key_limit(raw: Any, field_name: str) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} 必须是整数")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是整数") from exc
    if val == -1:
        return -1
    if val <= 0:
        return None
    return val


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


def reveal_file_in_explorer(file_path: Path | str) -> None:
    """Open the system file manager with the target file selected."""
    target = Path(file_path)
    if not target.exists():
        raise FileNotFoundError(f"文件不存在: {target}")
    if sys.platform.startswith("win"):
        subprocess.Popen(["explorer.exe", f"/select,{target}"])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target.parent)])


def _now() -> float:
    return round(time.time(), 3)


_WIN_LOG_PATH_RE = re.compile(
    r'([A-Za-z]:(?:\\|/)+(?:[^\\/:*?"<>|\r\n{}\[\]()（）\'"`,;；，。！？】]+(?:\\|/))*[^\\/:*?"<>|\r\n{}\[\]()（）\'"`,;；，。！？】]+\.(?:log|txt))(?=$|[\s"\'`)\]}},;；，。！？）\]】])',
    re.IGNORECASE,
)
_POSIX_LOG_PATH_RE = re.compile(
    r'(?<![A-Za-z0-9_:])(/(?:[^/\r\n{}\[\]()（）\'"`,;；，。！？】\s]+/)*[^/\r\n{}\[\]()（）\'"`,;；，。！？】\s]+\.(?:log|txt))(?=$|[\s"\'`)\]}},;；，。！？）\]】])',
    re.IGNORECASE,
)


def extract_log_path_from_message(message: str) -> str:
    """Extract and normalize a log file path embedded inside an error message."""
    text = str(message or "").strip()
    if not text:
        return ""
    normalized = re.sub(r"(?<!^)\\{2,}", r"\\", text)
    match = _WIN_LOG_PATH_RE.search(normalized)
    if match:
        return re.sub(r"\\{2,}", r"\\", match.group(1)).strip()
    match = _POSIX_LOG_PATH_RE.search(normalized)
    if match:
        return match.group(1).strip()
    return ""


def build_desktop_log_paths(paths: AppPaths) -> dict[str, str]:
    """Return user-facing log file and folder paths exposed by the Hub."""
    return {
        "logs_dir": str(paths.logs_dir),
        "desktop_log": str(paths.logs_dir / "desktop.log"),
        "login_window_log": str(paths.logs_dir / "login-window.log"),
        "supervisor_log": str(paths.logs_dir / "supervisor.log"),
        "gateway_log": str(paths.logs_dir / "gateway.log"),
        "aistudio_log": str(paths.logs_dir / "aistudio-api.log"),
        "cloudflared_dir": str(paths.cloudflared_dir),
        "quick_gw_log": str(paths.cloudflared_dir / "quick-gw.log"),
        "named_gw_log": str(paths.cloudflared_dir / "named-gw.log"),
        "data_dir": str(paths.data_dir),
    }


def resolve_error_log_path(
    message: str,
    paths: AppPaths,
    *,
    error_code: str = "",
    category: str = "",
) -> str:
    """Resolve the best log file or folder path to copy for an error message."""
    extracted = extract_log_path_from_message(message)
    if extracted:
        return extracted
    text = str(message or "").lower()
    code = str(error_code or "").lower()
    cat = str(category or "").lower()
    log_map = build_desktop_log_paths(paths)
    if (
        cat == "keepalive"
        or code in ("keepalive_error", "keepalive_sync_error")
        or any(kw in text for kw in ("login-window", "keepalive", "保活", "重拉", "内置浏览器"))
    ):
        return log_map["login_window_log"]
    if any(
        kw in text
        for kw in ("named-gw", "cf_tunnel", "fixed-domain", "固定域名")
    ):
        return log_map["named_gw_log"]
    if (
        cat == "tunnel"
        or code == "tunnel_error"
        or any(
            kw in text
            for kw in ("quick-url", "quick_tunnel", "quick-gw", "cloudflared", "trycloudflare", "隧道")
        )
    ):
        return log_map["quick_gw_log"]
    if (
        cat == "gateway"
        or code in ("key_error", "open_admin_error")
        or any(kw in text for kw in ("gateway", "网关", "密钥", "/admin"))
    ):
        return log_map["gateway_log"]
    if (
        cat in ("aistudio", "proxy")
        or code in ("proxy_error", "import_error")
        or any(kw in text for kw in ("aistudio", "cookie", "代理", "测通"))
    ):
        return log_map["aistudio_log"]
    if (
        cat == "login"
        or code in ("login_busy",)
        or any(kw in text for kw in ("登录", "webview", "edge"))
    ):
        return log_map["desktop_log"]
    if (
        cat == "supervisor"
        or code in ("worker_not_ready", "state_error")
        or "supervisor" in text
    ):
        return log_map["supervisor_log"]
    return log_map["logs_dir"]


_DIAGNOSTIC_REDACTED = "[REDACTED]"
_SECRET_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b")
_SECRET_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b")
_SECRET_PORTAL_RE = re.compile(r"(/portal-)[A-Za-z0-9_-]{4,}")
_SECRET_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}")
_SECRET_HEADER_RE = re.compile(
    r"(?im)^(\s*(?:Authorization|X-Egg-Desktop-Token|Cookie|Set-Cookie)\s*[:=]\s*)([^\r\n]+)$"
)
_SECRET_COOKIE_PAIR_RE = re.compile(
    r"((?:gw_admin|SAPISID|APISID|HSID|SSID|SID|__Secure-1PSID|__Secure-3PSID|__Secure-1PAPISID|__Secure-3PAPISID)=)([^;\s\"'\r\n]+)"
)
_SECRET_QUERY_RE = re.compile(
    r"(?i)([?&](?:key|token|secret|password|auth)=)([^&\s\"'\r\n]+)"
)
_SECRET_TUNNEL_TOKEN_JSON_RE = re.compile(
    r"""(?i)(["']tunnel_token["']\s*:\s*["'])([^"'\r\n]+)(["'])"""
)
_SECRET_TUNNEL_TOKEN_KV_RE = re.compile(
    r"""(?i)(\b(?:tunnel_token|token)\s*=\s*["']?)([^\s"'&;,\r\n]+)"""
)


def sanitize_diagnostic_text(text: str, *, secrets_obj: Any = None) -> str:
    """Mask API keys, cookies, passwords, and portal tokens in diagnostic output."""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    if secrets_obj is not None:
        for attr in (
            "web_password",
            "admin_password",
            "upstream_api_key",
            "admin_secret",
            "admin_portal_token",
        ):
            val = str(getattr(secrets_obj, attr, "") or "")
            if len(val) >= 4:
                cleaned = cleaned.replace(val, _DIAGNOSTIC_REDACTED)
    cleaned = _SECRET_PORTAL_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_SK_RE.sub(f"sk-{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_GOOGLE_KEY_RE.sub(f"AIza{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_BEARER_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_HEADER_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_COOKIE_PAIR_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_QUERY_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_TUNNEL_TOKEN_JSON_RE.sub(
        rf"\g<1>{_DIAGNOSTIC_REDACTED}\g<3>", cleaned
    )
    cleaned = _SECRET_TUNNEL_TOKEN_KV_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    return cleaned


def _mask_email(email: str) -> str:
    raw = str(email or "").strip()
    if "@" not in raw:
        return raw
    local, domain = raw.split("@", 1)
    if len(local) <= 2:
        masked = local[:1] + "***"
    else:
        masked = local[:2] + "***"
    return f"{masked}@{domain}"


def _resolve_safe_diagnostic_log_file(candidate: str, paths: AppPaths) -> Path | None:
    """Resolve ``candidate`` only if it is an existing file inside app directories."""
    raw = str(candidate or "").strip()
    if not raw:
        return None
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    allowed_roots = []
    for base in (paths.user_data_dir, paths.logs_dir, paths.cloudflared_dir):
        with contextlib.suppress(OSError):
            allowed_roots.append(base.resolve())
    for root in allowed_roots:
        with contextlib.suppress(ValueError):
            if resolved.is_relative_to(root):
                return resolved
    return None


def _read_tail_lines(path: Path, *, max_lines: int = 120, max_bytes: int = 32768) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(-max_bytes, os.SEEK_END)
            raw = fh.read()
    except OSError as exc:
        return f"[读取失败: {exc}]"
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return "[文件为空]"
    lines = text.splitlines()
    if len(lines) > max_lines:
        omitted = len(lines) - max_lines
        lines = [f"... (已省略前 {omitted} 行) ..."] + lines[-max_lines:]
    return "\n".join(lines)


def build_diagnostic_report(
    paths: AppPaths,
    supervisor: Any,
    *,
    settings: DesktopSettings | None = None,
    focus_log_path: str = "",
    error_message: str = "",
) -> str:
    """Assemble a sanitized, Discord-friendly plain-text diagnostic report."""
    secrets_obj = getattr(supervisor, "secrets", None)
    cfg = settings
    if cfg is None:
        sup_settings = getattr(supervisor, "settings", None)
        if isinstance(sup_settings, DesktopSettings):
            cfg = sup_settings

    status: dict[str, Any] = {}
    getter = getattr(supervisor, "get_runtime_status", None)
    if callable(getter):
        with contextlib.suppress(Exception):
            status = getter() or {}

    effective_proxy = ""
    proxy_resolver = getattr(supervisor, "effective_proxy", None)
    if callable(proxy_resolver):
        with contextlib.suppress(Exception):
            effective_proxy = str(proxy_resolver() or "")
    if not effective_proxy and cfg is not None:
        effective_proxy = cfg.proxy_url if cfg.proxy_mode == "custom" else cfg.proxy_mode

    qt = status.get("quick_tunnel")
    if not isinstance(qt, Mapping):
        qt = {}
    fd = status.get("fixed_domain")
    if not isinstance(fd, Mapping) or not fd:
        fd_getter = getattr(supervisor, "get_fixed_domain_status", None)
        if callable(fd_getter):
            try:
                raw_fd = fd_getter()
                fd = raw_fd if isinstance(raw_fd, Mapping) else {}
            except Exception:  # noqa: BLE001
                fd = {}
        else:
            fd = {}
    fd_url = str(fd.get("url") or "").strip() or "未配置"
    fd_mode = str(fd.get("mode") or "external").strip() or "external"
    fd_has_token = bool(
        fd.get("has_tunnel_token")
        if "has_tunnel_token" in fd
        else fd.get("has_token")
    )
    fd_last_check = fd.get("last_check")
    fd_last_ok = (
        fd_last_check.get("ok")
        if isinstance(fd_last_check, Mapping) and fd_last_check
        else None
    )
    local_qt = inspect_quick_tunnel_log(paths.cloudflared_dir)
    qt_last_error = str(qt.get("last_error") or local_qt.get("last_error") or "").strip()
    qt_suggested = str(qt.get("suggested_protocol") or local_qt.get("suggested_protocol") or "").strip()
    accounts = status.get("google_accounts")
    account_count = len(accounts) if isinstance(accounts, list) else 0
    account_summaries = []
    if isinstance(accounts, list):
        for acc in accounts[:10]:
            if isinstance(acc, Mapping):
                account_summaries.append(
                    f"{_mask_email(str(acc.get('email') or 'unknown'))} ({acc.get('tier') or 'Free'})"
                )
    api_keys = status.get("api_keys")
    key_count = len(api_keys) if isinstance(api_keys, list) else 0

    lines: list[str] = [
        "=== Egg Relay 桌面版诊断报告（已脱敏，可直接发给开发者/Discord）===",
        f"导出时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"应用版本: {APP_NAME} v{APP_VERSION}",
        f"运行平台: {sys.platform} / Python {sys.version.split()[0]}",
        f"数据目录: {paths.data_dir}",
        f"日志目录: {paths.logs_dir}",
    ]
    if error_message:
        lines.extend(["", "--- 当前报错信息 ---", str(error_message).strip()])

    lines.extend(
        [
            "",
            "--- 运行状态概览 ---",
            f"服务运行中: {bool(status.get('running'))}",
            f"上游 AI 服务健康: {bool(status.get('ai_healthy'))} (port={status.get('ai_port')})",
            f"网关服务健康: {bool(status.get('gateway_healthy'))} (port={status.get('gateway_port')})",
            f"代理模式: {getattr(cfg, 'proxy_mode', status.get('proxy_mode', 'unknown'))} | 生效代理: {effective_proxy or 'direct'}",
            f"隧道协议配置: {getattr(cfg, 'cloudflared_protocol', 'auto')}",
            f"隧道代理模式: {getattr(cfg, 'cloudflared_proxy_mode', 'direct')}",
            f"Quick Tunnel: running={bool(qt.get('running'))}, registered={bool(qt.get('registered'))}, connections={qt.get('connections', 0)}, protocol={qt.get('protocol', '')}",
            f"Quick Tunnel 最近错误: {qt_last_error or '无'}",
            f"固定域名连接: url={fd_url}, mode={fd_mode}, has_token={fd_has_token}, last_check.ok={fd_last_ok}",
            f"已导入账号数: {account_count}" + (f" [{', '.join(account_summaries)}]" if account_summaries else ""),
            f"已配置分发密钥数: {key_count}",
        ]
    )

    if local_qt.get("stalled_at_request"):
        lines.append(
            "诊断提示: cloudflared 停在 Requesting new quick Tunnel on trycloudflare.com..."
            "（cloudflared 不读取 HTTP_PROXY 环境变量，请开启代理 TUN 模式并检查未配置 "
            "PROCESS-NAME,cloudflared.exe,DIRECT 或直连 trycloudflare.com 的规则）"
        )
    elif qt_suggested:
        proto_label = "HTTP/2" if qt_suggested.lower() == "http2" else qt_suggested.upper()
        lines.append(
            f"诊断提示: 当前网络预检/报错建议将隧道协议切换为 {proto_label}（如 QUIC 超时而 TCP HTTP/2 连通正常）"
        )

    state_errors = status.get("errors")
    if isinstance(state_errors, Mapping) and state_errors:
        lines.append(f"状态提示错误: {dict(state_errors)}")

    candidate_logs: list[tuple[str, Path, int]] = []
    seen_paths: set[Path] = set()

    focus_file = _resolve_safe_diagnostic_log_file(focus_log_path, paths)
    if focus_file is None and error_message:
        extracted = extract_log_path_from_message(error_message)
        focus_file = _resolve_safe_diagnostic_log_file(extracted, paths)
    if focus_file is not None:
        resolved_focus = focus_file.resolve()
        seen_paths.add(resolved_focus)
        candidate_logs.append((f"关联日志 ({focus_file.name})", focus_file, 240))

    default_logs = [
        ("cloudflared/quick-gw.log", paths.cloudflared_dir / "quick-gw.log", 180),
        ("cloudflared/named-gw.log", paths.cloudflared_dir / "named-gw.log", 120),
        ("logs/gateway.log", paths.logs_dir / "gateway.log", 120),
        ("logs/aistudio-api.log", paths.logs_dir / "aistudio-api.log", 120),
        ("logs/login-window.log", paths.logs_dir / "login-window.log", 120),
        ("logs/supervisor.log", paths.logs_dir / "supervisor.log", 120),
        ("logs/desktop.log", paths.logs_dir / "desktop.log", 120),
    ]
    for label, path, max_lines in default_logs:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen_paths or not path.is_file():
            continue
        seen_paths.add(resolved)
        candidate_logs.append((label, path, max_lines))

    if not candidate_logs:
        lines.extend(["", "--- 日志内容 ---", "（当前目录下尚无已生成的日志文件）"])
    else:
        for label, log_file, max_lines in candidate_logs:
            lines.extend(
                [
                    "",
                    f"--- {label} ({log_file}) ---",
                    _read_tail_lines(log_file, max_lines=max_lines),
                ]
            )

    raw_report = "\n".join(lines).rstrip() + "\n"
    return sanitize_diagnostic_text(raw_report, secrets_obj=secrets_obj)


def copy_text_to_clipboard(text: str) -> None:
    """Copy text to the OS clipboard (Windows ctypes + clip.exe fallback)."""
    payload = str(text or "")
    if not payload:
        raise ValueError("待复制内容为空")
    if sys.platform.startswith("win"):
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            user32.OpenClipboard.argtypes = [wintypes.HWND]
            user32.OpenClipboard.restype = wintypes.BOOL
            user32.EmptyClipboard.argtypes = []
            user32.EmptyClipboard.restype = wintypes.BOOL
            user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
            user32.SetClipboardData.restype = wintypes.HANDLE
            user32.CloseClipboard.argtypes = []
            user32.CloseClipboard.restype = wintypes.BOOL

            kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
            kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
            kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalLock.restype = wintypes.LPVOID
            kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalUnlock.restype = wintypes.BOOL
            kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalFree.restype = wintypes.HGLOBAL

            cf_unicodetext = 13
            gmem_moveable = 0x0002
            raw = (payload + "\0").encode("utf-16-le")
            h_mem = kernel32.GlobalAlloc(gmem_moveable, len(raw))
            if not h_mem:
                raise OSError("GlobalAlloc failed")
            ptr = kernel32.GlobalLock(h_mem)
            if not ptr:
                kernel32.GlobalFree(h_mem)
                raise OSError("GlobalLock failed")
            try:
                ctypes.memmove(ptr, raw, len(raw))
            finally:
                kernel32.GlobalUnlock(h_mem)

            opened = False
            for _ in range(5):
                if user32.OpenClipboard(None):
                    opened = True
                    break
                time.sleep(0.02)
            if not opened:
                kernel32.GlobalFree(h_mem)
                raise OSError("OpenClipboard failed")
            try:
                if not user32.EmptyClipboard():
                    kernel32.GlobalFree(h_mem)
                    raise OSError("EmptyClipboard failed")
                if not user32.SetClipboardData(cf_unicodetext, h_mem):
                    kernel32.GlobalFree(h_mem)
                    raise OSError("SetClipboardData failed")
            finally:
                user32.CloseClipboard()
            return
        except Exception:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(
                ["clip.exe"],
                input=payload.encode("utf-16-le"),
                check=True,
                creationflags=creationflags,
            )
            return
    if sys.platform == "darwin":
        subprocess.run(["pbcopy"], input=payload.encode("utf-8"), check=True)
        return
    for cmd in (
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    ):
        try:
            subprocess.run(cmd, input=payload.encode("utf-8"), check=True)
            return
        except FileNotFoundError:
            continue
    raise RuntimeError("当前系统缺少可用剪贴板工具")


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
        on_request_exit: Callable[[], None] | None = None,
        updater: UpdateManager | Any | None = None,
        keepalive: WebViewKeepaliveManager | Any | None = None,
        keepalive_poll_interval: float = 60.0,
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
        self.on_request_exit = on_request_exit
        self._updater = updater or UpdateManager(
            self.paths,
            settings_getter=self._current_settings,
            current_version=APP_VERSION,
        )
        self.login_poll_interval = float(login_poll_interval)

        self._login_gate = threading.Lock()
        self._webview_profile_lock = threading.Lock()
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
        self._keepalive: WebViewKeepaliveManager | Any = keepalive or WebViewKeepaliveManager(
            self.paths,
            settings_getter=self._current_settings,
            ai_base_getter=self._ai_base_url,
            web_password_getter=self._web_password,
            proxy_getter=self._effective_proxy_or_none,
            status_getter=self._runtime_status,
            login_lock=self._webview_profile_lock,
            is_interactive_login_active=lambda: bool(self._login_gate.locked()),
            launch_fn=lambda *a, **kw: launch_login_window(*a, **kw),
            poll_interval=float(keepalive_poll_interval),
        )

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
            errors["runtime"] = humanize_error(
                exc, category="supervisor", context="读取运行状态失败"
            )
            status = {}

        settings = self._current_settings()
        effective_proxy: str | None = None
        resolver = getattr(self.supervisor, "effective_proxy", None)
        if callable(resolver):
            try:
                effective_proxy = str(resolver() or "")
            except Exception as exc:  # noqa: BLE001
                errors["proxy"] = humanize_error(
                    exc, category="proxy", context="解析生效代理失败"
                )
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
        raw_fixed_domain = status.get("fixed_domain")
        if not isinstance(raw_fixed_domain, Mapping) or not raw_fixed_domain:
            fd_getter = getattr(self.supervisor, "get_fixed_domain_status", None)
            if callable(fd_getter):
                try:
                    fetched_fd = fd_getter()
                    raw_fixed_domain = (
                        fetched_fd if isinstance(fetched_fd, Mapping) else {}
                    )
                except Exception:  # noqa: BLE001
                    raw_fixed_domain = {}
            else:
                raw_fixed_domain = {}
        fixed_domain = dict(raw_fixed_domain)
        fixed_domain.pop("tunnel_token", None)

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
                "fixed_domain": fixed_domain,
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
            "cloudflared_proxy_mode": normalize_cloudflared_proxy_mode(
                getattr(settings, "cloudflared_proxy_mode", "direct")
            ),
            "tunnel_active": bool(quick_url),
            "wizard_completed": bool(settings.wizard_completed),
            "start_page": settings.start_page,
            "extension_dir": str(extension_dir) if extension_dir else "",
            "paths": build_desktop_log_paths(self.paths),
            "appearance": _public_appearance(getattr(settings, "appearance", None)),
            "update": self._updater.snapshot(),
            "login": self.login_status(),
            "webview_keepalive": self._keepalive.snapshot(),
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

    def save_appearance(
        self, body: Mapping[str, Any] | str, *, source: str = "hub"
    ) -> dict[str, Any]:
        """Persist shared light/dark/custom appearance settings for Hub and /admin."""
        raw_obj: Any = body
        if isinstance(raw_obj, str):
            text = raw_obj.strip()
            raw_obj = json.loads(text) if text else {}
        if not isinstance(raw_obj, Mapping):
            raise ValueError("外观配置必须是 JSON 对象")

        eff_source = str(raw_obj.get("source") or source).strip().lower()
        settings = self._current_settings()
        if raw_obj.get("reset"):
            next_cfg: dict[str, Any] = {}
        else:
            payload = (
                raw_obj.get("appearance")
                if isinstance(raw_obj.get("appearance"), Mapping)
                else raw_obj
            )
            incoming = normalize_appearance(payload)
            incoming.pop("pending_admin_sync", None)
            if eff_source == "admin":
                next_cfg = incoming
            else:
                merged = dict(
                    normalize_appearance(getattr(settings, "appearance", None))
                )
                merged.pop("pending_admin_sync", None)
                merged.update(incoming)
                if merged.get("mode") in ("light", "dark") or incoming:
                    merged["pending_admin_sync"] = True
                next_cfg = normalize_appearance(merged)

        settings.appearance = next_cfg
        self._settings.appearance = dict(next_cfg)
        sup_settings = getattr(self.supervisor, "settings", None)
        if isinstance(sup_settings, DesktopSettings) and sup_settings is not settings:
            sup_settings.appearance = dict(next_cfg)
        save_desktop_settings(self.paths, settings)
        public = _public_appearance(next_cfg)
        mode_label = "暗夜模式" if public.get("mode") == "dark" else "白天模式"
        return {
            "ok": True,
            "appearance": public,
            "message": f"已切换为{mode_label}" if public.get("mode") else "已保存外观设置",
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
            msg = format_error(
                "已有登录采集任务正在进行",
                "请在已打开的登录窗口完成操作，或等待当前任务结束后再试",
            )
            return {
                "ok": False,
                "busy": True,
                "error": "login_busy",
                "message": msg,
                "log_path": resolve_error_log_path(
                    msg, self.paths, error_code="login_busy", category="login"
                ),
                "logs_dir": str(self.paths.logs_dir),
                "state": self.login_status(),
            }
        if not self._ai_worker_ready():
            self._login_gate.release()
            msg = format_error(
                "本地 AI 服务尚未就绪",
                "请稍候数秒等待服务启动完成，或查看 aistudio-api.log / supervisor.log 排查",
            )
            return {
                "ok": False,
                "error": "worker_not_ready",
                "message": msg,
                "log_path": resolve_error_log_path(
                    msg, self.paths, error_code="worker_not_ready", category="supervisor"
                ),
                "logs_dir": str(self.paths.logs_dir),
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
        raw_message = str(result.get("message") or "")
        message_text = raw_message
        log_path = ""
        if not result.get("ok") and status not in ("success", "idle", "running"):
            log_path = resolve_error_log_path(
                raw_message, self.paths, category="login"
            )
            if status in ("error", "timeout"):
                message_text = humanize_error(
                    raw_message, category="login", context="登录采集失败"
                )
        if mode == "webview" and bool(result.get("ok")):
            recorder = getattr(self._keepalive, "record_interactive_login_success", None)
            if callable(recorder):
                with contextlib.suppress(Exception):
                    recorder(
                        [a for a in accounts if isinstance(a, Mapping)],
                        int(result.get("imported_count") or len(accounts)),
                    )
        with self._state_lock:
            self._login_state.update(
                {
                    "status": status,
                    "mode": mode,
                    "phase": status,
                    "ok": bool(result.get("ok")),
                    "message": message_text,
                    "log_path": log_path,
                    "logs_dir": str(self.paths.logs_dir),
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
        canceller = getattr(self._keepalive, "cancel_active_run", None)
        if callable(canceller):
            with contextlib.suppress(Exception):
                canceller()
        ai_base = self._ai_base_url()
        password = self._web_password()
        proxy = self._effective_proxy_or_none()
        budget = float(timeout or DEFAULT_LOGIN_TIMEOUT)

        def _worker() -> None:
            result: dict[str, Any]
            acquired_profile = self._webview_profile_lock.acquire(timeout=5.0)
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
                    "message": humanize_error(
                        exc, category="login", context="启动内嵌登录窗口失败"
                    ),
                    "accounts": [],
                    "imported_count": 0,
                    "cookie_count": 0,
                }
            finally:
                if acquired_profile:
                    with contextlib.suppress(RuntimeError):
                        self._webview_profile_lock.release()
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
            "message": "内嵌登录窗口已启动，支持点底部「+ 添加其他账号」登录多个账号后点击「提取全部账号并完成」",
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
                    "message": humanize_error(
                        exc, category="login", context="Edge 自动采集失败"
                    ),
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

    def save_webview_keepalive_config(
        self, body: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Persist embedded WebView2 keepalive toggle and proactive refresh period."""
        with self._state_lock:
            current = self._current_settings()
            settings = DesktopSettings.from_dict(current.to_dict())
            if "webview_keepalive_enabled" in body:
                raw_enabled = body.get("webview_keepalive_enabled")
            elif "enabled" in body:
                raw_enabled = body.get("enabled")
            else:
                raw_enabled = settings.webview_keepalive_enabled
            if isinstance(raw_enabled, str):
                enabled = raw_enabled.strip().lower() not in ("0", "false", "no", "off", "")
            else:
                enabled = bool(raw_enabled)

            if "webview_proactive_refresh_minutes" in body:
                raw_minutes = body.get("webview_proactive_refresh_minutes")
            elif "proactive_refresh_minutes" in body:
                raw_minutes = body.get("proactive_refresh_minutes")
            else:
                raw_minutes = settings.webview_proactive_refresh_minutes
            minutes = normalize_webview_proactive_refresh_minutes(raw_minutes)

            settings.webview_keepalive_enabled = enabled
            settings.webview_proactive_refresh_minutes = minutes
            settings = settings.normalized()
            save_desktop_settings(self.paths, settings)
            self._settings = settings
            sup_settings = getattr(self.supervisor, "settings", None)
            if isinstance(sup_settings, DesktopSettings):
                sup_settings.webview_keepalive_enabled = settings.webview_keepalive_enabled
                sup_settings.webview_proactive_refresh_minutes = (
                    settings.webview_proactive_refresh_minutes
                )
        snap = self._keepalive.snapshot()
        return {
            "ok": True,
            "webview_keepalive": snap,
            "webview_keepalive_enabled": settings.webview_keepalive_enabled,
            "webview_proactive_refresh_minutes": settings.webview_proactive_refresh_minutes,
            "message": (
                f"已保存内置浏览器保活设置（每 {settings.webview_proactive_refresh_minutes} 分钟无冷却预刷新）"
                if settings.webview_keepalive_enabled
                else "已关闭内置浏览器自动保活同步"
            ),
        }

    def trigger_webview_keepalive_sync(self) -> dict[str, Any]:
        """Execute an immediate background silent WebView2 cookie pull."""
        result = self._keepalive.run_once(trigger="manual", force=True)
        payload = dict(result)
        payload["webview_keepalive"] = result.get("state") or self._keepalive.snapshot()
        payload.setdefault("log_path", str(self.paths.logs_dir / "login-window.log"))
        payload.setdefault("logs_dir", str(self.paths.logs_dir))
        return payload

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

    def start_tunnel(
        self, protocol: str | None = None, proxy_mode: str | None = None
    ) -> dict[str, Any]:
        settings = self._current_settings()
        if proxy_mode is not None and str(proxy_mode).strip():
            mode_text = str(proxy_mode).strip().lower()
            if mode_text not in CLOUDFLARED_PROXY_MODES:
                raise ValueError("隧道代理模式必须是 direct 或 follow")
            updater = getattr(self.supervisor, "update_cloudflared_proxy_mode", None)
            if callable(updater):
                updater(mode_text)
            else:
                settings.cloudflared_proxy_mode = mode_text
                save_desktop_settings(self.paths, settings)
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
        active_protocol = ""
        if isinstance(result, Mapping):
            url = str(result.get("url") or result.get("quick_url") or "")
            active_protocol = str(result.get("protocol") or "").strip().lower()
        quick_tunnel: dict[str, Any] = {}
        status_getter = getattr(self.supervisor, "get_quick_tunnel_status", None)
        if callable(status_getter):
            with contextlib.suppress(Exception):
                raw_status = status_getter()
                if isinstance(raw_status, Mapping):
                    quick_tunnel = dict(raw_status)
                    url = url or str(quick_tunnel.get("url") or "")
                    active_protocol = active_protocol or str(quick_tunnel.get("protocol") or "").strip().lower()
        if not url:
            getter = getattr(self.supervisor, "get_quick_tunnel_url", None)
            if callable(getter):
                with contextlib.suppress(Exception):
                    url = str(getter() or "")
        configured_protocol = normalize_cloudflared_protocol(
            requested_protocol or getattr(settings, "cloudflared_protocol", "auto")
        )
        effective_protocol = (
            active_protocol
            if active_protocol in CLOUDFLARED_PROTOCOLS
            else configured_protocol
        )
        fallback_note = (
            f"（已自动切换 {effective_protocol.upper()}）"
            if url and requested_protocol in (None, "auto") and effective_protocol != "auto"
            else ""
        )
        return {
            "ok": True,
            "url": url,
            "protocol": effective_protocol,
            "cloudflared_proxy_mode": normalize_cloudflared_proxy_mode(
                getattr(settings, "cloudflared_proxy_mode", "direct")
            ),
            "quick_tunnel": quick_tunnel,
            "message": (
                f"临时公网隧道已开启{fallback_note}"
                if url
                else "已请求开启临时公网隧道"
            ),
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

    @staticmethod
    def _normalize_allowed_models(raw: Any) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, str):
            parts = re.split(r"[\s,，;；]+", raw.strip())
        elif isinstance(raw, (list, tuple, set)):
            parts = [str(item or "").strip() for item in raw]
        else:
            raise ValueError("allowed_models 必须是模型名称列表或逗号分隔字符串")
        seen: set[str] = set()
        out: list[str] = []
        for item in parts:
            clean = str(item or "").strip()
            if not clean or clean in seen:
                continue
            seen.add(clean)
            out.append(clean)
        return out

    @staticmethod
    def _normalize_model_mode(raw: Any) -> str:
        mode = str(raw or "").strip().lower()
        if mode not in ("all", "whitelist"):
            raise ValueError("model_mode 必须是 all 或 whitelist")
        return mode

    def list_known_models(self, *, refresh: bool = False) -> dict[str, Any]:
        lister = getattr(self.supervisor, "list_known_models", None)
        if not callable(lister):
            return {"ok": True, "models": []}
        try:
            items = lister(refresh=bool(refresh))
        except TypeError:
            items = lister()
        cleaned = self._normalize_allowed_models(items) if items else []
        return {"ok": True, "models": cleaned}

    def create_key(self, body: Mapping[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "").strip()
        if not name:
            raise ValueError("密钥名称不能为空")
        creator = getattr(self.supervisor, "create_api_key", None)
        if not callable(creator):
            raise RuntimeError("网关服务尚未就绪")
        kwargs: dict[str, Any] = {}
        if "purpose" in body:
            raw_purpose = body.get("purpose")
            if isinstance(raw_purpose, bool):
                raise ValueError("purpose 必须是字符串")
            clean_purpose = normalize_purpose(raw_purpose)
            if clean_purpose:
                kwargs["purpose"] = clean_purpose
        if "ttl_seconds" in body:
            ttl = _parse_optional_positive_int(body.get("ttl_seconds"), "ttl_seconds")
            if ttl is not None:
                kwargs["ttl_seconds"] = ttl
        if "expire_action" in body and body.get("expire_action"):
            act = str(body.get("expire_action") or "").strip().lower()
            if act not in _VALID_EXPIRE_ACTIONS:
                raise ValueError("expire_action 必须是 delete / rotate_key / renew_quota")
            kwargs["expire_action"] = act
        if "allow_web_search" in body:
            raw_search = body.get("allow_web_search")
            if not isinstance(raw_search, bool):
                raise ValueError("allow_web_search 必须是布尔值")
            kwargs["allow_web_search"] = raw_search
        if "error_cooldown" in body:
            raw_cooldown = body.get("error_cooldown")
            if not isinstance(raw_cooldown, bool):
                raise ValueError("error_cooldown 必须是布尔值")
            kwargs["error_cooldown"] = raw_cooldown
        if "max_concurrency" in body:
            mc = _parse_optional_key_limit(body.get("max_concurrency"), "max_concurrency")
            if mc is not None:
                kwargs["max_concurrency"] = mc
        if "rate_limit_count" in body:
            rc = _parse_optional_key_limit(body.get("rate_limit_count"), "rate_limit_count")
            if rc is not None:
                kwargs["rate_limit_count"] = rc
        if "rate_limit_window" in body:
            rw = _parse_optional_positive_int(body.get("rate_limit_window"), "rate_limit_window")
            if rw is not None:
                kwargs["rate_limit_window"] = rw
        if "model_mode" in body:
            kwargs["model_mode"] = self._normalize_model_mode(body.get("model_mode"))
        if "allowed_models" in body:
            kwargs["allowed_models"] = self._normalize_allowed_models(
                body.get("allowed_models")
            )
        item = creator(name, **kwargs) if kwargs else creator(name)
        return {"ok": True, "key": item, "message": f"已创建密钥 {name}"}

    @staticmethod
    def _parse_key_id(body: Mapping[str, Any]) -> int:
        raw_id = body.get("id")
        if raw_id is None:
            raw_id = body.get("token_id")
        if isinstance(raw_id, bool):
            raise ValueError("缺少有效的密钥 ID")
        try:
            token_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("缺少有效的密钥 ID") from exc
        if token_id <= 0:
            raise ValueError("缺少有效的密钥 ID")
        return token_id

    def toggle_key(self, body: Mapping[str, Any]) -> dict[str, Any]:
        token_id = self._parse_key_id(body)
        toggler = getattr(self.supervisor, "toggle_api_key", None)
        if not callable(toggler):
            raise RuntimeError("网关服务尚未就绪")
        item = toggler(token_id)
        return {"ok": True, "key": item, "message": "密钥状态已更新"}

    def update_key(self, body: Mapping[str, Any]) -> dict[str, Any]:
        token_id = self._parse_key_id(body)
        payload: dict[str, Any] = {}
        if "name" in body:
            name = str(body.get("name") or "").strip()
            if not name:
                raise ValueError("密钥名称不能为空")
            payload["name"] = name
        if "purpose" in body:
            raw_purpose = body.get("purpose")
            if isinstance(raw_purpose, bool):
                raise ValueError("purpose 必须是字符串")
            payload["purpose"] = normalize_purpose(raw_purpose)
        if "allow_web_search" in body:
            raw_search = body.get("allow_web_search")
            if not isinstance(raw_search, bool):
                raise ValueError("allow_web_search 必须是布尔值")
            payload["allow_web_search"] = raw_search
        if "error_cooldown" in body:
            raw_cooldown = body.get("error_cooldown")
            if not isinstance(raw_cooldown, bool):
                raise ValueError("error_cooldown 必须是布尔值")
            payload["error_cooldown"] = raw_cooldown
        if "status" in body:
            raw_status = body.get("status")
            if (
                not isinstance(raw_status, int)
                or isinstance(raw_status, bool)
                or raw_status not in (1, 2)
            ):
                raise ValueError("status 必须是 1（启用）或 2（停用）")
            payload["status"] = raw_status
        if "ttl_seconds" in body:
            payload["ttl_seconds"] = _parse_optional_positive_int(
                body.get("ttl_seconds"), "ttl_seconds"
            )
        if "expire_action" in body:
            act = str(body.get("expire_action") or "").strip().lower()
            if act not in _VALID_EXPIRE_ACTIONS:
                raise ValueError("expire_action 必须是 delete / rotate_key / renew_quota")
            payload["expire_action"] = act
        if "reset_timer" in body:
            if not isinstance(body.get("reset_timer"), bool):
                raise ValueError("reset_timer 必须是布尔值")
            payload["reset_timer"] = body.get("reset_timer")
        if "max_concurrency" in body:
            payload["max_concurrency"] = _parse_optional_key_limit(
                body.get("max_concurrency"), "max_concurrency"
            )
        if "rate_limit_count" in body:
            payload["rate_limit_count"] = _parse_optional_key_limit(
                body.get("rate_limit_count"), "rate_limit_count"
            )
        if "rate_limit_window" in body:
            payload["rate_limit_window"] = _parse_optional_positive_int(
                body.get("rate_limit_window"), "rate_limit_window"
            )
        if "model_mode" in body:
            payload["model_mode"] = self._normalize_model_mode(body.get("model_mode"))
        if "allowed_models" in body:
            payload["allowed_models"] = self._normalize_allowed_models(
                body.get("allowed_models")
            )
        if not payload:
            raise ValueError("没有可更新的密钥字段")
        updater = getattr(self.supervisor, "update_api_key", None)
        if not callable(updater):
            raise RuntimeError("网关服务尚未就绪")
        item = updater(token_id, **payload)
        return {"ok": True, "key": item, "message": "密钥已更新"}

    def rotate_key(self, body: Mapping[str, Any]) -> dict[str, Any]:
        token_id = self._parse_key_id(body)
        rotator = getattr(self.supervisor, "rotate_api_key", None)
        if not callable(rotator):
            raise RuntimeError("网关服务尚未就绪")
        item = rotator(token_id)
        return {"ok": True, "key": item, "message": "已生成新 sk- 密钥"}

    def get_key_copy_info(self, raw_key: str) -> dict[str, Any]:
        key_text = str(raw_key or "").strip()
        if not key_text:
            raise ValueError("缺少 API 密钥")
        if not key_text.startswith("sk-"):
            key_text = f"sk-{key_text}"

        urls: list[dict[str, str]] = []
        seen: set[str] = set()

        fixed_domain_url = ""
        slug_url = ""
        slug_urls_getter = getattr(self.supervisor, "get_slug_urls", None)
        if callable(slug_urls_getter):
            raw_slug_urls = slug_urls_getter()
            if isinstance(raw_slug_urls, Mapping):
                fixed_domain_url = str(
                    raw_slug_urls.get("fixed_domain_url") or ""
                ).strip()
                slug_url = str(
                    raw_slug_urls.get("slug_url") or raw_slug_urls.get("url") or ""
                ).strip()
        else:
            slug_getter = getattr(self.supervisor, "get_fixed_slug_url", None)
            fixed_domain_url = str(
                slug_getter() if callable(slug_getter) else "" or ""
            ).strip()

        if fixed_domain_url and fixed_domain_url not in seen:
            urls.append(
                {
                    "label": f"固定域名地址: {fixed_domain_url}",
                    "value": fixed_domain_url,
                }
            )
            seen.add(fixed_domain_url)

        quick_getter = getattr(self.supervisor, "get_quick_tunnel_url", None)
        quick_url = str(quick_getter() if callable(quick_getter) else "" or "").strip()
        if quick_url:
            q_api = quick_url.rstrip("/") + "/v1"
            if q_api not in seen:
                urls.append({"label": f"临时隧道地址: {q_api}", "value": q_api})
                seen.add(q_api)

        if slug_url and slug_url not in seen:
            urls.append({"label": f"前缀域名地址: {slug_url}", "value": slug_url})
            seen.add(slug_url)

        gateway = self._gateway_base_url().rstrip("/")
        if gateway:
            local_api = f"{gateway}/v1"
            if local_api not in seen:
                urls.append({"label": f"本机地址: {local_api}", "value": local_api})
                seen.add(local_api)

        quota_summary: dict[str, Any] = {}
        quota_getter = getattr(self.supervisor, "get_key_quota", None)
        if callable(quota_getter):
            try:
                raw_quota = quota_getter(key_text)
                if isinstance(raw_quota, Mapping):
                    quota_summary = dict(raw_quota)
            except Exception:  # noqa: BLE001
                quota_summary = {}

        return {"ok": True, "urls": urls, "quota": quota_summary}

    def delete_key(self, body: Mapping[str, Any]) -> dict[str, Any]:
        token_id = self._parse_key_id(body)
        deleter = getattr(self.supervisor, "delete_api_key", None)
        if not callable(deleter):
            raise RuntimeError("网关服务尚未就绪")
        if not deleter(token_id):
            raise LookupError("密钥不存在")
        return {"ok": True, "id": token_id, "message": "密钥已删除"}

    # ------------------------------------------------------------------ updates

    def check_update(self) -> dict[str, Any]:
        snap = self._updater.check()
        return {
            "ok": True,
            "update": snap,
            "message": str(snap.get("message") or "检查更新完成"),
        }

    def apply_update(self) -> dict[str, Any]:
        snap = self._updater.start_apply(on_request_exit=self.on_request_exit)
        return {
            "ok": True,
            "update": snap,
            "message": str(snap.get("message") or "已开始下载更新"),
        }

    def skip_update(self, body: Mapping[str, Any]) -> dict[str, Any]:
        version = normalize_version_label(str(body.get("version") or ""))
        if not version:
            raise ValueError("缺少要跳过的版本号")
        with self._state_lock:
            settings = DesktopSettings.from_dict(self._current_settings().to_dict())
            settings.skipped_update_version = version
            settings = settings.normalized()
            save_desktop_settings(self.paths, settings)
            self._settings = settings
            sup_settings = getattr(self.supervisor, "settings", None)
            if isinstance(sup_settings, DesktopSettings):
                sup_settings.skipped_update_version = version
        return {
            "ok": True,
            "skipped_update_version": version,
            "message": f"已跳过 v{version}",
        }

    def open_release_page(self, body: Mapping[str, Any]) -> dict[str, Any]:
        snap = self._updater.snapshot()
        info = snap.get("info") if isinstance(snap.get("info"), Mapping) else {}
        url = str(body.get("url") or info.get("release_url") or "").strip()
        if not url:
            url = "https://github.com/su-moyun/egg-relay-desktop/releases"
        if not is_allowed_page_url(url):
            raise ValueError("仅允许打开官方 Releases 页面")
        webbrowser.open(url)
        return {"ok": True, "url": url, "message": "已在浏览器打开下载页面"}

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

    def export_diagnostics(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Generate a sanitized .txt diagnostic report for Discord sharing."""
        mode = str(body.get("mode") or "file").strip().lower()
        if mode not in ("file", "clipboard"):
            raise ValueError("导出模式必须是 file 或 clipboard")
        error_message = str(body.get("error_message") or "").strip()
        focus_log_path = str(body.get("log_path") or "").strip()
        reveal = bool(body.get("reveal", True))
        report = build_diagnostic_report(
            self.paths,
            self.supervisor,
            settings=self._current_settings(),
            focus_log_path=focus_log_path,
            error_message=error_message,
        )
        if mode == "clipboard":
            copy_text_to_clipboard(report)
            return {
                "ok": True,
                "mode": "clipboard",
                "content": report,
                "chars": len(report),
                "message": "已复制脱敏诊断日志，可直接粘贴到 Discord 发送",
            }
        self.paths.logs_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self.paths.logs_dir / f"egg-relay-diagnostic-{stamp}.txt"
        suffix = 1
        while target.exists():
            target = self.paths.logs_dir / f"egg-relay-diagnostic-{stamp}-{suffix}.txt"
            suffix += 1
        target.write_text(report, encoding="utf-8")
        revealed = False
        if reveal:
            try:
                reveal_file_in_explorer(target)
                revealed = True
            except Exception:  # noqa: BLE001
                revealed = False
        return {
            "ok": True,
            "mode": "file",
            "path": str(target),
            "filename": target.name,
            "size": target.stat().st_size,
            "revealed": revealed,
            "content": report,
            "message": f"已导出脱敏诊断报告 {target.name}（可直接拖进 Discord 发送）",
        }

    def copy_text(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Copy text to the local OS clipboard as a reliable WebView fallback."""
        text = str(body.get("text") or "")
        if not text.strip():
            raise ValueError("待复制内容不能为空")
        copy_text_to_clipboard(text)
        return {"ok": True, "copied": True, "message": "已复制到剪贴板"}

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

    _ERROR_CODE_CATEGORIES: dict[str, str] = {
        "proxy_error": "proxy",
        "import_error": "aistudio",
        "tunnel_error": "tunnel",
        "key_error": "gateway",
        "key_not_found": "gateway",
        "open_admin_error": "gateway",
        "login_busy": "login",
        "worker_not_ready": "supervisor",
        "state_error": "supervisor",
        "update_check_error": "update",
        "update_apply_error": "update",
        "update_skip_error": "update",
        "update_open_error": "update",
        "clipboard_error": "clipboard",
        "open_folder_error": "folder",
        "diagnostic_export_error": "desktop",
        "wizard_error": "desktop",
        "activate_error": "desktop",
        "appearance_error": "desktop",
        "keepalive_error": "keepalive",
        "keepalive_sync_error": "keepalive",
    }

    def _json_error(
        self,
        message: str | BaseException,
        *,
        status_code: int = 400,
        error: str = "bad_request",
        category: str = "",
        context: str = "",
        **extra: Any,
    ) -> JSONResponse:
        raw_message = str(message or "").strip()
        resolved_category = category or self._ERROR_CODE_CATEGORIES.get(error, "")
        formatted_message = humanize_error(
            message,
            category=resolved_category,
            context=context,
            status_code=status_code if status_code >= 400 else None,
        )
        log_path = resolve_error_log_path(
            raw_message,
            self.paths,
            error_code=error,
            category=resolved_category,
        )
        payload: dict[str, Any] = {
            "ok": False,
            "error": error,
            "message": formatted_message,
            "log_path": log_path,
            "logs_dir": str(self.paths.logs_dir),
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
            appearance_json = json.dumps(
                _public_appearance(
                    getattr(self._current_settings(), "appearance", None)
                ),
                ensure_ascii=False,
            ).replace("</", "<\\/")
            html = (
                _HUB_HTML.replace("__HUB_TOKEN__", token)
                .replace("__APP_VERSION__", APP_VERSION)
                .replace("/*__INITIAL_APPEARANCE__*/{}", appearance_json)
            )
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

        @app.get("/icon.png")
        async def _icon_png() -> Response:
            icon_path = self.paths.icon_png
            if icon_path is None:
                return Response(status_code=404)
            try:
                data = Path(icon_path).read_bytes()
            except OSError:
                return Response(status_code=404)
            return Response(
                content=data,
                media_type="image/png",
                headers={"Cache-Control": "public, max-age=3600"},
            )

        @app.get("/api/desktop/state")
        async def _state() -> Any:
            try:
                return await run_in_threadpool(self.build_state)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="state_error",
                    context="读取状态失败",
                )

        @app.post("/api/desktop/proxy")
        async def _proxy(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="proxy")
            try:
                return await run_in_threadpool(self.save_proxy_config, body)
            except ValueError as exc:
                return self._json_error(exc, category="proxy")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="proxy_error",
                    context="保存代理失败",
                )

        @app.post("/api/desktop/login/webview")
        async def _login_webview(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="login")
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
                return self._json_error(exc, category="login")
            if not result.get("ok"):
                status_code = 409 if result.get("busy") else 400
                return JSONResponse(result, status_code=status_code)
            return result

        @app.post("/api/desktop/login/edge")
        async def _login_edge(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="login")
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
                return self._json_error(exc, category="login")
            if not result.get("ok"):
                status_code = 409 if result.get("busy") else 400
                return JSONResponse(result, status_code=status_code)
            return result

        @app.get("/api/desktop/login/status")
        async def _login_status() -> Any:
            return self.login_status()

        @app.post("/api/desktop/webview-keepalive/config")
        async def _webview_keepalive_config(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="keepalive", error="keepalive_error")
            try:
                return await run_in_threadpool(self.save_webview_keepalive_config, body)
            except ValueError as exc:
                return self._json_error(exc, category="keepalive", error="keepalive_error")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="keepalive_error",
                    context="保存内置浏览器保活设置失败",
                )

        @app.post("/api/desktop/webview-keepalive/sync")
        async def _webview_keepalive_sync() -> Any:
            try:
                result = await run_in_threadpool(self.trigger_webview_keepalive_sync)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="keepalive_sync_error",
                    context="后台重拉 Cookie 失败",
                )
            if not result.get("ok"):
                status_code = 409 if result.get("busy") else 400
                return JSONResponse(result, status_code=status_code)
            return result

        @app.post("/api/desktop/accounts/import-json")
        async def _import_json(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="aistudio")
            try:
                return await run_in_threadpool(self.import_json_cookies, body)
            except ValueError as exc:
                return self._json_error(exc, category="aistudio")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=502,
                    error="import_error",
                    context="导入 Google 账号失败",
                )

        @app.post("/api/desktop/tunnel/start")
        async def _tunnel_start(request: Request) -> Any:
            raw_body = await request.body()
            body: dict[str, Any] = {}
            if raw_body.strip():
                try:
                    body = await self._read_json(request)
                except ValueError as exc:
                    return self._json_error(exc, category="tunnel")
            protocol = body.get("protocol")
            if protocol is not None:
                protocol = str(protocol).strip().lower()
                if protocol and protocol not in CLOUDFLARED_PROTOCOLS:
                    return self._json_error(
                        "隧道协议必须是 auto / quic / http2", category="tunnel"
                    )
                protocol = protocol or None
            proxy_mode = body.get("proxy_mode")
            if proxy_mode is not None:
                proxy_mode = str(proxy_mode).strip().lower()
                if proxy_mode and proxy_mode not in CLOUDFLARED_PROXY_MODES:
                    return self._json_error(
                        "隧道代理模式必须是 direct 或 follow", category="tunnel"
                    )
                proxy_mode = proxy_mode or None
            try:
                return await run_in_threadpool(
                    self.start_tunnel, protocol, proxy_mode=proxy_mode
                )
            except ValueError as exc:
                return self._json_error(exc, category="tunnel")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="tunnel_error",
                    context="开启临时公网隧道失败",
                )

        @app.post("/api/desktop/tunnel/stop")
        async def _tunnel_stop() -> Any:
            try:
                return await run_in_threadpool(self.stop_tunnel)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="tunnel_error",
                    context="停止临时公网隧道失败",
                )

        @app.get("/api/desktop/keys/known-models")
        async def _keys_known_models(refresh: bool = False) -> Any:
            try:
                return await run_in_threadpool(
                    self.list_known_models, refresh=bool(refresh)
                )
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="key_error",
                    context="获取可用模型列表失败",
                )

        @app.get("/api/desktop/keys/copy-info")
        async def _keys_copy_info(key: str = "") -> Any:
            try:
                return await run_in_threadpool(self.get_key_copy_info, key)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="key_error",
                    context="读取密钥复制信息失败",
                )

        @app.post("/api/desktop/keys/rotate")
        async def _key_rotate(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            try:
                return await run_in_threadpool(self.rotate_key, body)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="key_error",
                    context="换新密钥失败",
                )

        @app.post("/api/desktop/keys/create")
        async def _key_create(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            try:
                return await run_in_threadpool(self.create_key, body)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="key_error",
                    context="创建密钥失败",
                )

        @app.post("/api/desktop/keys/toggle")
        async def _key_toggle(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            try:
                return await run_in_threadpool(self.toggle_key, body)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="key_error",
                    context="切换密钥状态失败",
                )

        @app.post("/api/desktop/keys/update")
        async def _key_update(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            try:
                return await run_in_threadpool(self.update_key, body)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="key_error",
                    context="更新密钥失败",
                )

        @app.post("/api/desktop/keys/delete")
        async def _key_delete(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            try:
                return await run_in_threadpool(self.delete_key, body)
            except ValueError as exc:
                return self._json_error(exc, category="gateway")
            except LookupError as exc:
                return self._json_error(
                    exc, status_code=404, error="key_not_found", category="gateway"
                )
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="key_error",
                    context="删除密钥失败",
                )

        @app.post("/api/desktop/actions/open-folder")
        async def _open_folder(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="folder")
            try:
                return await run_in_threadpool(
                    self.open_folder, str(body.get("target") or "")
                )
            except (ValueError, FileNotFoundError) as exc:
                return self._json_error(exc, category="folder")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="open_folder_error",
                    context="打开目录失败",
                )

        @app.post("/api/desktop/actions/wizard-done")
        async def _wizard_done(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="desktop")
            try:
                return await run_in_threadpool(self.mark_wizard_done, body)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="wizard_error",
                    context="保存向导状态失败",
                )

        @app.post("/api/desktop/actions/open-admin")
        async def _open_admin() -> Any:
            try:
                return await run_in_threadpool(self.open_admin)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=400,
                    error="open_admin_error",
                    context="打开 Web 控制台失败",
                )

        @app.post("/api/desktop/actions/copy-text")
        async def _copy_text(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="clipboard")
            try:
                return await run_in_threadpool(self.copy_text, body)
            except ValueError as exc:
                return self._json_error(exc, category="clipboard")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="clipboard_error",
                    context="复制失败",
                )

        @app.post("/api/desktop/diagnostics/export")
        async def _export_diagnostics(request: Request) -> Any:
            raw_body = await request.body()
            body: dict[str, Any] = {}
            if raw_body.strip():
                try:
                    body = await self._read_json(request)
                except ValueError as exc:
                    return self._json_error(exc, category="desktop")
            try:
                return await run_in_threadpool(self.export_diagnostics, body)
            except ValueError as exc:
                return self._json_error(exc, category="desktop")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="diagnostic_export_error",
                    context="导出诊断日志失败",
                )

        @app.post("/api/desktop/activate")
        async def _activate() -> Any:
            try:
                return await run_in_threadpool(self.activate_window)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="activate_error",
                    context="唤醒主窗口失败",
                )

        @app.post("/api/desktop/update/check")
        async def _update_check() -> Any:
            try:
                return await run_in_threadpool(self.check_update)
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="update_check_error",
                    context="检查更新失败",
                )

        @app.post("/api/desktop/update/apply")
        async def _update_apply() -> Any:
            try:
                return await run_in_threadpool(self.apply_update)
            except RuntimeError as exc:
                return self._json_error(
                    exc,
                    status_code=400,
                    error="update_apply_error",
                    context="应用更新失败",
                )
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="update_apply_error",
                    context="应用更新失败",
                )

        @app.post("/api/desktop/update/skip")
        async def _update_skip(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="update")
            try:
                return await run_in_threadpool(self.skip_update, body)
            except ValueError as exc:
                return self._json_error(exc, category="update")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="update_skip_error",
                    context="跳过更新失败",
                )

        @app.post("/api/desktop/update/open-release")
        async def _update_open_release(request: Request) -> Any:
            raw_body = await request.body()
            body: dict[str, Any] = {}
            if raw_body.strip():
                try:
                    body = await self._read_json(request)
                except ValueError as exc:
                    return self._json_error(exc, category="update")
            try:
                return await run_in_threadpool(self.open_release_page, body)
            except ValueError as exc:
                return self._json_error(exc, category="update")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="update_open_error",
                    context="打开下载页面失败",
                )

        @app.post("/api/desktop/appearance")
        async def _save_appearance(request: Request) -> Any:
            try:
                body = await self._read_json(request)
            except ValueError as exc:
                return self._json_error(exc, category="desktop")
            try:
                return await run_in_threadpool(self.save_appearance, body)
            except ValueError as exc:
                return self._json_error(exc, category="desktop")
            except Exception as exc:  # noqa: BLE001
                return self._json_error(
                    exc,
                    status_code=500,
                    error="appearance_error",
                    context="保存外观设置失败",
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
                    starter = getattr(self._keepalive, "start", None)
                    if callable(starter):
                        with contextlib.suppress(Exception):
                            starter()
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.15)
        self.stop()
        raise RuntimeError("Hub 服务启动超时")

    def stop(self, timeout: float = 8.0) -> None:
        """Signal Uvicorn to exit and join the thread; close owned guard."""
        stopper = getattr(self._keepalive, "stop", None)
        if callable(stopper):
            with contextlib.suppress(Exception):
                stopper()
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
<link rel="icon" type="image/png" href="/icon.png">
<style>
:root {
  color-scheme: light dark;
  --bg: #f2f5fb;
  --card: #ffffff;
  --card-rgb: 255, 255, 255;
  --card-alpha: 1;
  --card-blur: 0px;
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
  --bg-layer: none;
  --bg-size: auto;
  --bg-overlay: transparent;
}
:root[data-theme="light"] {
  color-scheme: light;
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --bg: #0b1220;
  --card: #111b2e;
  --card-rgb: 17, 27, 46;
  --text: #e5edf9;
  --muted: #94a3b8;
  --border: #24324a;
  --primary: #60a5fa;
  --primary-ink: #0b1220;
  --soft: #17233a;
  --shadow: 0 8px 30px rgba(0, 0, 0, .35);
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0b1220;
    --card: #111b2e;
    --card-rgb: 17, 27, 46;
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
html.has-custom-bg body { background: transparent; }
html.has-custom-bg body::before {
  content: ""; position: fixed; inset: 0; z-index: -2;
  background: var(--bg-layer); background-size: var(--bg-size);
  background-position: center; background-repeat: no-repeat; pointer-events: none;
}
html.has-custom-bg body::after {
  content: ""; position: fixed; inset: 0; z-index: -1;
  background: var(--bg-overlay); pointer-events: none;
}
html.has-custom-bg .card {
  background: rgba(var(--card-rgb), var(--card-alpha));
  backdrop-filter: blur(var(--card-blur));
  -webkit-backdrop-filter: blur(var(--card-blur));
}
.wrap { max-width: 1080px; margin: 0 auto; padding: 28px 20px 48px; }
.hero { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; margin-bottom: 22px; }
.brand { display: flex; align-items: center; gap: 12px; }
.logo {
  width: 42px; height: 42px; border-radius: 11px; display: block; object-fit: cover;
  box-shadow: 0 6px 18px rgba(37, 99, 235, .28);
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
.btn.danger-fill { background: var(--err); border-color: transparent; color: #fff; }
.btn.sm { padding: 5px 10px; border-radius: 8px; font-size: 12.5px; white-space: nowrap; }
.btn:disabled { opacity: .55; cursor: not-allowed; transform: none; }
.list-item { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 10px; margin-bottom: 8px; }
.list-item.key-item { flex-direction: column; align-items: stretch; gap: 8px; }
.key-meta { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; min-width: 0; }
.key-meta b { overflow-wrap: anywhere; }
.key-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.key-edit-form { display: flex; flex-direction: column; gap: 8px; }
.key-edit-form label.small { margin-top: 0; }
.key-edit-form input[type="text"], .key-edit-form input[type="number"], .key-edit-form select { margin-top: 0; padding: 7px 10px; }
.key-form-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.key-form-row > * { flex: 1; min-width: 110px; }
.modal-mask { position: fixed; inset: 0; background: rgba(15, 23, 42, .52); display: flex; align-items: center; justify-content: center; padding: 16px; z-index: 95; }
.modal-box { width: min(580px, 100%); max-height: 90vh; overflow-y: auto; background: var(--card); color: var(--text); border: 1px solid var(--border); border-radius: 16px; padding: 18px 20px; box-shadow: 0 20px 44px rgba(0, 0, 0, .28); }
.modal-hd { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding-bottom: 10px; border-bottom: 1px solid var(--border); margin-bottom: 12px; }
.modal-ft { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; padding-top: 12px; border-top: 1px solid var(--border); margin-top: 12px; }
.chk-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 8px; margin-bottom: 10px; }
.chk-item { display: flex; align-items: center; gap: 7px; font-size: 12.5px; padding: 7px 10px; border: 1px solid var(--border); border-radius: 9px; background: var(--soft); cursor: pointer; user-select: none; }
.chk-item input { width: auto; margin: 0; padding: 0; }
.copy-preview { width: 100%; font-family: ui-monospace, Consolas, monospace; font-size: 12px; line-height: 1.5; padding: 10px 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--soft); color: var(--text); resize: vertical; }
.tag.info { background: rgba(37, 99, 235, .14); color: var(--primary); }
.tag.err { background: rgba(220, 38, 38, .14); color: var(--err); }
.key-models-box {
  padding: 8px 10px; border: 1px dashed var(--border); border-radius: 9px;
  background: var(--soft); display: flex; flex-direction: column; gap: 6px;
}
.key-models-grid { display: flex; flex-wrap: wrap; gap: 8px 12px; max-height: 120px; overflow: auto; }
.chk-row { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--muted); cursor: pointer; }
.chk-row input { width: auto; margin: 0; }
.list-item .sub-line { display: block; color: var(--muted); font-size: 12px; margin-top: 2px; }
.tag { font-size: 11.5px; padding: 3px 8px; border-radius: 999px; background: var(--soft); color: var(--muted); white-space: nowrap; }
.tag.ok { background: rgba(5, 150, 105, .14); color: var(--ok); }
.tag.warn { background: rgba(217, 119, 6, .14); color: var(--warn); }
.key-value { font-family: ui-monospace, Consolas, monospace; font-size: 12px; word-break: break-all; }
.empty { padding: 16px; border: 1px dashed var(--border); border-radius: 10px; color: var(--muted); font-size: 13.5px; text-align: center; }
.progress { margin-top: 12px; padding: 11px 13px; border-radius: 10px; background: var(--soft); font-size: 13.5px; line-height: 1.5; }
.progress.running { border-left: 3px solid var(--primary); }
.progress.err { background: rgba(220, 38, 38, .12); color: var(--err); border-left: 3px solid var(--err); }
.keepalive-box { margin-top: 14px; padding: 12px 14px; border: 1px solid var(--border); border-radius: 11px; background: var(--soft); }
.keepalive-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; }
.keepalive-head b { font-size: 13.5px; }
.keepalive-controls { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.keepalive-controls label.chk-row { font-size: 13px; color: var(--text); }
.keepalive-period { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--muted); }
.keepalive-period input { width: 76px; margin-top: 0; padding: 5px 8px; }
.keepalive-status { margin-top: 9px; padding: 8px 10px; border-radius: 8px; background: var(--card); border: 1px solid var(--border); font-size: 12.5px; line-height: 1.5; }
.keepalive-status.warn { border-color: rgba(217, 119, 6, .4); background: rgba(217, 119, 6, .09); color: var(--warn); }
.keepalive-status.err { border-color: rgba(220, 38, 38, .35); background: rgba(220, 38, 38, .10); color: var(--err); }
.keepalive-note { margin-top: 7px; font-size: 12px; color: var(--muted); line-height: 1.45; }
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
.err-copyable { cursor: pointer; transition: background .15s ease, border-color .15s ease; }
.kv-row.err-copyable { background: rgba(220, 38, 38, .10); border: 1px solid rgba(220, 38, 38, .28); }
.kv-row.err-copyable:hover, .result.err.err-copyable:hover, .progress.err.err-copyable:hover {
  background: rgba(220, 38, 38, .18);
}
.err-copy-hint { display: block; margin-top: 4px; font-size: 11.5px; color: var(--err); font-weight: 600; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.chip { font-size: 12px; padding: 4px 9px; border-radius: 999px; background: var(--soft); border: 1px solid var(--border); cursor: pointer; }
.toast {
  position: fixed; left: 50%; bottom: 24px; transform: translate(-50%, 20px);
  background: #111827; color: #fff; padding: 10px 18px; border-radius: 14px; font-size: 13.5px;
  opacity: 0; pointer-events: none; transition: opacity .2s ease, transform .2s ease; z-index: 99; max-width: min(680px, 92vw);
  box-shadow: 0 12px 28px rgba(15, 23, 42, .28); word-break: break-word; line-height: 1.45;
}
.toast.show { opacity: 1; transform: translate(-50%, 0); pointer-events: auto; }
.toast.ok { background: #065f46; border-radius: 999px; }
.toast.err { background: #991b1b; padding: 12px 16px; border: 1px solid rgba(254, 202, 202, .35); }
.toast.err.clickable { cursor: pointer; }
.toast.err.clickable:hover { background: #b91c1c; }
.toast-row { display: flex; align-items: flex-start; gap: 10px; }
.toast-main { flex: 1; min-width: 0; }
.toast-msg { font-weight: 500; overflow-wrap: anywhere; }
.toast-tip {
  margin-top: 6px; padding-top: 6px; border-top: 1px dashed rgba(255, 255, 255, .28);
  font-size: 12px; color: #fee2e2; display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
}
.toast-tip code {
  font-family: ui-monospace, Consolas, monospace; font-size: 11.5px;
  background: rgba(0, 0, 0, .24); padding: 2px 6px; border-radius: 6px; word-break: break-all;
}
.toast-close {
  border: 0; background: rgba(255, 255, 255, .14); color: #fff; width: 22px; height: 22px;
  border-radius: 999px; cursor: pointer; font-size: 14px; line-height: 22px; text-align: center;
  flex: 0 0 auto; padding: 0;
}
.toast-close:hover { background: rgba(255, 255, 255, .26); }
.toast-actions { margin-top: 7px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.toast-btn {
  border: 1px solid rgba(255, 255, 255, .36); background: rgba(255, 255, 255, .14); color: #fff;
  padding: 3px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 600; cursor: pointer;
}
.toast-btn:hover { background: rgba(255, 255, 255, .26); }
.err-mini-actions { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
.err-mini-btn {
  border: 1px solid rgba(220, 38, 38, .35); background: rgba(255, 255, 255, .82); color: #991b1b;
  padding: 2px 8px; border-radius: 999px; font-size: 11.5px; font-weight: 600; cursor: pointer;
}
.err-mini-btn:hover { background: #fee2e2; }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) .err-mini-btn { background: rgba(15, 23, 42, .6); color: #fecaca; border-color: rgba(248, 113, 113, .4); }
  :root:not([data-theme="light"]) .err-mini-btn:hover { background: rgba(153, 27, 27, .45); }
}
:root[data-theme="dark"] .err-mini-btn { background: rgba(15, 23, 42, .6); color: #fecaca; border-color: rgba(248, 113, 113, .4); }
:root[data-theme="dark"] .err-mini-btn:hover { background: rgba(153, 27, 27, .45); }
.update-banner {
  margin-bottom: 18px; padding: 14px 16px; border-radius: var(--radius);
  border: 1px solid rgba(37, 99, 235, .28); background: rgba(37, 99, 235, .08);
  box-shadow: var(--shadow);
}
.update-banner.err { border-color: rgba(220, 38, 38, .35); background: rgba(220, 38, 38, .08); }
.update-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.update-notes {
  margin: 10px 0 0; padding: 10px 12px; border-radius: 10px;
  background: var(--card); border: 1px solid var(--border);
  font-size: 12.5px; line-height: 1.55; color: var(--text);
  max-height: 220px; overflow: auto;
}
.update-notes h4 { margin: 8px 0 4px; font-size: 13px; font-weight: 700; color: var(--text); }
.update-notes h4:first-child { margin-top: 0; }
.update-notes p { margin: 4px 0; color: var(--muted); word-break: break-word; }
.update-notes p:first-child { margin-top: 0; }
.update-notes p:last-child, .update-notes ul:last-child { margin-bottom: 0; }
.update-notes ul { margin: 4px 0 6px; padding-left: 18px; color: var(--muted); }
.update-notes li { margin: 2px 0; word-break: break-word; }
.update-notes strong { color: var(--text); font-weight: 600; }
.update-notes code {
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 11.5px;
  padding: 1px 5px; border-radius: 5px; background: var(--soft); color: var(--text);
}
.update-bar { height: 6px; border-radius: 999px; background: rgba(37, 99, 235, .18); margin-top: 10px; overflow: hidden; }
.update-bar > span { display: block; height: 100%; background: var(--primary); transition: width .2s ease; }
footer { text-align: center; color: var(--muted); font-size: 12px; margin-top: 26px; }
</style>
<script>
window.__INITIAL_APPEARANCE__ = /*__INITIAL_APPEARANCE__*/{};
(function () {
  try {
    var cfg = window.__INITIAL_APPEARANCE__ || {};
    var root = document.documentElement;
    var mode = cfg.mode === "dark" || cfg.mode === "light" ? cfg.mode : "";
    if (mode) { root.setAttribute("data-theme", mode); }
    var isDark = mode ? mode === "dark" : (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
    if (cfg.brandColor && /^#[0-9a-fA-F]{3,6}$/.test(cfg.brandColor)) {
      root.style.setProperty("--primary", cfg.brandColor);
    }
    var hasCustom = cfg.bgMode && cfg.bgMode !== "default";
    if (hasCustom) {
      var bgLayer = "none";
      if (cfg.bgMode === "solid") {
        bgLayer = cfg.bgColor || (isDark ? "#0b1220" : "#f2f5fb");
      } else if (cfg.bgMode === "gradient") {
        var c1 = cfg.bgColor || (isDark ? "#0b1220" : "#f2f5fb");
        var c2 = cfg.bgGradientEnd || (isDark ? "#1e1b4b" : "#dbeafe");
        var ang = Number(cfg.bgGradientAngle != null ? cfg.bgGradientAngle : 135);
        bgLayer = "linear-gradient(" + ang + "deg, " + c1 + " 0%, " + c2 + " 100%)";
      } else if (cfg.bgMode === "image" && cfg.bgImage) {
        var safeUrl = String(cfg.bgImage).replace(/"/g, "%22").replace(/\\)/g, "%29");
        bgLayer = 'url("' + safeUrl + '")';
      }
      if (bgLayer !== "none") {
        root.classList.add("has-custom-bg");
        root.style.setProperty("--bg-layer", bgLayer);
        root.style.setProperty("--bg-size", cfg.bgMode === "image" ? "cover" : "auto");
        var ov = cfg.bgMode === "image" ? Math.max(0, Math.min(0.85, Number(cfg.bgOverlay || 0))) : 0;
        root.style.setProperty("--bg-overlay", "rgba(" + (isDark ? "7,11,20" : "255,255,255") + ", " + ov + ")");
        root.style.setProperty("--card-alpha", String(Math.max(0.4, Math.min(1, Number(cfg.cardOpacity || 0.88)))));
        root.style.setProperty("--card-blur", Math.max(0, Math.min(24, Number(cfg.cardBlur || 0))) + "px");
      }
    }
    if (cfg.textColor && /^#[0-9a-fA-F]{3,6}$/.test(cfg.textColor)) {
      root.style.setProperty("--text", cfg.textColor);
    }
  } catch (_) {}
})();
</script>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div>
      <div class="brand"><img class="logo" src="/icon.png" alt="Egg Relay"><h1>Egg Relay 快捷助手</h1></div>
      <p class="sub">几步完成 Google 账号接入、网络代理设置与朋友密钥分发，无需懂技术。</p>
    </div>
    <div class="hero-actions">
      <span id="app-ver-pill" class="pill">v__APP_VERSION__</span>
      <span id="svc-pill" class="pill">正在读取状态...</span>
      <button class="btn ghost" id="btn-hub-theme" type="button" onclick="toggleHubTheme()" title="切换暗夜 / 白天模式（与控制台同步）">🌙 暗夜</button>
      <button class="btn ghost" id="btn-check-update" onclick="checkUpdate(true)">检查更新</button>
      <button class="btn ghost" onclick="refreshState()">刷新状态</button>
    </div>
  </header>
  <section id="update-banner" class="update-banner hidden"></section>

  <main class="grid">
    <section class="card span2">
      <div class="card-head"><h2>服务状态</h2><span class="hint">本地 AI 服务与网关运行情况</span></div>
      <div id="status-body" class="kv"></div>
      <div class="form-row" style="margin-top: 12px">
        <label for="tunnel-protocol">临时公网隧道协议</label>
        <select id="tunnel-protocol">
          <option value="auto">自动（auto，失败自动尝试 HTTP/2）</option>
          <option value="quic">QUIC（推荐 TUN 代理）</option>
          <option value="http2">HTTP/2（已分配域名但未注册连接时选此项）</option>
        </select>
        <div class="hint">若提示「已分配 trycloudflare.com 但未收到 Registered tunnel connection」（UDP/QUIC 被节点或网络拦截），请切为 <b>HTTP/2</b>；若 HTTP/2 报 TLS EOF，请切为 <b>QUIC</b>。</div>
      </div>
      <div class="form-row">
        <label for="tunnel-proxy-mode">临时公网隧道网络方式</label>
        <select id="tunnel-proxy-mode">
          <option value="direct">直连 / TUN 模式（默认，清空代理变量）</option>
          <option value="follow">跟随桌面网络代理（仅传递给支持的封装层）</option>
        </select>
        <div class="hint">注意：内置 cloudflared 原生不读取 HTTP_PROXY 环境变量，需依赖本机直连或 Clash TUN 路由。若卡在 Requesting new quick Tunnel，请开启 TUN 模式，并检查 Clash 分流规则<b>不要</b>包含 <code>PROCESS-NAME,cloudflared.exe,DIRECT</code>。</div>
        <div class="hint" style="margin-top:6px">提示：临时隧道重启或换新后会更换域名（频繁建连触发 429/1015 会跳过自动重试）。如需绑定自有固定域名或 Cloudflare Zero Trust Tunnel Token，可打开 Web 控制台「入口与朋友地址 → 自有固定域名连接口」；如需 0 元固定入口（重启不改客户端 URL），请打开统一 Web 控制台查看 <code>/__gateway/guide/cf-worker</code>，或阅读 <a href="https://github.com/su-moyun/egg-relay-desktop/blob/main/docs/CF_WORKER_FIXED_URL_GUIDE.md" target="_blank" rel="noopener noreferrer" style="color:var(--primary);text-decoration:none;font-weight:600">docs/CF_WORKER_FIXED_URL_GUIDE.md ↗</a>。</div>
      </div>
      <div class="row-actions">
        <button class="btn primary" onclick="openAdmin()">打开统一 Web 控制台</button>
        <button class="btn" id="tunnel-btn" onclick="toggleTunnel()">开启临时公网隧道</button>
        <button class="btn" onclick="openFolder('data')">打开数据目录</button>
        <button class="btn" onclick="openFolder('logs')">打开日志目录</button>
        <button class="btn" onclick="exportDiagnostics('file', '', '')">导出诊断报告 (.txt)</button>
      </div>
    </section>

    <section class="card span2" id="quick-local-card">
      <div class="card-head"><h2>本机快速接入</h2><span class="hint">日常统一连网关 :3001/v1（兼容配额/缓存/日志），随机上游端口仅作底层调试兜底</span></div>
      <div class="kv">
        <div class="kv-row">
          <span>网关 API 地址 (OpenAI Base URL)</span>
          <b class="mono"><span id="hub-quick-api-url">尚未就绪</span> <button type="button" class="btn sm ghost" style="margin-left:8px" onclick="copyHubApiUrl()">复制地址</button></b>
        </div>
      </div>
      <div class="key-form-row" style="margin-top:10px">
        <select id="hub-quick-key-select" style="flex:1.4;min-width:210px;margin-top:0" onchange="onHubQuickKeyChange()">
          <option value="">暂无可用密钥（点击右侧一键生成）</option>
        </select>
        <button type="button" class="btn" id="btn-hub-gen-self-key" style="flex:0 0 auto" onclick="createHubSelfKey()">+ 一键生成本机自用密钥</button>
        <button type="button" class="btn primary" style="flex:0 0 auto" onclick="copyHubUrlAndKey()">复制 URL + 密钥</button>
      </div>
      <details class="manual" id="hub-upstream-direct-details">
        <summary>高级：底层反代直连端口（仅调试兜底，绕过网关配额、缓存与调用日志）</summary>
        <div id="hub-upstream-direct-body" class="kv" style="margin-top:8px"></div>
      </details>
    </section>

    <section class="card span2">
      <div class="card-head"><h2>Google 账号</h2><span class="hint">内嵌登录支持点底部「+ 添加其他账号」登录多个账号后再提取全部账号</span></div>
      <div id="accounts-body"></div>
      <div class="row-actions">
        <button class="btn primary" id="btn-login-webview" onclick="startLogin('webview')">添加 Google 账号（内嵌登录）</button>
        <button class="btn" id="btn-login-edge" onclick="startLogin('edge')">添加 Google 账号（Edge 自动导入）</button>
      </div>
      <div class="hint" style="margin-top:6px">提示：内嵌登录默认不自动关窗，可点底部「+ 添加其他账号」连续登录多个账号，全部登完后点「提取全部账号并完成」。</div>
      <div id="login-progress" class="progress hidden"></div>
      <div id="keepalive-panel" class="keepalive-box">
        <div class="keepalive-head">
          <b>内置浏览器自动保活同步</b>
          <span id="keepalive-status-tag" class="tag">待初始化</span>
        </div>
        <div class="keepalive-controls">
          <label class="chk-row">
            <input type="checkbox" id="keepalive-enabled" checked>
            <span>启用后台巡检、无冷却定期预刷新与掉线自动重拉</span>
          </label>
          <label class="keepalive-period" for="keepalive-minutes">
            <span>预刷新周期</span>
            <input id="keepalive-minutes" type="number" min="10" max="720" value="25">
            <span>分钟</span>
          </label>
          <button type="button" class="btn sm" id="btn-keepalive-save" onclick="saveKeepaliveConfig()">保存设置</button>
          <button type="button" class="btn sm primary" id="btn-keepalive-sync" onclick="syncKeepaliveNow()">立即后台重拉 Cookie</button>
        </div>
        <div id="keepalive-status-box" class="keepalive-status">首次完成「内嵌登录」后自动开启后台保活巡检。</div>
        <div class="keepalive-note">同时兼容内置浏览器自动保活与独立 Edge / 浏览器扩展同步，互不冲突；冷却期将自动跳过定期预刷新，掉线或登出时绝不打扰弹窗。</div>
      </div>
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
      <div class="inline-form" style="margin-top:8px">
        <input id="key-purpose" placeholder="用途说明（可选），例如：朋友A酒馆 / Cherry Studio">
      </div>
      <details class="manual" id="create-key-advanced" style="margin-top:10px;padding-top:10px">
        <summary>新建选项：有效期 / 并发限流 / 搜索权限（可选）</summary>
        <div class="key-edit-form" style="margin-top:8px">
          <div class="key-form-row">
            <select id="create-key-ttl" onchange="onCreateKeyTtlChange()">
              <option value="">有效期：永久有效</option>
              <option value="3600">有效期：1 小时</option>
              <option value="21600">有效期：6 小时</option>
              <option value="86400">有效期：1 天</option>
              <option value="259200">有效期：3 天</option>
              <option value="604800">有效期：7 天</option>
              <option value="2592000">有效期：30 天</option>
              <option value="custom">有效期：自定义…</option>
            </select>
            <select id="create-key-expire-action">
              <option value="delete">到期：直接删除</option>
              <option value="rotate_key">到期：自动换新密钥</option>
            </select>
          </div>
          <div id="create-key-ttl-custom" class="key-form-row hidden">
            <input id="create-key-ttl-num" type="number" min="1" value="1" placeholder="时长">
            <select id="create-key-ttl-unit">
              <option value="60">分钟</option>
              <option value="3600">小时</option>
              <option value="86400" selected>天</option>
            </select>
          </div>
          <div class="key-form-row">
            <input id="create-key-max-conc" type="number" min="-1" placeholder="并发上限（空=全局，-1=不限）">
            <input id="create-key-rate-cnt" type="number" min="-1" placeholder="时间窗次数（空=全局，-1=不限）">
            <input id="create-key-rate-win" type="number" min="1" placeholder="窗口秒数(60)">
          </div>
          <label class="chk-row"><input id="create-key-search" type="checkbox" checked><span>允许联网搜索</span></label>
        </div>
      </details>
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
<div id="hub-copy-modal" class="modal-mask hidden" role="dialog" aria-modal="true">
  <div class="modal-box">
    <div class="modal-hd">
      <strong>复制密钥与用法说明</strong>
      <button type="button" class="btn sm ghost" onclick="closeHubCopyModal()">关闭</button>
    </div>
    <div class="chk-grid">
      <label class="chk-item"><input type="checkbox" id="hchk-copy-key" checked onchange="onHubCopyOptionChange()"><span>API 密钥 (sk-...)</span></label>
      <label class="chk-item"><input type="checkbox" id="hchk-copy-url" checked onchange="onHubCopyOptionChange()"><span>API 入口地址 (URL)</span></label>
      <label class="chk-item"><input type="checkbox" id="hchk-copy-quota" checked onchange="onHubCopyOptionChange()"><span>配额与模型限制</span></label>
      <label class="chk-item"><input type="checkbox" id="hchk-copy-meta" checked onchange="onHubCopyOptionChange()"><span>有效期与搜索权限</span></label>
      <label class="chk-item"><input type="checkbox" id="hchk-copy-my" checked onchange="onHubCopyOptionChange()"><span>自助查额度 (/my) 与用法</span></label>
    </div>
    <div id="hub-copy-url-row" class="form-row">
      <label for="hub-copy-url-select">要附带的 API 地址：</label>
      <select id="hub-copy-url-select" onchange="onHubCopyOptionChange()"></select>
    </div>
    <div class="form-row">
      <label for="hub-copy-preview">预览（可直接编辑）：</label>
      <textarea id="hub-copy-preview" class="copy-preview" rows="8"></textarea>
    </div>
    <div class="modal-ft">
      <button type="button" class="btn" onclick="copyHubOnlyKey()">仅复制密钥</button>
      <button type="button" class="btn ghost" onclick="closeHubCopyModal()">取消</button>
      <button type="button" class="btn primary" onclick="confirmHubCopyModal()">复制所选内容</button>
    </div>
  </div>
</div>
<div id="toast" class="toast"></div>
<script>
const HUB_TOKEN = "__HUB_TOKEN__";
const pageState = { data: null, login: null, loginTimer: null, loginWasRunning: false, lastSuccessShown: false, editingKeyId: null, confirmDeleteKeyId: null, updateTimer: null, forceShowUpdate: false, knownModels: null, copyModalCtx: null, selectedQuickKey: "", appearance: window.__INITIAL_APPEARANCE__ || {}, lastAppearanceSig: "" };

function hubEffectiveDark(cfg) {
  const c = cfg || {};
  if (c.mode === "dark") { return true; }
  if (c.mode === "light") { return false; }
  return Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
}
function applyHubAppearance(cfg) {
  const next = cfg && typeof cfg === "object" ? cfg : {};
  pageState.appearance = next;
  const sig = JSON.stringify(next);
  const root = document.documentElement;
  const isDark = hubEffectiveDark(next);
  if (sig !== pageState.lastAppearanceSig) {
    pageState.lastAppearanceSig = sig;
    if (next.mode === "dark" || next.mode === "light") {
      root.setAttribute("data-theme", next.mode);
    } else {
      root.removeAttribute("data-theme");
    }
    if (next.brandColor && /^#[0-9a-fA-F]{3,6}$/.test(next.brandColor)) {
      root.style.setProperty("--primary", next.brandColor);
    } else {
      root.style.removeProperty("--primary");
    }
    let bgLayer = "none";
    if (next.bgMode === "solid") {
      bgLayer = next.bgColor || (isDark ? "#0b1220" : "#f2f5fb");
    } else if (next.bgMode === "gradient") {
      const c1 = next.bgColor || (isDark ? "#0b1220" : "#f2f5fb");
      const c2 = next.bgGradientEnd || (isDark ? "#1e1b4b" : "#dbeafe");
      const ang = Number(next.bgGradientAngle != null ? next.bgGradientAngle : 135);
      bgLayer = "linear-gradient(" + ang + "deg, " + c1 + " 0%, " + c2 + " 100%)";
    } else if (next.bgMode === "image" && next.bgImage) {
      const safeUrl = String(next.bgImage).replace(/"/g, "%22").replace(/\\)/g, "%29");
      bgLayer = 'url("' + safeUrl + '")';
    }
    const hasCustom = Boolean(next.bgMode && next.bgMode !== "default" && bgLayer !== "none");
    root.classList.toggle("has-custom-bg", hasCustom);
    root.style.setProperty("--bg-layer", bgLayer);
    root.style.setProperty("--bg-size", hasCustom && next.bgMode === "image" ? "cover" : "auto");
    const ov = hasCustom && next.bgMode === "image" ? Math.max(0, Math.min(0.85, Number(next.bgOverlay || 0))) : 0;
    root.style.setProperty("--bg-overlay", "rgba(" + (isDark ? "7,11,20" : "255,255,255") + ", " + ov + ")");
    root.style.setProperty("--card-alpha", hasCustom ? String(Math.max(0.4, Math.min(1, Number(next.cardOpacity || 0.88)))) : "1");
    root.style.setProperty("--card-blur", hasCustom ? Math.max(0, Math.min(24, Number(next.cardBlur || 0))) + "px" : "0px");
    if (next.textColor && /^#[0-9a-fA-F]{3,6}$/.test(next.textColor)) {
      root.style.setProperty("--text", next.textColor);
    } else {
      root.style.removeProperty("--text");
    }
  }
  const btn = $("btn-hub-theme");
  if (btn) {
    btn.textContent = isDark ? "☀️ 白天" : "🌙 暗夜";
  }
}
async function toggleHubTheme() {
  const cur = pageState.appearance || {};
  const nextMode = hubEffectiveDark(cur) ? "light" : "dark";
  const next = Object.assign({}, cur, { mode: nextMode });
  applyHubAppearance(next);
  try {
    const res = await api("/api/desktop/appearance", { mode: nextMode, source: "hub" });
    if (res && res.appearance) {
      applyHubAppearance(res.appearance);
    }
  } catch (err) {
    showErrorToast(err, "desktop");
  }
}

function $(id) { return document.getElementById(id); }
function esc(value) {
  return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
    return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c];
  });
}
const WIN_LOG_RE = /([A-Za-z]:(?:\\\\|\\/)+(?:[^\\\\\\/:*?"<>|\\r\\n{}\\[\\]()（）'"`,;；，。！？】]+(?:\\\\|\\/))*[^\\\\\\/:*?"<>|\\r\\n{}\\[\\]()（）'"`,;；，。！？】]+\\.(?:log|txt))(?=$|[\\s"'`)\\]},;；，。！？）\\]】])/i;
const POSIX_LOG_RE = /(?:^|[^A-Za-z0-9_:])(\\/(?:[^\\/\\r\\n{}\\[\\]()（）'"`,;；，。！？】\\s]+\\/)*[^\\/\\r\\n{}\\[\\]()（）'"`,;；，。！？】\\s]+\\.(?:log|txt))(?=$|[\\s"'`)\\]},;；，。！？）\\]】])/i;

function extractLogPathFromMessage(message) {
  const raw = String(message || "").trim();
  if (!raw) { return ""; }
  const normalized = raw.replace(/\\\\{2,}/g, "\\\\");
  const winMatch = normalized.match(WIN_LOG_RE);
  if (winMatch && winMatch[1]) {
    return winMatch[1].replace(/\\\\{2,}/g, "\\\\").trim();
  }
  const posixMatch = normalized.match(POSIX_LOG_RE);
  if (posixMatch && posixMatch[1]) {
    return posixMatch[1].trim();
  }
  return "";
}

function resolveErrorLogPath(message, explicitPath, category) {
  const extracted = extractLogPathFromMessage(message);
  if (extracted) { return extracted; }
  if (explicitPath) { return String(explicitPath); }
  const paths = (pageState.data && pageState.data.paths) || {};
  const text = String(message || "").toLowerCase();
  const cat = String(category || "").toLowerCase();
  if (/named-gw|cf_tunnel|fixed-domain|固定域名/.test(text)) {
    return paths.named_gw_log || paths.logs_dir || "";
  }
  if (cat === "tunnel" || /quick-url|quick_tunnel|quick-gw|cloudflared|trycloudflare|隧道/.test(text)) {
    return paths.quick_gw_log || paths.logs_dir || "";
  }
  if (cat === "gateway" || /gateway|网关|密钥|\\/admin/.test(text)) {
    return paths.gateway_log || paths.logs_dir || "";
  }
  if (cat === "aistudio" || cat === "proxy" || /aistudio|cookie|代理|测通/.test(text)) {
    return paths.aistudio_log || paths.logs_dir || "";
  }
  if (cat === "keepalive" || /login-window|keepalive|保活|重拉|内置浏览器/.test(text)) {
    return paths.login_window_log || paths.desktop_log || paths.logs_dir || "";
  }
  if (cat === "login" || /登录|webview|edge/.test(text)) {
    return paths.desktop_log || paths.logs_dir || "";
  }
  if (cat === "supervisor" || /supervisor|worker/.test(text)) {
    return paths.supervisor_log || paths.logs_dir || "";
  }
  return paths.logs_dir || paths.desktop_log || "";
}

function hideToast() {
  const el = $("toast");
  clearTimeout(el._timer);
  el.className = "toast";
  el.onclick = null;
  el.onmouseenter = null;
  el.onmouseleave = null;
  el.title = "";
}

function scheduleToastHide(delayMs) {
  const el = $("toast");
  clearTimeout(el._timer);
  el._timer = setTimeout(hideToast, delayMs);
}

function humanizeClientError(errOrMsg, status) {
  const raw = typeof errOrMsg === "string"
    ? errOrMsg
    : String((errOrMsg && (errOrMsg.message || (errOrMsg.payload && errOrMsg.payload.message))) || errOrMsg || "");
  const trimmed = raw.trim();
  const code = Number(status || (errOrMsg && errOrMsg.status) || 0);
  const low = trimmed.toLowerCase();
  if (trimmed.indexOf("；解决方案：") !== -1 || trimmed.indexOf("解决方案：") !== -1) {
    return trimmed;
  }
  const isAbort = (errOrMsg && errOrMsg.name === "AbortError") ||
    low.indexOf("aborterror") !== -1 ||
    low.indexOf("the user aborted a request") !== -1 ||
    low.indexOf("signal is aborted") !== -1;
  if (isAbort) {
    return "请求已取消或等待超时；解决方案：请检查本地服务与网络连接后重试（原始信息：" + (trimmed || "AbortError") + "）";
  }
  if (
    low.indexOf("failed to fetch") !== -1 ||
    low.indexOf("networkerror") !== -1 ||
    low.indexOf("network request failed") !== -1 ||
    low.indexOf("load failed") !== -1 ||
    low.indexOf("err_connection") !== -1
  ) {
    return "无法连接本地快捷助手服务（桌面服务可能未启动、正在重启或连接中断）；解决方案：请稍候数秒刷新页面，或从系统托盘重新打开快捷助手（原始信息：" + trimmed + "）";
  }
  if (code === 401 || low.indexOf("missing_token") !== -1) {
    return "桌面助手访问令牌缺失或已失效（HTTP 401）；解决方案：请刷新当前页面，或从系统托盘重新打开快捷助手（原始信息：" + (trimmed || "HTTP 401") + "）";
  }
  if (code === 403 || low.indexOf("invalid_token") !== -1 || low.indexOf("forbidden_host") !== -1 || low.indexOf("forbidden_origin") !== -1) {
    return "请求被本地安全策略拒绝（HTTP 403）；解决方案：请仅在本机快捷助手窗口内操作，并刷新页面重试（原始信息：" + (trimmed || "HTTP 403") + "）";
  }
  if (code === 502 || low === "http 502" || low.indexOf("502 bad gateway") !== -1) {
    return "本地反代或上游返回异常（HTTP 502）；解决方案：请检查本地 AI 服务与网关进程是否运行正常，或检查代理连通性后重试（原始信息：" + (trimmed || "HTTP 502") + "）";
  }
  if (code === 503 || low === "http 503" || low.indexOf("503 service unavailable") !== -1) {
    return "服务暂时不可用（HTTP 503）；解决方案：请稍候数秒等待服务启动完成后重试（原始信息：" + (trimmed || "HTTP 503") + "）";
  }
  if (code === 504 || code === 524 || low === "http 504" || low === "http 524" || low.indexOf("504 gateway") !== -1 || low.indexOf("gateway time-out") !== -1) {
    const sc = code || (low.indexOf("524") !== -1 ? 524 : 504);
    return "代理或隧道等待响应超时（HTTP " + sc + "）；解决方案：请检查本机网络代理、隧道协议设置或服务负载后重试（原始信息：" + (trimmed || ("HTTP " + sc)) + "）";
  }
  if (/<!doctype\\s+html|<html\\b|<title[\\s>]/i.test(trimmed)) {
    const m = trimmed.match(/<title[^>]*>([\\s\\S]*?)<\\/title>/i);
    const title = m ? m[1].replace(/\\s+/g, " ").trim() : ("HTTP " + (code || "错误"));
    return "服务端返回异常错误页（" + title + "）；解决方案：请检查本地服务、网络代理或隧道状态后刷新重试（原始信息：" + title + "）";
  }
  if (low.indexOf("quic") !== -1 || low.indexOf("no recent network activity") !== -1) {
    return "公网隧道 QUIC (UDP) 连接超时；解决方案：请在隧道协议下拉框切换为 HTTP/2 重试，或开启代理软件 TUN 模式（原始信息：" + trimmed + "）";
  }
  if (low.indexOf("tls") !== -1 || low.indexOf("ssl") !== -1 || low.indexOf("handshake") !== -1 || low.indexOf("certificate") !== -1) {
    return "TLS/SSL 安全连接握手失败或超时；解决方案：请检查系统时间、代理节点稳定性，或尝试切换隧道协议重试（原始信息：" + trimmed + "）";
  }
  if (low.indexOf("timed out") !== -1 || low.indexOf("timeout") !== -1) {
    return "网络连接或等待响应超时；解决方案：请检查本机网络与代理设置后重试（原始信息：" + trimmed + "）";
  }
  if (low.indexOf("connection refused") !== -1 || low.indexOf("econnrefused") !== -1 || low.indexOf("10061") !== -1) {
    return "目标服务连接被拒绝；解决方案：请确认本地服务或代理软件已启动且端口配置正确后重试（原始信息：" + trimmed + "）";
  }
  if (low.indexOf("proxyerror") !== -1 || low.indexOf("tunnel connection failed") !== -1) {
    return "网络代理连接异常；解决方案：请检查代理软件运行状态、端口与节点可用性后重试（原始信息：" + trimmed + "）";
  }
  if (!trimmed) {
    return "操作失败；解决方案：请刷新页面或导出诊断日志排查";
  }
  if (!/[\\u4e00-\\u9fff]/.test(trimmed)) {
    return "操作失败；解决方案：请稍后重试，或导出诊断日志排查（原始信息：" + trimmed + "）";
  }
  return trimmed + "；解决方案：请检查相关配置后重试，或导出诊断日志排查";
}

function toast(message, kind, options) {
  const el = $("toast");
  const opts = options || {};
  clearTimeout(el._timer);
  el.innerHTML = "";
  el.onclick = null;
  el.onmouseenter = null;
  el.onmouseleave = null;
  el.title = "";

  const isErr = kind === "err";
  const rawMessage = String(message || "");
  const displayMessage = isErr ? humanizeClientError(rawMessage) : rawMessage;
  const logPath = isErr
    ? (resolveErrorLogPath(rawMessage, opts.logPath, opts.category) || resolveErrorLogPath(displayMessage, opts.logPath, opts.category))
    : "";

  const row = document.createElement("div");
  row.className = "toast-row";
  const main = document.createElement("div");
  main.className = "toast-main";
  const msgEl = document.createElement("div");
  msgEl.className = "toast-msg";
  msgEl.textContent = displayMessage;
  main.appendChild(msgEl);

  if (isErr && logPath) {
    const tip = document.createElement("div");
    tip.className = "toast-tip";
    const label = document.createElement("span");
    label.textContent = "点击此报错直接复制日志路径：";
    const code = document.createElement("code");
    code.textContent = logPath;
    tip.appendChild(label);
    tip.appendChild(code);
    main.appendChild(tip);
  }
  if (isErr) {
    const actions = document.createElement("div");
    actions.className = "toast-actions";
    const btnTxt = document.createElement("button");
    btnTxt.type = "button";
    btnTxt.className = "toast-btn";
    btnTxt.textContent = "导出 .txt 发群";
    btnTxt.onclick = function (event) {
      event.stopPropagation();
      exportDiagnostics("file", displayMessage, logPath);
    };
    const btnCopy = document.createElement("button");
    btnCopy.type = "button";
    btnCopy.className = "toast-btn";
    btnCopy.textContent = "复制脱敏日志";
    btnCopy.onclick = function (event) {
      event.stopPropagation();
      exportDiagnostics("clipboard", displayMessage, logPath);
    };
    actions.appendChild(btnTxt);
    actions.appendChild(btnCopy);
    main.appendChild(actions);
  }
  row.appendChild(main);

  if (isErr) {
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "toast-close";
    closeBtn.textContent = "×";
    closeBtn.title = "关闭";
    closeBtn.setAttribute("aria-label", "关闭");
    closeBtn.onclick = function (event) {
      event.stopPropagation();
      hideToast();
    };
    row.appendChild(closeBtn);
  }

  el.appendChild(row);
  el.className = "toast show" + (kind ? " " + kind : "") + (isErr && logPath ? " clickable" : "");

  if (isErr && logPath) {
    el.title = "点击直接复制日志路径：" + logPath;
    el.onclick = function () {
      copyText(logPath, "已复制日志路径：" + logPath);
    };
  }

  const autoHideMs = isErr ? 12000 : 3400;
  if (isErr) {
    el.onmouseenter = function () { clearTimeout(el._timer); };
    el.onmouseleave = function () {
      if (el.classList.contains("show")) { scheduleToastHide(4500); }
    };
  }
  scheduleToastHide(autoHideMs);
}

function showErrorToast(errOrMsg, category) {
  if (errOrMsg && typeof errOrMsg === "object") {
    const payload = errOrMsg.payload || {};
    const msg = humanizeClientError(errOrMsg.message || payload.message || "操作失败", errOrMsg.status);
    toast(msg, "err", {
      logPath: payload.log_path || "",
      category: category || ""
    });
    return;
  }
  toast(humanizeClientError(String(errOrMsg || "操作失败")), "err", { category: category || "" });
}

function appendDiagnosticMiniButtons(container, message, logPath) {
  if (!container) { return; }
  const bar = document.createElement("div");
  bar.className = "err-mini-actions";
  const btnTxt = document.createElement("button");
  btnTxt.type = "button";
  btnTxt.className = "err-mini-btn";
  btnTxt.textContent = "导出 .txt 发群";
  btnTxt.onclick = function (event) {
    event.stopPropagation();
    exportDiagnostics("file", message, logPath);
  };
  const btnCopy = document.createElement("button");
  btnCopy.type = "button";
  btnCopy.className = "err-mini-btn";
  btnCopy.textContent = "复制脱敏日志";
  btnCopy.onclick = function (event) {
    event.stopPropagation();
    exportDiagnostics("clipboard", message, logPath);
  };
  bar.appendChild(btnTxt);
  bar.appendChild(btnCopy);
  container.appendChild(bar);
}

function bindCopyableError(el, message, explicitPath, category) {
  if (!el) { return ""; }
  const logPath = resolveErrorLogPath(message, explicitPath, category);
  if (!logPath) {
    el.classList.remove("err-copyable");
    el.onclick = null;
    el.title = "";
    return "";
  }
  el.classList.add("err-copyable");
  el.title = "点击直接复制日志路径：" + logPath;
  el.onclick = function () {
    copyText(logPath, "已复制日志路径：" + logPath);
  };
  return logPath;
}

async function exportDiagnostics(mode, errorMessage, logPath) {
  try {
    const result = await api("/api/desktop/diagnostics/export", {
      mode: mode || "file",
      error_message: String(errorMessage || ""),
      log_path: String(logPath || ""),
      reveal: true
    });
    if (mode === "clipboard") {
      toast(result.message || "已复制脱敏诊断日志", "ok");
      return;
    }
    if (result.path) {
      await copyText(result.path, result.message || ("已导出并复制路径：" + result.path));
    } else {
      toast(result.message || "已导出脱敏诊断报告", "ok");
    }
  } catch (err) {
    showErrorToast(err, "desktop");
  }
}
async function api(path, body) {
  const headers = { "X-Egg-Desktop-Token": HUB_TOKEN };
  const options = { method: body === undefined ? "GET" : "POST", headers: headers, cache: "no-store" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch (fetchErr) {
    const netErr = new Error(humanizeClientError(fetchErr, 0));
    netErr.cause = fetchErr;
    netErr.status = 0;
    netErr.payload = {};
    throw netErr;
  }
  let data = {};
  let rawText = "";
  try {
    rawText = await response.text();
    data = rawText ? JSON.parse(rawText) : {};
    if (!data || typeof data !== "object") { data = {}; }
  } catch (err) {
    data = {};
  }
  if (!response.ok) {
    const rawMsg = data.message || data.error || (rawText && rawText.trim().slice(0, 300)) || ("HTTP " + response.status);
    const error = new Error(humanizeClientError(rawMsg, response.status));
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
    showErrorToast(err, "supervisor");
  }
}

function renderState(data) {
  const appInfo = data.app || {};
  const verPill = $("app-ver-pill");
  if (verPill && appInfo.version) { verPill.textContent = "v" + String(appInfo.version); }
  if (data.appearance) { applyHubAppearance(data.appearance); }
  if (data.update) { renderUpdateBanner(data.update); }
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
  const fd = (svc && svc.fixed_domain) || {};
  const fdHasUrl = Boolean(fd && fd.url);
  const fdDisplayUrl = fdHasUrl ? (fd.api_url || fd.url) : "";
  const fdCheck = (fd && fd.last_check) || {};
  let fdStatusText = "";
  if (fdHasUrl) {
    if (fdCheck.ok === true) {
      const fdLatency = Number(fdCheck.latency_ms || 0);
      fdStatusText = " · 已连通" + (fdLatency > 0 ? " (" + fdLatency + "ms)" : "");
    } else if (fdCheck.ok === false) {
      fdStatusText = " · 未连通";
    } else {
      fdStatusText = " · 待检测";
    }
  }
  $("status-body").innerHTML =
    '<div class="kv-row"><span>上游 AI 服务</span><b>' + (svc.ai_healthy ? "正常" : "未连接") +
      (svc.ai_port ? " · 端口 " + esc(svc.ai_port) + ' <span class="small">（随机端口仅作底层调试兜底）</span>' : "") + '</b></div>' +
    '<div class="kv-row"><span>网关服务</span><b>' + (svc.gateway_healthy ? "正常" : "未连接") +
      (svc.gateway_port ? " · 端口 " + esc(svc.gateway_port) : "") + '</b></div>' +
    '<div class="kv-row"><span>本机 API 地址</span><b class="mono">' +
      esc(data.local_api_url || "尚未就绪") +
      (data.local_api_url ? ' <button type="button" class="btn sm ghost" style="margin-left:8px" onclick="copyHubApiUrl()">复制</button>' : '') +
      '</b></div>' +
    (fdHasUrl ? '<div class="kv-row"><span>固定域名入口</span><b class="mono">' +
      esc(fdDisplayUrl) + '<span class="small">' + esc(fdStatusText) + '</span></b></div>' : "") +
    '<div class="kv-row"><span>临时公网隧道</span><b>' +
      (qtUrl ? esc(qtUrl) : "未开启") + '</b></div>' +
    '<div class="kv-row"><span>隧道连接状态</span><b>' + esc(tunnelStateLabel) +
      (qtUrl ? " · 连接数 " + esc(qtConnections) + " · 协议 " + esc(String(qtProtocol).toUpperCase()) : "") +
      '</b></div>' +
    (qtLastError ? '<div id="qt-last-error-row" class="kv-row err-copyable"><span>隧道最近错误</span><b class="small">' +
      esc(humanizeClientError(qtLastError)) + '<span class="err-copy-hint">点击复制日志路径</span></b></div>' : "") +
    '<div class="kv-row"><span>扩展目录</span><b class="mono small">' +
      esc(data.extension_dir || "未找到") + '</b></div>' +
    (data.wizard_completed ? '<div class="kv-row"><span>向导状态</span><b>已完成</b></div>' : "") +
    (errorKeys.length ? '<div id="state-errors-row" class="kv-row err-copyable"><span>提示</span><b class="small">' +
      esc(errorKeys.map(function (k) { return humanizeClientError(errors[k]); }).join("；")) +
      '<span class="err-copy-hint">点击复制日志路径</span></b></div>' : "");

  if (qtLastError) {
    const qtDisplayErr = humanizeClientError(qtLastError);
    const qtRow = $("qt-last-error-row");
    const qtLogPath = bindCopyableError(qtRow, qtLastError, "", "tunnel");
    appendDiagnosticMiniButtons(qtRow ? qtRow.querySelector("b") : null, qtDisplayErr, qtLogPath);
  }
  if (errorKeys.length) {
    const rawJoinedErrors = errorKeys.map(function (k) { return errors[k]; }).join("；");
    const displayJoinedErrors = errorKeys.map(function (k) { return humanizeClientError(errors[k]); }).join("；");
    const errRow = $("state-errors-row");
    const errLogPath = bindCopyableError(errRow, rawJoinedErrors, "", "");
    appendDiagnosticMiniButtons(errRow ? errRow.querySelector("b") : null, displayJoinedErrors, errLogPath);
  }

  $("tunnel-btn").textContent = data.tunnel_active ? "停止临时公网隧道" : "开启临时公网隧道";
  const protocolSelect = $("tunnel-protocol");
  const serverProtocol = data.cloudflared_protocol || qtProtocol || "auto";
  if (protocolSelect && pageState.lastTunnelProtocol !== serverProtocol) {
    protocolSelect.value = serverProtocol;
    pageState.lastTunnelProtocol = serverProtocol;
  }
  const tunnelProxySelect = $("tunnel-proxy-mode");
  const serverTunnelProxy = data.cloudflared_proxy_mode || "direct";
  if (tunnelProxySelect && pageState.lastTunnelProxy !== serverTunnelProxy) {
    tunnelProxySelect.value = serverTunnelProxy;
    pageState.lastTunnelProxy = serverTunnelProxy;
  }

  const accounts = Array.isArray(data.accounts) ? data.accounts : [];
  $("accounts-body").innerHTML = accounts.length
    ? accounts.map(function (account) {
        return '<div class="list-item"><div><b>' + esc(account.name || "Google 账号") + '</b>' +
          '<span class="sub-line">' + esc(account.email || "") + " · " + esc(account.tier || "Free") +
          '</span></div><span class="tag ok">已导入</span></div>';
      }).join("")
    : '<div class="empty">还没有导入 Google 账号，请点击下方按钮登录添加。</div>';

  renderWebviewKeepalive(data.webview_keepalive);

  const keys = Array.isArray(data.api_keys) ? data.api_keys : [];
  renderKeys(keys);
  renderQuickLocalConnect(data, keys);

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
  if (mode === "custom" && !proxyUrl) { toast("请填写自定义代理地址", "err", { category: "proxy" }); return; }
  const body = { mode: mode, proxy_url: mode === "custom" ? proxyUrl : "", test: Boolean(doTest), save: Boolean(doSave), restart: true };
  try {
    const result = await api("/api/desktop/proxy", body);
    renderProxyResult(result);
    toast(result.message || "完成", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "proxy");
  }
}
function renderProxyResult(result) {
  const el = $("proxy-result");
  const test = result && result.test;
  if (!test) {
    el.className = "result hidden";
    el.onclick = null;
    el.title = "";
    return;
  }
  if (test.ok) {
    el.className = "result ok";
    el.onclick = null;
    el.title = "";
    el.textContent = "连接 Google AI Studio 成功" + (test.latency_ms ? "（" + test.latency_ms + " ms）" : "");
    return;
  }
  const rawProxyErr = String(test.error || "未知错误");
  const errText = humanizeClientError(rawProxyErr);
  el.className = "result err";
  el.innerHTML = "";
  const msgNode = document.createElement("div");
  msgNode.textContent = errText;
  el.appendChild(msgNode);
  const logPath = bindCopyableError(el, rawProxyErr, result && result.log_path, "proxy");
  if (logPath) {
    const hint = document.createElement("span");
    hint.className = "err-copy-hint";
    hint.textContent = "点击直接复制日志路径：" + logPath;
    el.appendChild(hint);
  }
  appendDiagnosticMiniButtons(el, errText, logPath);
}

async function startLogin(mode) {
  try {
    const result = await api("/api/desktop/login/" + mode, {});
    toast(result.message || "已开始登录采集", "ok");
    pollLogin();
  } catch (err) {
    if (err.payload && err.payload.busy) {
      showErrorToast(err, "login");
      pollLogin();
    } else {
      showErrorToast(err, "login");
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
  const isErr = !status.running && (status.status === "error" || status.status === "timeout");
  const loginDisplayMsg = isErr ? humanizeClientError(status.message || "登录采集失败") : String(status.message || "");
  if (loginDisplayMsg) { parts.push(esc(loginDisplayMsg)); }
  if (status.cookie_count) { parts.push("已读取 Cookie：" + esc(status.cookie_count)); }
  if (status.imported_count) { parts.push("已导入账号：" + esc(status.imported_count)); }
  el.innerHTML = parts.join(" · ");
  el.className = "progress " + (status.running ? "running" : (isErr ? "err" : ""));
  if (isErr) {
    const logPath = bindCopyableError(el, status.message || "", status.log_path, "login");
    if (logPath) {
      const hint = document.createElement("span");
      hint.className = "err-copy-hint";
      hint.textContent = "点击直接复制日志路径：" + logPath;
      el.appendChild(hint);
    }
    appendDiagnosticMiniButtons(el, loginDisplayMsg, logPath);
  } else {
    el.classList.remove("err-copyable");
    el.onclick = null;
    el.title = "";
  }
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
        toast(status.message || "登录采集未完成", "err", {
          logPath: status.log_path || "",
          category: "login"
        });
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
  if (!text) { toast("请先粘贴 Cookie JSON", "err", { category: "aistudio" }); return; }
  const prefix = $("name-prefix").value.trim() || "Google Account";
  try {
    const result = await api("/api/desktop/accounts/import-json", { cookies: text, name_prefix: prefix });
    toast(result.message || "导入成功", "ok");
    textarea.value = "";
    await refreshState();
  } catch (err) {
    showErrorToast(err, "aistudio");
  }
}

function formatKeepaliveTime(epochSec) {
  const ts = Number(epochSec || 0);
  if (!ts || !isFinite(ts)) { return ""; }
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch (e) {
    return "";
  }
}

function renderWebviewKeepalive(ka) {
  const box = $("keepalive-status-box");
  const tag = $("keepalive-status-tag");
  if (!box || !tag || !ka) { return; }

  const enabledChk = $("keepalive-enabled");
  const minInput = $("keepalive-minutes");
  const serverEnabled = Boolean(ka.enabled);
  const serverMinutes = Number(ka.proactive_refresh_minutes || 25);
  if (enabledChk && pageState.lastKeepaliveEnabled !== serverEnabled) {
    enabledChk.checked = serverEnabled;
    pageState.lastKeepaliveEnabled = serverEnabled;
  }
  if (minInput && pageState.lastKeepaliveMinutes !== serverMinutes) {
    minInput.value = String(serverMinutes);
    pageState.lastKeepaliveMinutes = serverMinutes;
  }

  const syncBtn = $("btn-keepalive-sync");
  if (syncBtn) {
    syncBtn.disabled = Boolean(ka.running || (pageState.login && pageState.login.running));
    syncBtn.textContent = ka.running ? "后台重拉中..." : "立即后台重拉 Cookie";
  }

  box.className = "keepalive-status";
  box.onclick = null;
  box.title = "";
  box.innerHTML = "";

  const timeText = formatKeepaliveTime(ka.last_sync_at);
  const logPathHint = ka.log_path || ((pageState.data && pageState.data.paths && pageState.data.paths.login_window_log) || "");

  if (ka.running) {
    tag.className = "tag info";
    tag.textContent = "后台同步中";
    box.textContent = "正在静默刷新并重拉内置浏览器 Cookie，请稍候...";
    return;
  }

  if (ka.needs_manual_login) {
    tag.className = "tag warn";
    tag.textContent = "需要重新登录";
    box.className = "keepalive-status warn";
    const errText = humanizeClientError(ka.last_sync_error || ka.last_sync_message || "内置浏览器 Google 登录态已退出");
    const msgNode = document.createElement("div");
    msgNode.textContent = errText + (timeText ? "（检测时间：" + timeText + "）" : "");
    box.appendChild(msgNode);
    const lp = bindCopyableError(box, errText, logPathHint, "keepalive");
    if (lp) {
      const hint = document.createElement("span");
      hint.className = "err-copy-hint";
      hint.textContent = "点击直接复制日志路径：" + lp;
      box.appendChild(hint);
    }
    appendDiagnosticMiniButtons(box, errText, lp);
    return;
  }

  if (ka.last_sync_ok === false && (ka.last_sync_error || ka.last_sync_message)) {
    tag.className = "tag err";
    tag.textContent = "最近同步失败";
    box.className = "keepalive-status err";
    const errText = humanizeClientError(ka.last_sync_error || ka.last_sync_message);
    const backoffText = ka.backoff_until && ka.backoff_until > (Date.now() / 1000)
      ? " · 下次自动重试：" + formatKeepaliveTime(ka.backoff_until)
      : "";
    const msgNode = document.createElement("div");
    msgNode.textContent = errText + (timeText ? "（时间：" + timeText + "）" : "") + backoffText;
    box.appendChild(msgNode);
    const lp = bindCopyableError(box, errText, logPathHint, "keepalive");
    if (lp) {
      const hint = document.createElement("span");
      hint.className = "err-copy-hint";
      hint.textContent = "点击直接复制日志路径：" + lp;
      box.appendChild(hint);
    }
    appendDiagnosticMiniButtons(box, errText, lp);
    return;
  }

  if (!ka.has_profile) {
    tag.className = "tag";
    tag.textContent = serverEnabled ? "待首次内嵌登录" : "已暂停";
    box.textContent = "尚未检测到内置浏览器会话，请先点击「添加 Google 账号（内嵌登录）」登录一次。";
    return;
  }

  if (!serverEnabled) {
    tag.className = "tag";
    tag.textContent = "已关闭自动保活";
    box.textContent = (ka.last_sync_message ? ka.last_sync_message + (timeText ? " · " + timeText : "") + " · " : "") + "自动后台保活已关闭，可随时点击右侧按钮手动后台重拉。";
    return;
  }

  tag.className = "tag ok";
  tag.textContent = "保活运行中";
  const parts = [];
  if (ka.last_sync_message) { parts.push(ka.last_sync_message); }
  else { parts.push("已检测到内置浏览器会话，自动巡检已就绪"); }
  if (timeText) { parts.push("最近同步：" + timeText); }
  parts.push("无冷却预刷新周期：" + serverMinutes + " 分钟");
  box.textContent = parts.join(" · ");
}

async function saveKeepaliveConfig() {
  const enabled = Boolean($("keepalive-enabled") && $("keepalive-enabled").checked);
  const rawMin = $("keepalive-minutes") ? Number($("keepalive-minutes").value) : 25;
  try {
    const res = await api("/api/desktop/webview-keepalive/config", {
      webview_keepalive_enabled: enabled,
      webview_proactive_refresh_minutes: isFinite(rawMin) ? Math.round(rawMin) : 25
    });
    pageState.lastKeepaliveEnabled = undefined;
    pageState.lastKeepaliveMinutes = undefined;
    if (res && res.webview_keepalive) { renderWebviewKeepalive(res.webview_keepalive); }
    toast((res && res.message) || "已保存内置浏览器保活设置", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "keepalive");
  }
}

async function syncKeepaliveNow() {
  const btn = $("btn-keepalive-sync");
  if (btn) { btn.disabled = true; btn.textContent = "后台重拉中..."; }
  try {
    const res = await api("/api/desktop/webview-keepalive/sync", {});
    if (res && res.webview_keepalive) { renderWebviewKeepalive(res.webview_keepalive); }
    toast((res && res.message) || "后台重拉 Cookie 成功", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "keepalive");
    await refreshState();
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "立即后台重拉 Cookie"; }
  }
}

function formatApiKey(raw) {
  const value = String(raw || "").trim();
  if (!value) { return ""; }
  return value.startsWith("sk-") ? value : ("sk-" + value);
}
function parseModelListText(raw) {
  const seen = {};
  const out = [];
  String(raw || "").split(/[\\s,，;；]+/).forEach(function (part) {
    const clean = part.trim();
    if (clean && !seen[clean]) { seen[clean] = true; out.push(clean); }
  });
  return out;
}
function renderEditKnownModels(kid, selectedList) {
  const listEl = $("edit-key-known-list-" + kid);
  if (!listEl) { return; }
  const known = Array.isArray(pageState.knownModels) ? pageState.knownModels : [];
  if (!known.length) {
    listEl.innerHTML = '<span class="small">暂未拉取到上游模型列表，可在下方输入框手动填写（逗号分隔）。</span>';
    return;
  }
  const selectedSet = {};
  (Array.isArray(selectedList) ? selectedList : []).forEach(function (m) {
    selectedSet[String(m)] = true;
  });
  listEl.innerHTML = known.map(function (m) {
    const chk = selectedSet[m] ? " checked" : "";
    return '<label class="chk-row"><input type="checkbox" name="edit-key-model-' + kid + '" value="' + esc(m) + '"' + chk + '><span>' + esc(m) + '</span></label>';
  }).join("");
}
async function ensureKnownModelsLoaded(kid, refresh, selectedList) {
  if (!refresh && Array.isArray(pageState.knownModels)) {
    renderEditKnownModels(kid, selectedList);
    return;
  }
  try {
    const result = await api("/api/desktop/keys/known-models" + (refresh ? "?refresh=true" : ""));
    pageState.knownModels = Array.isArray(result.models) ? result.models : [];
  } catch (err) {
    if (!Array.isArray(pageState.knownModels)) { pageState.knownModels = []; }
  }
  if (pageState.editingKeyId === kid) {
    const customEl = $("edit-key-custom-models-" + kid);
    const knownSet = {};
    pageState.knownModels.forEach(function (m) { knownSet[m] = true; });
    const current = Array.isArray(selectedList) ? selectedList : [];
    renderEditKnownModels(kid, current);
    if (customEl) {
      const extra = current.filter(function (m) { return !knownSet[m]; });
      customEl.value = extra.join(", ");
    }
  }
}
function renderQuickLocalConnect(data, keys) {
  const apiUrlEl = $("hub-quick-api-url");
  const apiUrl = String((data && data.local_api_url) || "").trim();
  if (apiUrlEl) { apiUrlEl.textContent = apiUrl || "尚未就绪"; }

  const sel = $("hub-quick-key-select");
  if (sel) {
    const activeKeys = (Array.isArray(keys) ? keys : []).filter(function (k) {
      return k && Number(k.status) === 1 && k.key;
    });
    const prev = pageState.selectedQuickKey || sel.value || "";
    if (activeKeys.length) {
      sel.innerHTML = activeKeys.map(function (k) {
        const fullKey = formatApiKey(k.key);
        const label = (k.name || "API Key") + (k.purpose ? " · " + k.purpose : "") + " (" + fullKey.slice(0, 9) + "...)";
        return '<option value="' + esc(fullKey) + '">' + esc(label) + '</option>';
      }).join("");
      const hasPrev = prev && activeKeys.some(function (k) { return formatApiKey(k.key) === prev; });
      sel.value = hasPrev ? prev : formatApiKey(activeKeys[0].key);
      pageState.selectedQuickKey = sel.value;
    } else {
      sel.innerHTML = '<option value="">暂无可用密钥（点击右侧一键生成）</option>';
      pageState.selectedQuickKey = "";
    }
  }

  const upBody = $("hub-upstream-direct-body");
  if (upBody) {
    const svc = (data && data.services) || {};
    const aiBase = String(svc.ai_base_url || "").replace(/\\/+$/, "");
    if (aiBase) {
      const upV1 = aiBase + "/v1";
      const upV1b = aiBase + "/v1beta";
      upBody.innerHTML =
        '<div class="kv-row"><span>底层 OpenAI /v1</span><b class="mono">' + esc(upV1) +
        ' <button type="button" class="btn sm ghost" style="margin-left:8px" onclick="copyHubUpstreamUrl(0)">复制</button></b></div>' +
        '<div class="kv-row"><span>底层 Gemini /v1beta</span><b class="mono">' + esc(upV1b) +
        ' <button type="button" class="btn sm ghost" style="margin-left:8px" onclick="copyHubUpstreamUrl(1)">复制</button></b></div>';
    } else {
      upBody.innerHTML = '<div class="small">底层 AI 服务尚未就绪</div>';
    }
  }
}
function onHubQuickKeyChange() {
  const sel = $("hub-quick-key-select");
  pageState.selectedQuickKey = sel ? String(sel.value || "") : "";
}
function copyHubApiUrl() {
  const apiUrl = String((pageState.data && pageState.data.local_api_url) || "").trim();
  if (!apiUrl) { toast("本机网关地址尚未就绪", "err", { category: "gateway" }); return; }
  copyText(apiUrl, "已复制本机网关地址：" + apiUrl);
}
function copyHubUpstreamUrl(kind) {
  const svc = (pageState.data && pageState.data.services) || {};
  const aiBase = String(svc.ai_base_url || "").replace(/\\/+$/, "");
  if (!aiBase) { toast("底层 AI 服务尚未就绪", "err", { category: "aistudio" }); return; }
  const target = (kind === 1 || kind === "v1beta") ? (aiBase + "/v1beta") : (aiBase + "/v1");
  copyText(target, "已复制底层直连地址：" + target);
}
async function createHubSelfKey() {
  const btn = $("btn-hub-gen-self-key");
  const old = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "生成中..."; }
  try {
    const res = await api("/api/desktop/keys/create", { name: "本机自用", purpose: "本机快速接入" });
    if (res && res.key && res.key.key) {
      pageState.selectedQuickKey = formatApiKey(res.key.key);
    }
    toast("已生成本机自用密钥", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "gateway");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = old || "+ 一键生成本机自用密钥"; }
  }
}
function copyHubUrlAndKey() {
  const apiUrl = String((pageState.data && pageState.data.local_api_url) || "").trim();
  if (!apiUrl) { toast("本机网关地址尚未就绪", "err", { category: "gateway" }); return; }
  const sel = $("hub-quick-key-select");
  const keyVal = String((sel && sel.value) || pageState.selectedQuickKey || "").trim();
  if (!keyVal) { toast("请先选择或点击「+ 一键生成本机自用密钥」", "err", { category: "gateway" }); return; }
  const lines = [
    "API 地址 (Base URL): " + apiUrl,
    "API 密钥 (API Key): " + keyVal,
    "提示: 日常请统一使用网关 /v1 地址（支持配额、缓存与日志）。"
  ];
  copyText(lines.join("\\n"), "已复制本机接入地址与密钥");
}
function onEditKeyModelModeChange(id) {
  const kid = Number(id);
  const sel = $("edit-key-model-mode-" + kid);
  const wrap = $("edit-key-models-wrap-" + kid);
  const isWl = sel && sel.value === "whitelist";
  if (wrap) { wrap.classList.toggle("hidden", !isWl); }
  if (isWl) {
    const keys = (pageState.data && pageState.data.api_keys) || [];
    const target = keys.find(function (k) { return Number(k.id) === kid; }) || {};
    ensureKnownModelsLoaded(kid, false, Array.isArray(target.allowed_models) ? target.allowed_models : []);
  }
}
function fmtKeyTime(ts) {
  if (!ts) { return ""; }
  try { return new Date(Number(ts) * 1000).toLocaleString(); } catch (e) { return String(ts); }
}
function fmtDurationSeconds(sec) {
  const s = Number(sec || 0);
  if (!s || s <= 0) { return ""; }
  if (s % 86400 === 0) { return (s / 86400) + "天"; }
  if (s % 3600 === 0) { return (s / 3600) + "小时"; }
  if (s % 60 === 0) { return (s / 60) + "分钟"; }
  return s + "秒";
}
function fmtHubIntervalSeconds(sec) {
  const s = Math.max(60, Number(sec || 86400));
  if (s % 86400 === 0) { return (s / 86400) + " 天"; }
  if (s % 3600 === 0) { return (s / 3600) + " 小时"; }
  return Math.max(1, Math.round(s / 60)) + " 分钟";
}
function fmtHubRefreshRuleText(rf) {
  if (!rf) { return "每天 16:00 自动重置"; }
  const em = rf.effective_mode || rf.mode || "daily";
  if (em === "never") { return "不自动刷新（累计制）"; }
  if (em === "interval") { return "每 " + fmtHubIntervalSeconds(rf.effective_interval_seconds || rf.interval_seconds || 86400) + " 自动重置"; }
  return "每天 " + (rf.effective_daily_time || rf.daily_time || "16:00") + " 自动重置";
}
function fmtRemainUntil(expTs) {
  const exp = Number(expTs || 0);
  if (!exp) { return "永久有效"; }
  const left = exp - Math.floor(Date.now() / 1000);
  if (left <= 0) { return "即将到期处理"; }
  const d = Math.floor(left / 86400);
  const h = Math.floor((left % 86400) / 3600);
  const m = Math.floor((left % 3600) / 60);
  if (d >= 1) { return "剩余 " + d + "天" + h + "小时"; }
  if (h >= 1) { return "剩余 " + h + "小时" + m + "分"; }
  return "剩余 " + Math.max(1, m) + "分钟";
}
function expireActionLabel(act) {
  if (act === "rotate_key") { return "到期自动换新密钥"; }
  if (act === "renew_quota") { return "到期自动刷新周期配额"; }
  return "到期直接删除";
}
function expireActionShortBadge(act) {
  if (act === "rotate_key") { return "自动换新"; }
  if (act === "renew_quota") { return "刷新配额"; }
  return "到期删除";
}
function onCreateKeyTtlChange() {
  const sel = $("create-key-ttl");
  const custom = $("create-key-ttl-custom");
  if (custom) { custom.classList.toggle("hidden", !sel || sel.value !== "custom"); }
}
function onEditKeyTtlChange(id) {
  const kid = Number(id);
  const sel = $("edit-key-ttl-" + kid);
  const custom = $("edit-key-ttl-custom-" + kid);
  if (custom) { custom.classList.toggle("hidden", !sel || sel.value !== "custom"); }
}
function parseHubOptLimit(rawVal) {
  const raw = String(rawVal == null ? "" : rawVal).trim();
  if (!raw) { return null; }
  const n = Number(raw);
  if (!Number.isInteger(n)) { return null; }
  if (n === -1) { return -1; }
  return n > 0 ? n : null;
}
function renderKeys(keys, force) {
  const list = Array.isArray(keys) ? keys : [];
  if (pageState.editingKeyId !== null && !list.some(function (k) { return Number(k.id) === pageState.editingKeyId; })) {
    pageState.editingKeyId = null;
  }
  if (pageState.confirmDeleteKeyId !== null && !list.some(function (k) { return Number(k.id) === pageState.confirmDeleteKeyId; })) {
    pageState.confirmDeleteKeyId = null;
  }
  if (!force && pageState.editingKeyId !== null) { return; }
  $("keys-body").innerHTML = list.length
    ? list.map(function (key, index) {
        const disabled = Number(key.status) === 2;
        const allowSearch = key.allow_web_search !== false;
        const errorCooldown = key.error_cooldown !== false;
        const modelMode = key.model_mode === "whitelist" ? "whitelist" : "all";
        const allowedModels = Array.isArray(key.allowed_models) ? key.allowed_models : [];
        const kid = Number(key.id);
        const eff = key.effective_limits || {};
        if (pageState.editingKeyId === kid) {
          const known = Array.isArray(pageState.knownModels) ? pageState.knownModels : [];
          const knownSet = {};
          known.forEach(function (m) { knownSet[m] = true; });
          const customModels = known.length ? allowedModels.filter(function (m) { return !knownSet[m]; }) : allowedModels;
          const ttlKeepLabel = key.expires_at
            ? ("保持当前到期：" + fmtKeyTime(key.expires_at) + "（周期 " + fmtDurationSeconds(key.ttl_seconds) + "）")
            : "保持当前设置（当前永久有效）";
          const expCurHint = key.expires_at
            ? ("当前截止：" + fmtKeyTime(key.expires_at) + "（" + fmtRemainUntil(key.expires_at) + " · " + expireActionLabel(key.expire_action) + "）")
            : "当前状态：永久有效";
          const maxConcVal = key.max_concurrency != null ? String(key.max_concurrency) : "";
          const rateCntVal = key.rate_limit_count != null ? String(key.rate_limit_count) : "";
          const rateWinVal = key.rate_limit_window != null ? String(key.rate_limit_window) : "";
          const expAct = key.expire_action || "delete";
          return '<div class="list-item key-item">' +
            '<div class="key-edit-form">' +
            '<label class="small" for="edit-key-name-' + kid + '">备注名称</label>' +
            '<input id="edit-key-name-' + kid + '" type="text" value="' + esc(key.name || "") + '" placeholder="备注名称" onkeydown="onEditKeyKeydown(event, ' + kid + ')">' +
            '<label class="small" for="edit-key-purpose-' + kid + '">用途说明（可选）</label>' +
            '<input id="edit-key-purpose-' + kid + '" type="text" value="' + esc(key.purpose || "") + '" placeholder="例如：朋友A酒馆 / Cherry Studio">' +
            '<label class="small" for="edit-key-ttl-' + kid + '">有效期与到期处理</label>' +
            '<div class="key-form-row">' +
            '<select id="edit-key-ttl-' + kid + '" onchange="onEditKeyTtlChange(' + kid + ')">' +
            '<option value="keep" selected>' + esc(ttlKeepLabel) + '</option>' +
            '<option value="">永久有效</option>' +
            '<option value="3600">1 小时</option>' +
            '<option value="21600">6 小时</option>' +
            '<option value="86400">1 天</option>' +
            '<option value="259200">3 天</option>' +
            '<option value="604800">7 天</option>' +
            '<option value="2592000">30 天</option>' +
            '<option value="custom">自定义时长…</option>' +
            '</select>' +
            '<select id="edit-key-expire-action-' + kid + '">' +
            '<option value="delete"' + (expAct === "delete" ? " selected" : "") + '>到期：直接删除</option>' +
            '<option value="rotate_key"' + (expAct === "rotate_key" ? " selected" : "") + '>到期：自动换新密钥</option>' +
            (expAct === "renew_quota" ? '<option value="renew_quota" selected>兼容旧设置：到期顺延并重置配额（新配置请用配额刷新）</option>' : '') +
            '</select>' +
            '</div>' +
            '<div id="edit-key-ttl-custom-' + kid + '" class="key-form-row hidden">' +
            '<input id="edit-key-ttl-num-' + kid + '" type="number" min="1" value="7">' +
            '<select id="edit-key-ttl-unit-' + kid + '"><option value="60">分钟</option><option value="3600">小时</option><option value="86400" selected>天</option></select>' +
            '</div>' +
            '<span class="small">' + esc(expCurHint) + '</span>' +
            '<label class="chk-row"><input id="edit-key-reset-timer-' + kid + '" type="checkbox"><span>从现在起重新开始计时</span></label>' +
            '<label class="small">单密钥并发与时间窗限流（留空=跟随全局默认，-1=明确不限）</label>' +
            '<div class="key-form-row">' +
            '<input id="edit-key-max-conc-' + kid + '" type="number" min="-1" value="' + esc(maxConcVal) + '" placeholder="并发上限">' +
            '<input id="edit-key-rate-cnt-' + kid + '" type="number" min="-1" value="' + esc(rateCntVal) + '" placeholder="窗限次数">' +
            '<input id="edit-key-rate-win-' + kid + '" type="number" min="1" value="' + esc(rateWinVal) + '" placeholder="秒(60)">' +
            '</div>' +
            '<label class="chk-row"><input id="edit-key-search-' + kid + '" type="checkbox"' + (allowSearch ? " checked" : "") + '><span>允许联网搜索</span></label>' +
            '<label class="chk-row"><input id="edit-key-error-cooldown-' + kid + '" type="checkbox"' + (errorCooldown ? " checked" : "") + '><span>错误过多冷却（防连续 503 等报错锁定，关闭后不锁定模型）</span></label>' +
            '<label class="small" for="edit-key-model-mode-' + kid + '">可用模型范围（与配额 0 解耦）</label>' +
            '<select id="edit-key-model-mode-' + kid + '" onchange="onEditKeyModelModeChange(' + kid + ')">' +
            '<option value="all"' + (modelMode === "all" ? " selected" : "") + '>全放开（全部模型可用）</option>' +
            '<option value="whitelist"' + (modelMode === "whitelist" ? " selected" : "") + '>仅限勾选 / 填写模型</option>' +
            '</select>' +
            '<div id="edit-key-models-wrap-' + kid + '" class="key-models-box' + (modelMode === "whitelist" ? "" : " hidden") + '">' +
            '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px">' +
            '<span class="small">勾选允许的基础模型（自动涵盖抗截断/缓存变体，查询额度始终可用）</span>' +
            '<button type="button" class="btn sm ghost" onclick="refreshEditKnownModels(' + kid + ')">刷新模型</button>' +
            '</div>' +
            '<div id="edit-key-known-list-' + kid + '" class="key-models-grid"></div>' +
            '<input id="edit-key-custom-models-' + kid + '" type="text" value="' + esc(customModels.join(", ")) + '" placeholder="手输补充模型名（逗号分隔），例如：gemini-3.8-flash">' +
            '</div>' +
            '<div class="key-actions">' +
            '<button class="btn sm primary" onclick="saveEditKey(' + kid + ')">保存</button>' +
            '<button class="btn sm" onclick="cancelEditKey()">取消</button>' +
            '<button class="btn sm danger" onclick="rotateKey(' + kid + ')">立即换新密钥</button>' +
            '</div></div></div>';
        }
        const actionsHtml = pageState.confirmDeleteKeyId === kid
          ? '<span class="small" style="color:var(--err);font-weight:600">确定删除？</span>' +
            '<button class="btn sm danger-fill" onclick="confirmDeleteKey(' + kid + ')">确认删除</button>' +
            '<button class="btn sm ghost" onclick="cancelDeleteKey()">取消</button>'
          : '<button class="btn sm ghost" onclick="copyKey(' + index + ')">复制</button>' +
            '<button class="btn sm" onclick="startEditKey(' + kid + ')">编辑</button>' +
            '<button class="btn sm" onclick="toggleKey(' + kid + ')">' + (disabled ? "启用" : "停用") + '</button>' +
            '<button class="btn sm danger" onclick="askDeleteKey(' + kid + ')">删除</button>';
        const modelTag = modelMode === "whitelist"
          ? '<span class="tag warn">仅限 ' + esc(allowedModels.length) + ' 个模型</span>'
          : '<span class="tag">全模型</span>';
        const expTag = key.expires_at
          ? '<span class="tag info">' + esc(fmtRemainUntil(key.expires_at)) + '</span><span class="tag">' + esc(expireActionShortBadge(key.expire_action)) + '</span>'
          : '<span class="tag">永久有效</span>';
        const concVal = Number(eff.max_concurrency || 0);
        const concTag = concVal > 0
          ? '<span class="tag info">并发 ' + esc(key.inflight || 0) + '/' + esc(concVal) + '</span>'
          : '<span class="tag">并发不限</span>';
        const rateCnt = Number(eff.rate_limit_count || 0);
        const rateWin = Number(eff.rate_limit_window || 60);
        const winTag = rateCnt > 0
          ? '<span class="tag warn">' + esc(rateWin) + 's内限' + esc(rateCnt) + '次</span>'
          : '';
        const expLine = key.expires_at
          ? '<span class="sub-line">有效期：周期 ' + esc(fmtDurationSeconds(key.ttl_seconds) || "-") + ' · 至 ' + esc(fmtKeyTime(key.expires_at)) + '</span>'
          : '';
        const whitelistHint = modelMode === "whitelist"
          ? '<span class="sub-line">允许模型：' + esc(allowedModels.length ? allowedModels.join(", ") : "未勾选（仅查询额度）") + '</span>'
          : '';
        const purposeTag = key.purpose
          ? '<span class="tag info" title="用途说明">' + esc(key.purpose) + '</span>'
          : '';
        return '<div class="list-item key-item">' +
          '<div><div class="key-meta"><b>' + esc(key.name || "API Key") + '</b>' +
          purposeTag +
          '<span class="tag ' + (disabled ? "warn" : "ok") + '">' + (disabled ? "已停用" : "已启用") + '</span>' +
          '<span class="tag ' + (allowSearch ? "" : "warn") + '">' + (allowSearch ? "可联网" : "禁联网") + '</span>' +
          (errorCooldown ? '' : '<span class="tag" title="已关闭错误过多自动冷却">免错误冷却</span>') +
          modelTag + expTag + concTag + winTag + '</div>' +
          '<span class="sub-line key-value">' + esc(formatApiKey(key.key)) + '</span>' + expLine + whitelistHint + '</div>' +
          '<div class="key-actions">' + actionsHtml + '</div></div>';
      }).join("")
    : '<div class="empty">还没有分发密钥，输入名称后点击“创建密钥”。</div>';
}
function refreshEditKnownModels(id) {
  const kid = Number(id);
  const checked = Array.from(document.querySelectorAll('input[name="edit-key-model-' + kid + '"]:checked')).map(function (el) { return el.value; });
  const customEl = $("edit-key-custom-models-" + kid);
  const merged = parseModelListText(checked.join(",") + "," + (customEl ? customEl.value : ""));
  ensureKnownModelsLoaded(kid, true, merged);
}
async function createKey() {
  const input = $("key-name");
  const purposeInput = $("key-purpose");
  const name = input.value.trim();
  if (!name) { toast("请填写密钥名称", "err", { category: "gateway" }); return; }
  const payload = { name: name };
  const purpose = purposeInput ? purposeInput.value.trim() : "";
  if (purpose) { payload.purpose = purpose; }
  const ttlSel = $("create-key-ttl");
  if (ttlSel && ttlSel.value) {
    let sec = 0;
    if (ttlSel.value === "custom") {
      const n = Number(($("create-key-ttl-num") || {}).value || 0);
      const u = Number(($("create-key-ttl-unit") || {}).value || 86400);
      sec = Math.round(n * u);
    } else {
      sec = Number(ttlSel.value);
    }
    if (!Number.isFinite(sec) || sec <= 0) { toast("请填写有效的有效期时长", "err", { category: "gateway" }); return; }
    payload.ttl_seconds = sec;
    const actEl = $("create-key-expire-action");
    if (actEl && actEl.value) { payload.expire_action = actEl.value; }
  }
  const mc = parseHubOptLimit(($("create-key-max-conc") || {}).value);
  const rc = parseHubOptLimit(($("create-key-rate-cnt") || {}).value);
  const rwRaw = Number(($("create-key-rate-win") || {}).value || 0);
  if (mc !== null) { payload.max_concurrency = mc; }
  if (rc !== null) { payload.rate_limit_count = rc; }
  if (rwRaw > 0 && Number.isInteger(rwRaw)) { payload.rate_limit_window = rwRaw; }
  const searchChk = $("create-key-search");
  if (searchChk && searchChk.checked === false) { payload.allow_web_search = false; }
  try {
    const result = await api("/api/desktop/keys/create", payload);
    input.value = "";
    if (purposeInput) { purposeInput.value = ""; }
    if (ttlSel) { ttlSel.value = ""; onCreateKeyTtlChange(); }
    if ($("create-key-max-conc")) { $("create-key-max-conc").value = ""; }
    if ($("create-key-rate-cnt")) { $("create-key-rate-cnt").value = ""; }
    if ($("create-key-rate-win")) { $("create-key-rate-win").value = ""; }
    if (searchChk) { searchChk.checked = true; }
    toast(result.message || "密钥已创建", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "gateway");
  }
}
function startEditKey(id) {
  pageState.confirmDeleteKeyId = null;
  const kid = Number(id);
  pageState.editingKeyId = kid;
  const keys = (pageState.data && pageState.data.api_keys) || [];
  renderKeys(keys, true);
  const target = keys.find(function (k) { return Number(k.id) === kid; }) || {};
  const allowed = Array.isArray(target.allowed_models) ? target.allowed_models : [];
  renderEditKnownModels(kid, allowed);
  if (target.model_mode === "whitelist") { ensureKnownModelsLoaded(kid, false, allowed); }
  const input = $("edit-key-name-" + kid);
  if (input) { input.focus(); input.select(); }
}
function cancelEditKey() {
  pageState.editingKeyId = null;
  const keys = (pageState.data && pageState.data.api_keys) || [];
  renderKeys(keys, true);
}
function onEditKeyKeydown(event, id) {
  if (event.key === "Enter") {
    event.preventDefault();
    saveEditKey(id);
  } else if (event.key === "Escape") {
    event.preventDefault();
    cancelEditKey();
  }
}
async function saveEditKey(id) {
  const kid = Number(id);
  const nameInput = $("edit-key-name-" + kid);
  const purposeInput = $("edit-key-purpose-" + kid);
  const searchInput = $("edit-key-search-" + kid);
  const cooldownInput = $("edit-key-error-cooldown-" + kid);
  const modeSel = $("edit-key-model-mode-" + kid);
  const customInput = $("edit-key-custom-models-" + kid);
  const name = nameInput ? nameInput.value.trim() : "";
  if (!name) { toast("请填写密钥名称", "err", { category: "gateway" }); return; }
  const payload = { id: kid, name: name };
  if (purposeInput) { payload.purpose = purposeInput.value.trim(); }
  if (searchInput) { payload.allow_web_search = Boolean(searchInput.checked); }
  if (cooldownInput) { payload.error_cooldown = Boolean(cooldownInput.checked); }
  const ttlSel = $("edit-key-ttl-" + kid);
  if (ttlSel) {
    if (ttlSel.value === "") {
      payload.ttl_seconds = null;
    } else if (ttlSel.value === "custom") {
      const n = Number(($("edit-key-ttl-num-" + kid) || {}).value || 0);
      const u = Number(($("edit-key-ttl-unit-" + kid) || {}).value || 86400);
      const sec = Math.round(n * u);
      if (!Number.isFinite(sec) || sec <= 0) { toast("请填写有效的有效期时长", "err", { category: "gateway" }); return; }
      payload.ttl_seconds = sec;
    } else if (ttlSel.value !== "keep") {
      payload.ttl_seconds = Number(ttlSel.value);
    }
  }
  const expActEl = $("edit-key-expire-action-" + kid);
  if (expActEl && expActEl.value) { payload.expire_action = expActEl.value; }
  const resetTimerEl = $("edit-key-reset-timer-" + kid);
  if (resetTimerEl && resetTimerEl.checked) { payload.reset_timer = true; }
  if ($("edit-key-max-conc-" + kid)) { payload.max_concurrency = parseHubOptLimit($("edit-key-max-conc-" + kid).value); }
  if ($("edit-key-rate-cnt-" + kid)) { payload.rate_limit_count = parseHubOptLimit($("edit-key-rate-cnt-" + kid).value); }
  if ($("edit-key-rate-win-" + kid)) {
    const rw = Number($("edit-key-rate-win-" + kid).value || 0);
    payload.rate_limit_window = (rw > 0 && Number.isInteger(rw)) ? rw : null;
  }
  if (modeSel) {
    payload.model_mode = modeSel.value === "whitelist" ? "whitelist" : "all";
    const checked = Array.from(document.querySelectorAll('input[name="edit-key-model-' + kid + '"]:checked')).map(function (el) { return el.value; });
    const extras = parseModelListText(customInput ? customInput.value : "");
    payload.allowed_models = parseModelListText(checked.concat(extras).join(","));
  }
  try {
    const result = await api("/api/desktop/keys/update", payload);
    pageState.editingKeyId = null;
    toast(result.message || "密钥已更新", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "gateway");
  }
}
async function rotateKey(id) {
  const kid = Number(id);
  try {
    const result = await api("/api/desktop/keys/rotate", { id: kid });
    pageState.editingKeyId = null;
    toast(result.message || "已更换为新密钥", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "gateway");
  }
}
function askDeleteKey(id) {
  pageState.editingKeyId = null;
  pageState.confirmDeleteKeyId = Number(id);
  const keys = (pageState.data && pageState.data.api_keys) || [];
  renderKeys(keys, true);
}
function cancelDeleteKey() {
  pageState.confirmDeleteKeyId = null;
  const keys = (pageState.data && pageState.data.api_keys) || [];
  renderKeys(keys, true);
}
async function confirmDeleteKey(id) {
  const kid = Number(id);
  try {
    const result = await api("/api/desktop/keys/delete", { id: kid });
    pageState.confirmDeleteKeyId = null;
    toast(result.message || "密钥已删除", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "gateway");
  }
}
async function toggleKey(id) {
  try {
    const result = await api("/api/desktop/keys/toggle", { id: id });
    toast(result.message || "已更新", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "gateway");
  }
}
function buildHubCopyText() {
  const ctx = pageState.copyModalCtx;
  if (!ctx || !ctx.token) { return ""; }
  const token = ctx.token;
  const quotaSummary = ctx.quotaSummary;
  const fullKey = formatApiKey(token.key);
  const includeKey = Boolean(($("hchk-copy-key") || {}).checked);
  const includeUrl = Boolean(($("hchk-copy-url") || {}).checked);
  const includeQuota = Boolean(($("hchk-copy-quota") || {}).checked);
  const includeMeta = Boolean(($("hchk-copy-meta") || {}).checked);
  const includeMy = Boolean(($("hchk-copy-my") || {}).checked);
  const sel = $("hub-copy-url-select");
  const selectedApiUrl = String((sel && sel.value) || (pageState.data && pageState.data.local_api_url) || "").trim();
  const baseRoot = selectedApiUrl.replace(/\\/v1\\/?$/, "");
  const lines = [];
  if (includeUrl && selectedApiUrl) {
    lines.push("API 地址 (Base URL): " + selectedApiUrl);
  }
  if (includeKey) {
    lines.push("API 密钥 (" + (token.name || "friend") + "): " + fullKey);
  }
  if ((includeKey || includeMeta) && token.purpose) {
    lines.push("用途说明: " + token.purpose);
  }
  if (includeMeta) {
    const searchStr = token.allow_web_search !== false ? "允许联网搜索" : "禁止联网搜索";
    const expStr = token.expires_at
      ? (fmtKeyTime(token.expires_at) + "（周期 " + (fmtDurationSeconds(token.ttl_seconds) || "-") + "，" + expireActionLabel(token.expire_action) + "）")
      : "永久有效";
    const eff = token.effective_limits || {};
    const concPart = Number(eff.max_concurrency || 0) > 0 ? (" · 最大并发: " + eff.max_concurrency) : "";
    const winPart = Number(eff.rate_limit_count || 0) > 0 ? (" · 频率限制: " + (eff.rate_limit_window || 60) + "秒内" + eff.rate_limit_count + "次") : "";
    const modelPart = token.model_mode === "whitelist"
      ? (" · 可用模型: 仅限 " + (Array.isArray(token.allowed_models) ? token.allowed_models.length : 0) + " 个")
      : " · 可用模型: 全放开";
    lines.push("权限与有效期: " + searchStr + " · " + (token.error_cooldown !== false ? "错误冷却:开启" : "错误冷却:关闭") + modelPart + " · 有效期: " + expStr + concPart + winPart);
  }
  if (includeQuota && quotaSummary && quotaSummary.default != null) {
    const defVal = quotaSummary.default;
    const defText = defVal === -1 ? "不限" : (String(defVal || 0) + " 次/模型");
    const rows = Array.isArray(quotaSummary.rows) ? quotaSummary.rows : [];
    const customRows = rows.filter(function (r) { return r.personal || (r.used || 0) > 0 || (r.quota !== defVal); });
    if (customRows.length) {
      const detail = customRows.slice(0, 12).map(function (r) {
        const qT = r.quota === -1 ? "不限" : (r.quota + "次");
        const uT = r.used ? ("（已用 " + r.used + "）") : "";
        return r.model + ": " + qT + uT;
      }).join("；");
      const more = customRows.length > 12 ? (" 等 " + customRows.length + " 个模型") : "";
      lines.push("模型配额: 默认 " + defText + "；特殊限制: " + detail + more);
    } else if (rows.length) {
      lines.push("模型配额: 全模型统一 " + defText + "（共 " + rows.length + " 个已知模型）");
    } else {
      lines.push("模型配额: 默认 " + defText);
    }
  } else if (includeQuota) {
    const mDesc = token.model_mode === "whitelist"
      ? ("仅限 " + (Array.isArray(token.allowed_models) ? token.allowed_models.join(", ") : "指定模型"))
      : "全模型可用（配额详见 Web 控制台）";
    lines.push("模型范围: " + mDesc);
  }
  if (includeQuota && quotaSummary && quotaSummary.refresh) {
    lines.push("额度刷新: " + fmtHubRefreshRuleText(quotaSummary.refresh));
  }
  if (includeMy && baseRoot) {
    lines.push("自助查额度与用法: 浏览器打开 " + baseRoot + "/my 输入上方 sk- 密钥可查剩余次数与冷却状态；或在客户端填 Base URL（" + selectedApiUrl + "）与密钥后，选「查询额度」发任意消息；「-缓存」后缀模型可免费取回上次回复");
  }
  return lines.join("\\n");
}
function onHubCopyOptionChange() {
  const urlRow = $("hub-copy-url-row");
  const chkUrl = $("hchk-copy-url");
  if (urlRow && chkUrl) { urlRow.classList.toggle("hidden", !chkUrl.checked); }
  const preview = $("hub-copy-preview");
  if (preview) { preview.value = buildHubCopyText(); }
}
function closeHubCopyModal() {
  const modal = $("hub-copy-modal");
  if (modal) { modal.classList.add("hidden"); }
  pageState.copyModalCtx = null;
}
function copyHubOnlyKey() {
  const ctx = pageState.copyModalCtx;
  if (!ctx || !ctx.token) { return; }
  copyText(formatApiKey(ctx.token.key), "已复制 API 密钥");
  closeHubCopyModal();
}
function confirmHubCopyModal() {
  const preview = $("hub-copy-preview");
  const txt = String((preview && preview.value) || "").trim();
  if (!txt) { toast("请至少勾选一项要复制的内容", "err", { category: "gateway" }); return; }
  copyText(txt, "已复制密钥与用法说明");
  closeHubCopyModal();
}
async function copyKey(index) {
  const keys = (pageState.data && pageState.data.api_keys) || [];
  const token = keys[index];
  if (!token) { return; }
  const fullKey = formatApiKey(token.key);
  let info = { urls: [], quota: null };
  try {
    info = await api("/api/desktop/keys/copy-info?key=" + encodeURIComponent(fullKey));
  } catch (err) {
    info = { urls: [], quota: null };
  }
  const urlList = Array.isArray(info.urls) && info.urls.length
    ? info.urls
    : ((pageState.data && pageState.data.local_api_url) ? [{ label: "本机地址: " + pageState.data.local_api_url, value: pageState.data.local_api_url }] : []);
  const sel = $("hub-copy-url-select");
  if (sel) {
    sel.innerHTML = urlList.map(function (u) { return '<option value="' + esc(u.value) + '">' + esc(u.label) + '</option>'; }).join("");
  }
  ["hchk-copy-key", "hchk-copy-url", "hchk-copy-quota", "hchk-copy-meta", "hchk-copy-my"].forEach(function (cid) {
    const el = $(cid);
    if (el) { el.checked = true; }
  });
  pageState.copyModalCtx = { token: token, quotaSummary: info.quota || null };
  onHubCopyOptionChange();
  const modal = $("hub-copy-modal");
  if (modal) { modal.classList.remove("hidden"); }
}
function fallbackExecCopy(text) {
  try {
    const ta = document.createElement("textarea");
    ta.value = String(text || "");
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand && document.execCommand("copy");
    document.body.removeChild(ta);
    return Boolean(ok);
  } catch (err) {
    return false;
  }
}
async function copyText(text, successMsg) {
  const value = String(text || "");
  if (!value) { return; }
  let copied = false;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(value);
      copied = true;
    } catch (err) {
      copied = false;
    }
  }
  if (!copied) {
    copied = fallbackExecCopy(value);
  }
  if (!copied) {
    try {
      const result = await api("/api/desktop/actions/copy-text", { text: value });
      copied = Boolean(result && result.copied);
    } catch (err) {
      copied = false;
    }
  }
  if (copied) {
    toast(successMsg || "已复制到剪贴板", "ok");
  } else {
    toast("复制失败，请手动复制", "err", { category: "desktop" });
  }
}

async function toggleTunnel() {
  const active = Boolean(pageState.data && pageState.data.tunnel_active);
  const protocolEl = $("tunnel-protocol");
  const protocol = protocolEl ? protocolEl.value : "auto";
  const proxyModeEl = $("tunnel-proxy-mode");
  const proxyMode = proxyModeEl ? proxyModeEl.value : "direct";
  try {
    const body = active ? {} : { protocol: protocol, proxy_mode: proxyMode };
    const result = await api(active ? "/api/desktop/tunnel/stop" : "/api/desktop/tunnel/start", body);
    if (!active) {
      pageState.lastTunnelProtocol = result.protocol || protocol;
      pageState.lastTunnelProxy = result.cloudflared_proxy_mode || proxyMode;
    }
    toast(result.message || (active ? "已停止" : "已开启"), "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "tunnel");
    await refreshState();
  }
}

async function openFolder(target) {
  try {
    const result = await api("/api/desktop/actions/open-folder", { target: target });
    toast(result.message || "已打开目录", "ok");
  } catch (err) {
    showErrorToast(err, "desktop");
  }
}
async function markWizardDone() {
  try {
    const result = await api("/api/desktop/actions/wizard-done", {});
    toast(result.message || "向导已完成", "ok");
    await refreshState();
  } catch (err) {
    showErrorToast(err, "desktop");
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
    showErrorToast(err, "gateway");
  }
}

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (n <= 0) { return ""; }
  if (n >= 1048576) { return (n / 1048576).toFixed(1) + " MB"; }
  if (n >= 1024) { return (n / 1024).toFixed(0) + " KB"; }
  return n + " B";
}
function stopUpdatePolling() {
  if (pageState.updateTimer) {
    clearTimeout(pageState.updateTimer);
    pageState.updateTimer = null;
  }
}
function scheduleUpdatePolling() {
  stopUpdatePolling();
  pageState.updateTimer = setTimeout(function () { refreshState(); }, 1000);
}
function formatUpdateNotesInline(escapedText) {
  const codeSlots = [];
  const withCodes = escapedText.replace(/`([^`]+)`/g, function (_, code) {
    const idx = codeSlots.length;
    codeSlots.push("<code>" + code + "</code>");
    return "<CODE_" + idx + ">";
  });
  const formatted = withCodes.replace(/\\*\\*([^*\\n]+?)\\*\\*/g, "<strong>$1</strong>");
  return formatted.replace(/<CODE_(\\d+)>/g, function (_, idx) {
    return codeSlots[Number(idx)] || "";
  });
}
function formatUpdateNotesHtml(notes) {
  const raw = String(notes == null ? "" : notes).replace(/\\r\\n?/g, "\\n").trim();
  if (!raw) { return ""; }
  const lines = esc(raw).split("\\n");
  const parts = [];
  let inList = false;
  function flushList() {
    if (inList) { parts.push("</ul>"); inList = false; }
  }
  for (let i = 0; i < lines.length; i++) {
    const trimmed = lines[i].trim();
    if (!trimmed) { flushList(); continue; }
    const headingMatch = trimmed.match(/^(#{1,4})\\s+(.+)$/);
    if (headingMatch) {
      flushList();
      parts.push("<h4>" + formatUpdateNotesInline(headingMatch[2].trim()) + "</h4>");
      continue;
    }
    const listMatch = trimmed.match(/^[-*+]\\s+(.+)$/);
    if (listMatch) {
      if (!inList) { parts.push("<ul>"); inList = true; }
      parts.push("<li>" + formatUpdateNotesInline(listMatch[1].trim()) + "</li>");
      continue;
    }
    flushList();
    parts.push("<p>" + formatUpdateNotesInline(trimmed) + "</p>");
  }
  flushList();
  return parts.join("");
}
function renderUpdateBanner(upd) {
  const box = $("update-banner");
  if (!box || !upd) { return; }
  const status = String(upd.status || "idle");
  const info = upd.info || null;
  const mode = String(upd.install_mode || "source");
  const modeLabel = mode === "portable" ? "便携版无损替换（保留 EggRelayData）" : (mode === "installer" ? "安装版静默升级" : "源码运行模式（请通过 git pull 更新）");
  const hasUpdate = Boolean(info && info.has_update);
  const skipped = Boolean(info && info.skipped);
  const notesHtml = (info && info.notes)
    ? '<div class="update-notes">' + formatUpdateNotesHtml(info.notes) + '</div>'
    : '';

  if (status === "downloading" || status === "applying") {
    const pct = Math.max(0, Math.min(100, Number(upd.percent || 0)));
    box.className = "update-banner";
    box.innerHTML =
      '<div class="update-head"><b>' + esc(upd.message || "正在更新...") + '</b>' +
      '<span class="small">' + esc(modeLabel) + '</span></div>' +
      '<div class="update-bar"><span style="width:' + pct + '%"></span></div>' +
      notesHtml;
    scheduleUpdatePolling();
    return;
  }
  stopUpdatePolling();

  if (status === "error" && pageState.forceShowUpdate) {
    const updErrText = humanizeClientError(upd.error || upd.message || "更新失败");
    box.className = "update-banner err";
    box.innerHTML =
      '<div class="update-head"><b>' + esc(updErrText) + '</b>' +
      '<div class="key-actions">' +
      '<button class="btn sm" onclick="openReleasePage()">打开下载页</button>' +
      '<button class="btn sm ghost" onclick="hideUpdateBanner()">关闭</button>' +
      '</div></div>';
    return;
  }

  if (!hasUpdate || (skipped && !pageState.forceShowUpdate)) {
    box.className = "update-banner hidden";
    box.innerHTML = "";
    return;
  }

  const sizeText = formatBytes(info.asset_size);
  const canApply = mode !== "source" && Boolean(info.download_url) && Boolean(info.checksums_url);
  box.className = "update-banner";
  box.innerHTML =
    '<div class="update-head">' +
      '<div><b>发现新版本 v' + esc(info.latest_version || "") + '</b>' +
      ' <span class="small">（当前 v' + esc(info.current_version || upd.current_version || "") + ' · ' + esc(modeLabel) + (sizeText ? " · " + esc(sizeText) : "") + '）</span></div>' +
      '<div class="key-actions">' +
        (canApply ? '<button class="btn sm primary" onclick="applyUpdate()">立即更新并重启</button>' : '') +
        '<button class="btn sm" onclick="openReleasePage()">打开下载页</button>' +
        '<button class="btn sm ghost" data-ver="' + esc(info.latest_version || "") + '" onclick="skipUpdate(this.dataset.ver)">跳过此版本</button>' +
      '</div>' +
    '</div>' +
    notesHtml;
}
function hideUpdateBanner() {
  pageState.forceShowUpdate = false;
  const box = $("update-banner");
  if (box) { box.className = "update-banner hidden"; box.innerHTML = ""; }
}
async function checkUpdate(manual) {
  const btn = $("btn-check-update");
  if (manual && btn) { btn.disabled = true; btn.textContent = "检查中..."; }
  try {
    const result = await api("/api/desktop/update/check", {});
    const upd = result.update || {};
    if (manual) { pageState.forceShowUpdate = true; }
    renderUpdateBanner(upd);
    if (manual) {
      toast(result.message || "检查完成", "ok");
    }
  } catch (err) {
    if (manual) {
      pageState.forceShowUpdate = true;
      showErrorToast(err, "desktop");
    }
  } finally {
    if (manual && btn) { btn.disabled = false; btn.textContent = "检查更新"; }
  }
}
async function applyUpdate() {
  pageState.forceShowUpdate = true;
  try {
    const result = await api("/api/desktop/update/apply", {});
    if (result.update) { renderUpdateBanner(result.update); }
    toast(result.message || "已开始下载更新包并校验 SHA-256", "ok");
  } catch (err) {
    showErrorToast(err, "desktop");
  }
}
async function skipUpdate(version) {
  try {
    const result = await api("/api/desktop/update/skip", { version: version });
    pageState.forceShowUpdate = false;
    hideUpdateBanner();
    toast(result.message || "已跳过此版本", "ok");
  } catch (err) {
    showErrorToast(err, "desktop");
  }
}
async function openReleasePage() {
  try {
    const info = pageState.data && pageState.data.update && pageState.data.update.info;
    await api("/api/desktop/update/open-release", { url: (info && info.release_url) || "" });
  } catch (err) {
    showErrorToast(err, "desktop");
  }
}

applyHubAppearance(window.__INITIAL_APPEARANCE__ || {});
refreshState();
loadLoginStatus();
setTimeout(function () { checkUpdate(false); }, 2500);
setInterval(function () {
  if (!pageState.loginWasRunning) { refreshState(); }
}, 8000);
</script>
</body>
</html>
"""
