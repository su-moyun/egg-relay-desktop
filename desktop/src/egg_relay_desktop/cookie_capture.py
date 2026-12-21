"""Google cookie filtering, import and Edge CDP capture for the desktop app.

The filtering rules intentionally mirror ``extension/edge-cookie-sync/src/shared.js``
and reuse the shared sets/helper from :mod:`egg_relay_desktop.constants` so the
desktop app and the browser extension always agree on which cookies matter.

Split into two capture channels:
    * Channel A (this module): isolated Edge/Chrome launched with a dedicated
      ``--user-data-dir`` and CDP debugging port, polling ``Storage.getCookies``.
    * Channel B (:mod:`egg_relay_desktop.login_window`): embedded WebView2
      login window running in a subprocess.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import email.utils
import json
import logging
import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

import httpx

from .constants import (
    ALLOWED_HOST_COOKIES,
    CORE_SESSION_COOKIES,
    DISCARDABLE_COOKIE_NAMES,
    GOOGLE_COOKIE_URLS,
    HOST_COOKIE_PREFIX,
    ROTATING_COOKIE_NAMES,
    should_keep_cookie,
)
from .error_messages import format_error, humanize_error
from .paths import AppPaths, resolve_app_paths
from .proxy import normalize_proxy_url
from .supervisor import find_free_port

_LOGGER = logging.getLogger(__name__)

AI_STUDIO_URL = "https://aistudio.google.com/"
DEFAULT_NAME_PREFIX = "Google Account"

_SESSION_ID_COOKIE_NAMES = ("__Secure-1PSID", "SID", "__Secure-3PSID")
_API_SID_COOKIE_NAMES = (
    "SAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PAPISID",
    "APISID",
)
_ACCOUNTS_HOST = "accounts.google.com"
_GOOGLE_ROOTS = ("google.com", "googleusercontent.com")

_SAME_SITE_MAP = {
    "": "unspecified",
    "none": "no_restriction",
    "no_restriction": "no_restriction",
    "no-restriction": "no_restriction",
    "unspecified": "unspecified",
    "lax": "lax",
    "strict": "strict",
}
_DIRECT_PROXY_TOKENS = frozenset({"", "direct", "none", "off"})
_SESSION_STRING_SENTINELS = frozenset({"", "0", "-1", "none", "null", "nan"})

# Exported for tests that want to double-check parity with shared.js.
__all__ = [
    "ALLOWED_HOST_COOKIES",
    "CORE_SESSION_COOKIES",
    "DISCARDABLE_COOKIE_NAMES",
    "GOOGLE_COOKIE_URLS",
    "ROTATING_COOKIE_NAMES",
    "CookieCaptureError",
    "EdgeCdpCapture",
    "build_browser_command",
    "collect_cookies_by_source",
    "cookies_to_json",
    "filter_cookies",
    "find_browser_executable",
    "format_cookie",
    "has_login_credentials",
    "import_cookies_to_aistudio",
    "is_aistudio_logged_in_url",
    "is_google_cookie_domain",
    "is_login_redirect_url",
    "parse_cdp_cookies_response",
    "parse_cdp_targets",
    "parse_cdp_version_response",
    "parse_cookie_input",
    "run_edge_cdp_login",
]


class CookieCaptureError(RuntimeError):
    """Raised when cookie capture or import cannot proceed."""


# ---------------------------------------------------------------------------
# Domain / expiration helpers
# ---------------------------------------------------------------------------


def _clean_domain(domain: Any) -> str:
    text = str(domain or "").strip().lower()
    if text.startswith("["):
        text = text.strip("[]")
    return text.lstrip(".").rstrip(".")


def _host_from_url(url: Any) -> str:
    try:
        return _clean_domain(urlsplit(str(url or "")).hostname or "")
    except ValueError:
        return ""


def _is_accounts_domain(domain: Any) -> bool:
    return _clean_domain(domain) == _ACCOUNTS_HOST


def is_google_cookie_domain(domain: Any) -> bool:
    """Return True for ``google.com`` / ``googleusercontent.com`` hosts."""
    host = _clean_domain(domain)
    if not host:
        return False
    return any(host == root or host.endswith(f".{root}") for root in _GOOGLE_ROOTS)


def parse_cookie_expiration(raw: Any) -> float | None:
    """Parse a cookie expiration value into epoch seconds.

    Returns ``None`` for session cookies. WebView2 reports ``DateTime.MinValue``
    (``0001-01-01`` / RFC ``Mon, 01 Jan 0001 ...``) for session cookies; numeric
    ``-1`` / ``0`` and empty strings are also treated as session cookies.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        if not math.isfinite(value) or value <= 0:
            return None
        # Tiny values are sentinel dates (e.g. .NET ticks or 0001-01-01), not
        # real expirations; modern Unix cookie timestamps are > 1e9.
        if value < 1_000_000_000:
            return None
        return value

    text = str(raw).strip()
    if not text:
        return None
    lower = text.lower()
    if lower in _SESSION_STRING_SENTINELS:
        return None
    if "0001-01-01" in lower or "01 jan 0001" in lower or "jan 1, 0001" in lower:
        return None

    # Numeric string (e.g. "1735689600" or "-1").
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        return parse_cookie_expiration(numeric)

    # ISO-8601 (with or without timezone / trailing Z).
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    parsed: _dt.datetime | None = None
    try:
        parsed = _dt.datetime.fromisoformat(iso_text)
    except ValueError:
        parsed = None
    if parsed is None:
        try:
            parsed = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            parsed = None
    if parsed is None:
        return None
    if parsed.year <= 1:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.UTC)
    timestamp = parsed.timestamp()
    return timestamp if timestamp > 0 else None


def _normalize_same_site(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in _SAME_SITE_MAP:
        return _SAME_SITE_MAP[text]
    if text.endswith("lax"):
        return "lax"
    if text.endswith("strict"):
        return "strict"
    if text.endswith("none"):
        return "no_restriction"
    return "unspecified"


def _first_present(raw: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in raw and raw.get(key) is not None:
            return raw.get(key)
    return None


def format_cookie(
    raw: Mapping[str, Any],
    *,
    fallback_domain: str = "",
    from_accounts_host: bool = False,
) -> dict[str, Any]:
    """Normalize any cookie mapping into a Cookie-Editor compatible dict.

    Handles Chrome extension/cookie API fields, CDP fields (``expires``,
    ``httpOnly``) and WebView2 fields (``IsSession``, ``0001-01-01`` expiry).
    """
    name = str(_first_present(raw, ("name", "Name")) or "").strip()
    value = str(_first_present(raw, ("value", "Value")) or "")
    domain = str(
        _first_present(raw, ("domain", "Domain", "host", "Host")) or fallback_domain
    ).strip()
    path = str(_first_present(raw, ("path", "Path")) or "/").strip() or "/"

    host_only_raw = _first_present(raw, ("hostOnly", "HostOnly"))
    if host_only_raw is None:
        host_only = bool(domain) and not domain.lstrip().startswith(".")
    else:
        host_only = bool(host_only_raw)

    http_only_raw = _first_present(
        raw, ("httpOnly", "httponly", "HttpOnly", "isHttpOnly", "IsHttpOnly")
    )
    secure_raw = _first_present(
        raw, ("secure", "Secure", "isSecure", "IsSecure")
    )

    session_raw = _first_present(raw, ("session", "Session", "isSession", "IsSession"))
    expiry_raw = _first_present(
        raw,
        (
            "expirationDate",
            "expires",
            "expiry",
            "Expires",
            "Expiry",
        ),
    )
    expiration = parse_cookie_expiration(expiry_raw)
    is_session = bool(session_raw) if session_raw is not None else expiration is None
    if expiration is None:
        is_session = True
    elif is_session:
        # Explicit session flag wins and clears the expiry (0001-01-01 case).
        expiration = None
    if is_session:
        expiration = None

    same_site_raw = _first_present(
        raw, ("sameSite", "samesite", "SameSite")
    )
    return {
        "domain": domain,
        "expirationDate": expiration,
        "hostOnly": host_only,
        "httpOnly": bool(http_only_raw),
        "name": name,
        "path": path,
        "sameSite": _normalize_same_site(same_site_raw),
        "secure": bool(secure_raw),
        "session": is_session,
        "value": value,
    }


def _from_accounts_for(raw: Mapping[str, Any], source_url: str | None) -> bool:
    if source_url:
        return _host_from_url(source_url) == _ACCOUNTS_HOST
    flag = _first_present(raw, ("fromAccountsHost", "from_accounts_host"))
    if flag is not None:
        return bool(flag)
    domain = _first_present(raw, ("domain", "Domain", "host", "Host")) or ""
    return _is_accounts_domain(domain)


def filter_cookies(
    raw_cookies: Iterable[Mapping[str, Any]],
    *,
    source_url: str | None = None,
    dedup: str = "name",
    require_google_domain: bool = False,
) -> list[dict[str, Any]]:
    """Filter and normalize cookies using the shared extension rules.

    Args:
        raw_cookies: Raw cookie mappings from CDP, WebView2 or pasted JSON.
        source_url: When given, every cookie is treated as originating from this
            URL (used for the per-domain WebView2 CookieManager queries).
        dedup: ``"name"`` (extension parity, keeps first non-accounts value),
            ``"tuple"`` (``name/domain/path``, used for multi-domain queries),
            or ``"none"``.
        require_google_domain: Drop cookies whose domain is not a Google host
            (used for browser-wide CDP dumps).

    Returns:
        Cookie-Editor compatible dict list.
    """
    entries: list[tuple[bool, Mapping[str, Any], str]] = []
    fallback_domain = _host_from_url(source_url) if source_url else ""
    for raw in raw_cookies:
        if not isinstance(raw, Mapping):
            continue
        entries.append((_from_accounts_for(raw, source_url), raw, fallback_domain))

    if dedup == "name":
        # Prefer cookies collected from aistudio/makersuite over accounts.
        entries.sort(key=lambda item: 1 if item[0] else 0)

    seen: set[Any] = set()
    collected: list[dict[str, Any]] = []
    for from_accounts, raw, fallback in entries:
        name = str(_first_present(raw, ("name", "Name")) or "").strip()
        value = str(_first_present(raw, ("value", "Value")) or "").strip()
        if not name or not value:
            continue
        domain = str(
            _first_present(raw, ("domain", "Domain", "host", "Host")) or fallback
        ).strip()
        if require_google_domain and domain and not is_google_cookie_domain(domain):
            continue
        if not should_keep_cookie(
            name, value, from_accounts_host=bool(from_accounts)
        ):
            continue
        cookie = format_cookie(
            raw,
            fallback_domain=fallback,
            from_accounts_host=from_accounts,
        )
        if dedup == "name":
            key: Any = name
        elif dedup == "tuple":
            key = (
                name,
                str(cookie.get("domain") or "").lower(),
                str(cookie.get("path") or "/"),
            )
        else:
            key = None
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        collected.append(cookie)
    return collected


def collect_cookies_by_source(
    cookie_sources: Mapping[str, Iterable[Mapping[str, Any]]],
) -> list[dict[str, Any]]:
    """Collect cookies queried from the three Google domains (WebView2 path).

    Duplicates returned by overlapping domain queries are removed by
    ``(name, domain, path)`` exactly as required for `CoreWebView2.CookieManager`.
    Iterates in ``GOOGLE_COOKIE_URLS`` order so accounts cookies are processed
    last.
    """
    collected: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    ordered_urls = list(GOOGLE_COOKIE_URLS)
    for url in cookie_sources:
        if url not in ordered_urls:
            ordered_urls.append(url)
    for url in ordered_urls:
        raw_list = cookie_sources.get(url)
        if not raw_list:
            continue
        from_accounts = _host_from_url(url) == _ACCOUNTS_HOST
        fallback_domain = _host_from_url(url)
        for raw in raw_list:
            if not isinstance(raw, Mapping):
                continue
            name = str(_first_present(raw, ("name", "Name")) or "").strip()
            value = str(_first_present(raw, ("value", "Value")) or "").strip()
            if not name or not value:
                continue
            if not should_keep_cookie(name, value, from_accounts_host=from_accounts):
                continue
            cookie = format_cookie(
                raw,
                fallback_domain=fallback_domain,
                from_accounts_host=from_accounts,
            )
            key = (
                str(cookie["name"]),
                str(cookie.get("domain") or "").lower(),
                str(cookie.get("path") or "/"),
            )
            if key in seen:
                continue
            seen.add(key)
            collected.append(cookie)
    return collected


def has_login_credentials(cookies: Iterable[Mapping[str, Any]]) -> bool:
    """Check for the SID + SAPISID family needed by AI Studio probes."""
    names: set[str] = set()
    for cookie in cookies:
        if not isinstance(cookie, Mapping):
            continue
        name = str(_first_present(cookie, ("name", "Name")) or "").strip()
        value = str(_first_present(cookie, ("value", "Value")) or "").strip()
        if name and value:
            names.add(name)
    has_session = any(name in names for name in _SESSION_ID_COOKIE_NAMES)
    has_api_sid = any(name in names for name in _API_SID_COOKIE_NAMES)
    return bool(has_session and has_api_sid)


def cookies_to_json(cookies: Iterable[Mapping[str, Any]]) -> str:
    """Serialize normalized cookies to the JSON string expected by probe-import."""
    return json.dumps(list(cookies), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Cookie input parsing & AI Studio import
# ---------------------------------------------------------------------------


def _parse_cookie_header(text: str) -> list[dict[str, Any]]:
    cookies: list[dict[str, Any]] = []
    for part in text.split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name and value:
            cookies.append({"name": name, "value": value})
    return cookies


def parse_cookie_input(raw: Any) -> list[dict[str, Any]]:
    """Parse pasted Cookie JSON (list / ``{"cookies": [...]}``) or cookie header."""
    if isinstance(raw, Mapping):
        nested = raw.get("cookies")
        if isinstance(nested, (list, tuple)):
            return [dict(item) for item in nested if isinstance(item, Mapping)]
        return [dict(raw)]
    if isinstance(raw, (list, tuple)):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        decoded = json.loads(text)
    except (ValueError, json.JSONDecodeError):
        decoded = None
    if decoded is not None:
        return parse_cookie_input(decoded)
    return _parse_cookie_header(text)


def prepare_cookie_list(raw: Any) -> list[dict[str, Any]]:
    """Normalize user-supplied cookies and apply the shared filter rules."""
    parsed = parse_cookie_input(raw)
    return filter_cookies(parsed, dedup="name")


def _extract_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, Mapping):
        detail = payload.get("detail") or payload.get("message") or payload.get("error")
        if isinstance(detail, Mapping):
            detail = detail.get("message") or detail.get("detail")
        if detail:
            return str(detail)[:300]
    text = (response.text or "").strip()
    return text[:300] if text else f"HTTP {response.status_code}"


def import_cookies_to_aistudio(
    ai_base_url: str,
    web_password: str,
    cookies: Any,
    name_prefix: str = DEFAULT_NAME_PREFIX,
    *,
    timeout: float = 60.0,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    """POST cookies to ``/api/accounts/probe-import`` and return imported accounts.

    The client always uses ``trust_env=False`` unless an explicit client is
    supplied (for tests with ASGI/TestClient transports).
    """
    base = str(ai_base_url or "").strip().rstrip("/")
    password = str(web_password or "").strip()
    if not base:
        raise ValueError(
            format_error(
                "本地 AI 服务地址（ai_base_url）不能为空",
                "请等待本地 AI 服务启动完成后再试",
            )
        )
    if not password:
        raise ValueError(
            format_error(
                "本地 AI 服务凭据（web_password）不能为空",
                "请重启桌面应用以重新加载本地凭据",
            )
        )

    if isinstance(cookies, str):
        cookie_list = parse_cookie_input(cookies)
    else:
        cookie_list = parse_cookie_input(cookies)
    cookie_list = [format_cookie(cookie) for cookie in cookie_list]
    if not cookie_list:
        raise ValueError(
            format_error(
                "Cookie 列表为空",
                "请先在浏览器登录 Google AI Studio 并导出完整 Cookie JSON 后再粘贴",
            )
        )
    if not has_login_credentials(cookie_list):
        raise ValueError(
            format_error(
                "Cookie 中缺少有效的 Google 登录凭据（SID 与 SAPISID 系列）",
                "请先在浏览器完成 Google AI Studio 登录并进入主界面，再重新提取或粘贴完整 Cookie",
            )
        )

    normalized_base = base if "://" in base else f"http://{base}"
    url = f"{normalized_base}/api/accounts/probe-import"
    payload = {
        "cookies": cookies_to_json(cookie_list),
        "name_prefix": str(name_prefix or DEFAULT_NAME_PREFIX).strip()
        or DEFAULT_NAME_PREFIX,
    }
    headers = {
        "Authorization": f"Bearer {password}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    try:
        if client is not None:
            response = client.post(url, headers=headers, json=payload)
        else:
            with httpx.Client(trust_env=False, timeout=timeout) as http_client:
                response = http_client.post(url, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        raise RuntimeError(
            format_error(
                "导入 Google 账号超时",
                "请检查本地 AI 服务是否正常运行，并确认当前代理能顺畅访问 Google 后重试",
                raw=exc,
            )
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(
            humanize_error(exc, category="aistudio", context="导入 Google 账号失败")
        ) from exc

    if response.status_code >= 400:
        detail = _extract_error_message(response)
        raise RuntimeError(
            humanize_error(
                f"HTTP {response.status_code} {detail}",
                category="aistudio",
                context="导入 Google 账号失败",
                status_code=response.status_code,
            )
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError(
            format_error(
                "导入 Google 账号失败：本地服务返回了无效 JSON",
                "请查看 aistudio-api.log 确认本地 AI 服务状态后重试",
                raw=exc,
            )
        ) from exc
    if isinstance(data, Mapping):
        accounts = data.get("accounts")
    elif isinstance(data, list):
        accounts = data
    else:
        accounts = None
    if not isinstance(accounts, list):
        return []
    return [dict(item) for item in accounts if isinstance(item, Mapping)]


# ---------------------------------------------------------------------------
# CDP response parsing helpers
# ---------------------------------------------------------------------------


def parse_cdp_version_response(data: Any) -> dict[str, Any]:
    """Parse ``/json/version`` into a normalized browser metadata mapping."""
    payload = data
    if isinstance(data, (str, bytes, bytearray)):
        try:
            payload = json.loads(data)
        except (ValueError, json.JSONDecodeError) as exc:
            raise CookieCaptureError(
                format_error(
                    "无法解析浏览器调试版本响应（/json/version）",
                    "请关闭冲突的浏览器进程后重试，或改用「内嵌登录窗口」导入",
                    raw=exc,
                )
            ) from exc
    if not isinstance(payload, Mapping):
        raise CookieCaptureError(
            format_error(
                "浏览器调试版本响应格式无效（/json/version）",
                "请重新发起独立 Edge 登录采集，或改用「内嵌登录窗口」导入",
            )
        )
    ws_url = str(
        payload.get("webSocketDebuggerUrl")
        or payload.get("webSocketDebuggerURL")
        or ""
    ).strip()
    if not ws_url:
        raise CookieCaptureError(
            format_error(
                "浏览器调试响应缺少 WebSocket 地址（webSocketDebuggerUrl）",
                "请确认浏览器未被策略禁用远程调试后重试，或改用「内嵌登录窗口」导入",
            )
        )
    return {
        "browser": str(payload.get("Browser") or payload.get("browser") or ""),
        "protocol_version": str(
            payload.get("Protocol-Version") or payload.get("protocolVersion") or ""
        ),
        "web_socket_debugger_url": ws_url,
        "user_agent": str(payload.get("User-Agent") or payload.get("userAgent") or ""),
    }


def parse_cdp_targets(data: Any) -> list[dict[str, Any]]:
    """Parse ``/json/list`` into a list of target dicts."""
    payload = data
    if isinstance(data, (str, bytes, bytearray)):
        try:
            payload = json.loads(data)
        except (ValueError, json.JSONDecodeError) as exc:
            raise CookieCaptureError(
                format_error(
                    "无法解析浏览器页面列表响应（/json/list）",
                    "请重新发起独立 Edge 登录采集，或改用「内嵌登录窗口」导入",
                    raw=exc,
                )
            ) from exc
    if isinstance(payload, Mapping):
        payload = payload.get("targets")
    if not isinstance(payload, list):
        return []
    targets: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        targets.append(
            {
                "id": str(item.get("id") or ""),
                "type": str(item.get("type") or ""),
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "web_socket_debugger_url": str(
                    item.get("webSocketDebuggerUrl") or ""
                ),
            }
        )
    return targets


def parse_cdp_cookies_response(message: Any) -> list[dict[str, Any]]:
    """Return the cookies list from a CDP ``Storage.getCookies`` response."""
    payload = message
    if isinstance(message, (str, bytes, bytearray)):
        try:
            payload = json.loads(message)
        except (ValueError, json.JSONDecodeError) as exc:
            raise CookieCaptureError(
                format_error(
                    "无法解析浏览器 CDP 响应",
                    "请重新发起独立 Edge 登录采集，或改用「内嵌登录窗口」导入",
                    raw=exc,
                )
            ) from exc
    if not isinstance(payload, Mapping):
        raise CookieCaptureError(
            format_error(
                "浏览器 CDP 响应格式无效",
                "请重新发起独立 Edge 登录采集，或改用「内嵌登录窗口」导入",
            )
        )
    error = payload.get("error")
    if error:
        if isinstance(error, Mapping):
            text = str(error.get("message") or error)
        else:
            text = str(error)
        raise CookieCaptureError(
            format_error(
                "浏览器 CDP 协议调用失败",
                "请确认浏览器窗口未被关闭后重试，或改用「内嵌登录窗口」导入",
                raw=text,
            )
        )
    result = payload.get("result")
    if not isinstance(result, Mapping):
        return []
    cookies = result.get("cookies")
    if not isinstance(cookies, list):
        return []
    return [dict(item) for item in cookies if isinstance(item, Mapping)]


def filter_cdp_cookies(cdp_cookies: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Filter browser-wide CDP cookies down to usable Google credentials."""
    return filter_cookies(
        cdp_cookies,
        dedup="name",
        require_google_domain=True,
    )


def is_login_redirect_url(url: str) -> bool:
    """Mirror the extension's login-redirect detection."""
    text = str(url or "").strip()
    if not text:
        return False
    lower = text.lower()
    if "accounts.google.com" in lower and any(
        token in lower
        for token in ("servicelogin", "signin", "accountchooser", "interactivelogin")
    ):
        return True
    try:
        parsed = urlsplit(text)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if host.endswith("aistudio.google.com") and path.startswith("/welcome"):
        return True
    return False


def is_aistudio_logged_in_url(url: str) -> bool:
    """True when ``url`` is a logged-in AI Studio page (not a login redirect)."""
    text = str(url or "").strip()
    if not text or is_login_redirect_url(text):
        return False
    try:
        parsed = urlsplit(text)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host != "aistudio.google.com" and not host.endswith(".aistudio.google.com"):
        return False
    path = (parsed.path or "/").lower()
    if any(
        token in path for token in ("servicelogin", "signin", "accountchooser")
    ):
        return False
    return True


# ---------------------------------------------------------------------------
# Browser discovery / command building
# ---------------------------------------------------------------------------


def _edge_chrome_candidates(prefer_edge: bool) -> list[Path]:
    edge_rel = Path("Microsoft") / "Edge" / "Application" / "msedge.exe"
    chrome_rel = Path("Google") / "Chrome" / "Application" / "chrome.exe"
    ordered_rels = (edge_rel, chrome_rel) if prefer_edge else (chrome_rel, edge_rel)
    candidates: list[Path] = []

    if sys.platform.startswith("win"):
        env_bases = ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")
        for rel in ordered_rels:
            for env_name in env_bases:
                base = (os.environ.get(env_name) or "").strip()
                if base:
                    candidates.append(Path(base) / rel)
        for name in (
            ("msedge.exe", "chrome.exe") if prefer_edge else ("chrome.exe", "msedge.exe")
        ):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    elif sys.platform == "darwin":
        apps = (
            ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
             "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
            if prefer_edge
            else ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
        )
        for app in apps:
            candidates.append(Path(app))
    else:
        names = (
            ("microsoft-edge", "microsoft-edge-stable", "msedge", "google-chrome",
             "google-chrome-stable", "chromium", "chromium-browser")
            if prefer_edge
            else ("google-chrome", "google-chrome-stable", "chromium",
                  "chromium-browser", "microsoft-edge", "microsoft-edge-stable",
                  "msedge")
        )
        for name in names:
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    return candidates


def find_browser_executable(prefer_edge: bool = True) -> Path | None:
    """Locate a local Chromium-based browser (Edge first, Chrome fallback).

    Honors ``EGG_RELAY_BROWSER_EXE`` for explicit overrides and tests. No
    personal paths are hard-coded; Windows locations derive from ProgramFiles
    and LOCALAPPDATA environment variables.
    """
    override = (os.environ.get("EGG_RELAY_BROWSER_EXE") or "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return candidate
    for candidate in _edge_chrome_candidates(prefer_edge):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def build_browser_command(
    executable: Path | str,
    *,
    port: int,
    user_data_dir: Path | str,
    start_url: str = AI_STUDIO_URL,
    proxy_url: str | None = None,
    headless: bool = False,
) -> list[str]:
    """Build Chromium/Edge CDP launch arguments for an isolated profile."""
    args: list[str] = [
        str(executable),
        f"--remote-debugging-port={int(port)}",
        f"--user-data-dir={Path(user_data_dir)}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
    ]
    if proxy_url is not None:
        raw = str(proxy_url).strip()
        if raw.lower() not in _DIRECT_PROXY_TOKENS:
            normalized = normalize_proxy_url(raw)
            if normalized:
                if normalized.startswith("socks5h://"):
                    normalized = "socks5://" + normalized[len("socks5h://") :]
                args.append(f"--proxy-server={normalized}")
    if headless:
        args.extend(["--headless=new", "--disable-gpu"])
    args.append(start_url or AI_STUDIO_URL)
    return args


# ---------------------------------------------------------------------------
# Channel A: isolated Edge CDP capture
# ---------------------------------------------------------------------------


class EdgeCdpCapture:
    """Launch an isolated Edge/Chrome session and auto-import Google cookies.

    Typical usage::

        capture = EdgeCdpCapture(paths, proxy_url=proxy, ai_base_url=..., web_password=...)
        result = capture.run(timeout=240)
        # or call capture.sync_now() for an immediate manual sync.
    """

    def __init__(
        self,
        paths: AppPaths | None = None,
        *,
        ai_base_url: str = "",
        web_password: str = "",
        proxy_url: str | None = None,
        name_prefix: str = DEFAULT_NAME_PREFIX,
        preferred_port: int = 9222,
        user_data_dir: Path | str | None = None,
        start_url: str = AI_STUDIO_URL,
        timeout: float = 240.0,
        poll_interval: float = 2.0,
        browser_executable: Path | str | None = None,
        headless: bool = False,
        on_progress: Any = None,
    ) -> None:
        self.paths = paths or resolve_app_paths()
        self.ai_base_url = ai_base_url
        self.web_password = web_password
        self.proxy_url = proxy_url
        self.name_prefix = name_prefix
        self.preferred_port = int(preferred_port)
        self.user_data_dir = (
            Path(user_data_dir)
            if user_data_dir is not None
            else self.paths.browser_profiles_dir / "edge_cdp"
        )
        self.start_url = start_url
        self.timeout = float(timeout)
        self.poll_interval = max(0.1, float(poll_interval))
        self.browser_executable = (
            Path(browser_executable) if browser_executable is not None else None
        )
        self.headless = bool(headless)
        self.on_progress = on_progress

        self._cancel_event = threading.Event()
        self._lock = threading.RLock()
        self._cdp_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._port: int | None = None
        self._version: dict[str, Any] = {}
        self._state: dict[str, Any] = {
            "status": "idle",
            "ok": False,
            "message": "",
            "cookie_count": 0,
            "imported_count": 0,
            "accounts": [],
        }

    # ------------------------------------------------------------------ state

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel_event

    def state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _set_state(self, **updates: Any) -> dict[str, Any]:
        with self._lock:
            self._state.update(updates)
            snapshot = dict(self._state)
        if callable(self.on_progress):
            with contextlib.suppress(Exception):
                self.on_progress(snapshot)
        return snapshot

    def cancel(self) -> None:
        """Request cancellation of the polling loop and browser cleanup."""
        self._cancel_event.set()

    # ------------------------------------------------------------------ browser

    def _popen_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name != "nt":
            kwargs["start_new_session"] = True
        return kwargs

    def start_browser(self) -> tuple[Path, int]:
        """Spawn the isolated browser and return ``(executable, port)``."""
        executable = self.browser_executable or find_browser_executable()
        if executable is None:
            raise CookieCaptureError(
                format_error(
                    "未找到本机 Edge 或 Chrome 浏览器",
                    "请先安装 Microsoft Edge，或改用「内嵌登录窗口」/「粘贴 Cookie JSON」方式导入",
                )
            )
        if not executable.is_file():
            raise CookieCaptureError(
                format_error(
                    "浏览器可执行文件不存在",
                    "请检查本机 Edge/Chrome 安装路径或 EGG_RELAY_BROWSER_EXE 配置，也可改用「内嵌登录窗口」导入",
                    raw=str(executable),
                )
            )
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        port = find_free_port(self.preferred_port)
        command = build_browser_command(
            executable,
            port=port,
            user_data_dir=self.user_data_dir,
            start_url=self.start_url,
            proxy_url=self.proxy_url,
            headless=self.headless,
        )
        try:
            proc = subprocess.Popen(command, **self._popen_kwargs())
        except OSError as exc:
            raise CookieCaptureError(
                format_error(
                    "启动隔离浏览器失败",
                    "请检查杀毒软件是否拦截或浏览器安装是否完整，也可改用「内嵌登录窗口」导入",
                    raw=exc,
                )
            ) from exc
        with self._lock:
            self._proc = proc
            self._port = port
        _LOGGER.info(
            "已启动隔离浏览器调试会话: exe=%s port=%s profile=%s",
            executable.name,
            port,
            self.user_data_dir,
        )
        return executable, port

    def _wait_for_cdp(self, timeout: float = 45.0) -> dict[str, Any]:
        """Poll ``/json/version`` until CDP is ready or timeout/cancel."""
        if self._port is None:
            raise CookieCaptureError(
                format_error(
                    "浏览器尚未启动",
                    "请重新点击登录按钮启动独立浏览器采集会话",
                )
            )
        version_url = f"http://127.0.0.1:{self._port}/json/version"
        deadline = time.monotonic() + max(1.0, float(timeout))
        last_error = ""
        while time.monotonic() < deadline:
            if self._cancel_event.is_set():
                raise CookieCaptureError(
                    format_error(
                        "已取消浏览器登录采集",
                        "如需导入账号，请重新点击登录按钮",
                    )
                )
            proc = self._proc
            if proc is not None and proc.poll() is not None:
                raise CookieCaptureError(
                    format_error(
                        "浏览器提前退出",
                        "请勿在完成导入前关闭浏览器窗口；若持续闪退，请关闭残留 Edge 进程或改用「内嵌登录窗口」导入",
                        raw=f"exit={proc.returncode}",
                    )
                )
            try:
                with httpx.Client(trust_env=False, timeout=1.5) as client:
                    response = client.get(version_url)
                if response.status_code == 200:
                    version = parse_cdp_version_response(response.json())
                    with self._lock:
                        self._version = version
                    return version
                last_error = f"HTTP {response.status_code}"
            except (httpx.HTTPError, ValueError, CookieCaptureError) as exc:
                last_error = str(exc)
            self._cancel_event.wait(0.25)
        raise CookieCaptureError(
            format_error(
                "等待浏览器调试端口超时",
                "请关闭残留的 Edge/Chrome 调试进程后重试，或改用「内嵌登录窗口」导入",
                raw=last_error or "无响应",
            )
        )

    def _fetch_targets(self) -> list[dict[str, Any]]:
        if self._port is None:
            return []
        try:
            with httpx.Client(trust_env=False, timeout=2.5) as client:
                response = client.get(f"http://127.0.0.1:{self._port}/json/list")
            if response.status_code != 200:
                return []
            return parse_cdp_targets(response.json())
        except Exception:  # noqa: BLE001 - target polling is best effort
            return []

    def _current_page_url(self, targets: Sequence[Mapping[str, Any]]) -> str:
        for target in targets:
            if target.get("type") != "page":
                continue
            url = str(target.get("url") or "")
            if not url:
                continue
            if "aistudio.google.com" in url or "accounts.google.com" in url:
                return url
        for target in targets:
            if target.get("type") == "page" and target.get("url"):
                return str(target["url"])
        return ""

    # ------------------------------------------------------------------ CDP IO

    def _cdp_request(
        self,
        ws_url: str,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        if not ws_url:
            raise CookieCaptureError(
                format_error(
                    "缺少 CDP WebSocket 地址",
                    "请重新发起独立 Edge 登录采集，或改用「内嵌登录窗口」导入",
                )
            )
        try:
            from websockets.sync.client import connect as ws_connect
        except ImportError as exc:  # pragma: no cover - dependency optional at import
            raise CookieCaptureError(
                format_error(
                    "缺少 websockets 依赖，无法通过 CDP 读取 Cookie",
                    "请安装 websockets 依赖后重试，或改用「内嵌登录窗口」/「粘贴 Cookie JSON」导入",
                    raw=exc,
                )
            ) from exc
        request_id = 1
        message = json.dumps(
            {"id": request_id, "method": method, "params": dict(params or {})}
        )
        try:
            with ws_connect(
                ws_url,
                open_timeout=min(10.0, timeout),
                close_timeout=2.0,
                max_size=16 * 1024 * 1024,
            ) as connection:
                connection.send(message)
                deadline = time.monotonic() + max(1.0, float(timeout))
                while time.monotonic() < deadline:
                    if self._cancel_event.is_set():
                        raise CookieCaptureError(
                            format_error(
                                "已取消 CDP 请求",
                                "如需导入账号，请重新点击登录按钮",
                            )
                        )
                    remaining = max(0.1, deadline - time.monotonic())
                    raw = connection.recv(timeout=remaining)
                    payload = json.loads(raw)
                    if isinstance(payload, Mapping) and payload.get("id") == request_id:
                        return dict(payload)
                    # Ignore unrelated CDP events.
        except CookieCaptureError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface as capture error
            raise CookieCaptureError(
                format_error(
                    "浏览器 CDP 通信失败",
                    "请确认浏览器窗口仍在运行且未被安全软件拦截，也可改用「内嵌登录窗口」导入",
                    raw=exc,
                )
            ) from exc
        raise CookieCaptureError(
            format_error(
                "浏览器 CDP 请求超时",
                "请重试登录采集，或改用「内嵌登录窗口」导入",
            )
        )

    def _fetch_cookies_via_cdp(self) -> list[dict[str, Any]]:
        """Call ``Storage.getCookies`` on the browser websocket, with page fallback."""
        ws_candidates: list[str] = []
        version = self._version or {}
        browser_ws = str(
            version.get("web_socket_debugger_url")
            or version.get("webSocketDebuggerUrl")
            or ""
        )
        if browser_ws:
            ws_candidates.append(browser_ws)
        for target in self._fetch_targets():
            target_ws = str(
                target.get("web_socket_debugger_url")
                or target.get("webSocketDebuggerUrl")
                or ""
            )
            if target.get("type") == "page" and target_ws:
                ws_candidates.append(target_ws)
        if not ws_candidates:
            raise CookieCaptureError(
                format_error(
                    "无法获取 CDP WebSocket 地址",
                    "请确认浏览器页面已正常打开后重试，或改用「内嵌登录窗口」导入",
                )
            )
        last_error: Exception | None = None
        for ws_url in ws_candidates:
            try:
                response = self._cdp_request(ws_url, "Storage.getCookies", timeout=12.0)
                return parse_cdp_cookies_response(response)
            except CookieCaptureError as exc:
                last_error = exc
                continue
        raise CookieCaptureError(
            humanize_error(
                last_error or "读取浏览器 Cookie 失败",
                category="login",
                context="读取浏览器 Cookie 失败",
            )
        )

    # ------------------------------------------------------------------ capture

    def collect_snapshot(self) -> dict[str, Any]:
        """Read and filter cookies plus current page state from the debug session."""
        with self._cdp_lock:
            targets = self._fetch_targets()
            page_url = self._current_page_url(targets)
            raw_cookies = self._fetch_cookies_via_cdp()
        cookies = filter_cdp_cookies(raw_cookies)
        snapshot = {
            "cookies": cookies,
            "count": len(cookies),
            "has_login_credentials": has_login_credentials(cookies),
            "page_url": page_url,
            "page_logged_in": is_aistudio_logged_in_url(page_url),
        }
        return snapshot

    def _import_snapshot(self, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        accounts = import_cookies_to_aistudio(
            self.ai_base_url,
            self.web_password,
            snapshot.get("cookies") or [],
            self.name_prefix,
        )
        imported_count = len(accounts)
        result = {
            "ok": True,
            "status": "success",
            "message": f"成功导入 {imported_count} 个 Google 账号",
            "accounts": accounts,
            "imported_count": imported_count,
            "cookie_count": int(snapshot.get("count") or 0),
            "page_url": str(snapshot.get("page_url") or ""),
        }
        self._set_state(**result)
        return result

    def sync_now(self) -> dict[str, Any]:
        """Manually collect cookies now and import them if credentials exist."""
        snapshot = self.collect_snapshot()
        if not snapshot["has_login_credentials"]:
            raise CookieCaptureError(
                format_error(
                    "尚未检测到有效的 Google 登录凭据",
                    "请先在打开的浏览器中完成 Google AI Studio 登录并进入主界面后再同步",
                )
            )
        return self._import_snapshot(snapshot)

    def run(self, timeout: float | None = None) -> dict[str, Any]:
        """Run the full capture loop until auto-import, cancel or timeout."""
        budget = self.timeout if timeout is None else float(timeout)
        deadline = time.monotonic() + max(5.0, budget)
        result: dict[str, Any] = {
            "ok": False,
            "status": "error",
            "message": "未完成 Google 账号采集",
            "accounts": [],
            "imported_count": 0,
            "cookie_count": 0,
        }
        try:
            self._set_state(status="starting", ok=False, message="正在启动隔离浏览器...")
            _, port = self.start_browser()
            wait_budget = min(45.0, max(5.0, deadline - time.monotonic()))
            self._wait_for_cdp(timeout=wait_budget)
            self._set_state(
                status="waiting_login",
                ok=False,
                message="请在打开的浏览器窗口中登录 Google AI Studio",
                port=port,
            )

            while not self._cancel_event.is_set() and time.monotonic() < deadline:
                try:
                    snapshot = self.collect_snapshot()
                except CookieCaptureError as exc:
                    self._set_state(status="waiting_login", message=str(exc))
                    self._cancel_event.wait(self.poll_interval)
                    continue

                self._set_state(
                    status="waiting_login",
                    cookie_count=int(snapshot["count"]),
                    page_url=snapshot["page_url"],
                    message=(
                        "正在读取登录凭据..."
                        if snapshot["has_login_credentials"]
                        else "请在浏览器中登录 Google AI Studio（登录后自动导入）"
                    ),
                )
                # Accept credentials once the page is on AI Studio; if the
                # target URL is empty (headless/unusual) fall back to creds.
                page_ok = snapshot["page_logged_in"] or not snapshot["page_url"]
                if snapshot["has_login_credentials"] and page_ok:
                    try:
                        result = self._import_snapshot(snapshot)
                    except Exception as exc:  # noqa: BLE001
                        result = {
                            "ok": False,
                            "status": "error",
                            "message": humanize_error(
                                exc, category="aistudio", context="导入 Google 账号失败"
                            ),
                            "accounts": [],
                            "imported_count": 0,
                            "cookie_count": int(snapshot["count"]),
                        }
                        self._set_state(**result)
                    return result
                self._cancel_event.wait(self.poll_interval)

            if self._cancel_event.is_set():
                result = {
                    "ok": False,
                    "status": "cancelled",
                    "message": "已取消 Edge 登录采集",
                    "accounts": [],
                    "imported_count": 0,
                    "cookie_count": int(self.state().get("cookie_count") or 0),
                }
            else:
                result = {
                    "ok": False,
                    "status": "timeout",
                    "message": format_error(
                        "等待登录超时",
                        "请重新发起登录，并在打开的浏览器中完成 Google AI Studio 登录直至进入主界面",
                    ),
                    "accounts": [],
                    "imported_count": 0,
                    "cookie_count": int(self.state().get("cookie_count") or 0),
                }
            self._set_state(**result)
            return result
        except Exception as exc:  # noqa: BLE001 - always return structured result
            result = {
                "ok": False,
                "status": "error",
                "message": humanize_error(
                    exc, category="login", context="Edge 登录采集失败"
                ),
                "accounts": [],
                "imported_count": 0,
                "cookie_count": int(self.state().get("cookie_count") or 0),
            }
            self._set_state(**result)
            return result
        finally:
            self.close()

    # ------------------------------------------------------------------ cleanup

    def close(self) -> None:
        """Terminate the temporary browser process tree (never blocks long)."""
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            if os.name == "nt":
                with contextlib.suppress(Exception):
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=6,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        check=False,
                    )
            else:
                with contextlib.suppress(Exception):
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(Exception):
                    if os.name != "nt":
                        os.killpg(
                            os.getpgid(proc.pid),
                            getattr(signal, "SIGKILL", signal.SIGTERM),
                        )
                    else:
                        proc.kill()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=3.0)
        for stream_name in ("stdin", "stdout", "stderr"):
            stream = getattr(proc, stream_name, None)
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()


def run_edge_cdp_login(
    paths: AppPaths | None = None,
    *,
    ai_base_url: str,
    web_password: str,
    proxy_url: str | None = None,
    name_prefix: str = DEFAULT_NAME_PREFIX,
    timeout: float = 240.0,
    preferred_port: int = 9222,
    on_progress: Any = None,
    headless: bool = False,
) -> dict[str, Any]:
    """Convenience wrapper to run Channel A end-to-end."""
    capture = EdgeCdpCapture(
        paths,
        ai_base_url=ai_base_url,
        web_password=web_password,
        proxy_url=proxy_url,
        name_prefix=name_prefix,
        timeout=timeout,
        preferred_port=preferred_port,
        on_progress=on_progress,
        headless=headless,
    )
    return capture.run()
