"""Multiple independent OpenAI-compatible upstreams with per-upstream concurrency limits."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
import threading
import time
import uuid
import weakref
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi.responses import JSONResponse, Response, StreamingResponse

from aistudio_api.config import resolve_data_dir
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("moon_upstream")

DEFAULT_BASE_URL = ""
DEFAULT_API_KEY = ""
DEFAULT_PREFIX = "up-"
DEFAULT_MODELS: tuple[str, ...] = ()
_MODEL_CACHE_TTL = 300.0
_cfg_lock = threading.Lock()
_upstreams_cache: list[dict[str, Any]] | None = None
_model_cache: dict[str, tuple[float, list[str]]] = {}
_stats_map: dict[str, dict[str, Any]] = {}

_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()


def _storage_path() -> Path:
    return resolve_data_dir() / "independent_upstreams.json"


_RESERVED_UPSTREAM_HOSTS = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "instance-data",
    "instance-data.ec2.internal",
}
_RESERVED_UPSTREAM_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
    ".home.arpa",
)
# Clash/Mihomo TUN 模式的 fake-ip DNS 地址段（非真实内网地址）。
# 仅对非保留域名解析结果生效；字面 IP 仍按 _is_blocked_ip 严格拦截。
_FAKE_IP_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"),)


def _allow_private_upstream() -> bool:
    return os.getenv("AISTUDIO_UPSTREAM_ALLOW_PRIVATE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _is_blocked_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


_UPSTREAM_ENDPOINT_SUFFIXES = (
    "/v1/chat/completions",
    "/v1/models",
    "/v1",
)
_PORTAL_PATH_PREFIX_RE = re.compile(r"^portal-[A-Za-z0-9_-]+(?:/|$)")
_NATIVE_WRAPPER_PREFIXES = ("流式扛截断-", "抗截断-", "续写-")


def _strip_upstream_endpoint_suffix(raw_url: str) -> str:
    """规范化独立上游 Base URL，去掉末尾多余的 /、/v1(/models|/chat/completions) 与误贴的 /portal-<令牌> 路径。"""
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw.rstrip("/")
    if not parsed.scheme or not parsed.netloc:
        return raw.rstrip("/")
    path = (parsed.path or "").rstrip("/")
    while path:
        low = path.lower()
        matched = next((s for s in _UPSTREAM_ENDPOINT_SUFFIXES if low.endswith(s)), None)
        if not matched:
            break
        path = path[: -len(matched)].rstrip("/")
    stripped = path.lstrip("/")
    if _PORTAL_PATH_PREFIX_RE.match(stripped):
        stripped = _PORTAL_PATH_PREFIX_RE.sub("", stripped, count=1).rstrip("/")
        path = f"/{stripped}" if stripped else ""
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)).rstrip("/")


_normalize_upstream_base_url = _strip_upstream_endpoint_suffix


def _describe_upstream_fetch_error(exc: Exception, url: str) -> str:
    """把上游拉取模型失败异常转成可读、可排查的中文提示。"""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (520, 521, 522, 523, 524, 525, 526, 530):
            return (
                f"HTTP {code}：上游的 Cloudflare 隧道离线或地址已失效（{url}）。"
                "临时隧道每次重启都会换新地址，请向对方索取当前「临时隧道当前地址」"
                "（形如 https://xxxx.trycloudflare.com/v1）；Base URL 只填协议+域名（可带 /v1），"
                "不要填 /portal-<令牌> 管理入口。"
            )
        if code in (401, 403):
            return f"HTTP {code}：API Key 无效、已停用或无权限（{url}）。"
        if code == 404:
            return (
                f"HTTP 404：上游地址路径不对（{url}）。Base URL 只填协议+域名（可带 /v1），"
                "不要填 /portal-<令牌> 管理入口。"
            )
        return f"HTTP {code}：拉取模型失败（{url}）。"
    if isinstance(exc, httpx.TimeoutException):
        return f"连接上游超时（{url}），请检查本机网络、代理或隧道状态。"
    if isinstance(exc, httpx.ConnectError) or "getaddrinfo" in str(exc):
        return (
            f"无法连接上游（{url}）：域名解析/连接失败。"
            "临时隧道可能已离线或换了新地址，请向对方索取当前「临时隧道当前地址」；"
            "也请检查本机 DNS 与网络。"
        )
    return f"拉取模型失败：{exc}（{url}）"


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_HTML_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _contains_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _clean_html_error_text(text: str) -> str:
    """把上游返回的 HTML 错误页压缩成一段可读文本。"""
    cleaned = _HTML_SCRIPT_STYLE_RE.sub(" ", text or "")
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = unescape(cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def _upstream_http_hint(status_code: int) -> tuple[str, str]:
    """返回独立上游 HTTP 错误的中文原因与解决方案。"""
    if status_code == 400:
        return (
            "上游认为请求参数无效",
            "请检查模型名、messages/工具调用参数是否合法，以及是否使用了上游不支持的字段后重试。",
        )
    if status_code == 401:
        return (
            "上游认证失败（API Key 无效或已过期）",
            "请检查独立上游的 API Key 是否正确、已启用且拥有访问该模型的权限。",
        )
    if status_code == 403:
        return (
            "上游拒绝访问（无权限、账号或地区受限）",
            "请检查 API Key 权限、账号状态及访问地区限制，必要时更换 Key、账号或代理节点。",
        )
    if status_code == 404:
        return (
            "上游接口或模型不存在",
            "请检查独立上游 Base URL 是否正确（只填协议+域名，可带 /v1，不要填 /portal-<令牌> 管理入口）以及模型名是否可用。",
        )
    if status_code == 429:
        return (
            "上游限流或配额耗尽",
            "请稍后重试、降低并发与请求频率，或检查独立上游账户额度是否充足。",
        )
    if status_code in (502, 503):
        return (
            f"上游网关或服务暂时不可用（HTTP {status_code}）",
            "请稍后重试；若持续失败，请检查独立上游服务是否在线、Base URL/端口与网络代理是否正常，"
            "也可尝试开启流式（stream=true）或增大等待时间。",
        )
    if status_code == 504:
        return (
            "上游响应超时（HTTP 504）",
            "请稍后重试；建议在客户端开启流式（stream=true）或增大等待时间，"
            "并检查独立上游服务负载、网络与代理是否正常。",
        )
    if status_code >= 500:
        return (
            f"上游内部错误（HTTP {status_code}）",
            "请稍后重试；若持续出现，请联系独立上游维护者查看服务日志并检查上游服务状态。",
        )
    return (
        f"上游返回错误（HTTP {status_code}）",
        "请检查请求参数与独立上游配置后重试。",
    )


def _format_upstream_conn_error(upstream_name: str, exc: Exception) -> str:
    """把独立上游建连/超时/代理/TLS/流式读取异常转为中文原因与解决方案。"""
    label = str(upstream_name or "upstream")
    raw = str(exc).strip() or exc.__class__.__name__
    low = raw.lower()
    prefix = f"独立上游 [{label}] "
    suffix = f"（原始信息：{raw}）"

    if (
        isinstance(exc, httpx.TimeoutException)
        or "timeout" in low
        or "timed out" in low
    ):
        return (
            prefix
            + "请求超时：在设定时间内没有收到上游响应。"
            "解决方案：请在客户端开启流式（stream=true）并适当增大超时/等待时间后重试；"
            "同时检查本机网络、代理节点以及独立上游服务是否在线。"
            + suffix
        )
    if (
        isinstance(exc, httpx.ProxyError)
        or "proxy" in low
        or "fake-ip" in low
        or "198.18." in low
    ):
        return (
            prefix
            + "代理或 fake-ip 解析异常：无法通过当前代理正常访问独立上游。"
            "解决方案：请检查代理分流规则（将该独立上游域名加入直连或正确的代理规则），"
            "调整 Clash/Mihomo 的 fake-ip 与 TUN 设置，并确认代理节点可用。"
            + suffix
        )
    if any(
        marker in low
        for marker in ("certificate", "ssl", "tls", "handshake", "cert verify")
    ):
        return (
            prefix
            + "TLS/证书校验失败：无法与独立上游建立安全连接。"
            "解决方案：请确认 Base URL 的 http/https 协议正确、对方证书有效且未过期；"
            "若使用代理（尤其是 HTTPS 解密）或自签证书，请检查代理证书设置。"
            + suffix
        )
    if isinstance(exc, httpx.ConnectError) or any(
        marker in low
        for marker in (
            "refused",
            "getaddrinfo",
            "name resolution",
            "nodename nor servname",
            "10061",
        )
    ):
        if "refused" in low or "10061" in low:
            return (
                prefix
                + "连接被拒绝：目标地址没有在监听或拒绝了连接。"
                "解决方案：请检查独立上游 Base URL 与端口是否正确、对方服务是否已启动，"
                "并确认本机防火墙/代理没有拦截该端口。"
                + suffix
            )
        return (
            prefix
            + "无法连接：域名解析或网络连接失败。"
            "解决方案：请检查独立上游 Base URL 是否填写正确（只填协议+域名，可带 /v1，不要填管理入口路径），"
            "确认临时隧道/服务地址仍在线、本机 DNS 与网络正常，并检查代理分流设置。"
            + suffix
        )
    if isinstance(exc, httpx.StreamError) or any(
        marker in low
        for marker in (
            "stream",
            "peer closed",
            "incomplete chunked",
            "remote protocol",
            "remoteprotocol",
            "read error",
            "connection reset",
        )
    ):
        return (
            prefix
            + "流式读取异常：连接在传输过程中被中断或响应不完整。"
            "解决方案：请重试请求；若频繁中断，请检查网络/代理稳定性，"
            "或暂时关闭流式（stream=false）后重试，并确认独立上游服务未异常重启。"
            + suffix
        )
    return (
        prefix
        + "连接失败：请求未能完成。"
        "解决方案：请稍后重试；若持续失败，请检查独立上游 Base URL/端口、API Key、"
        "对方服务状态以及本机网络与代理分流设置。"
        + suffix
    )


def _localize_upstream_http_error(
    upstream_name: str, status_code: int, raw_bytes: bytes
) -> bytes | None:
    """把独立上游 HTTP 错误响应本地化为标准 OpenAI JSON 错误。

    返回 None 表示原始响应已是中文错误或无需改写；返回 bytes 表示已清洗/翻译。
    """
    if 200 <= status_code < 400:
        return None
    label = str(upstream_name or "upstream")
    raw_text = (
        raw_bytes.decode("utf-8", errors="replace").strip() if raw_bytes else ""
    )
    if _contains_cjk(raw_text):
        return None

    stripped = raw_text.lstrip()
    is_html = bool(stripped) and (
        stripped[:120].lower().startswith(("<!doctype html", "<html"))
        or "<body" in stripped[:500].lower()
        or "</html>" in stripped[-500:].lower()
    )

    if is_html:
        detail = _clean_html_error_text(raw_text)[:300]
    elif not raw_text:
        detail = ""
    else:
        detail = raw_text[:300]
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(raw_text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict):
                    detail = str(
                        err.get("message")
                        or err.get("detail")
                        or err.get("status")
                        or ""
                    ).strip()
                elif isinstance(err, str):
                    detail = err.strip()
                if not detail:
                    detail = str(
                        parsed.get("message")
                        or parsed.get("detail")
                        or parsed.get("status")
                        or ""
                    ).strip()
                if not detail:
                    detail = raw_text[:300]
            if _contains_cjk(detail):
                return None
        detail = detail[:300]

    reason, solution = _upstream_http_hint(status_code)
    message = f"独立上游 [{label}] {reason}。解决方案：{solution}"
    if detail:
        message = f"{message}（上游原始信息：{detail}）"
    payload = {
        "error": {
            "message": message,
            "type": "upstream_error",
            "code": status_code,
        }
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _validate_upstream_url(base_url: str) -> str:
    """校验独立上游 Base URL，防止 SSRF（内网/本机/元数据地址），并剥离末尾多余 /v1。

    - 仅允许 http/https，必须含主机名，禁止携带 userinfo；
    - 除非 AISTUDIO_UPSTREAM_ALLOW_PRIVATE 显式放行，否则禁止保留域名及
      解析到内网/回环/链路本地/保留/组播/未指定地址的 IP；
    - 非保留域名解析出 Clash/Mihomo TUN fake-ip 段（198.18.0.0/15）时跳过拦截，
      但同一域名若解析到其它真实内网/回环/链路本地 IP 仍严格报错；字面 IP 不享受该放行；
    - DNS 解析失败（socket.gaierror）时不做内网 IP 判定，保证离线单测兼容。
    """
    raw = str(base_url or "").strip()
    if not raw:
        raise ValueError("Base URL 不能为空")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(
            f"不支持的 Base URL 协议: {parsed.scheme or '(空)'}（仅允许 http/https）"
        )
    if not parsed.hostname:
        raise ValueError("Base URL 缺少有效主机名")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Base URL 禁止携带用户名或密码")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Base URL 端口无效") from exc

    normalized = _strip_upstream_endpoint_suffix(raw)
    if _allow_private_upstream():
        return normalized

    host = parsed.hostname.strip().rstrip(".").lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].lower()
    if (
        host in _RESERVED_UPSTREAM_HOSTS
        or host.endswith(_RESERVED_UPSTREAM_SUFFIXES)
    ):
        raise ValueError(f"禁止访问本机/内网/元数据保留域名: {host}")
    # RFC 2606 保留 TLD：.invalid 公网永不解析，等价于 DNS gaierror 分支，
    # 避免部分环境把 NXDOMAIN 劫持成保留/伪造 IP 而破坏离线单测兼容性。
    if host == "invalid" or host.endswith(".invalid"):
        return normalized

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if _is_blocked_ip(literal_ip):
            raise ValueError(f"禁止访问内网或保留 IP 地址: {host}")
        return normalized

    try:
        infos = socket.getaddrinfo(
            host,
            port or (443 if scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror:
        # 离线或不可解析域名（如 example.invalid）：无法解析出内网 IP，放行。
        return normalized

    for info in infos:
        sockaddr = info[4] if len(info) > 4 else None
        addr = str(sockaddr[0]) if isinstance(sockaddr, tuple) and sockaddr else ""
        if not addr:
            continue
        try:
            resolved_ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            continue
        # 非保留域名解析出 198.18.0.0/15 视为本机代理的 TUN fake-ip，跳过拦截。
        # 若同时/单独解析出其它真实内网/回环/链路本地 IP，下面仍会严格抛错。
        if any(
            resolved_ip.version == net.version and resolved_ip in net
            for net in _FAKE_IP_NETWORKS
        ):
            continue
        if _is_blocked_ip(resolved_ip):
            raise ValueError(
                f"上游域名解析到内网或保留 IP 地址: {host} -> {resolved_ip}"
            )
    return normalized


def _legacy_moon_path() -> Path:
    return resolve_data_dir() / "moon_upstream.json"


def _default_moon_entry() -> dict[str, Any]:
    enabled_raw = os.getenv("AISTUDIO_MOON_ENABLED", "1").strip().lower()
    try:
        conc = max(1, int(os.getenv("AISTUDIO_MOON_MAX_CONCURRENCY", "1")))
    except ValueError:
        conc = 1
    return {
        "id": "moon",
        "name": "moon",
        "enabled": enabled_raw not in {"0", "false", "no", "off"},
        "base_url": _strip_upstream_endpoint_suffix(
            os.getenv("AISTUDIO_MOON_BASE_URL", DEFAULT_BASE_URL)
        ),
        "api_key": os.getenv("AISTUDIO_MOON_API_KEY", DEFAULT_API_KEY).strip(),
        "prefix": os.getenv("AISTUDIO_MOON_PREFIX", DEFAULT_PREFIX),
        "max_concurrency": conc,
        "expose_native_wrappers": False,
    }


def _normalize_entry(raw: dict[str, Any], fallback_id: str | None = None) -> dict[str, Any]:
    uid = str(raw.get("id") or fallback_id or uuid.uuid4().hex[:8]).strip()
    prefix = str(raw.get("prefix") if raw.get("prefix") is not None else "").strip()
    name = str(raw.get("name") or prefix.rstrip("-") or uid).strip()
    try:
        conc = max(1, int(raw.get("max_concurrency") or 1))
    except (TypeError, ValueError):
        conc = 1
    return {
        "id": uid,
        "name": name,
        "enabled": bool(raw.get("enabled", True)),
        "base_url": _strip_upstream_endpoint_suffix(str(raw.get("base_url") or "")),
        "api_key": str(raw.get("api_key") or "").strip(),
        "prefix": prefix,
        "max_concurrency": conc,
        "expose_native_wrappers": bool(raw.get("expose_native_wrappers", False)),
    }


def load_upstreams() -> list[dict[str, Any]]:
    global _upstreams_cache
    with _cfg_lock:
        if _upstreams_cache is not None:
            return [dict(x) for x in _upstreams_cache]

    path = _storage_path()
    items: list[dict[str, Any]] | None = None
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw_list = data.get("upstreams") if isinstance(data, dict) else data
            if isinstance(raw_list, list):
                items = [_normalize_entry(x) for x in raw_list if isinstance(x, dict)]
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 independent_upstreams.json 失败: %s", exc)

    if items is None:
        items = []

    with _cfg_lock:
        _upstreams_cache = [dict(x) for x in items]
    return [dict(x) for x in items]


def _save_upstreams(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    global _upstreams_cache
    normalized = [_normalize_entry(x) for x in items]
    atomic_write_json(_storage_path(), {"upstreams": normalized}, mode=0o600)
    with _cfg_lock:
        _upstreams_cache = [dict(x) for x in normalized]
    _semaphores.clear()
    return [dict(x) for x in normalized]


def _get_stats(uid: str) -> dict[str, Any]:
    s = _stats_map.get(uid)
    if s is None:
        s = {
            "in_flight": 0,
            "total_requests": 0,
            "success_count": 0,
            "error_count": 0,
            "last_latency_ms": None,
            "last_error": "",
        }
        _stats_map[uid] = s
    return s


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 10:
        return "*" * len(key)
    return f"{key[:6]}...{key[-4:]}"


def _get_semaphore(upstream: dict[str, Any]) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    per_loop = _semaphores.get(loop)
    if per_loop is None:
        per_loop = {}
        _semaphores[loop] = per_loop
    uid = upstream["id"]
    sem = per_loop.get(uid)
    if sem is None:
        sem = asyncio.Semaphore(max(1, int(upstream.get("max_concurrency") or 1)))
        per_loop[uid] = sem
    return sem


def match_upstream(model: str) -> dict[str, Any] | None:
    """Match an enabled independent upstream by longest prefix."""
    text = model or ""
    candidates = [
        u for u in load_upstreams()
        if u.get("enabled") and u.get("prefix") and text.startswith(u["prefix"])
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda u: len(u["prefix"]), reverse=True)
    return candidates[0]


def _default_models_for(upstream: dict[str, Any]) -> list[str]:
    prefix = upstream.get("prefix") or ""
    if upstream.get("id") == "moon" or prefix == "moon-":
        raw = os.getenv("AISTUDIO_MOON_MODELS", "").strip()
        bases = [m.strip() for m in raw.split(",") if m.strip()] if raw else list(DEFAULT_MODELS)
        return [m if m.startswith(prefix) else f"{prefix}{m}" for m in bases]
    return []


async def fetch_upstream_models(
    upstream: dict[str, Any], *, force: bool = False
) -> list[str]:
    if not upstream.get("enabled"):
        return []
    uid = upstream["id"]
    prefix = upstream.get("prefix") or ""
    if uid == "moon" and os.getenv("AISTUDIO_MOON_MODELS", "").strip():
        return _default_models_for(upstream)

    now = time.monotonic()
    cached = _model_cache.get(uid)
    if not force and cached and (now - cached[0]) < _MODEL_CACHE_TTL:
        return list(cached[1])

    base_url = str(upstream.get("base_url") or "").rstrip("/")
    api_key = str(upstream.get("api_key") or "")
    if not base_url:
        return _default_models_for(upstream)

    base_url = _validate_upstream_url(base_url)
    url = f"{base_url}/v1/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json().get("data") or []
        bases: list[str] = []
        expose = bool(upstream.get("expose_native_wrappers", False))
        for item in data:
            mid = str(item.get("id") or "").strip() if isinstance(item, dict) else ""
            if not mid or (not expose and mid.startswith(_NATIVE_WRAPPER_PREFIXES)):
                continue
            prefixed = mid if (not prefix or mid.startswith(prefix)) else f"{prefix}{mid}"
            if prefixed not in bases:
                bases.append(prefixed)
        if bases:
            _model_cache[uid] = (now, bases)
            return list(bases)
    except Exception as exc:  # noqa: BLE001
        logger.warning("拉取独立上游 [%s] 模型失败: %s", upstream.get("name"), exc)
        if force:
            raise RuntimeError(_describe_upstream_fetch_error(exc, url)) from exc

    if cached:
        return list(cached[1])
    return _default_models_for(upstream)


async def fetch_all_prefixed_models(*, force: bool = False) -> list[tuple[dict[str, Any], str]]:
    enabled = [u for u in load_upstreams() if u.get("enabled")]
    if not enabled:
        return []
    lists = await asyncio.gather(
        *(fetch_upstream_models(u, force=force) for u in enabled),
        return_exceptions=True,
    )
    out: list[tuple[dict[str, Any], str]] = []
    for u, res in zip(enabled, lists):
        if isinstance(res, list):
            for mid in res:
                out.append((u, mid))
    return out


def _to_ui_item(u: dict[str, Any]) -> dict[str, Any]:
    uid = u["id"]
    cached = _model_cache.get(uid)
    models = list(cached[1]) if cached else _default_models_for(u)
    return {
        "id": uid,
        "name": u["name"],
        "enabled": u["enabled"],
        "base_url": u["base_url"],
        "api_key_masked": _mask_key(u["api_key"]),
        "has_api_key": bool(u["api_key"]),
        "prefix": u["prefix"],
        "max_concurrency": u["max_concurrency"],
        "expose_native_wrappers": bool(u.get("expose_native_wrappers", False)),
        "models": models,
        "stats": dict(_get_stats(uid)),
    }


def list_ui_upstreams() -> list[dict[str, Any]]:
    return [_to_ui_item(u) for u in load_upstreams()]


def create_upstream(data: dict[str, Any]) -> dict[str, Any]:
    items = load_upstreams()
    prefix = str(data.get("prefix") or "").strip()
    if not prefix:
        raise ValueError("模型前缀不能为空（例如 foo-）")
    if any(u.get("prefix") == prefix for u in items):
        raise ValueError(f"模型前缀 {prefix} 已存在")
    base_url = str(data.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise ValueError("Base URL 不能为空")
    base_url = _validate_upstream_url(base_url)
    uid = uuid.uuid4().hex[:8]
    entry = _normalize_entry({**data, "id": uid, "base_url": base_url}, fallback_id=uid)
    items.append(entry)
    _save_upstreams(items)
    return _to_ui_item(entry)


def update_upstream(uid: str, patch: dict[str, Any]) -> dict[str, Any]:
    items = load_upstreams()
    idx = next((i for i, u in enumerate(items) if u["id"] == uid), None)
    if idx is None:
        raise KeyError(f"未找到上游 {uid}")
    cur = dict(items[idx])
    if "name" in patch and patch["name"] is not None:
        cur["name"] = str(patch["name"]).strip() or cur["name"]
    if "enabled" in patch and patch["enabled"] is not None:
        cur["enabled"] = bool(patch["enabled"])
    if "base_url" in patch and patch["base_url"] is not None:
        new_base_url = _validate_upstream_url(str(patch["base_url"]).strip().rstrip("/"))
        old_base_url = str(cur.get("base_url") or "")
        old_parts = urlsplit(old_base_url)
        new_parts = urlsplit(new_base_url)
        origin_changed = (
            old_parts.scheme.lower(),
            old_parts.netloc.lower(),
        ) != (
            new_parts.scheme.lower(),
            new_parts.netloc.lower(),
        )
        if origin_changed:
            existing_key = str(cur.get("api_key") or "").strip()
            raw_patch_key = patch.get("api_key") if "api_key" in patch else None
            patch_key = str(raw_patch_key).strip() if raw_patch_key is not None else ""
            has_new_key = bool(patch_key) and "*" not in patch_key
            if existing_key and not has_new_key:
                raise ValueError(
                    "修改上游地址时必须重新提供 API Key，不可沿用旧密钥"
                )
        cur["base_url"] = new_base_url
    if "api_key" in patch and patch["api_key"] is not None:
        k = str(patch["api_key"]).strip()
        if k and "*" not in k:
            cur["api_key"] = k
    if "prefix" in patch and patch["prefix"] is not None:
        new_prefix = str(patch["prefix"]).strip()
        if not new_prefix:
            raise ValueError("模型前缀不能为空")
        if any(u["id"] != uid and u.get("prefix") == new_prefix for u in items):
            raise ValueError(f"模型前缀 {new_prefix} 已被其他上游占用")
        cur["prefix"] = new_prefix
    if "max_concurrency" in patch and patch["max_concurrency"] is not None:
        cur["max_concurrency"] = max(1, int(patch["max_concurrency"]))
    if "expose_native_wrappers" in patch and patch["expose_native_wrappers"] is not None:
        cur["expose_native_wrappers"] = bool(patch["expose_native_wrappers"])
    items[idx] = _normalize_entry(cur, fallback_id=uid)
    _model_cache.pop(uid, None)
    _save_upstreams(items)
    return _to_ui_item(items[idx])


def delete_upstream(uid: str) -> None:
    items = load_upstreams()
    new_items = [u for u in items if u["id"] != uid]
    if len(new_items) == len(items):
        raise KeyError(f"未找到上游 {uid}")
    _model_cache.pop(uid, None)
    _stats_map.pop(uid, None)
    _save_upstreams(new_items)


async def refresh_upstream(uid: str) -> dict[str, Any]:
    items = load_upstreams()
    u = next((x for x in items if x["id"] == uid), None)
    if u is None:
        raise KeyError(f"未找到上游 {uid}")
    t0 = time.monotonic()
    models = await fetch_upstream_models(u, force=True)
    return {
        "ok": True,
        "count": len(models),
        "models": models,
        "latency_ms": int((time.monotonic() - t0) * 1000),
        "upstream": _to_ui_item(u),
    }


# ------------------------------------------------------------------ 兼容旧单上游调用


def is_moon_model(model: str) -> bool:
    return match_upstream(model) is not None


def strip_prefix(model: str, upstream: dict[str, Any] | None = None) -> str:
    u = upstream or match_upstream(model)
    prefix = (u.get("prefix") if u else DEFAULT_PREFIX) or ""
    if prefix and model.startswith(prefix):
        return model[len(prefix):]
    return model


def list_prefixed_models() -> list[str]:
    out: list[str] = []
    for u in load_upstreams():
        if u.get("enabled"):
            out.extend(_default_models_for(u))
    return out


async def fetch_prefixed_models(*, force: bool = False) -> list[str]:
    return [mid for _, mid in await fetch_all_prefixed_models(force=force)]


def get_ui_state() -> dict[str, Any]:
    items = list_ui_upstreams()
    if items:
        return items[0]
    return _to_ui_item(_default_moon_entry())


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    items = load_upstreams()
    uid = items[0]["id"] if items else "moon"
    return update_upstream(uid, patch)


def is_native_wrapped_model(
    model: str, upstream: dict[str, Any] | None = None
) -> bool:
    """判断独立上游暴露的模型在剥掉上游前缀后是否已自带 抗截断-/流式扛截断-/续写- 包装。"""
    stripped = strip_prefix(model, upstream)
    return stripped.startswith(_NATIVE_WRAPPER_PREFIXES)


async def forward_openai_chat(
    body: dict[str, Any],
    real_model: str,
    *,
    upstream: dict[str, Any] | None = None,
    proxy_url: str | None = None,
    upstream_prefix: str = "",
) -> Response:
    """Forward OpenAI chat/completions to the matched independent upstream under its concurrency semaphore."""
    u = upstream or match_upstream(real_model)
    if u is None:
        return JSONResponse(
            status_code=404,
            content={"error": {"message": f"未找到模型 {real_model} 对应的独立上游", "type": "invalid_request_error", "code": 404}},
        )

    uid = u["id"]
    stats = _get_stats(uid)
    stripped_model = strip_prefix(real_model, u)
    if stripped_model.startswith(_NATIVE_WRAPPER_PREFIXES):
        upstream_model = stripped_model
    else:
        upstream_model = f"{upstream_prefix}{stripped_model}"
    payload = dict(body)
    payload["model"] = upstream_model
    stream = bool(payload.get("stream"))
    if stream:
        so = payload.get("stream_options")
        so_dict = dict(so) if isinstance(so, dict) else {}
        so_dict.setdefault("include_usage", True)
        payload["stream_options"] = so_dict

    try:
        base_url = _validate_upstream_url(str(u.get("base_url") or "").rstrip("/"))
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": f"独立上游地址不安全或无效: {exc}",
                    "type": "invalid_request_error",
                    "code": 400,
                }
            },
        )
    url = f"{base_url}/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {u['api_key']}",
        "Content-Type": "application/json",
    }
    timeout = httpx.Timeout(300.0, connect=20.0)
    sem = _get_semaphore(u)

    if not stream:
        async with sem:
            stats["in_flight"] += 1
            stats["total_requests"] += 1
            t0 = time.monotonic()
            try:
                async with httpx.AsyncClient(
                    proxy=proxy_url,
                    trust_env=not bool(proxy_url),
                    timeout=timeout,
                    follow_redirects=False,
                ) as client:
                    resp = await client.post(url, headers=headers, json=payload)
                stats["last_latency_ms"] = int((time.monotonic() - t0) * 1000)
                if resp.status_code < 400:
                    stats["success_count"] += 1
                    stats["last_error"] = ""
                else:
                    stats["error_count"] += 1
                    stats["last_error"] = f"HTTP {resp.status_code}"
                    localized = _localize_upstream_http_error(
                        u["name"], resp.status_code, resp.content
                    )
                    if localized is not None:
                        return Response(
                            content=localized,
                            status_code=resp.status_code,
                            media_type="application/json",
                        )
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type=resp.headers.get("content-type", "application/json"),
                )
            except Exception as exc:  # noqa: BLE001
                stats["error_count"] += 1
                stats["last_error"] = str(exc)[:200]
                logger.warning("独立上游 [%s] 非流式失败 (%s): %s", u["name"], upstream_model, exc)
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": {
                            "message": _format_upstream_conn_error(u["name"], exc),
                            "type": "upstream_error",
                            "code": 502,
                        }
                    },
                )
            finally:
                stats["in_flight"] = max(0, stats["in_flight"] - 1)

    await sem.acquire()
    stats["in_flight"] += 1
    stats["total_requests"] += 1
    t0 = time.monotonic()
    client = httpx.AsyncClient(
        proxy=proxy_url,
        trust_env=not bool(proxy_url),
        timeout=timeout,
        follow_redirects=False,
    )
    try:
        req = client.build_request("POST", url, headers=headers, json=payload)
        resp = await client.send(req, stream=True)
    except Exception as exc:  # noqa: BLE001
        await client.aclose()
        stats["in_flight"] = max(0, stats["in_flight"] - 1)
        stats["error_count"] += 1
        stats["last_error"] = str(exc)[:200]
        sem.release()
        logger.warning("独立上游 [%s] 流式建连失败 (%s): %s", u["name"], upstream_model, exc)
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": _format_upstream_conn_error(u["name"], exc),
                    "type": "upstream_error",
                    "code": 502,
                }
            },
        )

    if resp.status_code >= 400:
        err_bytes = await resp.aread()
        await resp.aclose()
        await client.aclose()
        stats["in_flight"] = max(0, stats["in_flight"] - 1)
        stats["error_count"] += 1
        stats["last_error"] = f"HTTP {resp.status_code}"
        sem.release()
        localized = _localize_upstream_http_error(
            u["name"], resp.status_code, err_bytes
        )
        return Response(
            content=localized if localized is not None else err_bytes,
            status_code=resp.status_code,
            media_type=(
                "application/json"
                if localized is not None
                else resp.headers.get("content-type", "application/json")
            ),
        )

    raw_iter = resp.aiter_raw().__aiter__()
    preflight_raw = (os.getenv("AISTUDIO_STREAM_PREFLIGHT_SEC") or "").strip()
    try:
        preflight_sec = max(0.0, float(preflight_raw)) if preflight_raw else 8.0
    except ValueError:
        preflight_sec = 8.0

    first_chunk: bytes | None = None
    pending_first: asyncio.Task[bytes] | None = None
    if preflight_sec > 0:
        pending_first = asyncio.create_task(raw_iter.__anext__())
        done, _ = await asyncio.wait({pending_first}, timeout=preflight_sec)
        if pending_first in done:
            try:
                candidate = pending_first.result()
                pending_first = None
            except StopAsyncIteration:
                await resp.aclose()
                await client.aclose()
                stats["in_flight"] = max(0, stats["in_flight"] - 1)
                stats["error_count"] += 1
                stats["last_error"] = "HTTP 502: empty stream"
                sem.release()
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": {
                            "message": (
                                f"独立上游 [{u['name']}] 返回了空回复（未收到任何流式数据）。"
                                "解决方案：请重试；若反复为空，请确认独立上游模型可用、降低并发，"
                                "或暂时关闭流式（stream=false）后重试。"
                            ),
                            "type": "empty_response",
                            "code": 502,
                        }
                    },
                )
            except Exception as exc:  # noqa: BLE001
                await resp.aclose()
                await client.aclose()
                stats["in_flight"] = max(0, stats["in_flight"] - 1)
                stats["error_count"] += 1
                stats["last_error"] = str(exc)[:200]
                sem.release()
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": {
                            "message": _format_upstream_conn_error(u["name"], exc),
                            "type": "upstream_error",
                            "code": 502,
                        }
                    },
                )

            from aistudio_api.application import request_log

            cand_text = candidate.decode("utf-8", errors="replace") if isinstance(candidate, (bytes, bytearray)) else str(candidate)
            err_short, err_blob = request_log.extract_error_info(cand_text)
            if err_short:
                aligned = request_log.extract_error_status(err_blob or cand_text) or 502
                await resp.aclose()
                await client.aclose()
                stats["in_flight"] = max(0, stats["in_flight"] - 1)
                stats["error_count"] += 1
                stats["last_error"] = f"HTTP {aligned}: {err_short[:150]}"
                sem.release()
                return JSONResponse(
                    status_code=aligned,
                    content={"error": {"message": err_short, "type": "upstream_error", "code": aligned}},
                )
            first_chunk = candidate

    async def _stream_body():
        try:
            if first_chunk is not None:
                yield first_chunk
            elif pending_first is not None:
                try:
                    yield await pending_first
                except StopAsyncIteration:
                    return
            async for chunk in raw_iter:
                yield chunk
            stats["success_count"] += 1
            stats["last_error"] = ""
            stats["last_latency_ms"] = int((time.monotonic() - t0) * 1000)
        finally:
            if pending_first is not None and not pending_first.done():
                pending_first.cancel()
                await asyncio.gather(pending_first, return_exceptions=True)
            await resp.aclose()
            await client.aclose()
            stats["in_flight"] = max(0, stats["in_flight"] - 1)
            sem.release()

    return StreamingResponse(
        _stream_body(),
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "text/event-stream"),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
