"""System proxy detection, URL validation and connectivity diagnostics."""

from __future__ import annotations

import os
import socket
import sys
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .constants import LOCAL_PROXY_PROBE_PORTS

GOOGLE_PROBE_URL = "https://aistudio.google.com/"

_ALLOWED_SCHEMES = ("http", "https", "socks5", "socks5h")
_DIRECT_TOKENS = frozenset({"direct", "none", "off"})
_PROXY_ENV_NAMES = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)


def normalize_proxy_url(raw: str | None) -> str | None:
    """Validate and normalize a proxy URL.

    Supports ``http://``, ``https://``, ``socks5://`` and ``socks5h://``.
    Bare ``host:port`` values get ``http://`` prepended. Returns ``None`` for
    empty input and raises ``ValueError`` for malformed values.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    candidate = text if "://" in text else f"http://{text}"
    parsed = urlsplit(candidate)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f"不支持的代理协议: {parsed.scheme or '(空)'}")
    if not parsed.hostname:
        raise ValueError("代理地址缺少主机名")
    if any(ch.isspace() for ch in parsed.netloc):
        raise ValueError("代理地址包含空白字符")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("代理端口无效") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("代理端口超出范围")
    return f"{scheme}://{parsed.netloc}"


def parse_windows_proxy_server(raw: str | None) -> str | None:
    """Parse a Windows ``ProxyServer`` registry value into a proxy URL.

    Handles both ``host:port`` and ``http=host:port;https=host:port`` forms.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    if "=" not in text:
        try:
            return normalize_proxy_url(text)
        except ValueError:
            return None
    entries: dict[str, str] = {}
    for part in text.split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key_clean = key.strip().lower()
        value_clean = value.strip()
        if key_clean and value_clean:
            entries[key_clean] = value_clean
    for key in ("https", "http", "socks5h", "socks5", "socks"):
        value = entries.get(key)
        if not value:
            continue
        try:
            return normalize_proxy_url(value)
        except ValueError:
            continue
    return None


def _read_windows_registry_proxy() -> str | None:
    """Read the per-user Windows Internet Settings proxy value."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import winreg
    except ImportError:  # pragma: no cover - non-Windows
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            try:
                enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            except OSError:
                return None
            try:
                if not int(enabled):
                    return None
            except (TypeError, ValueError):
                return None
            try:
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
            except OSError:
                return None
            return parse_windows_proxy_server(str(server))
    except OSError:
        return None


def detect_system_proxy() -> str | None:
    """Detect a system or process-environment proxy URL.

    Checks process proxy environment variables first, then (on Windows) the
    current user's Internet Settings registry values. Never auto-enables any
    local proxy port.
    """
    candidates: list[str] = []
    explicit = (os.environ.get("AISTUDIO_PROXY") or "").strip()
    if explicit and explicit.lower() not in _DIRECT_TOKENS:
        candidates.append(explicit)
    for name in _PROXY_ENV_NAMES:
        value = (os.environ.get(name) or "").strip()
        if value:
            candidates.append(value)
    for raw in candidates:
        try:
            normalized = normalize_proxy_url(raw)
        except ValueError:
            continue
        if normalized:
            return normalized
    return _read_windows_registry_proxy()


def probe_local_proxy_ports(
    ports: tuple[int, ...] | None = None,
    timeout: float = 0.05,
) -> list[str]:
    """Probe common local proxy ports as wizard suggestions only.

    This list is advisory: callers must never enable a detected proxy without
    explicit user confirmation.
    """
    targets = tuple(ports) if ports is not None else LOCAL_PROXY_PROBE_PORTS
    found: list[str] = []
    for port in targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                if sock.connect_ex(("127.0.0.1", int(port))) == 0:
                    found.append(f"http://127.0.0.1:{int(port)}")
        except (OSError, ValueError):
            continue
    return found


def _redact_proxy_url(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlsplit(url)
    if parsed.username is None:
        return url
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"***@{host}"
    if parsed.port is not None:
        netloc += f":{parsed.port}"
    return f"{parsed.scheme}://{netloc}"


def test_google_connectivity(
    proxy_url: str | None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Probe ``https://aistudio.google.com/`` with an explicit, isolated client.

    Returns a structured diagnostic dictionary. ``trust_env=False`` ensures
    only the supplied proxy URL (or a direct connection when None) is used.
    """
    result: dict[str, Any] = {
        "ok": False,
        "status": None,
        "latency_ms": None,
        "proxy_url": None,
        "final_url": None,
        "error": "",
        "error_type": "",
    }
    try:
        normalized = normalize_proxy_url(proxy_url)
    except ValueError as exc:
        result["error"] = f"代理地址格式无效: {exc}"
        result["error_type"] = "invalid_proxy"
        return result
    result["proxy_url"] = _redact_proxy_url(normalized)

    start = time.perf_counter()
    try:
        with httpx.Client(
            proxy=normalized,
            trust_env=False,
            timeout=timeout,
            follow_redirects=True,
        ) as client:
            response = client.get(GOOGLE_PROBE_URL)
        result["latency_ms"] = round((time.perf_counter() - start) * 1000, 1)
        result["status"] = int(response.status_code)
        response_url = getattr(response, "url", None)
        result["final_url"] = str(response_url) if response_url else GOOGLE_PROBE_URL
        if 200 <= int(response.status_code) < 400:
            result["ok"] = True
        else:
            result["error"] = f"HTTP {response.status_code}"
            result["error_type"] = "http_status"
    except httpx.TimeoutException:
        result["latency_ms"] = round((time.perf_counter() - start) * 1000, 1)
        result["error"] = "连接 Google AI Studio 超时"
        result["error_type"] = "timeout"
    except httpx.ProxyError as exc:
        result["latency_ms"] = round((time.perf_counter() - start) * 1000, 1)
        result["error"] = f"代理连接失败: {exc}"
        result["error_type"] = "proxy"
    except httpx.ConnectError as exc:
        result["latency_ms"] = round((time.perf_counter() - start) * 1000, 1)
        result["error"] = f"网络连接失败: {exc}"
        result["error_type"] = "connect"
    except httpx.HTTPError as exc:
        result["latency_ms"] = round((time.perf_counter() - start) * 1000, 1)
        result["error"] = f"HTTP 客户端错误: {exc}"
        result["error_type"] = "http_error"
    except Exception as exc:  # noqa: BLE001 - diagnostics should never raise
        result["latency_ms"] = round((time.perf_counter() - start) * 1000, 1)
        result["error"] = f"未知错误: {exc}"
        result["error_type"] = "unknown"
    return result
