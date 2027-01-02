"""保活网关 + 按 (API Key, 模型) 缓存 —— 解决 Cloudflare 100 秒超时与缓存串号。

位置：
    下游客户端 → CF / 本地直连 → 本网关 :3001 → aistudio-api :8080

一、保活（解决 CF 免费版 100 秒无数据 524）
    抗截断模式下上游生成期间一个字节都不发，实测首字 90~135 秒。
    非流式 chat/completions：先直等 GRACE 秒，超时立即回响应头，
        之后每 INTERVAL 秒发一个 "\\n"，上游完成后把完整 JSON 一次补上。
    流式 chat/completions：透传 SSE，等待期间每 INTERVAL 秒插 ": ping"。
    其他路径：纯透传。

二、缓存（按 key + 模型隔离）
    aistudio-api 只认一个内部 key，所有朋友到它那层都是同一身份，
    它的 response_cache 键只有 model、全局共享 —— 会串号。
    只有网关能同时看到下游真实 token 和 model，所以缓存做在这里：
        每个 (key, model) 保留最新一次成功响应的完整正文，新覆盖旧。
        默认只存不重放；重放必须显式 arm，一次性、带 TTL。

环境变量：
    GATEWAY_UPSTREAM   上游，默认 http://127.0.0.1:8080
    GATEWAY_GRACE      非流式先直等秒数，默认 10
    GATEWAY_INTERVAL   心跳间隔秒数，默认 10（必须 < CF 的 100）
    GATEWAY_CACHE      缓存开关，默认开（见 cache_store.py）
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import html
import ipaddress
import json
import math
import os
from collections import deque
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

_GATEWAY_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _GATEWAY_DIR.parent
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

try:
    from dotenv import load_dotenv

    load_dotenv(_REPO_ROOT / ".env", override=False)
    load_dotenv(_GATEWAY_DIR / ".env", override=False)
except ImportError:
    pass

import admin_ui
import cache_store
import log_store
import quota_store
import repo_updater
import token_store

_UPDATE_LOCK = asyncio.Lock()
SEGMENTED_PREFIX = "流式扛截断-"

UPSTREAM = os.getenv("GATEWAY_UPSTREAM", "http://127.0.0.1:8080").rstrip("/")
UPSTREAM_API_KEY = os.getenv("GATEWAY_UPSTREAM_API_KEY", "").strip()
UPSTREAM_ADMIN_PASSWORD = (
    os.getenv("GATEWAY_UPSTREAM_ADMIN_PASSWORD")
    or os.getenv("AISTUDIO_WEB_PASSWORD")
    or ""
).strip()
GRACE = float(os.getenv("GATEWAY_GRACE", "10"))
INTERVAL = float(os.getenv("GATEWAY_INTERVAL", "10"))


def _upstream_admin_token() -> str:
    return (
        os.getenv("GATEWAY_UPSTREAM_ADMIN_PASSWORD")
        or os.getenv("AISTUDIO_WEB_PASSWORD")
        or UPSTREAM_ADMIN_PASSWORD
        or ""
    ).strip()


def _upstream_headers(headers: dict[str, str]) -> dict[str, str]:
    out = dict(headers)
    out["X-Relay-Source"] = "sumo-gateway"
    if UPSTREAM_API_KEY:
        for k in list(out.keys()):
            if k.lower() in ("authorization", "x-api-key", "x-goog-api-key"):
                out.pop(k, None)
        out["Authorization"] = f"Bearer {UPSTREAM_API_KEY}"
    return out

# 强制改写思考强度：off=删除该参数（让上游用默认），low/minimal/medium/high=强制该值
FORCE_THINKING = os.getenv("GATEWAY_FORCE_THINKING", "").strip().lower()


def _rewrite_thinking(body: bytes) -> bytes:
    """按 GATEWAY_FORCE_THINKING 改写请求体里的 reasoning_effort。

    上游 aistudio-api 的「思考强度」只是默认值，客户端一旦自己传了
    reasoning_effort 就会覆盖它。要让上游配置真正生效，必须在这里动手。
    """
    if not FORCE_THINKING:
        return body
    try:
        obj = json.loads(body)
    except Exception:
        return body
    if not isinstance(obj, dict):
        return body

    keys = ("reasoning_effort", "reasoningEffort", "reasoning")
    changed = False
    for k in keys:
        if k not in obj:
            continue
        if FORCE_THINKING == "off":
            obj.pop(k, None)
        else:
            obj[k] = FORCE_THINKING
        changed = True

    if not changed:
        return body
    try:
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except Exception:
        return body


def _ensure_stream_usage(body: bytes) -> bytes:
    """流式请求补上 stream_options.include_usage=true。

    OpenAI 协议下流式响应只有显式要求才回 usage，而客户端（酒馆）基本不传，
    于是网关卡在「拿不到 token 数」这一步。用户显式写 include_usage=false
    时尊重原意，不覆盖。
    """
    try:
        obj = json.loads(body)
    except Exception:
        return body
    if not isinstance(obj, dict):
        return body
    opts = obj.get("stream_options")
    if isinstance(opts, dict) and opts.get("include_usage") is False:
        return body
    merged = dict(opts) if isinstance(opts, dict) else {}
    merged["include_usage"] = True
    obj["stream_options"] = merged
    try:
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except Exception:
        return body

def _normalize_domain_suffix(raw: str) -> str:
    val = (raw or "").strip().lower()
    if not val:
        return ".example.com"
    return val if val.startswith(".") else "." + val


# 当天放行的朋友子域名 slug（改这个文件即生效，不用重启隧道）
SLUG_FILE = Path(
    os.getenv("GATEWAY_SLUG_FILE", str(_GATEWAY_DIR / "current-slug.txt"))
)
DOMAIN_SUFFIX = _normalize_domain_suffix(
    os.getenv("GATEWAY_DOMAIN_SUFFIX", ".example.com")
)
# 管理后台子域名，不受 slug 限制
ADMIN_SLUG = os.getenv("GATEWAY_ADMIN_SLUG", "admin").lower()
GATEWAY_PORT = int(os.getenv("GATEWAY_PORT", "3001"))
# 是否允许通过临时隧道（*.trycloudflare.com）进入管理后台（无自有域名时可设为 1）
QUICK_ALLOW_ADMIN = (
    os.getenv("GATEWAY_QUICK_ALLOW_ADMIN", "").strip().lower()
    in {"1", "true", "yes", "on"}
)

# 方案 B：朋友入口走 Cloudflare 临时域名（quick tunnel），管理后台仍用固定域名
QUICK_URL_FILE = Path(
    os.getenv("GATEWAY_QUICK_URL_FILE", str(_REPO_ROOT / "cloudflared" / "current-url.txt"))
)
QUICK_LOG_FILE = Path(
    os.getenv("GATEWAY_QUICK_LOG_FILE", str(_REPO_ROOT / "cloudflared" / "quick-gw.log"))
)
CLOUDFLARED_EXE = Path(
    os.getenv("GATEWAY_CLOUDFLARED_EXE", "cloudflared")
)
QUICK_TUNNEL_TARGET = f"http://127.0.0.1:{GATEWAY_PORT}"
_QUICK_URL_RE = re.compile(
    r"https://(?!(?:api|www|update)\.trycloudflare\.com)[a-z0-9-]+\.trycloudflare\.com"
)
_QUICK_PROC: subprocess.Popen[bytes] | None = None
NAMED_LOG_FILE = Path(
    os.getenv("GATEWAY_NAMED_LOG_FILE", str(_REPO_ROOT / "cloudflared" / "named-gw.log"))
)
_NAMED_PROC: subprocess.Popen[bytes] | None = None
_ACTIVE_NAMED_PROTOCOL: str = ""
_PROBE_NONCE = secrets.token_hex(8)
_FIXED_RESERVED_HOSTS = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "instance-data",
    "instance-data.ec2.internal",
}
_FIXED_RESERVED_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain", ".home.arpa")
_FIXED_FAKE_IP_NETS = (ipaddress.ip_network("198.18.0.0/15"),)

_HOP = {
    "host", "content-length", "connection", "keep-alive", "transfer-encoding",
    "upgrade", "proxy-authenticate", "proxy-authorization", "te", "trailers",
    # httpx 已经把响应体解压了，再声称是 gzip 会让浏览器解压失败
    "content-encoding",
}

app = FastAPI(title="relay-keepalive-gateway")
_client: httpx.AsyncClient | None = None

_stats = {
    "requests": 0,
    "keepalive_nonstream": 0,
    "keepalive_stream": 0,
    "ping_sent": 0,
    "passthrough": 0,
    "cache_replay": 0,
    "cache_saved": 0,
}


_TOKEN_SWEEP_TASK: asyncio.Task[Any] | None = None


def _on_token_deleted(old_key: str) -> None:
    _TOKEN_IDX_CACHE["at"] = 0.0
    if old_key:
        quota_store.delete_key(old_key)
        _drop_key_window_hits(old_key)


def _on_token_rotated(old_key: str, new_key: str, reset_used: bool = True) -> None:
    _TOKEN_IDX_CACHE["at"] = 0.0
    if old_key and new_key:
        quota_store.migrate_key(old_key, new_key, reset_used=reset_used)
        _drop_key_window_hits(old_key, new_key)


def _on_token_renew_quota(api_key: str) -> None:
    if api_key:
        quota_store.reset(api_key)


token_store.set_lifecycle_hooks(
    on_delete=_on_token_deleted,
    on_rotate=_on_token_rotated,
    on_renew_quota=_on_token_renew_quota,
)


async def _token_expiry_sweep_loop() -> None:
    while True:
        await asyncio.sleep(30.0)
        try:
            token_store.sweep_expired()
        except Exception:
            pass
        try:
            quota_store.sweep_due_refreshes()
        except Exception:
            pass


@app.on_event("startup")
async def _startup() -> None:
    global _client, _TOKEN_SWEEP_TASK
    _client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=15.0, read=None, write=120.0, pool=15.0),
        limits=httpx.Limits(max_connections=300, max_keepalive_connections=80),
        follow_redirects=False,
    )
    loaded = cache_store.load()
    print("[gateway] cache loaded: %d entries" % loaded, flush=True)
    lloaded = log_store.load()
    print("[gateway] logs loaded: %d entries" % lloaded, flush=True)
    qloaded = quota_store.load()
    print("[gateway] quota loaded: %d keys" % qloaded, flush=True)
    quota_store.sweep_due_refreshes()
    tloaded = token_store.load()
    print("[gateway] tokens loaded: %d keys" % tloaded, flush=True)
    token_store.sweep_expired()
    topped = _ensure_admin_unlimited_quota()
    if topped:
        print("[gateway] admin quota topped up: %d user(s)" % topped, flush=True)
    if not (os.getenv("GATEWAY_ADMIN_PASSWORD") or "").strip():
        _admin_password()
    _admin_portal_token()
    if _TOKEN_SWEEP_TASK is None or _TOKEN_SWEEP_TASK.done():
        _TOKEN_SWEEP_TASK = asyncio.create_task(_token_expiry_sweep_loop())
    try:
        fd_cfg = quota_store.get_fixed_domain(include_secret=True)
        if fd_cfg.get("mode") == "cf_tunnel" and fd_cfg.get("tunnel_token") and fd_cfg.get("url"):
            asyncio.create_task(
                asyncio.to_thread(
                    _start_named_tunnel,
                    str(fd_cfg["tunnel_token"]),
                    str(fd_cfg.get("protocol") or "auto"),
                )
            )
    except Exception:
        pass
    try:
        if quota_store.get_instabox_scheduler_raw().get("enabled") and not os.getenv("PYTEST_CURRENT_TEST"):
            asyncio.create_task(
                asyncio.to_thread(_sync_instabox_scheduler_proc, restart_if_running=False)
            )
    except Exception:
        pass


@app.on_event("shutdown")
async def _shutdown() -> None:
    global _TOKEN_SWEEP_TASK
    if _TOKEN_SWEEP_TASK is not None and not _TOKEN_SWEEP_TASK.done():
        _TOKEN_SWEEP_TASK.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _TOKEN_SWEEP_TASK
    _TOKEN_SWEEP_TASK = None
    # 停机前强制落盘，别把最近 1 秒的日志丢了
    log_store.save(force=True)
    _stop_instabox_scheduler()
    _stop_quick_tunnels()
    _stop_named_tunnels()
    if _client is not None:
        await _client.aclose()


# ------------------------------------------------------------------ 工具


def _fwd_headers(request: Request) -> dict[str, str]:
    return {k: v for k, v in request.headers.items() if k.lower() not in _HOP}


def _back_headers(resp: httpx.Response) -> dict[str, str]:
    return {k: v for k, v in resp.headers.items() if k.lower() not in _HOP}


def _target(path: str, request: Request) -> str:
    url = f"{UPSTREAM}/{path}"
    if request.url.query:
        url += "?" + request.url.query
    return url


def _api_key(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _model_of(body: bytes) -> str:
    if not body:
        return ""
    try:
        obj = json.loads(body)
        if isinstance(obj, dict):
            return str(obj.get("model") or "")
    except Exception:
        pass
    return ""


def _request_model(normalized: str, body: bytes) -> str:
    """从请求体（OpenAI/Anthropic/Responses）或 Gemini 原生路径提取模型名。"""
    m = _model_of(body)
    if m:
        return m
    match = re.search(r"(?:^|/)v1beta/models/([^/:?#]+)", normalized, flags=re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return ""


def _is_public(request: Request) -> bool:
    """经过 Cloudflare 的请求一定带 CF-Connecting-IP / CF-Ray。"""
    h = request.headers
    return bool(h.get("cf-connecting-ip") or h.get("cf-ray"))


def _host_of(request: Request) -> str:
    raw = (request.headers.get("host") or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(f"//{raw}")
        if parsed.hostname:
            return parsed.hostname.lower()
    except Exception:
        pass
    return raw.split(":")[0].strip().lower()


def _slug_of(host: str) -> str:
    """从 <slug>.example.com 里取出 slug；不是本域名返回空串。"""
    if host.endswith(DOMAIN_SUFFIX):
        return host[: -len(DOMAIN_SUFFIX)]
    return ""


def _allowed_slug() -> str:
    """读取当天放行的 slug；文件不存在或为空表示不限制。"""
    try:
        return SLUG_FILE.read_text(encoding="utf-8").strip().lower()
    except Exception:
        return ""


def _read_quick_url() -> str:
    """读取当前临时隧道地址；不是 https://*.trycloudflare.com 一律当没有。"""
    try:
        raw = QUICK_URL_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""
    url = raw.rstrip("/")
    if not url.startswith("https://"):
        return ""
    if not _QUICK_URL_RE.fullmatch(url):
        return ""
    return url


def _quick_host() -> str:
    """当前临时隧道的 hostname（小写）；文件里没有有效地址时返回空串。"""
    url = _read_quick_url()
    return url[len("https://"):].lower() if url else ""


def _quick_guard(
    host: str, method: str, normalized: str, request: Request | None = None
) -> JSONResponse | None:
    """临时域名隔离：只认当前那一个，默认只放行 /v1/*。

    旧的 quick tunnel 地址在换新后立即 404，避免朋友继续用废链接，
    也避免有人拿它访问管理后台路径（除非已通过私密入口完成登录或开启 GATEWAY_QUICK_ALLOW_ADMIN=1）。
    """
    if not host.endswith(".trycloudflare.com"):
        return None
    current = _quick_host()
    if current and host != current:
        return _slug_reject("该临时地址已失效，请向管理员获取最新地址。")
    if QUICK_ALLOW_ADMIN or (request is not None and _admin_cookie_ok(request)):
        return None
    if normalized.startswith("portal-"):
        return None
    if method != "OPTIONS" and not normalized.startswith("v1/") and normalized not in ("my", "__gateway/my-quota", "__gateway/ping"):
        return _slug_reject("该地址只提供 /v1 API 服务。")
    return None


_CN_ERROR_HINTS = [
    (
        "expired sessions",
        "上游账号登录态全部失效；解决方案：请让管理员在「本地反代 → 账号池与 Cookie」重新导入 Cookie 或使用 Edge 扩展同步",
    ),
    (
        "please import fresh cookies",
        "上游账号登录态全部失效；解决方案：请让管理员在「本地反代 → 账号池与 Cookie」重新导入 Cookie 或使用 Edge 扩展同步",
    ),
    (
        "session expired",
        "上游账号登录态全部失效；解决方案：请让管理员在「本地反代 → 账号池与 Cookie」重新导入 Cookie 或使用 Edge 扩展同步",
    ),
    (
        "no available account",
        "上游可用账号当前全部处于冷却或限额中；解决方案：请稍候重试、切换其他模型或等待每日 16:00 配额重置",
    ),
    (
        "all accounts",
        "上游可用账号当前全部处于冷却或限额中；解决方案：请稍候重试、切换其他模型或等待每日 16:00 配额重置",
    ),
    (
        "cooldown",
        "上游可用账号当前全部处于冷却或限额中；解决方案：请稍候重试、切换其他模型或等待每日 16:00 配额重置",
    ),
    (
        "proxyerror",
        "网络代理连接异常；解决方案：请检查本机代理端口是否开启、代理节点是否可用及分流规则",
    ),
    (
        "tunnel connection failed",
        "网络代理连接异常；解决方案：请检查本机代理端口是否开启、代理节点是否可用及分流规则",
    ),
    (
        "socks",
        "网络代理连接异常；解决方案：请检查本机代理端口是否开启、代理节点是否可用及分流规则",
    ),
    (
        "connecterror",
        "无法连接本地反代或独立上游；解决方案：请检查上游服务是否已启动、端口与 GATEWAY_UPSTREAM 地址是否一致",
    ),
    (
        "all connection attempts failed",
        "无法连接本地反代或独立上游；解决方案：请检查上游服务是否已启动、端口与 GATEWAY_UPSTREAM 地址是否一致",
    ),
    (
        "connection refused",
        "无法连接本地反代或独立上游；解决方案：请检查上游服务是否已启动、端口与 GATEWAY_UPSTREAM 地址是否一致",
    ),
    (
        "10061",
        "无法连接本地反代或独立上游；解决方案：请检查上游服务是否已启动、端口与 GATEWAY_UPSTREAM 地址是否一致",
    ),
    (
        "name or service not known",
        "无法连接本地反代或独立上游；解决方案：请检查上游服务是否已启动、端口与 GATEWAY_UPSTREAM 地址是否一致",
    ),
    (
        "nodename nor servname",
        "无法连接本地反代或独立上游；解决方案：请检查上游服务是否已启动、端口与 GATEWAY_UPSTREAM 地址是否一致",
    ),
    (
        "ssl",
        "TLS/HTTP 连接异常或中途断开；解决方案：请检查代理稳定性或开启流式「流式扛截断-」重试",
    ),
    (
        "tls",
        "TLS/HTTP 连接异常或中途断开；解决方案：请检查代理稳定性或开启流式「流式扛截断-」重试",
    ),
    (
        "handshake",
        "TLS/HTTP 连接异常或中途断开；解决方案：请检查代理稳定性或开启流式「流式扛截断-」重试",
    ),
    (
        "remoteprotocolerror",
        "TLS/HTTP 连接异常或中途断开；解决方案：请检查代理稳定性或开启流式「流式扛截断-」重试",
    ),
    (
        "readtimeout",
        "请求等待上游超时；解决方案：建议开启流式传输并改用「流式扛截断-」模型保活，或检查代理/独立上游连通性",
    ),
    (
        "connecttimeout",
        "请求等待上游超时；解决方案：建议开启流式传输并改用「流式扛截断-」模型保活，或检查代理/独立上游连通性",
    ),
    (
        "deadline",
        "请求等待上游超时；解决方案：建议开启流式传输并改用「流式扛截断-」模型保活，或检查代理/独立上游连通性",
    ),
    (
        "timed out",
        "请求等待上游超时；解决方案：建议开启流式传输并改用「流式扛截断-」模型保活，或检查代理/独立上游连通性",
    ),
    (
        "timeout",
        "请求等待上游超时；解决方案：建议开启流式传输并改用「流式扛截断-」模型保活，或检查代理/独立上游连通性",
    ),
    (
        "high demand",
        "上游模型当前高负载繁忙；解决方案：请稍等数秒重试，或临时切换其他可用模型",
    ),
    (
        "overload",
        "上游服务过载（当前高负载繁忙）；解决方案：请稍等数秒重试，或临时切换其他可用模型",
    ),
    (
        "rate limit",
        "触发上游限流（频率/并发限制）；解决方案：请降低请求并发与频率，稍后再试或切换其他模型",
    ),
    (
        "too many requests",
        "触发上游限流（频率/并发限制）；解决方案：请降低请求并发与频率，稍后再试或切换其他模型",
    ),
    (
        "resource_exhausted",
        "触发上游限流（频率/并发限制）；解决方案：请降低请求并发与频率，稍后再试或切换其他模型",
    ),
    (
        "quota",
        "上游账号当日额度不足；解决方案：请切换其他模型、补充号池账号或等待每日 16:00 配额刷新",
    ),
    (
        "unavailable",
        "上游服务暂时不可用；解决方案：请稍后重试或切换其他模型",
    ),
    (
        "prohibited_content",
        "触发上游内容安全策略拦截；解决方案：请调整对话预设、破甲词或改写高敏感表达后重试",
    ),
    (
        "safety",
        "触发上游内容安全策略拦截；解决方案：请调整对话预设、破甲词或改写高敏感表达后重试",
    ),
    (
        "blocklist",
        "触发上游内容安全策略拦截；解决方案：请调整对话预设、破甲词或改写高敏感表达后重试",
    ),
    (
        "model turn",
        "请求消息角色顺序错误（预设末尾不能是 model 轮次）；解决方案：请检查客户端预设或对话末尾是否为 user 轮次，关闭末尾预填充后重试",
    ),
    (
        "only works in thinking mode",
        "思考模式参数与当前模型不兼容；解决方案：请在管理台把该模型思考强度调为低/中/高（勿设为 0）后重试",
    ),
    (
        "thinking_budget",
        "思考模式参数与当前模型不兼容；解决方案：请在管理台把该模型思考强度调为低/中/高（勿设为 0）后重试",
    ),
    (
        "location is not supported",
        "当前出口 IP 地区不受 Google 支持；解决方案：请将代理节点切换至美国、日本或新加坡等支持地区",
    ),
    (
        "region not supported",
        "当前出口 IP 地区不受 Google 支持；解决方案：请将代理节点切换至美国、日本或新加坡等支持地区",
    ),
    (
        "131072",
        "输入上下文或生成长度超出模型上限；解决方案：请精简历史消息、关闭部分世界书或调低 max_tokens",
    ),
    (
        "context length",
        "输入上下文或生成长度超出模型上限；解决方案：请精简历史消息、关闭部分世界书或调低 max_tokens",
    ),
    (
        "too long",
        "输入上下文或生成长度超出模型上限；解决方案：请精简历史消息、关闭部分世界书或调低 max_tokens",
    ),
    (
        "max_tokens",
        "输入上下文或生成长度超出模型上限；解决方案：请精简历史消息、关闭部分世界书或调低 max_tokens",
    ),
    (
        "waa",
        "本地 WAA 签名服务异常；解决方案：请重启本地反代服务或检查 waa-signer 运行状态",
    ),
    (
        "botguard",
        "本地 WAA 签名服务异常；解决方案：请重启本地反代服务或检查 waa-signer 运行状态",
    ),
    (
        "unauthorized",
        "上游认证密钥或登录凭据无效；解决方案：请核对 GATEWAY_UPSTREAM_API_KEY、独立上游 Key 与 Cookie 状态",
    ),
    (
        "unauthenticated",
        "上游认证密钥或登录凭据无效；解决方案：请核对 GATEWAY_UPSTREAM_API_KEY、独立上游 Key 与 Cookie 状态",
    ),
    (
        "invalid api key",
        "上游认证密钥或登录凭据无效；解决方案：请核对 GATEWAY_UPSTREAM_API_KEY、独立上游 Key 与 Cookie 状态",
    ),
    (
        "invalid token",
        "API 密钥无效或已被禁用；解决方案：请向管理员确认密钥状态或重新获取有效 sk- 密钥",
    ),
    (
        "permission",
        "当前账号等级无权调用该模型；解决方案：请切换有权限的模型，或联系管理员补充 Pro/Ultra 账号",
    ),
    (
        "invalid argument",
        "请求参数格式无效；解决方案：请检查客户端模型名称、参数范围或预填充格式",
    ),
    (
        "not found",
        "请求的模型或接口路径不存在；解决方案：请重新拉取模型列表并确认 Base URL 末尾是否正确填写 /v1",
    ),
    (
        "internal",
        "上游内部异常；解决方案：请稍后重试或更换其他模型",
    ),
]

_HTML_TAG_RE = re.compile(r"<!doctype\s+html|<html\b|<head\b|<body\b|<title\b", re.IGNORECASE)
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_STRIP_RE = re.compile(r"<[^>]+>")


def _match_cn_error_hint(text: str) -> str | None:
    low = (text or "").lower()
    for kw, hint in _CN_ERROR_HINTS:
        if kw in low:
            return hint
    return None


def _describe_gateway_exception(exc: Exception) -> str:
    """把网关连上游时抛出的 httpx / 网络 / 超时 / 协议异常翻译为中文原因与解决方案。"""
    exc_name = type(exc).__name__
    exc_str = str(exc).strip()
    raw_detail = f"{exc_name}: {exc_str}" if exc_str else exc_name
    low = raw_detail.lower()

    cn: str | None = None
    if isinstance(exc, httpx.ProxyError) or any(
        k in low for k in ("proxyerror", "tunnel connection failed", "socks")
    ):
        cn = "网络代理连接异常；解决方案：请检查本机代理端口是否开启、代理节点是否可用及分流规则"
    elif isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError)):
        cn = "请求等待上游超时；解决方案：建议开启流式传输并改用「流式扛截断-」模型保活，或检查代理/独立上游连通性"
    elif any(k in low for k in ("ssl", "tls", "handshake")):
        cn = "TLS/HTTP 连接异常或中途断开；解决方案：请检查代理稳定性或开启流式「流式扛截断-」重试"
    elif isinstance(exc, (httpx.ConnectError, ConnectionRefusedError, socket.gaierror)):
        cn = "无法连接本地反代或独立上游；解决方案：请检查上游服务是否已启动、端口与 GATEWAY_UPSTREAM 地址是否一致"
    elif isinstance(exc, (httpx.RemoteProtocolError, httpx.ProtocolError, ConnectionResetError, BrokenPipeError)):
        cn = "TLS/HTTP 连接异常或中途断开；解决方案：请检查代理稳定性或开启流式「流式扛截断-」重试"
    else:
        cn = _match_cn_error_hint(raw_detail)

    if cn is None:
        cn = "无法连接上游服务或连接异常中断；解决方案：请检查本地反代/独立上游运行状态及网络代理连通性后重试"
    return f"{cn}（原始信息：{raw_detail[:220]}）"


def _localize_non_json_error(raw: bytes, status: int) -> tuple[str, str] | None:
    """清洗非 JSON / HTML 上游错误页并翻译成 (err_type, 中文原因 + 解决方案)。"""
    text = raw.decode("utf-8", "ignore").strip()
    if not text and status < 400:
        return None
    is_html = bool(_HTML_TAG_RE.search(text))
    low_full = text.lower()
    has_known_status = status in (401, 403, 404, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526)
    if not is_html and not has_known_status and not _match_cn_error_hint(text):
        return None

    summary = ""
    if is_html:
        m = _HTML_TITLE_RE.search(text)
        if m:
            summary = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
        if not summary:
            cleaned = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
            cleaned = _HTML_STRIP_RE.sub(" ", cleaned)
            summary = re.sub(r"\s+", " ", html.unescape(cleaned)).strip()
    else:
        summary = re.sub(r"\s+", " ", text).strip()

    low = f"{summary.lower()} {low_full[:400]}"
    cn: str | None = None
    if (
        status == 403
        and ("cloudflare" in low or "just a moment" in low or "attention required" in low or "access denied" in low or is_html)
    ):
        cn = "请求被 Cloudflare 或上游防火墙拦截（HTTP 403）；解决方案：请切换代理节点、降低请求频率或检查上游访问策略"
    elif status == 502 or "502 bad gateway" in low or "bad gateway" in low:
        cn = "上游网关返回 502 Bad Gateway（上游服务未就绪或连接异常）；解决方案：请检查本地反代/独立上游是否正常运行，或稍后重试"
    elif status in (504, 524) or "504 gateway" in low or "gateway time-out" in low or "gateway timeout" in low or "a timeout occurred" in low:
        cn = f"上游或隧道等待响应超时（HTTP {status if status >= 400 else 504}）；解决方案：建议开启流式传输并改用「流式扛截断-」模型保活，或检查代理与隧道连通性"
    elif status == 503 or "503 service" in low:
        cn = "上游服务暂时不可用（HTTP 503）；解决方案：请稍候重试，或检查本地反代与账号池状态"
    elif 520 <= status <= 526 or ("cloudflare" in low and status >= 500):
        cn = f"Cloudflare 与源站连接异常（HTTP {status}）；解决方案：请检查本地网关、反代进程及隧道状态后重试"
    elif status == 429:
        cn = "触发上游限流（频率/并发限制）；解决方案：请降低请求并发与频率，稍后再试或切换其他模型"
    elif status == 401:
        cn = "上游认证密钥或登录凭据无效；解决方案：请核对 GATEWAY_UPSTREAM_API_KEY、独立上游 Key 与 Cookie 状态"
    elif status == 404:
        cn = "请求的模型或接口路径不存在；解决方案：请重新拉取模型列表并确认 Base URL 末尾是否正确填写 /v1"
    else:
        cn = _match_cn_error_hint(summary or text[:400])
        if cn is None:
            cn = (
                f"上游返回非预期错误响应（HTTP {status}）；解决方案：请检查上游服务地址（GATEWAY_UPSTREAM）与代理状态后稍后重试"
                if status >= 500
                else f"请求被上游拒绝（HTTP {status}）；解决方案：请检查模型名称、密钥权限与请求参数后重试"
            )

    if status == 429:
        err_type = "rate_limit_error"
    elif status == 401:
        err_type = "authentication_error"
    elif status == 403:
        err_type = "permission_error"
    else:
        err_type = "upstream_error"

    tail = f"（原始信息：{summary[:220]}）" if summary else ""
    return err_type, f"{cn}{tail}"


def _localize_error(raw: bytes, status: int) -> bytes | None:
    """把上游英文错误转成中文，同时把 type/code 对齐 aistudio-api。"""
    obj: Any = None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        obj = None

    if not isinstance(obj, dict) or not isinstance(obj.get("error"), dict):
        non_json = _localize_non_json_error(raw, status)
        if non_json is None:
            return None
        err_type, msg = non_json
        return json.dumps(
            {"error": {"message": msg, "type": err_type, "code": status}},
            ensure_ascii=False,
        ).encode("utf-8")

    err = obj["error"]
    raw_msg = str(err.get("message") or "")
    if "（原始信息：" in raw_msg:
        # 已中文化过：原样保留，避免二次翻译把真实原因抹成通用文案
        err["message"] = raw_msg
    else:
        cn = _match_cn_error_hint(raw_msg)
        if cn is None:
            cn = (
                "上游返回错误；解决方案：请稍后重试或切换其他模型"
                if status >= 500
                else "请求失败或参数不被上游接受；解决方案：请检查模型名称、参数范围与密钥权限后重试"
            )
        tail = f"（原始信息：{raw_msg[:220]}）" if raw_msg else ""
        err["message"] = f"{cn}{tail}"

    existing = str(err.get("type") or "").strip()
    if status == 429:
        err["type"] = "rate_limit_error"
    elif status == 401:
        err["type"] = "authentication_error"
    elif status == 403:
        err["type"] = "permission_error"
    elif existing:
        # 429/401/403 之外：上游自己给了有效 type 就保留，别硬改成 api_error
        err["type"] = existing
    elif status >= 500:
        err["type"] = "api_error"
    else:
        err["type"] = "invalid_request_error"
    err["code"] = status

    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _parse_upstream_error(raw: bytes, fallback_status: int) -> tuple[int, str, str]:
    """把上游错误体对齐成 (code, type, message)。

    真实 HTTP 状态码优先（503/429/400/500 原样还原），其次才用错误体里的 code；
    都没有才退到 502。消息优先用 _localize_error 的中文化结果。
    """
    parsed = cache_store.extract_error(raw)
    if fallback_status >= 400:
        code = fallback_status
    elif parsed:
        code = parsed[0]
    else:
        code = 502

    err_type = parsed[1] if parsed else "upstream_error"
    message = parsed[2] if parsed else ""

    localized = _localize_error(raw, code)
    if localized:
        try:
            obj = json.loads(localized.decode("utf-8"))
            err = obj.get("error") if isinstance(obj, dict) else None
            if isinstance(err, dict):
                message = str(err.get("message") or message)
                err_type = str(err.get("type") or err_type)
        except Exception:
            pass

    if not message:
        plain = raw.decode("utf-8", "ignore").strip()[:220]
        if plain:
            message = f"上游返回异常（HTTP {code}）；解决方案：请检查上游服务状态后稍后重试（原始信息：{plain}）"
        else:
            message = f"上游返回空错误响应（HTTP {code}）；解决方案：请检查上游服务状态后稍后重试"
    return code, err_type, message


def _oa_error(
    status: int,
    message: str,
    err_type: str = "invalid_request_error",
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    """与 aistudio-api 的 OpenAI 兼容错误格式完全一致。

    aistudio-api 的格式：{"error": {"message": ..., "type": ..., "code": <HTTP 状态码数字>}}
    其中 type 取值：authentication_error / permission_error / rate_limit_error /
                   invalid_request_error / api_error
    """
    return JSONResponse(
        content={"error": {"message": message, "type": err_type, "code": status}},
        status_code=status,
        headers=dict(extra_headers or {}),
    )


def _slug_reject(message: str) -> JSONResponse:
    return _oa_error(404, message, "invalid_request_error")


def _error_fields(status: int, body: bytes) -> tuple[str, str]:
    """从上游响应体里取 (error_type, error_message)，日志与前端共用一套口径。"""
    if status < 400:
        return "", ""
    _, err_type, message = _parse_upstream_error(body, status)
    return err_type, message[:300]


def _stream_outcome(raw: bytes) -> dict[str, Any]:
    """流结束后的统一判定：内嵌 error / 空流 / 正常，顺带解析正文与 usage。

    「纯工具调用」正文本来就是空的，用 has_tool_calls 区分，避免误判为空流。
    """
    try:
        text, finish, usage = cache_store.extract_reply(raw)
        error = cache_store.extract_error(raw)
        tools = cache_store.has_tool_calls(raw)
    except Exception:
        text, finish, usage, error, tools = "", None, None, None, False

    if error:
        code, err_type, message = error
        return {
            "kind": "error", "status": code, "type": err_type, "msg": message,
            "text": text, "finish": finish, "usage": usage,
        }
    if not text and not tools:
        return {
            "kind": "empty", "status": 502, "type": "empty_response",
            "msg": "上游返回了空回复（0 输出且无正文），请重试",
            "text": text, "finish": finish, "usage": usage,
        }
    return {
        "kind": "ok", "status": 200, "type": "", "msg": "",
        "text": text, "finish": finish, "usage": usage,
    }


def _opt_ts(raw: str | None) -> float | None:
    """周期参数（Unix 秒）：空值/非法值一律当「未传」，由 log_store 退化为不限。"""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _cache_replay_response(model: str, item: dict[str, Any]) -> JSONResponse:
    payload = {
        "id": "chatcmpl-cache",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": item.get("text") or ""},
                "finish_reason": item.get("finish_reason") or "stop",
            }
        ],
        "usage": item.get("usage") or {},
    }
    return JSONResponse(
        content=payload,
        headers={
            "X-Gateway-Cache": "replay",
            "X-Gateway-Cache-Key": item.get("key_id") or "",
        },
    )


# ------------------------------------------------------------------ 虚拟缓存模型

# 请求 <模型>-缓存 时，直接返回该 key 下 <模型> 的最新缓存，不打上游
CACHE_SUFFIXES = ("-缓存", "-cache")


def _cache_base_model(model: str) -> str | None:
    """若 model 是缓存回放变体，返回去掉后缀的真实模型名；否则 None。"""
    if not model:
        return None
    low = model.lower()
    for suf in CACHE_SUFFIXES:
        if low.endswith(suf.lower()):
            base = model[: len(model) - len(suf)].strip()
            return base or None
    return None


def _cache_model_name(model: str) -> str:
    """缓存统一按基础模型归槽：流式扛截断- / 抗截断- 前缀都剥掉，避免槽碎片化。"""
    name = model or ""
    changed = True
    while changed:
        changed = False
        for prefix in (SEGMENTED_PREFIX, "抗截断-"):
            if name.startswith(prefix):
                name = name[len(prefix):]
                changed = True
    return name


def _cache_miss_error(base_model: str, model: str) -> JSONResponse:
    msg = (
        f"该 key 下模型「{base_model}」还没有缓存内容。"
        f"请先正常调用一次 {base_model}（不带后缀），成功后再请求 {model}。"
    )
    return _oa_error(404, msg, "invalid_request_error", {"X-Gateway-Cache": "miss"})


async def _serve_cached_model(
    api_key: str, base_model: str, requested_model: str, wants_stream: bool
) -> Response:
    """把缓存正文按 OpenAI 协议回给下游，支持流式与非流式。"""
    item = cache_store.peek(api_key, _cache_model_name(base_model))
    if not item:
        return _cache_miss_error(base_model, requested_model)

    text = item.get("text") or ""
    finish = item.get("finish_reason") or "stop"
    usage = item.get("usage") or {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    _stats["cache_replay"] += 1

    common_headers = {
        "X-Gateway-Cache": "replay",
        "X-Gateway-Cache-Key": item.get("key_id") or "",
        # header 只能是 latin-1，模型名含中文必须 URL 编码
        "X-Gateway-Cache-From": quote(base_model, safe=""),
    }

    if not wants_stream:
        payload = {
            "id": "chatcmpl-cache",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": requested_model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": finish,
                }
            ],
            "usage": usage,
        }
        return JSONResponse(content=payload, headers=common_headers)

    async def gen():
        first = {
            "id": "chatcmpl-cache",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": requested_model,
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
        }
        yield ("data: " + json.dumps(first, ensure_ascii=False) + "\n\n").encode("utf-8")
        last = {
            "id": "chatcmpl-cache",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": requested_model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
        }
        yield ("data: " + json.dumps(last, ensure_ascii=False) + "\n\n").encode("utf-8")
        if usage:
            tail = {
                "id": "chatcmpl-cache",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": requested_model,
                "choices": [],
                "usage": usage,
            }
            yield ("data: " + json.dumps(tail, ensure_ascii=False) + "\n\n").encode("utf-8")
        yield b"data: [DONE]\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={**common_headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ------------------------------------------------------------------ 模型列表（追加缓存变体）

_MODELS_CACHE: dict[str, Any] = {"at": 0.0, "ids": []}
_MODELS_TTL = 60.0


@app.get("/v1/models")
async def list_models(request: Request) -> Response:
    """透传上游模型列表，并追加每个模型的 <model>-缓存 回放变体。"""
    assert _client is not None

    # 与 proxy 一致的 slug 校验（这个路由独立注册，不走 proxy）
    _host = _host_of(request)
    _slug = _slug_of(_host)
    if _slug and _slug != ADMIN_SLUG:
        _allowed = _allowed_slug()
        if _allowed and _slug != _allowed:
            return _slug_reject("该地址已失效，请向管理员获取最新地址。")
    _quick = _quick_guard(_host, request.method, "v1/models", request)
    if _quick is not None:
        return _quick

    _key = _api_key(request)
    _tok = token_store.verify(_key)
    if not _tok:
        return _oa_error(401, "无效或已禁用的 API 密钥", "authentication_error")

    url = _target("v1/models", request)
    headers = _upstream_headers(_fwd_headers(request))
    try:
        resp = await _client.request("GET", url, headers=headers)
    except Exception as exc:  # noqa: BLE001
        return _oa_error(502, _describe_gateway_exception(exc), "api_error")

    if resp.status_code != 200:
        out_body = resp.content
        out_headers = _back_headers(resp)
        localized = _localize_error(out_body, resp.status_code)
        if localized is not None:
            out_body = localized
            out_headers["content-type"] = "application/json; charset=utf-8"
            out_headers["content-length"] = str(len(out_body))
        return Response(
            content=out_body,
            status_code=resp.status_code,
            headers=out_headers,
        )

    try:
        data = json.loads(resp.content.decode("utf-8"))
    except Exception:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=_back_headers(resp),
        )

    items = data.get("data")
    if not isinstance(items, list):
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=_back_headers(resp),
        )

    # 记录全量上游真实模型名（供后台配额/模型开关页使用），再按当前 Key 白名单筛选输出
    real_ids = [str(m.get("id")) for m in items if isinstance(m, dict) and m.get("id")]
    _MODELS_CACHE["at"] = time.time()
    _MODELS_CACHE["ids"] = real_ids

    if token_store.normalize_model_mode(_tok.get("model_mode")) == "whitelist":
        items = [
            m
            for m in items
            if isinstance(m, dict)
            and m.get("id")
            and token_store.is_model_allowed(_tok, str(m.get("id")))
        ]

    existing = {str(m.get("id")) for m in items if isinstance(m, dict) and m.get("id")}
    extra = []
    for m in items:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if not mid or str(mid).endswith(CACHE_SUFFIXES):
            continue
        # 抗截断- / 流式扛截断- 只是同一真实模型的另一种传输方式，缓存统一走基础模型
        if str(mid).startswith(("抗截断-", SEGMENTED_PREFIX)):
            continue
        alias = f"{mid}-缓存"
        if alias in existing:
            continue
        existing.add(alias)
        extra.append(
            {
                "id": alias,
                "object": "model",
                "created": m.get("created") or 0,
                "owned_by": m.get("owned_by") or "gateway-cache",
                "permission": [],
                "root": mid,
                "parent": mid,
            }
        )

    if "查询额度" not in existing:
        existing.add("查询额度")
        extra.append(
            {
                "id": "查询额度",
                "object": "model",
                "created": 0,
                "owned_by": "egg-relay",
                "permission": [],
                "root": "查询额度",
                "parent": None,
            }
        )

    aliases = quota_store.resolve_model_aliases(_key)
    combined = items + extra
    if aliases:
        mapped_list: list[dict[str, Any]] = []
        seen_out: set[str] = set()
        for m in combined:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "")
            disp = quota_store.apply_model_alias(mid, aliases)
            if disp in seen_out:
                continue
            seen_out.add(disp)
            if disp != mid:
                nm = dict(m)
                nm["id"] = disp
                if nm.get("root"):
                    nm["root"] = quota_store.apply_model_alias(str(nm["root"]), aliases)
                if nm.get("parent"):
                    nm["parent"] = quota_store.apply_model_alias(str(nm["parent"]), aliases)
                mapped_list.append(nm)
            else:
                mapped_list.append(m)
        combined = mapped_list

    data["data"] = combined
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    out_headers = _back_headers(resp)
    out_headers.pop("content-length", None)
    out_headers["content-length"] = str(len(body))
    out_headers["X-Gateway-Cache-Models"] = str(len(extra))
    return Response(content=body, status_code=200, headers=out_headers)


# ------------------------------------------------------------------ 单密码登录页

LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录设置页面</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f5f6f8;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:#1a1a1a}
.card{width:100%;max-width:400px;padding:44px 36px;background:#fff;border-radius:18px;
box-shadow:0 8px 32px rgba(0,0,0,.07)}
h1{font-size:26px;font-weight:600;text-align:center;margin-bottom:6px}
.sub{font-size:13px;color:#909399;text-align:center;margin-bottom:30px}
.field{position:relative;margin-bottom:16px}
input{width:100%;height:48px;padding:0 46px 0 16px;font-size:15px;border:1px solid #dcdfe6;
border-radius:11px;outline:none;transition:border-color .2s,box-shadow .2s;background:#fff}
input:focus{border-color:#3b82f6;box-shadow:0 0 0 3px rgba(59,130,246,.12)}
.toggle{position:absolute;right:14px;top:50%;transform:translateY(-50%);border:none;
background:none;cursor:pointer;font-size:15px;color:#909399;padding:4px}
button.submit{width:100%;height:48px;font-size:15px;font-weight:500;color:#fff;background:#3b82f6;
border:none;border-radius:11px;cursor:pointer;transition:background .2s}
button.submit:hover{background:#2563eb}
button.submit:disabled{background:#93c5fd;cursor:not-allowed}
.msg{margin-top:14px;font-size:13px;text-align:center;min-height:18px}
.msg.err{color:#ef4444}
.msg.ok{color:#10b981}
.foot{margin-top:26px;font-size:12px;color:#b0b3b8;text-align:center}
@media (prefers-color-scheme:dark){
body{background:#141414;color:#e5e5e5}
.card{background:#1e1e1e;box-shadow:0 8px 32px rgba(0,0,0,.45)}
input{background:#262626;border-color:#3a3a3a;color:#e5e5e5}
.sub,.toggle,.foot{color:#8b8f96}
}
</style>
</head>
<body>
<div class="card">
  <h1>登录控制台</h1>
  <p class="sub">请输入管理员密码以进入 Egg Relay</p>
  <form id="f">
    <div class="field">
      <input id="pw" type="password" placeholder="请输入您的管理员密码"
             autocomplete="current-password" autofocus>
      <button class="toggle" type="button" id="tg" title="显示/隐藏密码">&#128065;</button>
    </div>
    <button class="submit" type="submit" id="sb">立即登录</button>
    <div class="msg" id="msg"></div>
  </form>
  <div class="foot">独立中转网关 · 无需 New API</div>
</div>
<script>
var f=document.getElementById('f'),pw=document.getElementById('pw'),
    sb=document.getElementById('sb'),msg=document.getElementById('msg'),
    tg=document.getElementById('tg');
tg.onclick=function(){pw.type=pw.type==='password'?'text':'password';};
f.onsubmit=async function(e){
  e.preventDefault();
  msg.textContent='';msg.className='msg';
  if(!pw.value){msg.textContent='请输入密码';msg.className='msg err';return;}
  sb.disabled=true;sb.textContent='登录中...';
  try{
    var pm=location.pathname.match(/^\\/portal-([A-Za-z0-9_-]+)/);
    var r=await fetch('/__gateway/login',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({password:pw.value,portal:pm?pm[1]:''})});
    var j=await r.json().catch(function(){return {};});
    if(r.ok&&j.success){
      msg.textContent='登录成功，正在进入...';msg.className='msg ok';
      location.replace('/admin');
    }else{
      var em=j.message||(j.error&&j.error.message)||'';
      if(!em){
        if(r.status===502||r.status===503){em='网关服务暂时不可用（HTTP '+r.status+'）；解决方案：请检查终端网关服务是否运行后刷新重试';}
        else if(r.status===504||r.status===524){em='网关响应超时（HTTP '+r.status+'）；解决方案：请检查代理或隧道连通性后重试';}
        else{em='密码错误或请求被拒绝（HTTP '+r.status+'）；解决方案：请核对管理员密码后重试';}
      }
      msg.textContent=em;msg.className='msg err';
      sb.disabled=false;sb.textContent='立即登录';
    }
  }catch(err){
    var raw=(err&&err.message)?String(err.message):String(err||'');
    msg.textContent='无法连接网关服务（网关可能未启动或网络已断开）；解决方案：请检查终端服务是否运行后刷新页面重试'+(raw?'（原始信息：'+raw+'）':'');
    msg.className='msg err';
    sb.disabled=false;sb.textContent='立即登录';
  }
};
</script>
</body>
</html>"""


def _is_literal_ip(host: str) -> bool:
    clean = (host or "").strip().strip("[]")
    if not clean:
        return False
    try:
        ipaddress.ip_address(clean)
        return True
    except ValueError:
        return False


def _is_admin_entry(request: Request, *, check_cookie: bool = True) -> bool:
    host = _host_of(request)
    if host.endswith(".trycloudflare.com"):
        current = _quick_host()
        if current and host != current:
            return False
        if QUICK_ALLOW_ADMIN:
            return True
        return check_cookie and _admin_cookie_ok(request)
    slug = _slug_of(host)
    if slug and slug != ADMIN_SLUG:
        return False
    if not _is_public(request):
        if host in ("127.0.0.1", "localhost", "::1") or _is_literal_ip(host):
            return True
        if host:
            return True
    if slug == ADMIN_SLUG or host == DOMAIN_SUFFIX.lstrip("."):
        return True
    # 未配置自定义多子域名规则（DOMAIN_SUFFIX 为默认 .example.com）时，
    # 允许 InstaBox 等沙盒平台分配的非 IP 预览域名进入管理登录页（仍强制密码登录）
    if (
        DOMAIN_SUFFIX == ".example.com"
        and host
        and host not in ("127.0.0.1", "localhost", "::1")
        and not _is_literal_ip(host)
        and not host.endswith(".example.com")
    ):
        return True
    # 已通过 /portal-<令牌> 获发签名 Cookie 的管理员，允许在预览域名等非朋友入口继续操作 /admin 与 /upstream/*
    if (
        check_cookie
        and not (_is_public(request) and _is_literal_ip(host))
        and _admin_cookie_ok(request)
    ):
        return True
    return False


def _is_portal_login_allowed(request: Request) -> bool:
    host = _host_of(request)
    if host.endswith(".trycloudflare.com"):
        current = _quick_host()
        return not current or host == current
    slug = _slug_of(host)
    if slug and slug != ADMIN_SLUG:
        return False
    return bool(host)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    return Response(status_code=204, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/login")
async def custom_login_page(request: Request) -> Response:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    return HTMLResponse(LOGIN_HTML, headers={"Cache-Control": "no-store"})


@app.get("/portal-{portal_token}")
@app.get("/portal-{portal_token}/login")
async def portal_login_page(request: Request, portal_token: str) -> Response:
    if not _is_portal_login_allowed(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    expected = _admin_portal_token()
    if not portal_token or not hmac.compare_digest(portal_token.strip(), expected):
        return JSONResponse({"error": "not found"}, status_code=404)
    if _admin_cookie_ok(request):
        return RedirectResponse(url="/admin", status_code=302)
    return HTMLResponse(LOGIN_HTML, headers={"Cache-Control": "no-store"})


_LOGIN_FAILS: dict[str, list[float]] = {}
_LOGIN_MAX_FAILS = 5
_LOGIN_WINDOW = 300.0


_LOCAL_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)
_TRUSTED_PROXY_NETS: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
for _raw_cidr in (os.getenv("GATEWAY_TRUSTED_PROXIES") or "").split(","):
    _item = _raw_cidr.strip()
    if not _item:
        continue
    try:
        _TRUSTED_PROXY_NETS.append(ipaddress.ip_network(_item, strict=False))
    except ValueError:
        pass


def _write_private_text(path: Path, content: str) -> None:
    """以尽可能收敛的权限（POSIX 0o600）原子写入敏感文本文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _is_trusted_proxy_peer(peer_host: str) -> bool:
    clean = (peer_host or "").strip().strip("[]")
    if not clean:
        return False
    try:
        addr = ipaddress.ip_address(clean)
        if any(addr in net for net in _LOCAL_PROXY_NETS):
            return True
        return any(addr in net for net in _TRUSTED_PROXY_NETS)
    except ValueError:
        return False


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    if _is_trusted_proxy_peer(peer):
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            first = xff.split(",", 1)[0].strip()
            if first:
                return first
    return peer or "unknown"


def _is_https_request(request: Request) -> bool:
    if (request.url.scheme or "").lower() == "https":
        return True
    peer = request.client.host if request.client else ""
    if not _is_trusted_proxy_peer(peer):
        return False
    xfp = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    if xfp == "https":
        return True
    cf_vis = (request.headers.get("cf-visitor") or "").replace(" ", "").lower()
    return '"scheme":"https"' in cf_vis


def _login_blocked(ip: str) -> int:
    """返回剩余锁定秒数；0 表示未锁定。"""
    now = time.time()
    ts = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < _LOGIN_WINDOW]
    _LOGIN_FAILS[ip] = ts
    if len(ts) < _LOGIN_MAX_FAILS:
        return 0
    return int(_LOGIN_WINDOW - (now - ts[0])) + 1


def _login_fail(ip: str) -> None:
    _LOGIN_FAILS.setdefault(ip, []).append(time.time())


def _login_success(ip: str) -> None:
    _LOGIN_FAILS.pop(ip, None)


async def _resolve_login_role(
    payload: dict[str, Any], username: str, set_cookies: list[str] | None = None
) -> tuple[int, int | None]:
    uid_val: int | None = None
    data = payload.get("data")
    if isinstance(data, dict):
        if data.get("id") is not None:
            try:
                uid_val = int(data["id"])
            except (TypeError, ValueError):
                pass
        if data.get("role") is not None:
            try:
                return int(data["role"]), uid_val
            except (TypeError, ValueError):
                pass
        nested = data.get("user")
        if isinstance(nested, dict):
            if uid_val is None and nested.get("id") is not None:
                try:
                    uid_val = int(nested["id"])
                except (TypeError, ValueError):
                    pass
            if nested.get("role") is not None:
                try:
                    return int(nested["role"]), uid_val
                except (TypeError, ValueError):
                    pass
    if _client is not None and set_cookies:
        cookie_hdr = "; ".join(c.split(";", 1)[0].strip() for c in set_cookies if "=" in c)
        if cookie_hdr:
            try:
                self_resp = await _client.get(
                    f"{UPSTREAM}/api/user/self",
                    headers={"Cookie": cookie_hdr},
                )
                if self_resp.status_code == 200:
                    sj = json.loads(self_resp.content.decode("utf-8"))
                    sdata = sj.get("data") if isinstance(sj, dict) else None
                    if isinstance(sdata, dict):
                        if uid_val is None and sdata.get("id") is not None:
                            try:
                                uid_val = int(sdata["id"])
                            except (TypeError, ValueError):
                                pass
                        if sdata.get("role") is not None:
                            return int(sdata["role"]), uid_val
            except Exception:
                pass
    try:
        import sqlite3

        db = os.getenv("GATEWAY_NEWAPI_DB") or "./new-api/one-api.db"
        if Path(db).is_file():
            with contextlib.closing(sqlite3.connect(db, timeout=5.0)) as c:
                row = c.execute(
                    "select role, id from users where username=? limit 1", (username,)
                ).fetchone()
            if row:
                if uid_val is None and row[1] is not None:
                    uid_val = int(row[1])
                if row[0] is not None:
                    return int(row[0]), uid_val
    except Exception:
        pass
    return (100 if username == "root" else 0), uid_val


def _admin_password() -> str:
    env_pw = (os.getenv("GATEWAY_ADMIN_PASSWORD") or "").strip()
    if env_pw:
        return env_pw
    pw_file = cache_store.storage_path().parent / ".admin_password"
    try:
        if pw_file.is_file():
            raw = pw_file.read_text(encoding="utf-8").strip()
            if raw:
                return raw
    except Exception:
        pass
    gen = secrets.token_urlsafe(12)
    try:
        _write_private_text(pw_file, gen)
        print(f"[gateway] generated initial admin password in {pw_file}", flush=True)
    except Exception:
        pass
    return gen


def _admin_portal_token() -> str:
    env_tok = (os.getenv("GATEWAY_ADMIN_PORTAL_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    tok_file = cache_store.storage_path().parent / ".admin_portal_token"
    try:
        if tok_file.is_file():
            raw = tok_file.read_text(encoding="utf-8").strip()
            if raw:
                return raw
    except Exception:
        pass
    gen = secrets.token_hex(8)
    try:
        _write_private_text(tok_file, gen)
        print(f"[gateway] generated private admin portal token in {tok_file}", flush=True)
    except Exception:
        pass
    return gen


@app.post("/__gateway/login")
async def gateway_login(request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)

    portal = str((body or {}).get("portal") or "").strip()
    portal_ok = bool(portal and hmac.compare_digest(portal, _admin_portal_token()))
    if not _is_admin_entry(request):
        if not (portal_ok and _is_portal_login_allowed(request)):
            return JSONResponse({"error": "not found"}, status_code=404)

    ip = _client_ip(request)
    rate_key = f"{ip}:portal" if portal_ok else f"{ip}:login"
    wait = _login_blocked(rate_key)
    if wait > 0:
        return _oa_error(
            429,
            f"登录失败次数过多，请 {wait} 秒后再试。可在服务端查看 gateway/cache/.admin_password 或 .env 的 GATEWAY_ADMIN_PASSWORD。",
            "rate_limit_error",
        )

    pwd = str((body or {}).get("password") or "")
    if not pwd:
        return JSONResponse({"success": False, "message": "请输入密码"}, status_code=400)

    expected = _admin_password()
    if not hmac.compare_digest(pwd, expected):
        _login_fail(rate_key)
        return JSONResponse(
            {"success": False, "message": "密码错误，请重试"},
            status_code=401,
        )

    _login_success(rate_key)
    resp = JSONResponse({"success": True, "uid": 1})
    _issue_admin_cookie(resp, uid=1, secure=_is_https_request(request))
    return resp


@app.post("/__gateway/logout")
async def gateway_logout(request: Request) -> Response:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    csrf_deny = _check_admin_csrf(request)
    if csrf_deny is not None:
        return csrf_deny
    raw = request.headers.get("cookie") or ""
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() == _ADMIN_COOKIE:
                _ADMIN_SESSIONS.pop(v.strip(), None)
    secure = _is_https_request(request)
    resp = JSONResponse({"success": True})
    resp.delete_cookie(_ADMIN_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")
    resp.delete_cookie(_ADMIN_CSRF_COOKIE, path="/", secure=secure, httponly=False, samesite="lax")
    return resp


# ------------------------------------------------------------------ 朋友地址管理页

SLUG_ADMIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>朋友地址管理</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;padding:40px 20px;background:#f5f6f8;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:#1a1a1a}
.wrap{max-width:640px;margin:0 auto}
h1{font-size:24px;font-weight:600;margin-bottom:8px}
.desc{font-size:14px;color:#6b7280;margin-bottom:28px}
.card{background:#fff;border-radius:14px;padding:24px;margin-bottom:18px;box-shadow:0 2px 12px rgba(0,0,0,.05)}
.label{font-size:13px;color:#6b7280;margin-bottom:8px}
.url{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:15px;word-break:break-all;
background:#f0f4ff;border:1px solid #dbe4ff;border-radius:9px;padding:14px;color:#1d4ed8}
.row{display:flex;gap:10px;margin-top:14px;flex-wrap:wrap}
input{flex:1;min-width:180px;height:44px;padding:0 14px;font-size:15px;border:1px solid #dcdfe6;
border-radius:10px;outline:none}
input:focus{border-color:#3b82f6}
button{height:44px;padding:0 20px;font-size:14px;font-weight:500;border:none;border-radius:10px;
cursor:pointer;transition:background .2s}
.b1{background:#3b82f6;color:#fff}
.b1:hover{background:#2563eb}
.b2{background:#eef2ff;color:#3b82f6}
.b2:hover{background:#e0e7ff}
.b3{background:#f3f4f6;color:#374151}
.b3:hover{background:#e5e7eb}
button:disabled{opacity:.6;cursor:default}
.msg{margin-top:12px;font-size:13px;min-height:18px}
.ok{color:#10b981}.err{color:#ef4444}
.hint{font-size:12px;color:#9ca3af;margin-top:14px;line-height:1.7}
@media (prefers-color-scheme:dark){
body{background:#141414;color:#e5e5e5}
.card{background:#1e1e1e;box-shadow:0 2px 12px rgba(0,0,0,.4)}
.url{background:#1a2233;border-color:#2a3a55;color:#7ea6f0}
input{background:#262626;border-color:#3a3a3a;color:#e5e5e5}
.b3{background:#2a2a2a;color:#d1d5db}
.desc,.label,.hint{color:#8b8f96}
}
</style>
</head>
<body>
<div class="wrap">
  <a href="/dashboard/overview" style="display:inline-block;margin-bottom:14px;font-size:13px;color:#3b82f6;text-decoration:none">&#8592; 返回控制台</a>
  <h1>朋友地址管理</h1>
  <p class="desc">朋友入口走 Cloudflare 临时域名；换新后旧地址立即失效。</p>

  <div class="card">
    <div class="label">当前给朋友用的地址（临时域名·不含原域名）</div>
    <div class="url" id="cur">加载中...</div>
    <div class="row">
      <button class="b1" id="rotateBtn" onclick="rotate()">换一个临时域名</button>
      <button class="b2" onclick="copyUrl()">复制完整地址</button>
    </div>
    <div class="msg" id="msg"></div>
  </div>

  <div class="card">
    <div class="label">说明</div>
    <div class="hint">
      管理后台固定为 <b>https://admin.example.com</b>，永远不变。<br>
      朋友的临时域名完全不含 <code>example.com</code>，且只放行 <code>/v1/*</code>。<br>
      换新地址后，旧临时域名下一次请求即 404。<br>
      带 <code>-缓存</code> 后缀的模型不消耗调用次数。
    </div>
  </div>
</div>
<script>
function apiUrl(u){ return u ? u + '/v1' : ''; }
function showUrl(u){
  window.__quickUrl = u || '';
  document.getElementById('cur').textContent =
    u ? apiUrl(u) : '未启动（点击下方换一个即可生成）';
}
async function load(){
  try{
    var r = await fetch('/__gateway/quick-url');
    if(r.status === 401){ location.href = '/login'; return; }
    var j = await r.json();
    showUrl(j.url || '');
  }catch(e){
    document.getElementById('cur').textContent = '读取失败';
  }
}
async function rotate(){
  var btn = document.getElementById('rotateBtn');
  var m = document.getElementById('msg');
  var old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '正在申请新临时隧道...';
  m.textContent = ''; m.className = 'msg';
  try{
    var r = await fetch('/__gateway/quick-url/rotate', {method: 'POST'});
    var j = await r.json().catch(function(){ return {}; });
    if(r.ok && j.success){
      showUrl(j.url);
      m.textContent = '已换新地址，旧地址立即失效';
      m.className = 'msg ok';
    }else{
      m.textContent = j.message || ('申请失败（HTTP ' + r.status + '）');
      m.className = 'msg err';
    }
  }catch(e){
    m.textContent = '网络错误，请重试';
    m.className = 'msg err';
  }
  btn.disabled = false;
  btn.textContent = old;
}
function copyUrl(){
  var t = document.getElementById('cur').textContent || '';
  var m = document.getElementById('msg');
  if(t.indexOf('http') !== 0){
    m.textContent = '还没有可复制的地址';
    m.className = 'msg err';
    return;
  }
  navigator.clipboard.writeText(t).then(function(){
    m.textContent = '已复制: ' + t;
    m.className = 'msg ok';
  }).catch(function(){
    m.textContent = '复制失败，请手动选中';
    m.className = 'msg err';
  });
}
load();
</script>
</body>
</html>"""


_ADMIN_SESSIONS: dict[str, float] = {}
_ADMIN_COOKIE = "gw_admin"
_ADMIN_CSRF_COOKIE = "gw_csrf"
_ADMIN_TTL = 7 * 86400
_EPHEMERAL_SECRET = secrets.token_bytes(32)


def _admin_secret() -> bytes:
    env_sec = (os.getenv("GATEWAY_ADMIN_SECRET") or "").strip()
    if env_sec:
        return env_sec.encode("utf-8")
    sec_file = cache_store.storage_path().parent / ".admin_secret"
    try:
        if sec_file.is_file():
            raw = sec_file.read_text(encoding="utf-8").strip()
            if raw:
                return raw.encode("utf-8")
        raw = secrets.token_hex(32)
        _write_private_text(sec_file, raw)
        return raw.encode("utf-8")
    except Exception:
        return _EPHEMERAL_SECRET


def _sign_admin_token(exp: int, uid: int = 1) -> str:
    payload = f"{uid}.{exp}"
    sig = hmac.new(_admin_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _csrf_token_for(admin_token: str) -> str:
    return hmac.new(
        _admin_secret(),
        f"csrf:{admin_token}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]


def _extract_cookie(request: Request, name: str) -> str:
    raw = request.headers.get("cookie") or ""
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() == name:
                return v.strip()
    return ""


def _issue_admin_cookie(resp: Response, uid: int = 1, *, secure: bool = False) -> None:
    exp = int(time.time() + _ADMIN_TTL)
    token = _sign_admin_token(exp, uid=uid)
    _ADMIN_SESSIONS[token] = float(exp)
    resp.set_cookie(
        _ADMIN_COOKIE,
        token,
        max_age=_ADMIN_TTL,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )
    resp.set_cookie(
        _ADMIN_CSRF_COOKIE,
        _csrf_token_for(token),
        max_age=_ADMIN_TTL,
        httponly=False,
        samesite="lax",
        secure=secure,
        path="/",
    )


def _parse_admin_cookie(request: Request) -> tuple[bool, int | None]:
    raw = request.headers.get("cookie") or ""
    token = ""
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() == _ADMIN_COOKIE:
                token = v.strip()
                break
    if not token:
        return False, None
    exp = _ADMIN_SESSIONS.get(token)
    if exp:
        if time.time() > exp:
            _ADMIN_SESSIONS.pop(token, None)
            return False, None
        parts = token.split(".")
        if len(parts) == 3 and parts[0].isdigit():
            return True, int(parts[0])
        return True, None
    parts = token.split(".")
    if len(parts) == 3:
        uid_str, exp_str, sig = parts
        try:
            uid_val = int(uid_str)
            exp_ts = int(exp_str)
        except ValueError:
            return False, None
        if time.time() > exp_ts:
            return False, None
        expected = hmac.new(
            _admin_secret(), f"{uid_str}.{exp_str}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if hmac.compare_digest(sig, expected):
            return True, uid_val
        return False, None
    if len(parts) == 2:
        exp_str, sig = parts
        try:
            exp_ts = int(exp_str)
        except ValueError:
            return False, None
        if time.time() > exp_ts:
            return False, None
        expected = hmac.new(_admin_secret(), exp_str.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected), None
    return False, None


def _admin_cookie_ok(request: Request) -> bool:
    ok, _ = _parse_admin_cookie(request)
    return ok


@app.get("/slug")
async def slug_admin_page(request: Request) -> Response:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _admin_cookie_ok(request):
        return RedirectResponse(url="/login", status_code=302)
    return HTMLResponse(SLUG_ADMIN_HTML, headers={"Cache-Control": "no-store"})


@app.get("/__gateway/ping", include_in_schema=False)
async def gateway_ping() -> Response:
    """轻量连通性自检探针（不包含敏感信息），供固定域名连接后自动校验端到端链路。"""
    return JSONResponse(
        {"ok": True, "service": "egg-relay-gateway", "probe_id": _PROBE_NONCE},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/__gateway/slug")
async def slug_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        cur = SLUG_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        cur = ""
    fixed_url = (
        f"https://{cur}{DOMAIN_SUFFIX}/v1"
        if cur and DOMAIN_SUFFIX and DOMAIN_SUFFIX != ".example.com"
        else ""
    )
    fd_cfg = quota_store.get_fixed_domain()
    return JSONResponse(
        {
            "success": True,
            "slug": cur,
            "domain_suffix": DOMAIN_SUFFIX,
            "url": fixed_url,
            "fixed_domain_url": fd_cfg.get("api_url") or "",
        }
    )


@app.post("/__gateway/slug")
async def slug_set(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    slug = str(body.get("slug") or "").strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$", slug):
        return JSONResponse(
            {"success": False, "message": "名字只能用 3-32 位小写字母、数字、连字符，首尾须为字母或数字"},
            status_code=400,
        )
    try:
        SLUG_FILE.parent.mkdir(parents=True, exist_ok=True)
        SLUG_FILE.write_text(slug, encoding="ascii")
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"success": False, "message": f"写入失败: {exc}"}, status_code=500)
    return JSONResponse({"success": True, "slug": slug})


def _strip_fixed_domain_url(raw_url: str) -> str:
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    parsed = urlsplit(raw)
    path = (parsed.path or "").rstrip("/")
    for suf in ("/v1/chat/completions", "/v1/models", "/v1"):
        if path.lower().endswith(suf):
            path = path[: -len(suf)].rstrip("/")
            break
    segs = [s for s in path.split("/") if s]
    if segs and segs[0].startswith("portal-"):
        segs = segs[1:]
    clean_path = ("/" + "/".join(segs)) if segs else ""
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, clean_path, "", "")).rstrip("/")


def _validate_fixed_domain_url(raw_url: str) -> str:
    """规范化并校验固定域名 URL（允许公网域名与 TUN fake-ip 198.18.0.0/15，阻止内网/保留/本机 SSRF）。"""
    normalized = _strip_fixed_domain_url(raw_url)
    if not normalized:
        raise ValueError("请输入固定域名或访问地址（例如 https://api.你的域名.com）")
    parsed = urlsplit(normalized)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("固定域名仅支持 https:// 或 http:// 协议")
    if not parsed.hostname:
        raise ValueError("固定域名缺少有效主机名")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("固定域名地址禁止包含用户名或密码")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("固定域名端口格式无效") from exc

    if os.getenv("GATEWAY_FIXED_DOMAIN_ALLOW_PRIVATE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return normalized

    host = parsed.hostname.strip().rstrip(".").lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].lower()
    if host in _FIXED_RESERVED_HOSTS or host.endswith(_FIXED_RESERVED_SUFFIXES):
        raise ValueError(f"固定域名不能使用本机或内网保留域名: {host}")
    if host == "invalid" or host.endswith(".invalid"):
        return normalized

    def _blocked_real_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return bool(
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if _blocked_real_ip(literal_ip):
            raise ValueError(f"固定域名请填写公网域名或有效入口，不能直接填内网/保留 IP: {host}")
        return normalized

    try:
        infos = socket.getaddrinfo(host, port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror:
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
        if any(resolved_ip.version == net.version and resolved_ip in net for net in _FIXED_FAKE_IP_NETS):
            continue
        if _blocked_real_ip(resolved_ip):
            raise ValueError(f"固定域名解析到内网或保留 IP 地址: {host} -> {resolved_ip}")
    return normalized


# ------------------------------------------------------------------ 临时域名（quick tunnel）


def _resolve_cloudflared_exe() -> str | None:
    raw = str(CLOUDFLARED_EXE).strip()
    if not raw:
        return None
    cand = Path(raw)
    if cand.is_file():
        return str(cand)
    if any(sep in raw for sep in ("/", "\\")):
        return None
    return shutil.which(raw)


_ACTIVE_QUICK_LOG: Path | None = None
_ACTIVE_QUICK_PROTOCOL: str = ""
_VALID_CLOUDFLARED_PROTOCOLS = ("auto", "quic", "http2")
_QUICK_REG_RE = re.compile(r"Registered tunnel connection\b")
_QUICK_REG_PROTO_RE = re.compile(
    r"Registered tunnel connection\b[^\r\n]*?\bprotocol=(quic|http2)\b",
    re.IGNORECASE,
)
_QUICK_SUGGESTED_PROTO_RE = re.compile(
    r'"?suggested_protocol"?\s*[:=]\s*"?(quic|http2)"?',
    re.IGNORECASE,
)
_QUICK_ERR_MARKERS = (
    "TLS handshake with edge error",
    "Unable to establish connection",
    "failed to request quick Tunnel",
    "failed to dial to edge",
    "Failed to dial a quic connection",
    "QUIC connection failed",
    "no recent network activity",
    "context deadline exceeded",
    "no such host",
    "i/o timeout",
    "connection refused",
    "connection reset",
    "network is unreachable",
    "Serve tunnel error",
    "429",
    "ERR ",
    '"level":"error"',
    '"level": "error"',
    '"status":"fail"',
    '"status": "fail"',
    '"suggested_protocol"',
)


def _cloudflared_protocol() -> str:
    """读取 cloudflared 传输协议配置：auto / quic / http2，默认 auto。"""
    raw = (
        os.getenv("GATEWAY_CLOUDFLARED_PROTOCOL")
        or os.getenv("CLOUDFLARED_PROTOCOL")
        or ""
    ).strip().lower()
    if not raw:
        return "auto"
    if raw in _VALID_CLOUDFLARED_PROTOCOLS:
        return raw
    print(
        f"[gateway] warning: invalid cloudflared protocol {raw!r}, falling back to 'auto'",
        flush=True,
    )
    return "auto"


def _cloudflared_proxy() -> str:
    """读取 cloudflared 代理开关：空/direct/none/off 清空代理；inherit/keep 保留环境代理；或指定代理 URL。"""
    raw = (
        os.getenv("GATEWAY_CLOUDFLARED_PROXY")
        or os.getenv("CLOUDFLARED_PROXY")
        or ""
    ).strip()
    if not raw or raw.lower() in {"direct", "none", "off"}:
        return ""
    if raw.lower() in {"inherit", "keep", "env", "system"}:
        return "inherit"
    return raw


def _active_quick_log_file() -> Path:
    return _ACTIVE_QUICK_LOG or QUICK_LOG_FILE


def _gateway_logs_dir() -> Path:
    for env_key in ("GATEWAY_LOGS_DIR", "EGG_RELAY_LOGS_DIR"):
        raw = (os.getenv(env_key) or "").strip()
        if raw:
            return Path(raw)
    data_dir = (os.getenv("EGG_RELAY_DATA_DIR") or "").strip()
    if data_dir:
        return Path(data_dir) / "logs"
    logs_dir = _REPO_ROOT / "logs"
    if logs_dir.is_dir():
        return logs_dir
    return QUICK_LOG_FILE.parent


def _build_gateway_log_paths() -> dict[str, str]:
    logs_dir = _gateway_logs_dir()
    gw_out = logs_dir / "gateway.log"
    if not gw_out.is_file():
        gw_out = _GATEWAY_DIR / "gw.out.log"
    gw_err = _GATEWAY_DIR / "gw.err.log"
    ai_log = logs_dir / "aistudio-api.log"
    if not ai_log.is_file():
        ai_log = _REPO_ROOT / "aistudio-api" / "aistudio.out.log"
    return {
        "logs_dir": str(logs_dir),
        "cloudflared_dir": str(QUICK_LOG_FILE.parent),
        "quick_gw_log": str(_active_quick_log_file()),
        "gateway_out_log": str(gw_out),
        "gateway_err_log": str(gw_err if gw_err.is_file() else gw_out),
        "aistudio_log": str(ai_log),
    }


def _quick_stderr_log_path(log_file: Path) -> Path:
    suffix = log_file.suffix or ".log"
    return log_file.with_name(f"{log_file.stem}.stderr{suffix}")


def _read_quick_stderr_text(log_file: Path) -> str:
    try:
        return _quick_stderr_log_path(log_file).read_text(
            encoding="utf-8", errors="ignore"
        )
    except Exception:
        return ""


def _sync_quick_stderr_to_log(log_file: Path) -> str:
    """将 cloudflared 进程独立写入 stderr 的错误/诊断输出合并回主日志，防止排障丢失关键线索。"""
    err_text = _read_quick_stderr_text(log_file).strip()
    if not err_text:
        return ""
    try:
        existing = log_file.read_text(encoding="utf-8", errors="ignore") if log_file.exists() else ""
    except Exception:
        existing = ""
    if err_text in existing:
        return err_text
    block = f"\n--- captured cloudflared stderr ---\n{err_text}\n"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as fh:
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write(block.lstrip("\n"))
    except Exception:
        pass
    return err_text


def _parse_quick_json_line(line: str) -> dict[str, Any] | None:
    s = line.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    try:
        obj = json.loads(s)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _inspect_quick_log(log_file: Path | None = None) -> dict[str, Any]:
    """解析 quick tunnel 主日志与 stderr 中的临时域名、真实注册连接数、协议、建议协议与最近错误。"""
    src_log = log_file or _ACTIVE_QUICK_LOG or QUICK_LOG_FILE
    try:
        text = src_log.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        text = ""
    stderr_text = _read_quick_stderr_text(src_log)
    combined_text = text if not stderr_text else (
        f"{text}\n{stderr_text}" if stderr_text not in text else text
    )

    match = _QUICK_URL_RE.search(combined_text)
    url = match.group(0).rstrip("/") if match else ""
    connections = len(_QUICK_REG_RE.findall(combined_text))
    proto_matches = _QUICK_REG_PROTO_RE.findall(combined_text)
    json_reg_protocols: list[str] = []
    suggested_protocol = ""
    quic_error_count = 0
    udp_precheck_fail = False
    tcp_precheck_pass = False
    last_error = ""

    for raw_line in combined_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        obj = _parse_quick_json_line(line)
        if obj is not None:
            level = str(obj.get("level") or "").strip().lower()
            status = str(obj.get("status") or "").strip().lower()
            err_val = str(obj.get("error") or "").strip()
            msg_val = str(obj.get("message") or "").strip()
            component_val = str(obj.get("component") or "").strip()
            details_val = str(obj.get("details") or "").strip()
            sugg_val = str(obj.get("suggested_protocol") or "").strip().lower()
            proto_val = str(obj.get("protocol") or "").strip().lower()

            if "Registered tunnel connection" in msg_val and proto_val in ("quic", "http2"):
                json_reg_protocols.append(proto_val)
            if sugg_val in ("quic", "http2"):
                suggested_protocol = sugg_val
            comp_low = component_val.lower()
            if "udp" in comp_low and status in ("fail", "failed", "error"):
                udp_precheck_fail = True
            if "tcp" in comp_low and status in ("pass", "ok", "success"):
                tcp_precheck_pass = True

            combined_msg = f"{msg_val} {err_val} {details_val}".lower()
            if any(
                k in combined_msg
                for k in (
                    "failed to dial a quic connection",
                    "failed to dial to edge with quic",
                    "no recent network activity",
                )
            ):
                quic_error_count += 1

            is_real_err = level in ("error", "fatal", "panic") or bool(err_val)
            is_status_fail = status in ("fail", "failed", "error")
            if is_real_err or is_status_fail:
                if msg_val and err_val and err_val not in msg_val:
                    summary = f"{msg_val}: {err_val}"
                elif component_val and (details_val or status):
                    prefix = f"{msg_val} ({component_val})" if msg_val else component_val
                    summary = f"{prefix}: {details_val or status}"
                else:
                    summary = err_val or details_val or msg_val
                if sugg_val in ("quic", "http2") and "suggested_protocol" not in summary:
                    summary = (
                        f"{summary} (suggested_protocol={sugg_val})"
                        if summary
                        else f"suggested_protocol={sugg_val}"
                    )
                if is_real_err and summary:
                    last_error = summary
                elif is_status_fail:
                    if not last_error:
                        last_error = summary
                    elif sugg_val in ("quic", "http2") and "suggested_protocol" not in last_error:
                        last_error = f"{last_error} (suggested_protocol={sugg_val})"
            elif sugg_val in ("quic", "http2"):
                sugg_summary = f"{msg_val or 'precheck'} (suggested_protocol={sugg_val})"
                if not last_error:
                    last_error = sugg_summary
                elif "suggested_protocol" not in last_error:
                    last_error = f"{last_error} (suggested_protocol={sugg_val})"
            continue

        sugg_match = _QUICK_SUGGESTED_PROTO_RE.search(line)
        if sugg_match:
            suggested_protocol = sugg_match.group(1).lower()
        low_line = line.lower()
        if any(
            k in low_line
            for k in (
                "failed to dial a quic connection",
                "failed to dial to edge with quic",
                "no recent network activity",
            )
        ):
            quic_error_count += 1
        if any(marker in line for marker in _QUICK_ERR_MARKERS):
            last_error = line

    protocol = (
        proto_matches[-1].lower()
        if proto_matches
        else (
            json_reg_protocols[-1]
            if json_reg_protocols
            else (_ACTIVE_QUICK_PROTOCOL or "")
        )
    )
    return {
        "url": url,
        "registered": connections > 0,
        "connections": connections,
        "protocol": protocol,
        "suggested_protocol": suggested_protocol,
        "udp_fail_tcp_pass": bool(udp_precheck_fail and tcp_precheck_pass),
        "quic_error_count": quic_error_count,
        "last_error": last_error,
    }


def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass


def _stop_quick_tunnels(*, keep_pids: set[int] | None = None) -> None:
    """只停止 quick tunnel（--url），绝不碰命名隧道，且支持保留指定新进程 PID。"""
    global _QUICK_PROC
    keep = {int(p) for p in (keep_pids or set()) if p}
    if _QUICK_PROC is not None and _QUICK_PROC.pid not in keep:
        _terminate_proc(_QUICK_PROC)
        _QUICK_PROC = None

    if os.name == "nt":
        keep_filter = ""
        if keep:
            joined = ",".join(str(p) for p in sorted(keep))
            keep_filter = f" -and ($_.ProcessId -notin @({joined}))"
        script = (
            "Get-CimInstance Win32_Process -Filter \"Name='cloudflared.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*--url {QUICK_TUNNEL_TARGET}*' "
            f"-and $_.CommandLine -notlike '*tunnel*run*'{keep_filter} }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    else:
        pgrep_bin = shutil.which("pgrep")
        if pgrep_bin:
            try:
                res = subprocess.run(
                    [pgrep_bin, "-f", f"cloudflared.*--url {QUICK_TUNNEL_TARGET}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                for line in (res.stdout or "").splitlines():
                    try:
                        pid = int(line.strip())
                    except ValueError:
                        continue
                    if pid in keep or pid == os.getpid():
                        continue
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
            except Exception:
                pass
        elif not keep:
            pkill_bin = shutil.which("pkill")
            if pkill_bin:
                try:
                    subprocess.run(
                        [pkill_bin, "-f", f"cloudflared.*--url {QUICK_TUNNEL_TARGET}"],
                        capture_output=True,
                        timeout=5,
                    )
                except Exception:
                    pass


def _next_quick_log_file() -> Path:
    alt = QUICK_LOG_FILE.with_name(f"{QUICK_LOG_FILE.stem}.alt{QUICK_LOG_FILE.suffix}")
    if _ACTIVE_QUICK_LOG == QUICK_LOG_FILE:
        return alt
    return QUICK_LOG_FILE


def _start_quick_tunnel(
    log_file: Path | None = None,
    protocol: str | None = None,
) -> tuple[bool, str, Path]:
    """清空代理变量后后台拉起 quick tunnel，日志写进目标 log_file。"""
    global _QUICK_PROC, _ACTIVE_QUICK_LOG, _ACTIVE_QUICK_PROTOCOL
    target_log = log_file or QUICK_LOG_FILE
    exe = _resolve_cloudflared_exe()
    if not exe:
        return (
            False,
            "未检测到 cloudflared 可执行文件，请先安装 cloudflared（或设置环境变量 GATEWAY_CLOUDFLARED_EXE）。",
            target_log,
        )

    proto_raw = (protocol or "").strip().lower()
    if proto_raw and proto_raw in _VALID_CLOUDFLARED_PROTOCOLS:
        proto = proto_raw
    else:
        proto = _cloudflared_protocol()

    cf_proxy = _cloudflared_proxy()
    env = os.environ.copy()
    if cf_proxy == "inherit":
        pass
    elif cf_proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                    "http_proxy", "https_proxy", "all_proxy"):
            env[key] = cf_proxy
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"
        env["no_proxy"] = "127.0.0.1,localhost,::1"
    else:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                    "http_proxy", "https_proxy", "all_proxy"):
            env.pop(key, None)
        env["NO_PROXY"] = "*"
    stderr_log = _quick_stderr_log_path(target_log)
    try:
        target_log.parent.mkdir(parents=True, exist_ok=True)
        target_log.write_text("", encoding="utf-8")
        stderr_log.write_text("", encoding="utf-8")
    except Exception:
        pass

    stderr_fh = None
    try:
        stderr_fh = stderr_log.open("wb")
    except Exception:
        stderr_fh = None

    popen_kwargs: dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": stderr_fh if stderr_fh is not None else subprocess.DEVNULL,
    }
    exe_path = Path(exe)
    if exe_path.parent.is_dir():
        popen_kwargs["cwd"] = str(exe_path.parent)
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        _QUICK_PROC = subprocess.Popen(
            [
                exe,
                "tunnel",
                "--no-autoupdate",
                "--edge-ip-version", "4",
                "--protocol", proto,
                "--logfile", str(target_log),
                "--url", QUICK_TUNNEL_TARGET,
            ],
            **popen_kwargs,
        )
        _ACTIVE_QUICK_LOG = target_log
        _ACTIVE_QUICK_PROTOCOL = proto
    except OSError as exc:
        _QUICK_PROC = None
        return False, f"启动 cloudflared 失败: {exc}", target_log
    finally:
        if stderr_fh is not None:
            with contextlib.suppress(Exception):
                stderr_fh.close()
    return True, "", target_log


def _wait_quick_url(timeout: float = 20.0, log_file: Path | None = None) -> str:
    """从 quick tunnel 日志里等出临时地址并确认 Registered tunnel connection 后原子落盘。"""
    src_log = log_file or _ACTIVE_QUICK_LOG or QUICK_LOG_FILE
    deadline = time.time() + max(0.0, timeout)
    is_auto_detect = (
        _ACTIVE_QUICK_PROTOCOL == "auto"
        or (not _ACTIVE_QUICK_PROTOCOL and _cloudflared_protocol() == "auto")
    )
    while True:
        if _QUICK_PROC is not None and _QUICK_PROC.poll() is not None:
            break
        info = _inspect_quick_log(src_log)
        if info["url"] and info["registered"]:
            if _QUICK_PROC is not None and _QUICK_PROC.poll() is not None:
                break
            url = info["url"]
            try:
                QUICK_URL_FILE.parent.mkdir(parents=True, exist_ok=True)
                tmp = QUICK_URL_FILE.with_suffix(QUICK_URL_FILE.suffix + ".tmp")
                tmp.write_text(url, encoding="utf-8")
                os.replace(tmp, QUICK_URL_FILE)
            except Exception:
                pass
            return url
        if (
            is_auto_detect
            and info["url"]
            and not info["registered"]
            and (
                info.get("suggested_protocol") == "http2"
                or bool(info.get("udp_fail_tcp_pass"))
                or int(info.get("quic_error_count") or 0) >= 2
            )
        ):
            return ""
        if time.time() >= deadline:
            break
        time.sleep(min(0.5, max(0.01, deadline - time.time())))
    return ""


def _finish_quick_cleanup(old_proc: subprocess.Popen[bytes] | None, keep_pids: set[int]) -> None:
    if old_proc is not None and old_proc.pid not in keep_pids:
        _terminate_proc(old_proc)
    _stop_quick_tunnels(keep_pids=keep_pids)


def _auto_fallback_protocol(last_error: str) -> str | None:
    raw = (last_error or "").strip()
    if not raw:
        return None
    obj = _parse_quick_json_line(raw)
    if obj is not None:
        sugg = str(obj.get("suggested_protocol") or "").strip().lower()
        if sugg in ("http2", "quic"):
            return sugg
        raw = " ".join(
            str(x)
            for x in (
                obj.get("message") or "",
                obj.get("error") or "",
                obj.get("status") or "",
            )
            if x
        )
    sugg_match = _QUICK_SUGGESTED_PROTO_RE.search(raw)
    if sugg_match:
        return sugg_match.group(1).lower()
    low = raw.lower()
    if not low:
        return None
    if any(
        k in low
        for k in (
            "failed to dial to edge with quic",
            "failed to dial a quic connection",
            "quic connection failed",
            "no recent network activity",
            "quic",
            "udp",
        )
    ):
        return "http2"
    if any(
        k in low
        for k in (
            "tls handshake with edge error",
            "eof",
            "unable to establish connection",
            "serve tunnel error",
            "connection reset",
        )
    ):
        return "quic"
    return None


def _is_quick_tunnel_rate_limited(err_text: str, log_text: str = "") -> bool:
    combined = f"{err_text or ''}\n{log_text or ''}".lower()
    return (
        "with status 429" in combined
        or "status 429" in combined
        or "429 too many requests" in combined
        or "errorcode 1015" in combined
        or ("error 1015" in combined and "trycloudflare" in combined)
        or ("api.trycloudflare.com" in combined and "rate limit" in combined)
    )


def _rotate_quick_tunnel(
    delay_stop: float = 0.0,
    protocol: str | None = None,
) -> tuple[str, str]:
    global _QUICK_PROC, _ACTIVE_QUICK_LOG, _ACTIVE_QUICK_PROTOCOL
    old_proc = _QUICK_PROC
    old_log = _ACTIVE_QUICK_LOG
    old_proto = _ACTIVE_QUICK_PROTOCOL
    new_log = _next_quick_log_file() if delay_stop > 0 else QUICK_LOG_FILE
    if delay_stop <= 0:
        _stop_quick_tunnels()

    explicit_proto = (protocol or "").strip().lower()
    if explicit_proto and explicit_proto not in _VALID_CLOUDFLARED_PROTOCOLS:
        explicit_proto = ""

    auto_mode = not explicit_proto and _cloudflared_protocol() == "auto"
    if explicit_proto:
        ok, err, used_log = _start_quick_tunnel(new_log, protocol=explicit_proto)
    else:
        ok, err, used_log = _start_quick_tunnel(new_log)
    if not ok:
        if delay_stop > 0:
            _QUICK_PROC = old_proc
            _ACTIVE_QUICK_LOG = old_log
            _ACTIVE_QUICK_PROTOCOL = old_proto
        return "", err

    new_proc = _QUICK_PROC
    t0 = time.monotonic()
    first_timeout = 15.0 if auto_mode else 20.0
    url = _wait_quick_url(first_timeout, log_file=used_log)
    if not url:
        _sync_quick_stderr_to_log(used_log)
    info = _inspect_quick_log(used_log)
    round1_err = info.get("last_error") or ""
    try:
        round1_log_text = used_log.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        round1_log_text = ""
    is_cf_429 = _is_quick_tunnel_rate_limited(round1_err, round1_log_text)

    # 配置为 auto 且未显式强制协议时，遇到连接/TLS EOF 或 QUIC/UDP 失败（含 JSON precheck suggested_protocol / UDP fail + TCP pass）自动切换协议重试一次；若为 429/1015 限流则跳过重试以免加重封禁
    if not url and auto_mode and not is_cf_429:
        fallback_proto = (
            info.get("suggested_protocol")
            or ("http2" if info.get("udp_fail_tcp_pass") else "")
            or _auto_fallback_protocol(round1_err)
        )
        if fallback_proto and fallback_proto != _ACTIVE_QUICK_PROTOCOL:
            if new_proc is not None and new_proc is not old_proc:
                _terminate_proc(new_proc)
            ok2, _err2, used_log2 = _start_quick_tunnel(new_log, protocol=fallback_proto)
            if ok2:
                new_proc = _QUICK_PROC
                used_log = used_log2
                elapsed = time.monotonic() - t0
                retry_timeout = max(15.0, min(20.0, 35.0 - elapsed))
                url = _wait_quick_url(retry_timeout, log_file=used_log)
                if not url:
                    _sync_quick_stderr_to_log(used_log)
                info = _inspect_quick_log(used_log)

    if not url:
        raw_rc = new_proc.poll() if new_proc is not None else None
        proc_rc = raw_rc if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) else None
        if new_proc is not None and new_proc is not old_proc:
            _terminate_proc(new_proc)
        _sync_quick_stderr_to_log(used_log)
        info = _inspect_quick_log(used_log)
        if delay_stop > 0:
            _QUICK_PROC = old_proc
            _ACTIVE_QUICK_LOG = old_log
            _ACTIVE_QUICK_PROTOCOL = old_proto
        last_err = info.get("last_error") or round1_err or ""
        try:
            log_text = used_log.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            log_text = ""
        is_trycloudflare_stall = (
            "Requesting new quick Tunnel" in log_text
            or "trycloudflare.com" in last_err
            or "failed to request quick Tunnel" in last_err
        )
        if _is_quick_tunnel_rate_limited(last_err, log_text):
            msg = (
                "Cloudflare 临时隧道限流（HTTP 429 / 1015），请稍后重试，切勿连点"
                "（短时间反复重试会延长冷却，也可先改用固定域名或换代理出口）"
            )
        elif info.get("url"):
            msg = (
                f"20 秒内未完成临时隧道连接注册（已分配 {info['url']} "
                "但未收到 Registered tunnel connection）"
            )
        elif is_trycloudflare_stall:
            msg = (
                "20 秒内没拿到新临时地址（卡在请求 trycloudflare.com："
                "cloudflared 原生不读取 HTTP_PROXY，需依赖 TUN 模式且确保代理规则未设置 "
                "PROCESS-NAME,cloudflared.exe,DIRECT 或直连 trycloudflare.com；"
                "特殊环境下也可尝试配置 GATEWAY_CLOUDFLARED_PROXY）"
            )
        elif proc_rc is not None and not last_err:
            msg = (
                f"20 秒内没拿到新临时地址（cloudflared 进程启动后提前退出，exit={proc_rc}，"
                "请检查安全软件拦截或可执行文件权限）"
            )
        else:
            msg = "20 秒内没拿到新临时地址"
        if last_err:
            msg += f"；最近错误：{last_err}；可尝试切换协议（quic / http2）或检查 TUN / 代理设置"
        return "", f"{msg}，请查看日志：{used_log}"

    keep = {new_proc.pid} if new_proc is not None else set()
    if delay_stop > 0:
        t = threading.Timer(delay_stop, _finish_quick_cleanup, args=(old_proc, keep))
        t.daemon = True
        t.start()
    else:
        _stop_quick_tunnels(keep_pids=keep)
    return url, ""


_CF_LAST_KV_URL = ""
_CF_LAST_KV_MSG = ""


def _cf_worker_kv_config() -> tuple[str, str, str, str, str]:
    acc = (os.getenv("CF_KV_ACCOUNT_ID") or "").strip()
    ns = (os.getenv("CF_KV_NAMESPACE_ID") or "").strip()
    tok = (os.getenv("CF_KV_API_TOKEN") or "").strip()
    key = (os.getenv("CF_KV_KEY_NAME") or "ORIGIN_URL").strip() or "ORIGIN_URL"
    pub = (os.getenv("CF_WORKER_PUBLIC_URL") or "").strip().rstrip("/")
    return acc, ns, tok, key, pub


def _sync_cf_worker_kv(url: str) -> tuple[bool, str]:
    """如已配置 Cloudflare Workers KV 参数，则在获得有效临时隧道地址后自动写入 KV。"""
    global _CF_LAST_KV_URL, _CF_LAST_KV_MSG
    acc, ns, tok, key, _pub = _cf_worker_kv_config()
    if not (acc and ns and tok):
        return False, ""
    clean = (url or "").strip().rstrip("/")
    if not clean.startswith("https://"):
        _CF_LAST_KV_MSG = "无效的临时隧道 URL，跳过同步 KV"
        return False, _CF_LAST_KV_MSG
    endpoint = (
        f"https://api.cloudflare.com/client/v4/accounts/{acc}"
        f"/storage/kv/namespaces/{ns}/values/{key}"
    )
    try:
        with httpx.Client(timeout=10.0) as hc:
            r = hc.put(
                endpoint,
                headers={"Authorization": f"Bearer {tok}"},
                content=clean.encode("utf-8"),
            )
        if r.status_code < 400:
            _CF_LAST_KV_URL = clean
            _CF_LAST_KV_MSG = f"已同步至 Cloudflare Worker KV ({key})"
            return True, _CF_LAST_KV_MSG
        _CF_LAST_KV_MSG = f"同步 CF KV 失败 (HTTP {r.status_code})"
        return False, _CF_LAST_KV_MSG
    except Exception as exc:  # noqa: BLE001
        _CF_LAST_KV_MSG = f"同步 CF KV 异常: {str(exc)[:120]}"
        return False, _CF_LAST_KV_MSG


def _stop_named_tunnels() -> None:
    global _NAMED_PROC, _ACTIVE_NAMED_PROTOCOL
    if _NAMED_PROC is not None:
        _terminate_proc(_NAMED_PROC)
        _NAMED_PROC = None
    _ACTIVE_NAMED_PROTOCOL = ""


def _start_named_tunnel(token: str, protocol: str | None = None) -> tuple[bool, str]:
    """用 TUNNEL_TOKEN 环境变量后台启动 Cloudflare Named Tunnel（命令行不暴露密钥）。"""
    global _NAMED_PROC, _ACTIVE_NAMED_PROTOCOL
    clean_tok = (token or "").strip()
    if not clean_tok:
        return False, "请提供有效的 Cloudflare Tunnel Token。"
    exe = _resolve_cloudflared_exe()
    if not exe:
        return False, "未检测到 cloudflared 可执行文件，无法托管启动 Cloudflare Tunnel。"
    _stop_named_tunnels()
    proto_raw = (protocol or "").strip().lower()
    proto = proto_raw if proto_raw in _VALID_CLOUDFLARED_PROTOCOLS else _cloudflared_protocol()

    cf_proxy = _cloudflared_proxy()
    env = os.environ.copy()
    if cf_proxy == "inherit":
        pass
    elif cf_proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[key] = cf_proxy
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"
        env["no_proxy"] = "127.0.0.1,localhost,::1"
    else:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env.pop(key, None)
        env["NO_PROXY"] = "*"
    env["TUNNEL_TOKEN"] = clean_tok

    stderr_log = _quick_stderr_log_path(NAMED_LOG_FILE)
    try:
        NAMED_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        NAMED_LOG_FILE.write_text("", encoding="utf-8")
        stderr_log.write_text("", encoding="utf-8")
    except Exception:
        pass
    stderr_fh = None
    with contextlib.suppress(Exception):
        stderr_fh = stderr_log.open("wb")

    popen_kwargs: dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": stderr_fh if stderr_fh is not None else subprocess.DEVNULL,
    }
    exe_path = Path(exe)
    if exe_path.parent.is_dir():
        popen_kwargs["cwd"] = str(exe_path.parent)
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        _NAMED_PROC = subprocess.Popen(
            [
                exe,
                "tunnel",
                "--no-autoupdate",
                "--edge-ip-version", "4",
                "--protocol", proto,
                "--logfile", str(NAMED_LOG_FILE),
                "run",
            ],
            **popen_kwargs,
        )
        _ACTIVE_NAMED_PROTOCOL = proto
    except OSError as exc:
        _NAMED_PROC = None
        return False, f"启动 Named Tunnel 失败: {exc}"
    finally:
        if stderr_fh is not None:
            with contextlib.suppress(Exception):
                stderr_fh.close()
    return True, ""


def _wait_named_tunnel(timeout: float = 12.0) -> dict[str, Any]:
    deadline = time.time() + max(0.0, timeout)
    while True:
        info = _inspect_quick_log(NAMED_LOG_FILE)
        if info["registered"]:
            return info
        if _NAMED_PROC is not None and _NAMED_PROC.poll() is not None:
            _sync_quick_stderr_to_log(NAMED_LOG_FILE)
            return _inspect_quick_log(NAMED_LOG_FILE)
        if time.time() >= deadline:
            _sync_quick_stderr_to_log(NAMED_LOG_FILE)
            return _inspect_quick_log(NAMED_LOG_FILE)
        time.sleep(min(0.4, max(0.01, deadline - time.time())))


def _classify_probe_exception(exc: Exception) -> tuple[str, str]:
    msg = str(exc or "").strip()
    low = msg.lower()
    if any(k in low for k in ("getaddrinfo", "nodename", "name or service not known", "no such host", "temporary failure in name resolution")):
        return f"域名解析失败: {msg}", "请检查域名 DNS A/CNAME 记录或 Cloudflare 代理（橙云）是否已生效。"
    if any(k in low for k in ("ssl", "tls", "certificate", "handshake")):
        return f"HTTPS/TLS 握手失败: {msg}", "请确认 SSL 证书已签发（Cloudflare SSL 模式建议设为 Full，或暂时关闭强制重定向确认）。"
    if isinstance(exc, httpx.TimeoutException) or "timed out" in low or "timeout" in low:
        return f"连接固定域名超时: {msg}", "请检查目标域名是否可从当前网络访问、代理分流或防火墙端口放行情况。"
    if "connection refused" in low or "connecterror" in type(exc).__name__.lower():
        return f"连接被拒绝或不可达: {msg}", "请确认隧道 / Nginx / Caddy / FRP 正在运行且指向本机 127.0.0.1:3001。"
    return f"探测请求异常: {msg or type(exc).__name__}", "请检查固定域名配置与网络连通性。"


async def _probe_fixed_domain(base_url: str) -> dict[str, Any]:
    """向固定域名发起端到端连通性检测，验证 DNS/TLS/反向代理与网关可达性。"""
    clean = base_url.rstrip("/")
    ping_url = f"{clean}/__gateway/ping"
    t0 = time.perf_counter()
    checked_at = int(time.time())
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=6.0, read=8.0, write=8.0, pool=6.0),
            follow_redirects=False,
        ) as cli:
            r = await cli.get(ping_url, headers={"Accept": "application/json"})
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            if r.status_code == 200:
                try:
                    data = r.json()
                except Exception:
                    data = None
                if isinstance(data, dict) and data.get("service") == "egg-relay-gateway":
                    matched_self = data.get("probe_id") == _PROBE_NONCE
                    return {
                        "ok": True,
                        "reachable": True,
                        "matched_self": matched_self,
                        "status_code": 200,
                        "latency_ms": latency_ms,
                        "tested_url": ping_url,
                        "via": "ping",
                        "error": "",
                        "hint": (
                            "端到端已连通且精确命中当前 Egg Relay 网关实例。"
                            if matched_self
                            else "已连通 Egg Relay 网关响应（可能经过外部节点/缓存）。"
                        ),
                        "checked_at": checked_at,
                    }
                return {
                    "ok": False,
                    "reachable": True,
                    "matched_self": False,
                    "status_code": 200,
                    "latency_ms": latency_ms,
                    "tested_url": ping_url,
                    "via": "ping",
                    "error": "目标域名返回 HTTP 200，但响应内容不是 Egg Relay 网关",
                    "hint": "请检查域名反代或 Cloudflare Tunnel Public Hostname 是否正确指向 http://127.0.0.1:3001。",
                    "checked_at": checked_at,
                }

            if r.status_code in (301, 302, 307, 308):
                loc = r.headers.get("location") or ""
                return {
                    "ok": False,
                    "reachable": True,
                    "matched_self": False,
                    "status_code": r.status_code,
                    "latency_ms": latency_ms,
                    "tested_url": ping_url,
                    "via": "ping",
                    "error": f"收到 HTTP {r.status_code} 重定向（-> {loc or '未知位置'}）",
                    "hint": "若由 http 重定向到 https，请直接填写 https:// 开头的固定域名；若跳往登录页，请检查反代路径配置。",
                    "checked_at": checked_at,
                }

            # 若网关/Worker 仅转发 /v1/*（对 /__gateway/ping 返回 404/403），回退探测 /v1/models
            if r.status_code in (403, 404):
                models_url = f"{clean}/v1/models"
                t1 = time.perf_counter()
                r2 = await cli.get(models_url, headers={"Accept": "application/json"})
                latency2 = max(1, int((time.perf_counter() - t1) * 1000))
                txt2 = r2.text or ""
                if r2.status_code == 401 and ("authentication_error" in txt2 or "API 密钥" in txt2):
                    return {
                        "ok": True,
                        "reachable": True,
                        "matched_self": False,
                        "status_code": 401,
                        "latency_ms": latency2,
                        "tested_url": models_url,
                        "via": "v1_models",
                        "error": "",
                        "hint": "已通过 /v1/models 鉴权响应验证连通（仅开放 /v1 API 转发时属正常表现）。",
                        "checked_at": checked_at,
                    }

            hint_map = {
                502: "Bad Gateway：域名或隧道已连到边缘节点，但本地 127.0.0.1:3001 服务未收到请求（请检查隧道目标地址是否为 http://127.0.0.1:3001）。",
                504: "Gateway Timeout：上游响应超时，请检查本地网络与反代连接。",
                530: "Cloudflare Tunnel 离线或未注册连接（HTTP 530），请确认 Tunnel Token 已生效或本地 cloudflared 正在运行。",
            }
            return {
                "ok": False,
                "reachable": True,
                "matched_self": False,
                "status_code": r.status_code,
                "latency_ms": latency_ms,
                "tested_url": ping_url,
                "via": "ping",
                "error": f"固定域名返回异常状态 HTTP {r.status_code}",
                "hint": hint_map.get(r.status_code, "请检查域名反代目标（http://127.0.0.1:3001）及 Tunnel 路由配置。"),
                "checked_at": checked_at,
            }
    except Exception as exc:  # noqa: BLE001
        err_msg, hint = _classify_probe_exception(exc)
        return {
            "ok": False,
            "reachable": False,
            "matched_self": False,
            "status_code": 0,
            "latency_ms": max(1, int((time.perf_counter() - t0) * 1000)),
            "tested_url": ping_url,
            "via": "ping",
            "error": err_msg,
            "hint": hint,
            "checked_at": checked_at,
        }


def _fixed_domain_status_payload() -> dict[str, Any]:
    cfg = quota_store.get_fixed_domain(include_secret=False)
    info = _inspect_quick_log(NAMED_LOG_FILE) if NAMED_LOG_FILE.exists() else {
        "registered": False, "connections": 0, "protocol": "", "last_error": ""
    }
    running = bool(_NAMED_PROC is not None and _NAMED_PROC.poll() is None)
    _, _, _, _, env_worker = _cf_worker_kv_config()
    return {
        "success": True,
        **cfg,
        "tunnel_running": running,
        "tunnel_registered": bool(running and info.get("registered")),
        "tunnel_connections": int(info.get("connections") or 0) if running else 0,
        "tunnel_protocol": str(info.get("protocol") or _ACTIVE_NAMED_PROTOCOL or "") if running else "",
        "tunnel_last_error": str(info.get("last_error") or ""),
        "tunnel_log_path": str(NAMED_LOG_FILE),
        "env_domain_suffix": DOMAIN_SUFFIX,
        "env_worker_url": f"{env_worker}/v1" if env_worker else "",
    }


@app.get("/__gateway/fixed-domain")
async def fixed_domain_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    return JSONResponse(_fixed_domain_status_payload())


@app.post("/__gateway/fixed-domain/connect")
async def fixed_domain_connect(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)

    try:
        clean_url = _validate_fixed_domain_url(str(body.get("url") or ""))
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)

    raw_mode = str(body.get("mode") or "").strip().lower()
    raw_tok = str(body.get("tunnel_token") or "").strip()
    clear_tok = bool(body.get("clear_token"))
    existing = quota_store.get_fixed_domain(include_secret=True)
    mode = raw_mode if raw_mode in ("external", "cf_tunnel") else (
        "cf_tunnel" if (raw_tok and not clear_tok) else str(existing.get("mode") or "external")
    )
    proto = str(body.get("protocol") or existing.get("protocol") or "auto").strip().lower()
    if proto not in _VALID_CLOUDFLARED_PROTOCOLS:
        proto = "auto"

    effective_tok = "" if clear_tok else (raw_tok if (raw_tok and "*" not in raw_tok) else str(existing.get("tunnel_token") or ""))
    if mode == "cf_tunnel" and not effective_tok:
        return JSONResponse(
            {"success": False, "message": "选择托管 Cloudflare Tunnel 时请填入 Tunnel Token；若走 Nginx/Worker/外部隧道，请选「已有反代/外部隧道」。"},
            status_code=400,
        )

    patch: dict[str, Any] = {
        "url": clean_url,
        "mode": mode,
        "protocol": proto,
        "connected_at": int(time.time()),
        "clear_token": clear_tok,
    }
    if raw_tok and "*" not in raw_tok:
        patch["tunnel_token"] = raw_tok
    quota_store.set_fixed_domain(patch)

    tunnel_start_err = ""
    if mode == "cf_tunnel":
        ok_start, start_err = await asyncio.to_thread(_start_named_tunnel, effective_tok, proto)
        if not ok_start:
            tunnel_start_err = start_err
        else:
            t_info = await asyncio.to_thread(_wait_named_tunnel, 12.0)
            if not t_info.get("registered") and t_info.get("last_error"):
                tunnel_start_err = str(t_info["last_error"])
    else:
        await asyncio.to_thread(_stop_named_tunnels)

    auto_test = body.get("auto_test", True) is not False
    if auto_test:
        check_res = await _probe_fixed_domain(clean_url)
        if tunnel_start_err and not check_res.get("ok"):
            check_res["error"] = f"{tunnel_start_err} | {check_res.get('error') or ''}".strip(" |")
        quota_store.update_fixed_domain_check(check_res)
    elif tunnel_start_err:
        quota_store.update_fixed_domain_check(
            {
                "ok": False,
                "reachable": False,
                "matched_self": False,
                "status_code": 0,
                "latency_ms": 0,
                "tested_url": f"{clean_url}/__gateway/ping",
                "via": "tunnel",
                "error": tunnel_start_err,
                "hint": "请核对 Cloudflare Tunnel Token 是否正确，以及本机是否可连通 Cloudflare 边缘节点。",
                "checked_at": int(time.time()),
            }
        )

    return JSONResponse(_fixed_domain_status_payload())


@app.post("/__gateway/fixed-domain/test")
async def fixed_domain_test(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        raw_body = await request.body()
        body = json.loads(raw_body) if raw_body else {}
    except Exception:
        body = {}
    raw_url = str((body or {}).get("url") or "").strip() if isinstance(body, dict) else ""
    saved = quota_store.get_fixed_domain()
    target_input = raw_url or str(saved.get("url") or "")
    try:
        clean_url = _validate_fixed_domain_url(target_input)
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)

    check_res = await _probe_fixed_domain(clean_url)
    if saved.get("url") and clean_url == str(saved["url"]).rstrip("/"):
        quota_store.update_fixed_domain_check(check_res)
    return JSONResponse({"success": True, "check": check_res, **_fixed_domain_status_payload()})


@app.post("/__gateway/fixed-domain/disconnect")
async def fixed_domain_disconnect(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    await asyncio.to_thread(_stop_named_tunnels)
    quota_store.clear_fixed_domain()
    return JSONResponse(_fixed_domain_status_payload())


@app.get("/__gateway/quick-url")
async def quick_url_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    url = _read_quick_url()
    info = _inspect_quick_log()
    running = bool(_QUICK_PROC is not None and _QUICK_PROC.poll() is None)
    active = running or bool(url)
    acc, ns, tok, key, pub = _cf_worker_kv_config()
    return JSONResponse(
        {
            "success": True,
            "url": url,
            "api_url": f"{url}/v1" if url else "",
            "running": running,
            "registered": bool(active and info["registered"]),
            "connections": int(info["connections"]) if active else 0,
            "protocol": info["protocol"] if active else "",
            "configured_protocol": _cloudflared_protocol(),
            "cloudflared_proxy": _cloudflared_proxy() or "direct",
            "last_error": info["last_error"],
            "log_path": str(_active_quick_log_file()),
            "logs_dir": str(_gateway_logs_dir()),
            "worker_url": f"{pub}/v1" if pub else "",
            "worker_configured": bool(acc and ns and tok),
            "worker_kv_key": key,
            "worker_kv_msg": _CF_LAST_KV_MSG,
        }
    )


@app.post("/__gateway/quick-url/stop")
async def quick_url_stop(request: Request) -> Response:
    global _ACTIVE_QUICK_PROTOCOL
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    await asyncio.to_thread(_stop_quick_tunnels)
    _ACTIVE_QUICK_PROTOCOL = ""
    for path in (QUICK_URL_FILE, QUICK_LOG_FILE, _ACTIVE_QUICK_LOG):
        if path is None:
            continue
        for p in (path, _quick_stderr_log_path(path)):
            try:
                p.unlink()
            except (FileNotFoundError, OSError):
                pass
    return JSONResponse({"success": True})


@app.post("/__gateway/quick-url/rotate")
async def quick_url_rotate(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    req_proto: str | None = None
    try:
        raw_body = await request.body()
        if raw_body:
            body = json.loads(raw_body)
            if isinstance(body, dict) and body.get("protocol") is not None:
                p = str(body.get("protocol") or "").strip().lower()
                if p:
                    if p not in _VALID_CLOUDFLARED_PROTOCOLS:
                        return JSONResponse(
                            {"success": False, "message": "协议仅支持 auto、quic 或 http2"},
                            status_code=400,
                        )
                    req_proto = p
    except Exception:
        pass
    from_quick = _host_of(request).endswith(".trycloudflare.com")
    delay = 5.0 if from_quick else 0.0
    if req_proto is not None:
        url, err = await asyncio.to_thread(_rotate_quick_tunnel, delay, req_proto)
    else:
        url, err = await asyncio.to_thread(_rotate_quick_tunnel, delay)
    if not url:
        status = 503 if "未检测到 cloudflared" in err or "启动 cloudflared 失败" in err else 504
        return JSONResponse(
            {
                "success": False,
                "message": err,
                "log_path": str(_active_quick_log_file()),
                "logs_dir": str(_gateway_logs_dir()),
            },
            status_code=status,
        )
    portal_url = f"{url}/portal-{_admin_portal_token()}"
    kv_synced, kv_msg = await asyncio.to_thread(_sync_cf_worker_kv, url)
    _acc, _ns, _tok, _key, pub = _cf_worker_kv_config()
    info = _inspect_quick_log()
    return JSONResponse(
        {
            "success": True,
            "url": url,
            "api_url": f"{url}/v1",
            "portal_url": portal_url,
            "rotated_from_quick": from_quick,
            "registered": bool(info["registered"]),
            "protocol": info["protocol"] or req_proto or _ACTIVE_QUICK_PROTOCOL or _cloudflared_protocol(),
            "connections": int(info["connections"]),
            "kv_synced": kv_synced,
            "kv_message": kv_msg,
            "worker_url": f"{pub}/v1" if pub else "",
        }
    )


CF_WORKER_GUIDE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>0 元固定入口教程（Cloudflare Worker + KV / 免费域名绑 CF） - Egg Relay</title>
<style>
  :root { --bg: #f5f7fa; --card: #fff; --border: #e5e7eb; --text: #111827; --muted: #6b7280; --brand: #2563eb; --code-bg: #0f172a; --code-fg: #e2e8f0; --warn-bg: #fffbeb; --warn-bd: #fde68a; --warn-fg: #92400e; }
  :root[data-theme="dark"] { color-scheme: dark; --bg: #0b1120; --card: #111827; --border: #283548; --text: #f1f5f9; --muted: #94a3b8; --warn-bg: rgba(245,158,11,.14); --warn-bd: rgba(245,158,11,.35); --warn-fg: #fcd34d; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.65; padding: 24px 16px 48px; }
  .wrap { max-width: 860px; margin: 0 auto; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 18px 22px; margin-bottom: 16px; }
  h1 { margin: 0 0 8px; font-size: 21px; }
  h2 { margin: 0 0 10px; font-size: 16px; }
  h3 { margin: 14px 0 6px; font-size: 14px; }
  p, li { font-size: 13.5px; }
  .muted { color: var(--muted); font-size: 12.5px; }
  .warn-box { background: var(--warn-bg); border: 1px solid var(--warn-bd); color: var(--warn-fg); border-radius: 10px; padding: 10px 14px; font-size: 13px; margin-bottom: 14px; }
  pre { background: var(--code-bg); color: var(--code-fg); padding: 12px 14px; border-radius: 10px; overflow-x: auto; font-size: 12px; line-height: 1.5; margin: 8px 0; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12.5px; padding: 1px 5px; border-radius: 5px; background: rgba(148,163,184,.18); }
  pre code { background: transparent; padding: 0; }
  .btn { padding: 6px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--card); color: var(--text); font-size: 12px; cursor: pointer; font-weight: 600; }
  .btn.primary { background: var(--brand); border-color: var(--brand); color: #fff; }
  .top-row { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="top-row">
      <h1>Cloudflare Worker + KV / 免费域名绑 CF（0 元固定入口教程）</h1>
      <button type="button" class="btn" onclick="history.length>1?history.back():location.replace('/admin')">返回控制台</button>
    </div>
    <p class="muted">解决开启 <b>InstaBox 自动重启保活</b> 或服务器重启后 <code>*.trycloudflare.com</code> 临时地址更换、朋友客户端必须反复改 URL 的痛点（对应仓库文档 <code>docs/CF_WORKER_FIXED_URL_GUIDE.md</code>）。</p>
    <div class="warn-box">
      <b>为什么要配固定入口？</b> 每次 InstaBox 重启或人工更换临时隧道，旧的 <code>*.trycloudflare.com</code> 会立刻 404 作废。把前端入口固定成 <b>Cloudflare Worker</b> 或 <b>免费域名绑 Cloudflare</b> 后，重启再换地址也不用通知朋友改客户端。
    </div>
  </div>

  <div class="card">
    <h2>方案 A：0 元免域名（Cloudflare Worker + Workers KV 自动同步）</h2>
    <ol>
      <li>登录 <a href="https://dash.cloudflare.com/" target="_blank" rel="noopener noreferrer">Cloudflare Dashboard</a> → <b>Storage & Databases → Workers KV → Create instance</b>，名字填 <code>EGG_RELAY_KV</code>，记下 <b>Namespace ID</b>。</li>
      <li>进入 <b>Workers & Pages → Create Worker</b>（如叫 <code>egg-relay</code>），进 <b>Settings → Bindings → Add → KV Namespace</b>，变量名严格填 <code>RELAY_KV</code>，绑定到刚才的 <code>EGG_RELAY_KV</code>。</li>
      <li>点 <b>Edit code</b> 粘贴下面代码并部署（只转发 <code>/v1/*</code> 与 <code>/my</code>，后台入口一律返回 <code>404</code>）：</li>
    </ol>
    <div class="top-row"><b>Worker 代码</b><button type="button" class="btn primary" onclick="cp('wcode', this)">一键复制代码</button></div>
    <pre id="wcode">export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;
    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
          "Access-Control-Allow-Headers": "*",
          "Access-Control-Max-Age": "86400",
        },
      });
    }
    const allow = path === "/" || path === "/healthz" || path === "/my" || path === "/__gateway/my-quota" || path === "/v1" || path.startsWith("/v1/");
    if (!allow) return new Response(JSON.stringify({ error: "not found" }), { status: 404, headers: { "content-type": "application/json" } });
    const origin = (await env.RELAY_KV.get("ORIGIN_URL") || "").trim().replace(/\/+$/, "");
    if (!/^https:\/\/[a-z0-9-]+\.trycloudflare\.com$/i.test(origin)) {
      return new Response(JSON.stringify({ error: { message: "ORIGIN_URL 尚未就绪" } }), { status: 503, headers: { "content-type": "application/json" } });
    }
    if (path === "/") return new Response(`API: ${url.origin}/v1\nQuota: ${url.origin}/my\n`, { status: 200 });
    const headers = new Headers(request.headers);
    headers.set("Host", new URL(origin).host);
    ["cf-connecting-ip", "cf-ipcountry", "cf-ray", "cf-visitor"].forEach(k => headers.delete(k));
    const init = { method: request.method, headers, redirect: "manual" };
    if (request.method !== "GET" && request.method !== "HEAD") init.body = request.body;
    return fetch(origin + path + url.search, init);
  }
};</pre>
    <ol start="4">
      <li>右上角头像 → <b>My Profile → API Tokens → Create Custom Token</b>，给与权限 <code>Account → Workers KV Storage → Edit</code>，保存复制 <b>API Token</b>，并在网页 URL <code>dash.cloudflare.com/&lt;Account_ID&gt;/...</code> 复制 <b>Account ID</b>。</li>
      <li>把下面配置填入部署目录 <code>.env</code>（重启 <code>start.sh</code> 与管理台刷新隧道时会自动更新 KV）：</li>
    </ol>
    <div class="top-row"><b>.env 配置片段</b><button type="button" class="btn primary" onclick="cp('envcode', this)">复制 .env 配置</button></div>
    <pre id="envcode">CF_KV_ACCOUNT_ID=你的Cloudflare_Account_ID
CF_KV_NAMESPACE_ID=你的KV_Namespace_ID
CF_KV_API_TOKEN=仅含Workers_KV_Edit权限的Token
CF_KV_KEY_NAME=ORIGIN_URL
CF_WORKER_PUBLIC_URL=https://egg-relay.你的子域.workers.dev</pre>
  </div>

  <div class="card">
    <h2>方案 B：用免费域名绑定 Cloudflare（国内直连更稳 · 永不换地址）</h2>
    <p>若部分国内宽带直连 <code>*.workers.dev</code> 偏慢，可先申请一个支持自定义 NS 的免费域名 / 二级域名（如支持托管第三方 NS 的 DigitalPlat <code>dpdns.org</code>、<code>qzz.io</code>、EU.org / ClouDNS 等，以各站点开放注册为准），接入 Cloudflare Free 套餐（$0/月）：</p>
    <ol>
      <li>在 Cloudflare 点击 <b>Add a domain</b> 添加该免费域名（选 Free $0），按页面提示把域名商处的 Nameserver（NS）改成 Cloudflare 提供的两台 <code>*.ns.cloudflare.com</code>，等待激活为 Active。</li>
      <li><b>二选一接入方式</b>：
        <ul>
          <li><b>接法 B1（推荐省心 · Worker 自定义域 Custom Domain）</b>：保持方案 A 的 KV 自动同步不变，打开 Worker → <b>Settings → Domains & Routes → Add → Custom Domain</b> 填入如 <code>api.你的免费域名</code>。朋友以后写死 <code>https://api.你的免费域名/v1</code>，既摆脱 <code>workers.dev</code> 限制，又不用配本地隧道 JSON。</li>
          <li><b>接法 B2（最稳 · Cloudflare Named Tunnel 固定隧道，不用 KV）</b>：在 Cloudflare <b>Zero Trust → Networks → Tunnels</b> 创建隧道，下载 <code>config.yml</code> 与 <code>&lt;UUID&gt;.json</code> 放到 <code>cloudflared/</code> 并配置 <code>admin.&lt;域名&gt;</code> 与 <code>*.&lt;域名&gt;</code> 指向 <code>http://127.0.0.1:3001</code>，并在 <code>.env</code> 设置 <code>RELAY_DOMAIN</code> 与 <code>GATEWAY_DOMAIN_SUFFIX=.你的免费域名</code>。重启彻底不再走临时隧道。</li>
        </ul>
      </li>
    </ol>
  </div>
</div>
<script>
try {
  const saved = JSON.parse(localStorage.getItem('egg_admin_appearance_v1') || '{}');
  if (saved && saved.mode === 'dark') document.documentElement.setAttribute('data-theme', 'dark');
} catch {}
function cp(id, btn) {
  const text = document.getElementById(id)?.textContent || '';
  navigator.clipboard.writeText(text).then(() => {
    const old = btn.textContent;
    btn.textContent = '已复制';
    setTimeout(() => { btn.textContent = old; }, 1400);
  });
}
</script>
</body>
</html>"""


@app.get("/__gateway/guide/cf-worker")
async def cf_worker_guide_page(request: Request) -> Response:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _admin_cookie_ok(request):
        return RedirectResponse(url="/login", status_code=302)
    return HTMLResponse(CF_WORKER_GUIDE_HTML, headers={"Cache-Control": "no-store"})



async def _fetch_known_models() -> list[str]:
    """配额页面要展示的模型清单：缓存未过期时直接复用，否则刷新上游 /v1/models。"""
    ids = list(_MODELS_CACHE.get("ids") or [])
    at = float(_MODELS_CACHE.get("at") or 0.0)
    if ids and (time.time() - at) < _MODELS_TTL:
        return _dedup_models(ids)
    if _client is not None:
        try:
            r = await _client.get(
                f"{UPSTREAM}/v1/models",
                headers=_upstream_headers({}),
                timeout=8.0,
            )
            if r.status_code == 200:
                j = json.loads(r.content.decode("utf-8"))
                items = j.get("data") if isinstance(j, dict) else None
                if isinstance(items, list):
                    fetched = [
                        str(m.get("id"))
                        for m in items
                        if isinstance(m, dict) and m.get("id")
                    ]
                    if fetched:
                        _MODELS_CACHE["ids"] = fetched
                        _MODELS_CACHE["at"] = time.time()
                        return _dedup_models(fetched)
        except Exception:
            pass
    return _dedup_models(_known_models())


def _known_models() -> list[str]:
    """同步兜底模型清单：优先用运行时缓存。"""
    ids = list(_MODELS_CACHE.get("ids") or [])
    if ids:
        return _dedup_models(ids)
    return []


def _load_token_index() -> tuple[dict[str, dict[str, str]], bool]:
    """优先读原生 token_store；若指定了 GATEWAY_NEWAPI_DB（测试/迁移）则兼容读取。"""
    db = (os.getenv("GATEWAY_NEWAPI_DB") or "").strip()
    if db and Path(db).is_file():
        out: dict[str, dict[str, str]] = {}
        try:
            import sqlite3

            with contextlib.closing(sqlite3.connect(db, timeout=5.0)) as c:
                try:
                    rows = c.execute(
                        "select name, key from tokens where deleted_at is null"
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = c.execute("select name, key from tokens").fetchall()
            for name, key in rows:
                if not key:
                    continue
                full = "sk-" + str(key)
                kid = hashlib.sha256(full.encode("utf-8")).hexdigest()[:16]
                out[kid] = {"name": str(name or ""), "key": full}
            return out, True
        except Exception:
            pass
    return token_store.index_active(), True


def _token_index() -> dict[str, dict[str, str]]:
    """建立活跃 key_id -> {name, key} 映射。"""
    out, _ = _load_token_index()
    return out


def _token_display_index() -> dict[str, dict[str, Any]]:
    """tokens 全量的 key_id -> {name, deleted}，用于缓存与日志展示。"""
    db = (os.getenv("GATEWAY_NEWAPI_DB") or "").strip()
    if db and Path(db).is_file():
        out: dict[str, dict[str, Any]] = {}
        try:
            import sqlite3

            with contextlib.closing(sqlite3.connect(db, timeout=5.0)) as c:
                rows = c.execute("select name, key, deleted_at from tokens").fetchall()
            for name, key, deleted_at in rows:
                if not key:
                    continue
                kid = hashlib.sha256(("sk-" + str(key)).encode("utf-8")).hexdigest()[:16]
                out[kid] = {"name": str(name or "").strip(), "deleted": bool(deleted_at)}
            return out
        except Exception:
            pass
    return token_store.display_index()


def _all_token_names() -> dict[str, str]:
    """tokens 表全量（含已软删除）的 key_id -> name，仅用于日志显示真实名字。"""
    return {
        kid: str(info["name"])
        for kid, info in _token_display_index().items()
        if info.get("name")
    }


_ADMIN_QUOTA_FLOOR = 500_000_000_000
_ADMIN_QUOTA_TARGET = 5_000_000_000_000


def _ensure_admin_unlimited_quota(db_path: str | None = None) -> int:
    """确保 New API 数据库中管理员账号（role >= 10）永不因钱包额度归零而受阻。"""
    try:
        import sqlite3

        db = db_path or os.getenv("GATEWAY_NEWAPI_DB") or "./new-api/one-api.db"
        if not Path(db).is_file():
            return 0
        c = sqlite3.connect(db, timeout=5.0)
        try:
            cur = c.execute(
                "UPDATE users SET quota = ? WHERE role >= 10 AND (quota IS NULL OR quota < ?)",
                (_ADMIN_QUOTA_TARGET, _ADMIN_QUOTA_FLOOR),
            )
            changed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            if changed:
                c.commit()
            return changed
        finally:
            c.close()
    except Exception:
        return 0


_TOKEN_IDX_CACHE: dict[str, Any] = {"at": 0.0, "data": {}}


def _token_index_cached() -> dict[str, dict[str, str]]:
    now = time.time()
    if now - float(_TOKEN_IDX_CACHE["at"]) > 60:
        _ensure_admin_unlimited_quota()
        _TOKEN_IDX_CACHE["data"] = _token_index()
        _TOKEN_IDX_CACHE["at"] = now
    return _TOKEN_IDX_CACHE["data"]


def _key_label(api_key: str) -> tuple[str, str]:
    """返回 (key_id, 显示名)。"""
    kid = quota_store.key_id(api_key)
    info = _token_index_cached().get(kid) or {}
    return kid, (info.get("name") or quota_store.key_preview(api_key))


def _dedup_models(known: list[str]) -> list[str]:
    """把 流式扛截断- / 抗截断- 折叠成基础模型名，去重后按名称排序。"""
    out: list[str] = []
    for m in known:
        base = cache_store._base_model(m)
        if base and base not in out:
            out.append(base)
    return sorted(out)


@app.get("/__gateway/quota/model-defaults")
async def quota_model_defaults_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    cfg = quota_store.get_model_defaults()
    aliases = quota_store.get_model_aliases()
    rows = []
    for m in await _fetch_known_models():
        custom = cfg["model_defaults"].get(m)
        rows.append(
            {
                "model": m,
                "alias": aliases.get(m, ""),
                "custom": custom,
                "effective": (custom if custom is not None else cfg["fallback_default"]),
            }
        )
    return JSONResponse(
        {
            "success": True,
            "rows": rows,
            "model_aliases": aliases,
            "fallback_default": cfg["fallback_default"],
            "quota_refresh": quota_store.describe_refresh_state(None),
        }
    )


@app.get("/api/model-aliases")
@app.get("/__gateway/model-aliases")
async def api_model_aliases_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    return JSONResponse({"success": True, "model_aliases": quota_store.get_model_aliases()})


@app.put("/api/model-aliases")
@app.post("/api/model-aliases")
@app.post("/__gateway/model-aliases")
async def api_model_aliases_set(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    raw_map = body.get("model_aliases") if "model_aliases" in body else body.get("aliases")
    merge = bool(body.get("merge", False))
    if raw_map is None:
        raw_map = {k: v for k, v in body.items() if k not in ("merge",)}
    try:
        saved = quota_store.set_model_aliases(raw_map, merge=merge)
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    return JSONResponse({"success": True, "model_aliases": saved})


@app.get("/__gateway/quota/model-aliases")
async def quota_key_model_aliases_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    key = (request.query_params.get("key") or "").strip()
    if not key:
        return JSONResponse({"success": False, "message": "缺少 key 参数"}, status_code=400)
    return JSONResponse(
        {
            "success": True,
            "key_id": quota_store.key_id(key),
            "model_aliases": quota_store.get_key_model_aliases(key),
            "global_model_aliases": quota_store.get_model_aliases(),
            "effective_model_aliases": quota_store.resolve_model_aliases(key),
        }
    )


@app.post("/__gateway/quota/model-aliases")
async def quota_key_model_aliases_set(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    key = str(body.get("key") or "").strip()
    if not key:
        return JSONResponse({"success": False, "message": "缺少 key 参数"}, status_code=400)
    raw_map = body.get("model_aliases") if "model_aliases" in body else body.get("aliases")
    if raw_map is None and "model" in body:
        raw_map = {str(body.get("model") or ""): body.get("alias")}
    if not isinstance(raw_map, dict):
        return JSONResponse({"success": False, "message": "缺少 model_aliases 参数"}, status_code=400)
    merge = bool(body.get("merge", True))
    try:
        saved = quota_store.set_key_model_aliases(key, raw_map, merge=merge)
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    return JSONResponse(
        {
            "success": True,
            "key_id": quota_store.key_id(key),
            "model_aliases": saved,
            "effective_model_aliases": quota_store.resolve_model_aliases(key),
        }
    )


@app.post("/__gateway/quota/model-defaults")
async def quota_model_defaults_set(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)

    # 设置兜底默认值
    if "fallback_default" in body:
        raw_fb = body["fallback_default"]
        if isinstance(raw_fb, bool):
            return JSONResponse({"success": False, "message": "必须是整数"}, status_code=400)
        try:
            n = int(raw_fb)
        except Exception:
            return JSONResponse({"success": False, "message": "必须是整数"}, status_code=400)
        quota_store.set_fallback_default(n)

    # 批量设置模型默认配额（admin_ui.py 提交格式：{"models": {model: val_or_null, ...}}）
    if "models" in body and body["models"] is not None:
        models_map = body["models"]
        if not isinstance(models_map, dict):
            return JSONResponse({"success": False, "message": "models 必须是对象"}, status_code=400)
        parsed_models: list[tuple[str, int | None]] = []
        for raw_m, raw_v in models_map.items():
            m_name = str(raw_m or "").strip()
            if not m_name:
                continue
            if raw_v is None or (isinstance(raw_v, str) and raw_v.strip() == ""):
                parsed_models.append((m_name, None))
            else:
                if isinstance(raw_v, bool):
                    return JSONResponse({"success": False, "message": "必须是整数"}, status_code=400)
                try:
                    n = int(raw_v)
                except Exception:
                    return JSONResponse({"success": False, "message": "必须是整数"}, status_code=400)
                parsed_models.append((m_name, n))
        for m_name, val in parsed_models:
            quota_store.set_model_default(m_name, val)

    model = str(body.get("model") or "").strip()
    if model:
        raw = body.get("n", None)
        if raw is None or (isinstance(raw, str) and raw.strip() == ""):
            quota_store.set_model_default(model, None)
        else:
            if isinstance(raw, bool):
                return JSONResponse({"success": False, "message": "必须是整数"}, status_code=400)
            try:
                n = int(raw)
            except Exception:
                return JSONResponse({"success": False, "message": "必须是整数"}, status_code=400)
            quota_store.set_model_default(model, n)

    cfg = quota_store.get_model_defaults()
    rows = []
    for m in await _fetch_known_models():
        custom = cfg["model_defaults"].get(m)
        rows.append(
            {
                "model": m,
                "custom": custom,
                "effective": (custom if custom is not None else cfg["fallback_default"]),
            }
        )
    return JSONResponse(
        {
            "success": True,
            "rows": rows,
            "fallback_default": cfg["fallback_default"],
            "quota_refresh": quota_store.describe_refresh_state(None),
        }
    )


@app.get("/__gateway/quota/refresh-config")
async def quota_refresh_config_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    key = (request.query_params.get("key") or "").strip() or None
    return JSONResponse(
        {"success": True, "refresh": quota_store.describe_refresh_state(key)}
    )


@app.post("/__gateway/quota/refresh-config")
async def quota_refresh_config_set(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    key = str(body.get("key") or "").strip()
    patch: dict[str, Any] = {}
    if "mode" in body and body.get("mode") is not None:
        mode = str(body.get("mode") or "").strip().lower()
        allowed_modes = ("inherit", "daily", "interval", "never") if key else ("daily", "interval", "never")
        if mode not in allowed_modes:
            return JSONResponse({"success": False, "message": "无效的刷新模式"}, status_code=400)
        patch["mode"] = mode
    if "daily_time" in body and body.get("daily_time") is not None:
        raw_t = str(body.get("daily_time") or "").strip()
        if ":" not in raw_t:
            return JSONResponse({"success": False, "message": "时间格式应为 HH:MM"}, status_code=400)
        try:
            hh, mm = (int(x) for x in raw_t.split(":", 1))
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError("range")
        except Exception:
            return JSONResponse({"success": False, "message": "时间格式应为 HH:MM (00:00~23:59)"}, status_code=400)
        patch["daily_time"] = f"{hh:02d}:{mm:02d}"
    if "interval_seconds" in body and body.get("interval_seconds") is not None:
        raw_iv = body.get("interval_seconds")
        if isinstance(raw_iv, bool):
            return JSONResponse({"success": False, "message": "刷新间隔必须是整数秒"}, status_code=400)
        try:
            iv = int(raw_iv)
        except Exception:
            return JSONResponse({"success": False, "message": "刷新间隔必须是整数秒"}, status_code=400)
        if iv < 60:
            return JSONResponse({"success": False, "message": "刷新间隔至少 60 秒"}, status_code=400)
        patch["interval_seconds"] = iv

    if key:
        quota_store.set_key_refresh_config(key, patch)
        known = await _fetch_known_models()
        return JSONResponse({"success": True, **quota_store.summary(key, known)})
    info = quota_store.set_refresh_config(patch)
    return JSONResponse({"success": True, "quota_refresh": info})


@app.get("/__gateway/quota/keys")
async def quota_keys(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    keys = quota_store.list_all_keys()
    idx, db_ok = _load_token_index()
    if db_ok:
        keys = [k for k in keys if k["key_id"] in idx]
    for k in keys:
        info = idx.get(k["key_id"]) or {}
        k["name"] = info.get("name") or ""
        k["key"] = info.get("key") or ""
    # 把 New API 里有、但还没被调用过的密钥也补进来，方便提前设配额
    seen = {k["key_id"] for k in keys}
    for kid, info in idx.items():
        if kid in seen:
            continue
        keys.append(
            {
                "key_id": kid,
                "name": info.get("name") or "",
                "key": info.get("key") or "",
                "preview": quota_store.key_preview(info.get("key") or ""),
                "default": quota_store.default_quota(),
                "custom_models": 0,
                "total_used": 0,
                "updated_at": 0,
            }
        )
    return JSONResponse({"success": True, "keys": keys})


@app.get("/__gateway/quota")
async def quota_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    key = (request.query_params.get("key") or "").strip()
    if not key:
        return JSONResponse({"success": False, "message": "缺少 key"}, status_code=400)
    known = await _fetch_known_models()
    data = quota_store.summary(key, known)
    return JSONResponse({"success": True, **data})


@app.post("/__gateway/quota/default")
async def quota_set_default(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    key = str(body.get("key") or "").strip()
    if not key:
        return JSONResponse({"success": False, "message": "缺少 key"}, status_code=400)
    raw_n = body.get("n", None)
    if raw_n is None or (isinstance(raw_n, str) and raw_n.strip() == ""):
        quota_store.set_default(key, None)
    else:
        if isinstance(raw_n, bool):
            return JSONResponse({"success": False, "message": "次数必须是整数"}, status_code=400)
        try:
            n = int(raw_n)
        except Exception:
            return JSONResponse({"success": False, "message": "次数必须是整数"}, status_code=400)
        quota_store.set_default(key, n)
    known = await _fetch_known_models()
    return JSONResponse({"success": True, **quota_store.summary(key, known)})


@app.post("/__gateway/quota/model")
async def quota_set_model(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    key = str(body.get("key") or "").strip()
    model = str(body.get("model") or "").strip()
    if not key or not model:
        return JSONResponse({"success": False, "message": "缺少 key 或 model"}, status_code=400)

    known = await _fetch_known_models()
    # n 为空 / null 表示「取消该模型的个性化，回落到默认」
    raw = body.get("n", None)
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        quota_store.remove_model(key, model)
    else:
        if isinstance(raw, bool):
            return JSONResponse({"success": False, "message": "次数必须是整数"}, status_code=400)
        try:
            n = int(raw)
        except Exception:
            return JSONResponse({"success": False, "message": "次数必须是整数"}, status_code=400)
        quota_store.set_model(key, model, n)
    return JSONResponse({"success": True, **quota_store.summary(key, known)})


@app.post("/__gateway/quota/reset")
async def quota_reset(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        body = {}
    key = str(body.get("key") or "").strip()
    if not key:
        return JSONResponse({"success": False, "message": "缺少 key"}, status_code=400)
    model = body.get("model")
    quota_store.reset(key, str(model) if model else None)
    known = await _fetch_known_models()
    return JSONResponse({"success": True, **quota_store.summary(key, known)})


QUOTA_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>模型次数配额</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;padding:36px 20px;background:#f5f6f8;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:#1a1a1a}
.wrap{max-width:860px;margin:0 auto}
h1{font-size:24px;font-weight:600;margin-bottom:6px}
.desc{font-size:13px;color:#6b7280;margin-bottom:24px}
.card{background:#fff;border-radius:14px;padding:22px;margin-bottom:16px;box-shadow:0 2px 12px rgba(0,0,0,.05)}
.label{font-size:13px;color:#6b7280;margin-bottom:8px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
select,input{height:40px;padding:0 12px;font-size:14px;border:1px solid #dcdfe6;border-radius:9px;outline:none;background:#fff}
select{min-width:260px}
input:focus,select:focus{border-color:#3b82f6}
input[type=number]{width:110px}
button{height:40px;padding:0 16px;font-size:13px;font-weight:500;border:none;border-radius:9px;cursor:pointer}
.b1{background:#3b82f6;color:#fff}.b1:hover{background:#2563eb}
.b2{background:#eef2ff;color:#3b82f6}.b2:hover{background:#e0e7ff}
.b3{background:#f3f4f6;color:#374151}.b3:hover{background:#e5e7eb}
table{width:100%;border-collapse:collapse;margin-top:6px}
th,td{padding:11px 8px;text-align:left;font-size:13px;border-bottom:1px solid #f0f1f3}
th{font-size:12px;color:#6b7280;font-weight:500}
td.mono{font-family:ui-monospace,Menlo,monospace;font-size:12.5px}
.tag{display:inline-block;padding:1px 7px;border-radius:5px;font-size:11px;margin-left:6px}
.tag-c{background:#eef2ff;color:#3b82f6}
.tag-d{background:#f3f4f6;color:#9ca3af}
.bar{height:5px;border-radius:3px;background:#eef0f3;overflow:hidden;margin-top:5px;width:120px}
.bar>i{display:block;height:100%;background:#3b82f6}
.bar.warn>i{background:#f59e0b}
.bar.danger>i{background:#ef4444}
.msg{font-size:13px;min-height:18px;margin-top:10px}
.ok{color:#10b981}.err{color:#ef4444}
.hint{font-size:12px;color:#9ca3af;margin-top:12px;line-height:1.7}
@media (prefers-color-scheme:dark){
body{background:#141414;color:#e5e5e5}
.card{background:#1e1e1e;box-shadow:0 2px 12px rgba(0,0,0,.4)}
select,input{background:#262626;border-color:#3a3a3a;color:#e5e5e5}
th,td{border-bottom-color:#2a2a2a}
.b3{background:#2a2a2a;color:#d1d5db}
.bar{background:#2a2a2a}
.desc,.label,.hint,th{color:#8b8f96}
}
</style>
</head>
<body>
<div class="wrap">
  <a href="/dashboard/overview" style="display:inline-block;margin-bottom:14px;font-size:13px;color:#3b82f6;text-decoration:none">&#8592; 返回控制台</a>
  <h1>模型次数配额</h1>
  <p class="desc">按密钥给每个模型单独设次数；留空表示用「默认次数」。缓存回放不计次。</p>

  <div class="card">
    <div class="label">选择密钥</div>
    <div class="row">
      <select id="keySel"></select>
      <button class="b3" onclick="reloadKeys()">刷新</button>
    </div>
    <div class="row" style="margin-top:14px">
      <span class="label" style="margin:0">默认次数</span>
      <input type="number" id="defInp" placeholder="100">
      <button class="b1" onclick="saveDefault()">保存默认</button>
      <button class="b2" onclick="resetAll()">重置全部已用</button>
    </div>
    <div class="msg" id="msg"></div>
  </div>

  <div class="card">
    <div class="label">模型默认配额（新建密钥自动继承这套）</div>
    <div class="row" style="margin-bottom:14px">
      <span class="label" style="margin:0">兜底默认</span>
      <input type="number" id="fallbackInp" placeholder="100">
      <button class="b1" onclick="saveFallback()">保存兜底</button>
    </div>
    <table>
      <thead><tr><th>模型</th><th>默认配额</th><th>说明</th></tr></thead>
      <tbody id="defaultTbody"><tr><td colspan="3" style="color:#9ca3af">加载中...</td></tr></tbody>
    </table>
    <div class="hint">
      这里设的是<b>所有密钥共享</b>的模型默认值。留空 = 跟随「兜底默认」。<br>
      单个密钥还能在下面的表格里再单独覆盖，覆盖优先于这里。
    </div>
  </div>

  <div class="card">
    <div class="label">各模型配额</div>
    <table>
      <thead><tr><th>模型</th><th>上限</th><th>已用</th><th>剩余</th><th></th></tr></thead>
      <tbody id="tbody"><tr><td colspan="5" style="color:#9ca3af">加载中...</td></tr></tbody>
    </table>
    <div class="hint">
      「上限」留空 = 跟随默认次数。填 -1 = 该模型不限次数。<br>
      改完立即生效，无需重启。点「重置」只清该模型的已用计数。
    </div>
  </div>
</div>
<script>
var curKey = '';
function msg(t, ok){
  var m=document.getElementById('msg');
  m.textContent=t; m.className='msg '+(ok===false?'err':'ok');
}
async function api(path, opt){
  var r = await fetch(path, opt);
  return await r.json();
}
async function reloadKeys(){
  var j = await api('/__gateway/quota/keys');
  var sel = document.getElementById('keySel');
  var keys = (j.keys||[]);
  if(!keys.length){
    sel.innerHTML = '<option value="">（还没有任何密钥被使用过）</option>';
    return;
  }
  var html='';
  keys.forEach(function(k){
    var label = (k.name || k.preview || k.key_id) + '  ·  已用 ' + k.total_used;
    html += '<option value="' + (k.key || k.preview || k.key_id) + '">' + label + '</option>';
  });
  sel.innerHTML = html;
  if(!curKey) curKey = keys[0].key || keys[0].preview || keys[0].key_id;
  sel.value = curKey;
  sel.onchange = function(){ curKey = sel.value; loadQuota(); };
  loadQuota();
}
async function loadQuota(){
  if(!curKey){ return; }
  var j = await api('/__gateway/quota?key=' + encodeURIComponent(curKey));
  if(!j.success){ msg(j.message||'读取失败', false); return; }
  document.getElementById('defInp').value = j.default;
  render(j.rows);
}
function render(rows){
  var tb = document.getElementById('tbody');
  if(!rows || !rows.length){
    tb.innerHTML = '<tr><td colspan="5" style="color:#9ca3af">还没有调用记录</td></tr>';
    return;
  }
  var html='';
  rows.forEach(function(r){
    var q = r.quota;
    var unlimited = (q === -1);
    var pct = unlimited ? 0 : (q>0 ? Math.min(100, Math.round(r.used*100/q)) : 100);
    var cls = unlimited ? '' : (pct>=100 ? 'danger' : (pct>=80 ? 'warn' : ''));
    var remainTxt = unlimited ? '不限' : r.remaining;
    var srcLabel = r.source === 'personal' ? '个性化' : (r.source === 'model_default' ? '模型默认' : '兜底');
    var tagCls = r.source === 'personal' ? 'tag-c' : 'tag-d';
    var tag = '<span class="tag ' + tagCls + '">' + srcLabel + '</span>';
    html += '<tr>'
      + '<td class="mono">' + r.model + tag + '</td>'
      + '<td><input type="number" data-model="' + r.model + '" value="' + (r.personal ? q : '') + '" placeholder="' + q + '" style="width:96px"></td>'
      + '<td>' + r.used + '<div class="bar ' + cls + '"><i style="width:' + pct + '%"></i></div></td>'
      + '<td>' + remainTxt + '</td>'
      + '<td><button class="b3" data-reset="' + r.model + '">重置</button></td>'
      + '</tr>';
  });
  tb.innerHTML = html;
  tb.querySelectorAll('input[data-model]').forEach(function(inp){
    inp.onchange = function(){ saveModel(inp.dataset.model, inp.value); };
  });
  tb.querySelectorAll('button[data-reset]').forEach(function(btn){
    btn.onclick = function(){ resetOne(btn.dataset.reset); };
  });
}
async function loadModelDefaults(){
  var j = await api('/__gateway/quota/model-defaults');
  if(!j.success) return;
  document.getElementById('fallbackInp').value = j.fallback_default;
  var tb = document.getElementById('defaultTbody');
  var html = '';
  (j.rows||[]).forEach(function(r){
    var isCustom = (r.custom !== null && r.custom !== undefined);
    html += '<tr>'
      + '<td class="mono">' + r.model + '</td>'
      + '<td><input type="number" data-dm="' + r.model + '" value="' + (isCustom ? r.custom : '') + '" placeholder="' + r.effective + '" style="width:110px"></td>'
      + '<td style="font-size:12px;color:#8b8f96">' + (isCustom ? '自定义' : '跟随兜底 ' + r.effective) + '</td>'
      + '</tr>';
  });
  tb.innerHTML = html || '<tr><td colspan="3" style="color:#9ca3af">无模型</td></tr>';
  tb.querySelectorAll('input[data-dm]').forEach(function(inp){
    inp.onchange = function(){ saveModelDefault(inp.dataset.dm, inp.value); };
  });
}
async function saveModelDefault(model, val){
  var j = await api('/__gateway/quota/model-defaults', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({model: model, n: (val===''? null : parseInt(val,10))})});
  if(j.success){ loadModelDefaults(); load(); msg(model + ' 的默认配额已更新'); }
  else { msg(j.message||'保存失败', false); }
}
async function saveFallback(){
  var v = document.getElementById('fallbackInp').value;
  var j = await api('/__gateway/quota/model-defaults', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({fallback_default: (v===''?100:parseInt(v,10))})});
  if(j.success){ loadModelDefaults(); load(); msg('兜底默认已更新'); }
  else { msg(j.message||'保存失败', false); }
}
async function saveDefault(){
  var v = document.getElementById('defInp').value;
  var j = await api('/__gateway/quota/default', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({key: curKey, n: v===''?100:parseInt(v,10)})});
  if(j.success){ document.getElementById('defInp').value=j.default; render(j.rows); msg('默认次数已保存'); }
  else { msg(j.message||'保存失败', false); }
}
async function saveModel(model, val){
  var j = await api('/__gateway/quota/model', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({key: curKey, model: model, n: (val===''? null : parseInt(val,10))})});
  if(j.success){ render(j.rows); msg(val===''? (model+' 已回落到默认') : (model+' 上限已设为 '+val)); }
  else { msg(j.message||'保存失败', false); }
}
async function resetOne(model){
  var j = await api('/__gateway/quota/reset', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({key: curKey, model: model})});
  if(j.success){ render(j.rows); msg(model+' 已用已清零'); }
  else { msg(j.message||'重置失败', false); }
}
async function resetAll(){
  var j = await api('/__gateway/quota/reset', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({key: curKey})});
  if(j.success){ render(j.rows); msg('全部已用已清零'); }
  else { msg(j.message||'重置失败', false); }
}
loadModelDefaults();
reloadKeys();
</script>
</body>
</html>"""


@app.get("/quota")
async def quota_page(request: Request) -> Response:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _admin_cookie_ok(request):
        return RedirectResponse(url="/login", status_code=302)
    return HTMLResponse(QUOTA_HTML, headers={"Cache-Control": "no-store"})


LOGS_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>调用日志</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;padding:36px 20px;background:#f5f6f8;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:#1a1a1a}
.wrap{max-width:1100px;margin:0 auto}
h1{font-size:24px;font-weight:600;margin-bottom:6px}
.desc{font-size:13px;color:#6b7280;margin-bottom:24px}
.card{background:#fff;border-radius:14px;padding:22px;margin-bottom:16px;box-shadow:0 2px 12px rgba(0,0,0,.05)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.label{font-size:13px;color:#6b7280}
select,input{height:40px;padding:0 12px;font-size:14px;border:1px solid #dcdfe6;border-radius:9px;outline:none;background:#fff}
select{min-width:240px}
button{height:40px;padding:0 16px;font-size:13px;font-weight:500;border:none;border-radius:9px;cursor:pointer}
.b1{background:#3b82f6;color:#fff}.b1:hover{background:#2563eb}
.b3{background:#f3f4f6;color:#374151}.b3:hover{background:#e5e7eb}
.stats{display:flex;gap:26px;flex-wrap:wrap;margin-top:4px}
.stat b{font-size:20px;font-weight:600;display:block}
.stat span{font-size:12px;color:#6b7280}
.cycle{font-size:13px;font-family:ui-monospace,Menlo,monospace;color:#374151;
padding:6px 12px;border:1px solid #e5e7eb;border-radius:9px;background:#fafafa;white-space:nowrap}
table{width:100%;border-collapse:collapse;margin-top:4px}
th,td{padding:10px 8px;text-align:left;font-size:13px;border-bottom:1px solid #f0f1f3;vertical-align:top}
th{font-size:12px;color:#6b7280;font-weight:500;white-space:nowrap}
td.mono{font-family:ui-monospace,Menlo,monospace;font-size:12px}
td.num{font-family:ui-monospace,Menlo,monospace;font-size:12px;white-space:nowrap;font-variant-numeric:tabular-nums}
.s-ok{color:#10b981;font-weight:500}
.s-err{color:#ef4444;font-weight:500}
.s-warn{color:#f59e0b;font-weight:500}
.tip{cursor:help;border-bottom:1px dotted currentColor}
.tag{display:inline-block;padding:1px 7px;border-radius:5px;font-size:11px}
.t-cache{background:#ecfdf5;color:#10b981}
.t-stream{background:#eff6ff;color:#3b82f6}
.t-plain{background:#f3f4f6;color:#9ca3af}
.t-err{background:#fef2f2;color:#ef4444}
.empty{color:#9ca3af;font-size:13px;padding:20px 0;text-align:center}
.hint{font-size:12px;color:#9ca3af;margin-top:12px;line-height:1.7}
@media (prefers-color-scheme:dark){
body{background:#141414;color:#e5e5e5}
.card{background:#1e1e1e;box-shadow:0 2px 12px rgba(0,0,0,.4)}
select,input{background:#262626;border-color:#3a3a3a;color:#e5e5e5}
th,td{border-bottom-color:#2a2a2a}
.b3{background:#2a2a2a;color:#d1d5db}
.desc,.label,.hint,th,.stat span{color:#8b8f96}
.t-plain{background:#2a2a2a;color:#9ca3af}
.cycle{background:#262626;border-color:#3a3a3a;color:#d1d5db}
td.num{color:#c9ccd1}
}
</style>
</head>
<body>
<div class="wrap">
  <a href="/dashboard/overview" style="display:inline-block;margin-bottom:14px;font-size:13px;color:#3b82f6;text-decoration:none">&#8592; 返回控制台</a>
  <h1>调用日志</h1>
  <p class="desc">按密钥查看每一次调用。缓存回放不消耗次数，会标成「缓存」。</p>

  <div class="card">
    <div class="row">
      <span class="label">密钥</span>
      <select id="keySel"><option value="">全部</option></select>
      <span class="label">模型</span>
      <select id="modelSel"><option value="">全部</option></select>
      <button class="b1" onclick="load()">刷新</button>
      <button class="b3" onclick="toggleErr()" id="errBtn">只看失败</button>
    </div>
    <div class="row" style="margin-top:12px">
      <span class="label">周期</span>
      <span id="cycleLabel" class="cycle">-</span>
      <button class="b3" onclick="shiftCycle(-1)">上一周期</button>
      <button class="b1" onclick="shiftCycle(0)">当前周期</button>
      <button class="b3" onclick="shiftCycle(1)">下一周期</button>
      <button class="b3" onclick="showAll()" id="allBtn">全部记录</button>
    </div>
    <div class="stats" id="stats" style="margin-top:18px"></div>
  </div>

  <div class="card">
    <table>
      <thead><tr>
        <th>时间</th><th>密钥</th><th>模型</th><th>状态</th><th>耗时</th><th>类型</th><th>输入</th><th>输出</th><th>总Token</th><th>说明</th>
      </tr></thead>
      <tbody id="tbody"><tr><td colspan="10" class="empty">加载中...</td></tr></tbody>
    </table>
    <div class="hint">统计与列表默认按「每天 16:00 换日」的周期口径，可切上一/下一周期或看全部。<br>最多显示最近 300 条；持久保留最近 7 个 16:00 周期，网关重启不丢。<b>鼠标悬停状态码</b>可看具体错误内容，悬停 Token 数可看入/出/总明细。<br>Token 列为「-」表示上游这次没返回 usage，或这是一次缓存回放（不消耗新 Token）。499 = 下游客户端主动断开（客户端超时或用户停止），不算服务端故障。New API 自带的「通用日志」看不到缓存回放和配额拒绝，这里才有。</div>
  </div>
</div>
<script>
var onlyErr = false, keys = [];
var cycleMode = 'cycle', cycleOffset = 0, cycleStart = 0, cycleEnd = 0;
function pad2(n){ return n < 10 ? '0' + n : '' + n; }
// 16:00 分界：当前时间 < 16:00 时，本周期从昨天 16:00 开始
function cycleAnchor(offset){
  var now = new Date();
  var d = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 16, 0, 0, 0);
  if(now.getTime() < d.getTime()){ d.setDate(d.getDate() - 1); }
  d.setDate(d.getDate() + (offset || 0));
  return d;
}
function syncCycle(){
  var all = document.getElementById('allBtn');
  if(cycleMode !== 'cycle'){
    document.getElementById('cycleLabel').textContent = '全部记录（不限时间）';
    all.className = 'b1';
    return;
  }
  var s = cycleAnchor(cycleOffset);
  var e = new Date(s.getTime());
  e.setDate(e.getDate() + 1);
  cycleStart = Math.floor(s.getTime() / 1000);
  cycleEnd = Math.floor(e.getTime() / 1000);
  document.getElementById('cycleLabel').textContent =
    pad2(s.getMonth() + 1) + '-' + pad2(s.getDate()) + ' 16:00 ~ '
    + pad2(e.getMonth() + 1) + '-' + pad2(e.getDate()) + ' 16:00';
  all.className = 'b3';
}
function shiftCycle(n){
  cycleMode = 'cycle';
  cycleOffset = (n === 0) ? 0 : cycleOffset + n;
  syncCycle();
  load();
}
function showAll(){
  cycleMode = 'all';
  syncCycle();
  load();
}
function fmtTime(ts){
  var d = new Date(ts * 1000);
  var p = function(n){ return n<10?'0'+n:n; };
  return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())+' '
    + p(d.getHours())+':'+p(d.getMinutes())+':'+p(d.getSeconds());
}
function fmtMs(ms){
  if(ms >= 1000) return (ms/1000).toFixed(1)+'s';
  return Math.round(ms)+'ms';
}
function fmtNum(n){
  return Number(n || 0).toLocaleString();
}
function tokCell(v, tip){
  var title = tip ? ' title="' + esc(tip) + '"' : '';
  if(v === null || v === undefined) return '<td class="mono num"' + title + '>-</td>';
  return '<td class="mono num"' + title + '>' + Number(v).toLocaleString() + '</td>';
}
function tokCells(r){
  if(r.is_cache){
    var cacheTip = '缓存命中（未消耗新 Token）';
    return tokCell(null, cacheTip) + tokCell(null, cacheTip) + tokCell(null, cacheTip);
  }
  var p = r.prompt_tokens, c = r.completion_tokens, t = r.total_tokens;
  var miss = function(v){ return v === null || v === undefined; };
  if(miss(p) && miss(c) && miss(t)){
    var noTip = '上游未返回 usage';
    return tokCell(null, noTip) + tokCell(null, noTip) + tokCell(null, noTip);
  }
  var detail = '输入 ' + Number(p || 0).toLocaleString()
    + ' / 输出 ' + Number(c || 0).toLocaleString()
    + ' / 总 ' + Number(t || 0).toLocaleString();
  return tokCell(p, detail) + tokCell(c, detail) + tokCell(t, detail);
}
function esc(s){
  return String(s||'').replace(/[&<>"]/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];
  });
}
async function loadKeys(){
  var r = await fetch('/__gateway/quota/keys');
  var j = await r.json();
  keys = j.keys || [];
  var sel = document.getElementById('keySel');
  var html = '<option value="">全部</option>';
  keys.forEach(function(k){
    html += '<option value="' + k.key_id + '">' + esc(k.name || k.preview || k.key_id) + '</option>';
  });
  sel.innerHTML = html;
}
async function load(){
  var kid = document.getElementById('keySel').value;
  var model = document.getElementById('modelSel').value;
  var q = '/__gateway/logs?limit=300';
  if(cycleMode === 'cycle'){ q += '&start_ts=' + cycleStart + '&end_ts=' + cycleEnd; }
  if(kid) q += '&key_id=' + encodeURIComponent(kid);
  if(model) q += '&model=' + encodeURIComponent(model);
  if(onlyErr) q += '&only_error=1';

  var r = await fetch(q);
  var j = await r.json();
  renderStats(j.stats || {});
  renderRows(j.logs || []);
  if(!model && j.models){ renderModels(j.models); }
}
function renderStats(s){
  document.getElementById('stats').innerHTML =
    '<div class="stat"><b>' + (s.total||0) + '</b><span>总请求</span></div>' +
    '<div class="stat"><b style="color:#10b981">' + (s.ok||0) + '</b><span>成功</span></div>' +
    '<div class="stat"><b style="color:#ef4444">' + (s.error||0) + '</b><span>失败</span></div>' +
    '<div class="stat"><b style="color:#3b82f6">' + (s.cache_hits||0) + '</b><span>缓存回放</span></div>' +
    '<div class="stat"><b>' + fmtNum(s.prompt_tokens) + '</b><span>输入 Token</span></div>' +
    '<div class="stat"><b>' + fmtNum(s.completion_tokens) + '</b><span>输出 Token</span></div>' +
    '<div class="stat"><b>' + fmtNum(s.total_tokens) + '</b><span>总 Token</span></div>';
}
function renderModels(models){
  var sel = document.getElementById('modelSel');
  var cur = sel.value;
  var html = '<option value="">全部</option>';
  models.forEach(function(m){ html += '<option value="' + esc(m) + '">' + esc(m) + '</option>'; });
  sel.innerHTML = html;
  sel.value = cur;
}
function renderRows(rows){
  var tb = document.getElementById('tbody');
  if(!rows.length){
    tb.innerHTML = '<tr><td colspan="10" class="empty">没有记录</td></tr>';
    return;
  }
  var html = '';
  rows.forEach(function(r){
    var ok = r.status === 200;
    var cls = ok ? 's-ok' : (r.status === 499 ? 's-warn' : 's-err');
    var tip = r.error_message || (ok ? '请求成功' : '无详细信息');
    var typeTag = r.is_cache
      ? '<span class="tag t-cache">缓存</span>'
      : (r.is_stream ? '<span class="tag t-stream">流式</span>' : '<span class="tag t-plain">非流</span>');
    var note = '';
    if(r.error_type){ note += '<span class="tag t-err">' + esc(r.error_type) + '</span> '; }
    if(r.error_message){ note += esc(r.error_message.length > 60 ? r.error_message.slice(0,60)+'…' : r.error_message); }
    if(!note && r.quota_limit !== null && r.quota_limit !== undefined){
      note = '额度 ' + r.quota_used + ' / ' + r.quota_limit;
    }
    html += '<tr>'
      + '<td class="mono">' + fmtTime(r.ts) + '</td>'
      + '<td>' + esc(r.key_name || r.key_id) + '</td>'
      + '<td class="mono">' + esc(r.model) + '</td>'
      + '<td class="' + cls + ' tip" title="' + esc(tip) + '">' + r.status + '</td>'
      + '<td>' + fmtMs(r.duration_ms) + '</td>'
      + '<td>' + typeTag + '</td>'
      + tokCells(r)
      + '<td style="font-size:12px;color:#8b8f96">' + note + '</td>'
      + '</tr>';
  });
  tb.innerHTML = html;
}
function toggleErr(){
  onlyErr = !onlyErr;
  document.getElementById('errBtn').textContent = onlyErr ? '显示全部' : '只看失败';
  load();
}
(async function(){
  syncCycle();
  await loadKeys();
  document.getElementById('keySel').onchange = load;
  document.getElementById('modelSel').onchange = load;
  await load();
  setInterval(function(){
    if (document.hidden) return;
    load();
  }, 5000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) load();
  });
})();
</script>
</body>
</html>"""


@app.get("/logs")
async def logs_page(request: Request) -> Response:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _admin_cookie_ok(request):
        return RedirectResponse(url="/login", status_code=302)
    return HTMLResponse(LOGS_HTML, headers={"Cache-Control": "no-store"})


@app.get("/__gateway/logs")
async def logs_api(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    kid = (request.query_params.get("key_id") or "").strip() or None
    model = (request.query_params.get("model") or "").strip() or None
    only_err = (request.query_params.get("only_error") or "").strip() in ("1", "true", "yes")
    try:
        limit = int(request.query_params.get("limit") or 300)
    except ValueError:
        limit = 300
    limit = max(1, min(limit, 1000))
    start_ts = _opt_ts(request.query_params.get("start_ts"))
    end_ts = _opt_ts(request.query_params.get("end_ts"))
    rows = log_store.query(kid, model, only_err, limit, start_ts, end_ts)

    # 密钥可能已被删除：用全量 token 表把脱敏名补成真实名字（只影响展示）
    names = _all_token_names()
    logs = []
    for row in rows:
        item = dict(row)
        name = str(item.get("key_name") or "").strip()
        if not name or name.startswith("sk-****"):
            real = names.get(str(item.get("key_id") or ""))
            if real:
                item["key_name"] = real
        logs.append(item)

    key_list = [{"key_id": k, "name": v} for k, v in sorted(names.items(), key=lambda kv: kv[1])]
    return JSONResponse(
        {
            "success": True,
            "stats": log_store.stats(kid, model, only_err, start_ts, end_ts),
            "models": log_store.models_of(kid, start_ts, end_ts),
            "keys": key_list,
            "logs": logs,
        }
    )


# ------------------------------------------------------------------ 管理接口（仅本地）


@app.get("/admin")
async def native_admin_page(request: Request) -> Response:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _admin_cookie_ok(request):
        return RedirectResponse(url="/login", status_code=302)
    return HTMLResponse(admin_ui.ADMIN_HTML, headers={"Cache-Control": "no-store"})


def _check_admin_csrf(request: Request) -> Response | None:
    if request.method.upper() in ("GET", "HEAD", "OPTIONS"):
        return None
    sec_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_site and sec_site not in ("same-origin", "none"):
        return JSONResponse({"success": False, "message": "拒绝跨站写操作"}, status_code=403)
    host_hdr = (request.headers.get("host") or "").strip().lower()
    expected_scheme = "https" if _is_https_request(request) else (request.url.scheme or "http").lower()
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            return JSONResponse({"success": False, "message": "无效请求来源"}, status_code=403)
        try:
            po = urlsplit(origin)
        except Exception:
            return JSONResponse({"success": False, "message": "无效请求来源"}, status_code=403)
        if po.netloc.lower() != host_hdr or (po.scheme and po.scheme.lower() != expected_scheme):
            return JSONResponse({"success": False, "message": "拒绝跨源请求"}, status_code=403)
    else:
        referer = (request.headers.get("referer") or "").strip()
        if referer:
            try:
                pr = urlsplit(referer)
            except Exception:
                return JSONResponse({"success": False, "message": "无效请求来源"}, status_code=403)
            if pr.netloc.lower() != host_hdr:
                return JSONResponse({"success": False, "message": "拒绝跨源请求"}, status_code=403)
    csrf_cookie = _extract_cookie(request, _ADMIN_CSRF_COOKIE)
    if csrf_cookie:
        csrf_hdr = (request.headers.get("x-csrf-token") or "").strip()
        if not csrf_hdr or not hmac.compare_digest(csrf_hdr, csrf_cookie):
            return JSONResponse({"success": False, "message": "CSRF 校验失败，请刷新页面重试"}, status_code=403)
    return None


def _require_admin_api(request: Request) -> Response | None:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _admin_cookie_ok(request):
        return JSONResponse({"success": False, "message": "未登录"}, status_code=401)
    csrf_deny = _check_admin_csrf(request)
    if csrf_deny is not None:
        return csrf_deny
    return None


@app.get("/health")
@app.get("/healthz")
async def gateway_liveness() -> dict[str, bool]:
    """轻量存活探针，不含任何敏感配置或统计。"""
    return {"ok": True}


@app.get("/__gateway/health")
async def health(request: Request) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    return {
        "ok": True,
        "upstream": UPSTREAM,
        "grace": GRACE,
        "interval": INTERVAL,
        "stats": _stats,
        "cache": cache_store.stats(),
        "paths": _build_gateway_log_paths(),
    }


_DIAGNOSTIC_REDACTED = "[REDACTED]"
_WIN_LOG_PATH_RE = re.compile(
    r'([A-Za-z]:(?:\\|/)+(?:[^\\/:*?"<>|\r\n{}\[\]()（）\'"`,;；，。！？】]+(?:\\|/))*[^\\/:*?"<>|\r\n{}\[\]()（）\'"`,;；，。！？】]+\.(?:log|txt))(?=$|[\s"\'`)\]}},;；，。！？）\]】])',
    re.IGNORECASE,
)
_POSIX_LOG_PATH_RE = re.compile(
    r'(?<![A-Za-z0-9_:])(/(?:[^/\r\n{}\[\]()（）\'"`,;；，。！？】\s]+/)*[^/\r\n{}\[\]()（）\'"`,;；，。！？】\s]+\.(?:log|txt))(?=$|[\s"\'`)\]}},;；，。！？）\]】])',
    re.IGNORECASE,
)
_SECRET_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b")
_SECRET_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b")
_SECRET_PORTAL_RE = re.compile(r"(/portal-)[A-Za-z0-9_-]{4,}")
_SECRET_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}")
_SECRET_HEADER_RE = re.compile(
    r"(?im)^(\s*(?:Authorization|X-API-Key|X-Goog-Api-Key|X-CSRF-Token|X-Egg-Desktop-Token|Cookie|Set-Cookie)\s*[:=]\s*)([^\r\n]+)$"
)
_SECRET_COOKIE_PAIR_RE = re.compile(
    r"((?:gw_admin|gw_csrf|SAPISID|APISID|HSID|SSID|SID|LSID|OSID|__Secure-1PSID|__Secure-3PSID|__Secure-1PAPISID|__Secure-3PAPISID|__Secure-1PSIDTS|__Secure-3PSIDTS|__Secure-1PSIDCC|__Secure-3PSIDCC)=)([^;\s\"'\r\n]+)"
)
_SECRET_QUERY_RE = re.compile(
    r"(?i)([?&](?:key|token|secret|password|auth|portal)=)([^&\s\"'\r\n]+)"
)
_SECRET_JSON_FIELD_RE = re.compile(
    r'(?i)("(?:cookie|cookies|password|admin_password|web_password|authorization|api_key|token|secret|portal_token)"\s*:\s*")([^"\r\n]+)(")'
)
_SECRET_URL_USERINFO_RE = re.compile(
    r"(?i)(https?|socks5h?)://([^:/@\s]+:[^/@\s]+)@"
)
_EMAIL_IN_TEXT_RE = re.compile(
    r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b"
)


def _extract_log_path_from_message(message: str) -> str:
    """从报错文本中提取并规范化日志路径（兼容 JSON 转义双反斜杠）。"""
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


def _mask_email_addr(email: str) -> str:
    raw = str(email or "").strip()
    if "@" not in raw:
        return raw
    local, domain = raw.split("@", 1)
    if local.endswith("***"):
        return raw
    if len(local) <= 2:
        masked = local[:1] + "***"
    else:
        masked = local[:2] + "***"
    return f"{masked}@{domain}"


def _read_existing_secret_file(path: Path) -> str:
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        pass
    return ""


def _collect_known_secrets() -> list[str]:
    vals: list[str] = []
    cache_dir = cache_store.storage_path().parent
    candidates = [
        os.getenv("GATEWAY_ADMIN_PASSWORD") or "",
        os.getenv("GATEWAY_ADMIN_PORTAL_TOKEN") or "",
        os.getenv("GATEWAY_ADMIN_SECRET") or "",
        os.getenv("GATEWAY_UPSTREAM_API_KEY") or "",
        os.getenv("GATEWAY_UPSTREAM_ADMIN_PASSWORD") or "",
        os.getenv("AISTUDIO_WEB_PASSWORD") or "",
        UPSTREAM_API_KEY,
        _upstream_admin_token(),
        _read_existing_secret_file(cache_dir / ".admin_password"),
        _read_existing_secret_file(cache_dir / ".admin_portal_token"),
        _read_existing_secret_file(cache_dir / ".admin_secret"),
    ]
    with contextlib.suppress(Exception):
        for item in token_store.list_tokens():
            if isinstance(item, dict):
                raw_key = str(item.get("key") or "").strip()
                if raw_key:
                    candidates.append(f"sk-{raw_key}")
                    candidates.append(raw_key)
    seen: set[str] = set()
    for val in candidates:
        s = str(val or "").strip()
        if len(s) >= 4 and s not in seen:
            seen.add(s)
            vals.append(s)
    vals.sort(key=len, reverse=True)
    return vals


def sanitize_diagnostic_text(text: str) -> str:
    """对诊断输出做严格脱敏（Cookie、Bearer、密码、portal 令牌、sk- 密钥、邮箱前缀）。"""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    for secret_val in _collect_known_secrets():
        cleaned = cleaned.replace(secret_val, _DIAGNOSTIC_REDACTED)
    cleaned = _SECRET_URL_USERINFO_RE.sub(rf"\g<1>://{_DIAGNOSTIC_REDACTED}@", cleaned)
    cleaned = _SECRET_PORTAL_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_SK_RE.sub(f"sk-{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_GOOGLE_KEY_RE.sub(f"AIza{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_BEARER_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_HEADER_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_COOKIE_PAIR_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_QUERY_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}", cleaned)
    cleaned = _SECRET_JSON_FIELD_RE.sub(rf"\g<1>{_DIAGNOSTIC_REDACTED}\g<3>", cleaned)
    cleaned = _EMAIL_IN_TEXT_RE.sub(
        lambda m: _mask_email_addr(f"{m.group(1)}@{m.group(2)}"), cleaned
    )
    return cleaned


def _allowed_diagnostic_log_dirs() -> list[Path]:
    raw_dirs: list[Path] = [
        QUICK_LOG_FILE.parent,
        _GATEWAY_DIR,
        cache_store.storage_path().parent,
        log_store.LOG_FILE.parent,
        _REPO_ROOT / "cloudflared",
        _REPO_ROOT / "logs",
        _REPO_ROOT / "aistudio-api" / "data",
        _REPO_ROOT / "aistudio-api" / "logs",
    ]
    if _ACTIVE_QUICK_LOG is not None:
        raw_dirs.append(_ACTIVE_QUICK_LOG.parent)
    for env_key in (
        "GATEWAY_LOGS_DIR",
        "EGG_RELAY_LOGS_DIR",
        "AISTUDIO_DATA_DIR",
        "EGG_RELAY_DATA_DIR",
    ):
        val = (os.getenv(env_key) or "").strip()
        if val:
            base = Path(val)
            raw_dirs.append(base)
            if env_key == "EGG_RELAY_DATA_DIR":
                raw_dirs.extend([base / "logs", base / "cloudflared", base / "data", base / "gateway"])
    roots: list[Path] = []
    seen: set[Path] = set()
    for d in raw_dirs:
        with contextlib.suppress(OSError):
            rd = d.expanduser().resolve()
            if rd not in seen:
                seen.add(rd)
                roots.append(rd)
    return roots


def _resolve_safe_diagnostic_log_file(candidate: str) -> Path | None:
    """仅允许读取配置/日志目录内存在的 .log/.txt 文件，禁止路径穿越与读取敏感配置。"""
    raw = str(candidate or "").strip()
    if not raw or "\x00" in raw:
        return None
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    if resolved.name.startswith(".") or resolved.suffix.lower() not in {".log", ".txt"}:
        return None
    for root in _allowed_diagnostic_log_dirs():
        with contextlib.suppress(ValueError):
            if resolved.is_relative_to(root):
                return resolved
    return None


def _read_diagnostic_tail_lines(
    path: Path, *, max_lines: int = 120, max_bytes: int = 32768
) -> str:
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


async def _gather_diagnostic_upstream_summary() -> dict[str, Any]:
    summary: dict[str, Any] = {
        "reachable": False,
        "upstream": UPSTREAM,
        "accounts_summary": "",
        "error": "",
    }
    if _client is None:
        return summary
    adm_tok = _upstream_admin_token()
    hdrs: dict[str, str] = {"X-Relay-Source": "sumo-gateway"}
    if adm_tok:
        hdrs["Authorization"] = f"Bearer {adm_tok}"
    try:
        r_health, r_rot = await asyncio.gather(
            _client.get(f"{UPSTREAM}/health", headers=hdrs, timeout=1.5),
            _client.get(f"{UPSTREAM}/rotation", headers=hdrs, timeout=1.5),
            return_exceptions=True,
        )
        if isinstance(r_health, Exception):
            summary["error"] = str(r_health)
            return summary
        summary["reachable"] = r_health.status_code == 200
        if not isinstance(r_rot, Exception) and r_rot.status_code == 200:
            accs = (r_rot.json() or {}).get("accounts") or {}
            if isinstance(accs, dict):
                parts: list[str] = []
                for acc_id, st in list(accs.items())[:10]:
                    if not isinstance(st, dict):
                        continue
                    label = _mask_email_addr(str(st.get("email") or acc_id))
                    tier = str(st.get("tier") or ("expired" if st.get("session_expired") else "ok"))
                    parts.append(f"{label} ({tier})")
                summary["accounts_summary"] = f"{len(accs)} [{', '.join(parts)}]" if parts else str(len(accs))
    except Exception as exc:
        summary["error"] = str(exc)
    return summary


def build_diagnostic_report(
    *,
    error_message: str = "",
    focus_log_path: str = "",
    upstream_summary: dict[str, Any] | None = None,
) -> str:
    """组装面向 Discord 的纯文本脱敏诊断报告。"""
    qt_url = _read_quick_url()
    qt_info = _inspect_quick_log()
    qt_running = bool(_QUICK_PROC is not None and _QUICK_PROC.poll() is None)
    qt_active = qt_running or bool(qt_url)
    log_paths = _build_gateway_log_paths()
    bind_host = os.getenv("GATEWAY_HOST", "127.0.0.1").strip() or "127.0.0.1"
    cache_stats = cache_store.stats()
    up = upstream_summary or {}

    key_count = 0
    with contextlib.suppress(Exception):
        key_count = len(token_store.list_tokens())

    recent_errors: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        recent_errors = log_store.query(only_error=True, limit=8)

    lines: list[str] = [
        "=== Egg Relay 诊断报告（已脱敏，可直接发给开发者 / Discord）===",
        f"导出时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"运行平台: {sys.platform} / Python {sys.version.split()[0]}",
        f"网关监听: {bind_host}:{GATEWAY_PORT}",
        f"上游地址: {UPSTREAM}",
        f"日志目录: {log_paths['logs_dir']}",
        f"Quick Tunnel 日志: {log_paths['quick_gw_log']}",
    ]
    if error_message:
        lines.extend(["", "--- 当前报错信息 ---", str(error_message).strip()])

    lines.extend(
        [
            "",
            "--- 运行状态概览 ---",
            f"网关统计: requests={_stats.get('requests', 0)}, keepalive_nonstream={_stats.get('keepalive_nonstream', 0)}, keepalive_stream={_stats.get('keepalive_stream', 0)}, cache_replay={_stats.get('cache_replay', 0)}, cache_entries={cache_stats.get('entries', 0)}",
            f"上游反代连通: {bool(up.get('reachable'))}"
            + (f" | 账号: {up.get('accounts_summary')}" if up.get("accounts_summary") else "")
            + (f" | 错误: {up.get('error')}" if up.get("error") else ""),
            f"已配置分发密钥数: {key_count}",
            f"隧道协议配置: {_cloudflared_protocol()} | 代理配置: {_cloudflared_proxy() or 'direct (NO_PROXY=*)'}",
            f"Quick Tunnel: running={qt_running}, registered={bool(qt_active and qt_info['registered'])}, connections={int(qt_info['connections']) if qt_active else 0}, protocol={qt_info['protocol'] if qt_active else ''}, url={qt_url or '未运行'}",
            f"Quick Tunnel 最近错误: {qt_info['last_error'] or '无'}",
            (lambda fd: (
                f"Fixed Domain: url={fd.get('url') or '未配置'}, mode={fd.get('mode') or 'external'}, "
                f"has_token={bool(fd.get('has_tunnel_token'))}, "
                f"last_check_ok={(fd.get('last_check') or {}).get('ok') if fd.get('last_check') else None}"
            ))(quota_store.get_fixed_domain()),
        ]
    )

    if recent_errors:
        lines.extend(["", "--- 最近网关失败记录（最多 8 条）---"])
        for entry in recent_errors:
            ts_str = datetime.fromtimestamp(float(entry.get("ts") or 0)).strftime("%m-%d %H:%M:%S") if entry.get("ts") else "-"
            lines.append(
                f"[{ts_str}] model={entry.get('model') or '-'} status={entry.get('status') or '-'} type={entry.get('error_type') or '-'} msg={str(entry.get('error_message') or '')[:220]}"
            )

    candidate_logs: list[tuple[str, Path, int]] = []
    seen_paths: set[Path] = set()

    focus_file = _resolve_safe_diagnostic_log_file(focus_log_path)
    if focus_file is None and error_message:
        extracted = _extract_log_path_from_message(error_message)
        focus_file = _resolve_safe_diagnostic_log_file(extracted)
    if focus_file is not None:
        seen_paths.add(focus_file)
        candidate_logs.append((f"关联日志 ({focus_file.name})", focus_file, 240))

    logs_dir = _gateway_logs_dir()
    default_candidates: list[tuple[str, Path, int]] = [
        ("cloudflared/quick-gw.log", _active_quick_log_file(), 180),
        ("cloudflared/quick-gw.log (默认)", QUICK_LOG_FILE, 180),
        ("cloudflared/named.log", QUICK_LOG_FILE.parent / "named.log", 120),
        ("cloudflared/named-gw.log", NAMED_LOG_FILE, 120),
        ("logs/gateway.log", logs_dir / "gateway.log", 120),
        ("gateway/gw.err.log", _GATEWAY_DIR / "gw.err.log", 120),
        ("gateway/gw.out.log", _GATEWAY_DIR / "gw.out.log", 120),
        ("logs/aistudio-api.log", logs_dir / "aistudio-api.log", 120),
        ("aistudio-api/aistudio.err.log", _REPO_ROOT / "aistudio-api" / "aistudio.err.log", 120),
        ("aistudio-api/aistudio.out.log", _REPO_ROOT / "aistudio-api" / "aistudio.out.log", 120),
    ]
    for label, path, max_lines in default_candidates:
        safe_path = _resolve_safe_diagnostic_log_file(str(path))
        if safe_path is None or safe_path in seen_paths:
            continue
        seen_paths.add(safe_path)
        candidate_logs.append((label, safe_path, max_lines))

    if not candidate_logs:
        lines.extend(["", "--- 日志内容 ---", "（当前配置与日志目录下尚无可读的 .log/.txt 日志文件）"])
    else:
        for label, log_file, max_lines in candidate_logs:
            lines.extend(
                [
                    "",
                    f"--- {label} ({log_file}) ---",
                    _read_diagnostic_tail_lines(log_file, max_lines=max_lines),
                ]
            )

    raw_report = "\n".join(lines).rstrip() + "\n"
    return sanitize_diagnostic_text(raw_report)


def _diagnostic_filename() -> str:
    return f"egg-relay-diagnostic-{datetime.now().strftime('%Y%m%d-%H%M%S')}.txt"


@app.post("/__gateway/diagnostics/export")
async def export_gateway_diagnostics(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    body: dict[str, Any] = {}
    try:
        raw_body = await request.body()
        if raw_body.strip():
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict):
                body = parsed
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)

    mode = str(body.get("mode") or "text").strip().lower()
    if mode not in {"text", "download"}:
        return JSONResponse({"success": False, "message": "导出模式仅支持 text 或 download"}, status_code=400)

    error_message = str(body.get("error_message") or "").strip()
    focus_log_path = str(body.get("log_path") or "").strip()
    up_summary = await _gather_diagnostic_upstream_summary()
    report = await asyncio.to_thread(
        build_diagnostic_report,
        error_message=error_message,
        focus_log_path=focus_log_path,
        upstream_summary=up_summary,
    )
    filename = _diagnostic_filename()
    if mode == "download":
        return Response(
            content=report.encode("utf-8"),
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )
    return JSONResponse(
        {
            "success": True,
            "filename": filename,
            "content": report,
            "chars": len(report),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/__gateway/diagnostics/download")
async def download_gateway_diagnostics(
    request: Request,
    error_message: str = "",
    log_path: str = "",
) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    up_summary = await _gather_diagnostic_upstream_summary()
    report = await asyncio.to_thread(
        build_diagnostic_report,
        error_message=error_message.strip(),
        focus_log_path=log_path.strip(),
        upstream_summary=up_summary,
    )
    filename = _diagnostic_filename()
    return Response(
        content=report.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _collect_local_ips() -> tuple[list[str], list[str]]:
    """Return (tailscale_ips, lan_ips) without blocking network I/O."""
    ts_ips: list[str] = []
    lan_ips: list[str] = []
    seen: set[str] = set()

    def _add(ip_str: str) -> None:
        ip_str = (ip_str or "").strip()
        if not ip_str or ip_str in seen:
            return
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return
        if addr.version != 4 or addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            return
        seen.add(ip_str)
        if addr in ipaddress.ip_network("100.64.0.0/10"):
            ts_ips.append(ip_str)
        else:
            lan_ips.append(ip_str)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            _add(s.getsockname()[0])
    except Exception:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except Exception:
        pass

    return ts_ips, lan_ips


@app.get("/__gateway/access-info")
async def gateway_access_info(request: Request) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    bind_host = os.getenv("GATEWAY_HOST", "127.0.0.1").strip() or "127.0.0.1"
    ts_ips, lan_ips = _collect_local_ips()
    req_host = request.headers.get("host") or f"127.0.0.1:{GATEWAY_PORT}"
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    current_admin_url = f"{scheme}://{req_host}/admin"

    admin_urls = [current_admin_url]
    local_url = f"http://127.0.0.1:{GATEWAY_PORT}/admin"
    if local_url not in admin_urls:
        admin_urls.append(local_url)
    for ip in ts_ips:
        u = f"http://{ip}:{GATEWAY_PORT}/admin"
        if u not in admin_urls:
            admin_urls.append(u)
    for ip in lan_ips:
        u = f"http://{ip}:{GATEWAY_PORT}/admin"
        if u not in admin_urls:
            admin_urls.append(u)

    quick_url = _read_quick_url()
    portal_path = f"/portal-{_admin_portal_token()}"
    quick_portal_url = f"{quick_url}{portal_path}" if quick_url else ""

    direct_api_urls: list[dict[str, Any]] = []
    seen_direct: set[str] = set()

    def _add_direct(label: str, host_part: str, available: bool) -> None:
        base = f"http://{host_part}:{GATEWAY_PORT}"
        v1_u = f"{base}/v1"
        if v1_u in seen_direct:
            return
        seen_direct.add(v1_u)
        direct_api_urls.append(
            {
                "label": label,
                "url": v1_u,
                "my_url": f"{base}/my",
                "available": available,
            }
        )

    _add_direct("本机直连 (127.0.0.1)", "127.0.0.1", True)
    net_open = bind_host != "127.0.0.1"
    for ip in ts_ips:
        lbl = f"Tailscale 内网 ({ip})" if net_open else f"Tailscale 内网 ({ip} · 需将 GATEWAY_HOST 设为 0.0.0.0)"
        _add_direct(lbl, ip, net_open)
    for ip in lan_ips:
        lbl = f"局域网直连 ({ip})" if net_open else f"局域网直连 ({ip} · 需将 GATEWAY_HOST 设为 0.0.0.0)"
        _add_direct(lbl, ip, net_open)

    up_base = UPSTREAM.rstrip("/")
    upstream_direct = {
        "base_url": up_base,
        "v1_url": f"{up_base}/v1",
        "v1beta_url": f"{up_base}/v1beta",
    }

    return {
        "success": True,
        "bind_host": bind_host,
        "port": GATEWAY_PORT,
        "current_admin_url": current_admin_url,
        "admin_urls": admin_urls,
        "direct_api_urls": direct_api_urls,
        "upstream_direct": upstream_direct,
        "tailscale_ips": ts_ips,
        "lan_ips": lan_ips,
        "domain_suffix": DOMAIN_SUFFIX,
        "admin_slug": ADMIN_SLUG,
        "quick_url": quick_url,
        "portal_path": portal_path,
        "quick_portal_url": quick_portal_url,
        "quick_allow_admin": QUICK_ALLOW_ADMIN,
        "upstream": UPSTREAM,
    }


def _format_reset_hint(reset_sec: int | None, next_reset_at: str = "") -> str:
    if reset_sec is None or reset_sec < 0:
        return ""
    hrs = reset_sec // 3600
    mins = (reset_sec % 3600) // 60
    if hrs > 0:
        dur = f"{hrs} 小时 {mins} 分钟" if mins > 0 else f"{hrs} 小时"
    elif mins > 0:
        dur = f"{mins} 分钟"
    else:
        dur = f"{reset_sec} 秒"
    suffix = f"（{next_reset_at}）" if next_reset_at else "（16:00 重置）"
    return f"距重置约 {dur}{suffix}"


@app.get("/__gateway/upstream/keys")
async def gateway_upstream_keys(request: Request) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    assert _client is not None
    adm_tok = _upstream_admin_token()
    hdrs: dict[str, str] = {"X-Relay-Source": "sumo-gateway"}
    if adm_tok:
        hdrs["Authorization"] = f"Bearer {adm_tok}"
    up_base = UPSTREAM.rstrip("/")
    last_err = ""
    for endpoint in ("/api-keys", "/api/keys"):
        try:
            resp = await _client.get(f"{up_base}{endpoint}", headers=hdrs, timeout=4.0)
            if resp.status_code == 404:
                last_err = f"HTTP 404 ({endpoint})"
                continue
            if resp.status_code != 200:
                last_err = f"上游返回 HTTP {resp.status_code}"
                continue
            data = resp.json()
            if isinstance(data, list):
                keys = data
            elif isinstance(data, dict):
                raw_keys = data.get("keys") if isinstance(data.get("keys"), list) else data.get("items")
                keys = raw_keys if isinstance(raw_keys, list) else []
            else:
                keys = []
            return {
                "success": True,
                "keys": keys,
                "upstream": up_base,
            }
        except Exception as exc:
            last_err = str(exc)
    return {
        "success": False,
        "keys": [],
        "message": last_err or "无法获取底层反代 API Keys",
    }


@app.get("/__gateway/upstream/status")
async def gateway_upstream_status(request: Request) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    assert _client is not None

    base_info: dict[str, Any] = {
        "reachable": False,
        "upstream": UPSTREAM,
        "auth_enabled": None,
        "auth_ok": None,
        "accounts_total": 0,
        "accounts_active": 0,
        "accounts_cooling": 0,
        "accounts_expired": 0,
        "total_requests": 0,
        "web_search_enabled": None,
        "whitelist_enabled_count": None,
        "quota_reset_in_seconds": None,
        "quota_next_reset_at": "",
        "quota_reset_hint": "",
        "error": "",
    }
    adm_tok = _upstream_admin_token()
    hdrs: dict[str, str] = {"X-Relay-Source": "sumo-gateway"}
    if adm_tok:
        hdrs["Authorization"] = f"Bearer {adm_tok}"

    try:
        r_health, r_auth, r_rot, r_stats, r_search, r_filter = await asyncio.gather(
            _client.get(f"{UPSTREAM}/health", headers=hdrs, timeout=3.0),
            _client.get(f"{UPSTREAM}/auth/check", headers=hdrs, timeout=3.0),
            _client.get(f"{UPSTREAM}/rotation", headers=hdrs, timeout=3.0),
            _client.get(f"{UPSTREAM}/stats", headers=hdrs, timeout=3.0),
            _client.get(f"{UPSTREAM}/search-config", headers=hdrs, timeout=3.0),
            _client.get(f"{UPSTREAM}/model-filter", headers=hdrs, timeout=3.0),
            return_exceptions=True,
        )
        if isinstance(r_health, Exception) or r_health.status_code >= 500:
            err = str(r_health) if isinstance(r_health, Exception) else f"HTTP {r_health.status_code}"
            base_info["error"] = f"无法连接本地反代 ({UPSTREAM}): {err}"
            return base_info

        base_info["reachable"] = r_health.status_code == 200
        if not isinstance(r_auth, Exception) and r_auth.status_code == 200:
            try:
                base_info["auth_enabled"] = bool(r_auth.json().get("auth_enabled"))
            except Exception:
                pass

        if not isinstance(r_rot, Exception):
            if r_rot.status_code == 200:
                base_info["auth_ok"] = True
                try:
                    rot_json = r_rot.json() or {}
                    accs = rot_json.get("accounts") or {}
                    if isinstance(accs, dict):
                        base_info["accounts_total"] = len(accs)
                        for st in accs.values():
                            if not isinstance(st, dict):
                                continue
                            if st.get("session_expired"):
                                base_info["accounts_expired"] += 1
                            elif float(st.get("cooldown_remaining") or 0) > 0:
                                base_info["accounts_cooling"] += 1
                            elif st.get("enabled", True):
                                base_info["accounts_active"] += 1
                    reset_sec = rot_json.get("quota_reset_in_seconds")
                    next_reset_at = str(rot_json.get("quota_next_reset_at") or "").strip()
                    if isinstance(reset_sec, (int, float)) and not isinstance(reset_sec, bool):
                        sec_int = max(0, int(reset_sec))
                        base_info["quota_reset_in_seconds"] = sec_int
                        base_info["quota_next_reset_at"] = next_reset_at
                        base_info["quota_reset_hint"] = _format_reset_hint(sec_int, next_reset_at)
                except Exception:
                    pass
            elif r_rot.status_code == 401:
                base_info["auth_ok"] = False

        if not isinstance(r_stats, Exception) and r_stats.status_code == 200:
            base_info["auth_ok"] = True
            try:
                totals = (r_stats.json() or {}).get("totals") or {}
                base_info["total_requests"] = int(totals.get("requests") or 0)
            except Exception:
                pass

        if not isinstance(r_search, Exception) and r_search.status_code == 200:
            try:
                sdata = r_search.json() or {}
                if isinstance(sdata, dict) and "allow_web_search" in sdata:
                    base_info["web_search_enabled"] = bool(sdata.get("allow_web_search"))
            except Exception:
                pass

        if not isinstance(r_filter, Exception) and r_filter.status_code == 200:
            try:
                fdata = r_filter.json() or {}
                if isinstance(fdata, dict):
                    meta = fdata.get("models_meta")
                    if isinstance(meta, list):
                        base_info["whitelist_enabled_count"] = sum(
                            1 for m in meta if isinstance(m, dict) and m.get("in_whitelist")
                        )
                    elif isinstance(fdata.get("models"), list):
                        base_info["whitelist_enabled_count"] = len(fdata["models"])
            except Exception:
                pass
    except Exception as exc:
        base_info["error"] = str(exc)

    return base_info


@app.get("/__gateway/debug")
async def debug_host(request: Request) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    host = _host_of(request)
    return {
        "raw_host_header": request.headers.get("host"),
        "parsed_host": host,
        "suffix": DOMAIN_SUFFIX,
        "slug": _slug_of(host),
        "allowed_slug": _allowed_slug(),
        "admin_slug": ADMIN_SLUG,
        "slug_file": str(SLUG_FILE),
        "slug_file_exists": SLUG_FILE.exists(),
        "is_public": _is_public(request),
    }


@app.get("/__gateway/cache")
async def cache_list(request: Request) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    items = cache_store.list_all()
    names = _token_display_index()
    for it in items:
        kid = str(it.get("key_id") or "")
        info = names.get(kid)
        if info:
            if info.get("name"):
                it["key_name"] = info["name"]
            it["key_deleted"] = bool(info.get("deleted"))
    return {"stats": cache_store.stats(), "items": items}


@app.get("/__gateway/cache/one")
async def cache_one(request: Request, key: str, model: str) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    item = cache_store.peek(key, model)
    if not item:
        return JSONResponse({"error": "not found"}, status_code=404)
    return item


@app.post("/__gateway/cache/arm")
async def cache_arm(request: Request, key: str, model: str) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    item = cache_store.arm(key, model)
    if not item:
        return JSONResponse({"error": "no cache for this key+model"}, status_code=404)
    return {"armed": True, "model": model, "key_id": item.get("key_id"), "chars": item.get("chars")}


@app.post("/__gateway/cache/disarm")
async def cache_disarm(request: Request, key: str, model: str) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    return {"disarmed": cache_store.disarm(key, model)}


@app.delete("/__gateway/cache")
async def cache_clear(
    request: Request,
    key: str | None = None,
    key_id: str | None = None,
    model: str | None = None,
) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    if key_id is not None:
        kid_clean = key_id.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{16}", kid_clean):
            return JSONResponse({"error": "invalid key_id"}, status_code=400)
        return {"removed": cache_store.clear(model=model, key_id_val=kid_clean)}
    return {"removed": cache_store.clear(key, model)}


@app.get("/__gateway/known-models")
async def gateway_known_models(request: Request, refresh: bool = False) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    if refresh:
        _MODELS_CACHE["at"] = 0.0
    return {"success": True, "models": await _fetch_known_models()}


@app.get("/api/token/")
async def api_token_list(request: Request) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    items = []
    for it in token_store.list_all():
        enriched = dict(it)
        full_k = "sk-" + str(it.get("key") or "")
        eff = quota_store.resolve_key_rate_limits(it)
        enriched["effective_limits"] = eff
        enriched["inflight"] = _key_inflight_count(full_k)
        enriched["recent_requests"] = _key_recent_count(full_k, int(eff["rate_limit_window"]))
        items.append(enriched)
    return {
        "success": True,
        "data": {
            "items": items,
            "key_rate_defaults": quota_store.get_key_rate_defaults(),
        },
    }


@app.post("/api/token/")
async def api_token_create(request: Request) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        body = {}
    body_dict = body if isinstance(body, dict) else {}
    name = str(body_dict.get("name") or "friend").strip()
    ttl_seconds = body_dict.get("ttl_seconds")
    expires_at = body_dict.get("expires_at")
    if expires_at is None and body_dict.get("expired_time") not in (None, "", -1, 0):
        expires_at = body_dict.get("expired_time")
    expire_action = body_dict.get("expire_action") or "delete"
    allow_web_search = bool(body_dict.get("allow_web_search", True))
    error_cooldown = token_store.normalize_error_cooldown(
        body_dict.get("error_cooldown"), default=True
    )
    item = token_store.create(
        name,
        purpose=body_dict.get("purpose", ""),
        ttl_seconds=ttl_seconds,
        expires_at=expires_at,
        expire_action=expire_action,
        allow_web_search=allow_web_search,
        error_cooldown=error_cooldown,
        max_concurrency=body_dict.get("max_concurrency"),
        rate_limit_count=body_dict.get("rate_limit_count"),
        rate_limit_window=body_dict.get("rate_limit_window"),
        max_input_tokens=body_dict.get("max_input_tokens"),
        model_mode=body_dict.get("model_mode", "all"),
        allowed_models=body_dict.get("allowed_models"),
    )
    _TOKEN_IDX_CACHE["at"] = 0.0
    return {"success": True, "data": item}


def _apply_token_settings(token_id: int, body: dict[str, Any]) -> dict[str, Any] | None:
    kwargs: dict[str, Any] = {}
    if "name" in body:
        kwargs["name"] = body.get("name")
    if "purpose" in body:
        kwargs["purpose"] = body.get("purpose")
    if "ttl_seconds" in body:
        kwargs["ttl_seconds"] = body.get("ttl_seconds")
    if "expires_at" in body:
        kwargs["expires_at"] = body.get("expires_at")
    elif "expired_time" in body:
        exp_raw = body.get("expired_time")
        kwargs["expires_at"] = None if exp_raw in (None, "", -1, 0) else exp_raw
    if "expire_action" in body:
        kwargs["expire_action"] = body.get("expire_action")
    if "allow_web_search" in body and isinstance(body.get("allow_web_search"), bool):
        kwargs["allow_web_search"] = body.get("allow_web_search")
    if "error_cooldown" in body and body.get("error_cooldown") is not None:
        kwargs["error_cooldown"] = token_store.normalize_error_cooldown(
            body.get("error_cooldown"), default=True
        )
    if "status" in body and isinstance(body.get("status"), int):
        kwargs["status"] = body.get("status")
    if "max_concurrency" in body:
        kwargs["max_concurrency"] = body.get("max_concurrency")
    if "rate_limit_count" in body:
        kwargs["rate_limit_count"] = body.get("rate_limit_count")
    if "rate_limit_window" in body:
        kwargs["rate_limit_window"] = body.get("rate_limit_window")
    if "max_input_tokens" in body:
        kwargs["max_input_tokens"] = body.get("max_input_tokens")
    if "model_mode" in body:
        kwargs["model_mode"] = body.get("model_mode")
    if "allowed_models" in body:
        kwargs["allowed_models"] = body.get("allowed_models")
    if "reset_timer" in body:
        kwargs["reset_timer"] = bool(body.get("reset_timer"))
    return token_store.update(token_id, **kwargs)


@app.put("/api/token/{token_id}")
@app.post("/api/token/{token_id}")
@app.post("/api/token/{token_id}/settings")
async def api_token_update_settings(request: Request, token_id: int) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    item = _apply_token_settings(token_id, body)
    if not item:
        return JSONResponse({"success": False, "message": "密钥不存在或已过期删除"}, status_code=404)
    _TOKEN_IDX_CACHE["at"] = 0.0
    return {"success": True, "data": item}


@app.post("/api/token/{token_id}/rotate")
async def api_token_rotate(request: Request, token_id: int) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        body = {}
    body_dict = body if isinstance(body, dict) else {}
    item = token_store.rotate_key(
        token_id,
        reset_timer=bool(body_dict.get("reset_timer", True)),
        reset_used=bool(body_dict.get("reset_quota", True)),
    )
    if not item:
        return JSONResponse({"success": False, "message": "密钥不存在或已过期删除"}, status_code=404)
    _TOKEN_IDX_CACHE["at"] = 0.0
    return {"success": True, "data": item}


@app.post("/api/token/{token_id}/toggle")
async def api_token_toggle(request: Request, token_id: int) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    item = token_store.toggle(token_id)
    if not item:
        return JSONResponse({"success": False, "message": "密钥不存在"}, status_code=404)
    _TOKEN_IDX_CACHE["at"] = 0.0
    return {"success": True, "data": item}


@app.post("/api/token/{token_id}/toggle-search")
async def api_token_toggle_search(request: Request, token_id: int) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    item = token_store.toggle_web_search(token_id)
    if not item:
        return JSONResponse({"success": False, "message": "密钥不存在"}, status_code=404)
    return {"success": True, "data": item}


@app.post("/api/token/{token_id}/models")
async def api_token_models(request: Request, token_id: int) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    kwargs: dict[str, Any] = {}
    if "model_mode" in body:
        kwargs["model_mode"] = body.get("model_mode")
    if "allowed_models" in body:
        kwargs["allowed_models"] = body.get("allowed_models")
    item = token_store.update(token_id, **kwargs)
    if not item:
        return JSONResponse({"success": False, "message": "密钥不存在或已过期删除"}, status_code=404)
    _TOKEN_IDX_CACHE["at"] = 0.0
    return {"success": True, "data": item}


_SEARCH_TOOL_TYPES = frozenset(
    {
        "google_search",
        "google_search_retrieval",
        "web_search",
        "web_search_preview",
        "web_search_preview_2025_03_11",
        "web_search_20250305",
        "google_search_and_image_search",
        "image_search",
    }
)
_SEARCH_NATIVE_KEYS = (
    "googleSearch",
    "google_search",
    "googleSearchRetrieval",
    "google_search_retrieval",
)


def _strip_search_tools_from_body(body: bytes) -> bytes:
    if not body:
        return body
    try:
        obj = json.loads(body)
        if not isinstance(obj, dict):
            return body
        changed = "web_search_options" in obj
        obj.pop("web_search_options", None)
        tools = obj.get("tools")
        if isinstance(tools, list):
            kept = []
            for t in tools:
                if not isinstance(t, dict):
                    kept.append(t)
                    continue
                t_type = str(t.get("type") or "").strip().lower()
                if t_type in _SEARCH_TOOL_TYPES:
                    changed = True
                    continue
                cleaned = {k: v for k, v in t.items() if k not in _SEARCH_NATIVE_KEYS}
                if len(cleaned) != len(t):
                    changed = True
                if not cleaned:
                    continue
                kept.append(cleaned)
            if kept:
                obj["tools"] = kept
            else:
                obj.pop("tools", None)
        if not changed:
            return body
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except Exception:
        return body


_KEY_LIMIT_LOCK = threading.Lock()
_KEY_INFLIGHT: dict[str, int] = {}
_KEY_WINDOW_HITS: dict[str, deque[float]] = {}
_MAX_KEY_WINDOW_HITS = 20000


def _drop_key_window_hits(*keys: str) -> None:
    """密钥被删除/轮换后同步清理其时间窗命中记录，避免哈希槽位残留。"""
    kids = {quota_store.key_id(k) for k in keys if k}
    if not kids:
        return
    with _KEY_LIMIT_LOCK:
        for kid in kids:
            _KEY_WINDOW_HITS.pop(kid, None)


def _reset_key_limits_for_test() -> None:
    with _KEY_LIMIT_LOCK:
        _KEY_INFLIGHT.clear()
        _KEY_WINDOW_HITS.clear()


def _prune_key_hits(q: deque[float], cutoff: float) -> None:
    while q and q[0] <= cutoff:
        q.popleft()
    while len(q) > _MAX_KEY_WINDOW_HITS:
        q.popleft()


def _key_inflight_count(api_key: str) -> int:
    kid = quota_store.key_id(api_key)
    with _KEY_LIMIT_LOCK:
        return _KEY_INFLIGHT.get(kid, 0)


def _key_recent_count(api_key: str, window_sec: int = 60, *, now: float | None = None) -> int:
    kid = quota_store.key_id(api_key)
    cur_ts = time.monotonic() if now is None else float(now)
    cutoff = cur_ts - max(1, int(window_sec))
    with _KEY_LIMIT_LOCK:
        q = _KEY_WINDOW_HITS.get(kid)
        if not q:
            return 0
        _prune_key_hits(q, cur_ts - max(60, int(window_sec)))
        return sum(1 for ts in q if ts > cutoff)


def _try_acquire_key_limit(
    api_key: str,
    tok: dict[str, Any] | None,
    *,
    now: float | None = None,
) -> tuple[bool, str, int]:
    """原子检查并占用单 Key 并发槽与滑动时间窗频率额度；超限返回 (False, 报错, retry_after)。"""
    eff = quota_store.resolve_key_rate_limits(tok)
    max_conc = int(eff["max_concurrency"])
    rate_cnt = int(eff["rate_limit_count"])
    rate_win = int(eff["rate_limit_window"])
    kid = quota_store.key_id(api_key)
    cur_ts = time.monotonic() if now is None else float(now)
    retain_win = max(60, rate_win)

    with _KEY_LIMIT_LOCK:
        cur_inflight = _KEY_INFLIGHT.get(kid, 0)
        if max_conc > 0 and cur_inflight >= max_conc:
            return (
                False,
                f"当前 API 密钥并发已达上限（{cur_inflight}/{max_conc}），请稍后重试。",
                1,
            )

        q = _KEY_WINDOW_HITS.setdefault(kid, deque())
        _prune_key_hits(q, cur_ts - retain_win)
        if rate_cnt > 0:
            cutoff = cur_ts - rate_win
            hits_cnt = 0
            earliest: float | None = None
            for ts in q:
                if ts > cutoff:
                    if earliest is None:
                        earliest = ts
                    hits_cnt += 1
            if hits_cnt >= rate_cnt and earliest is not None:
                retry_after = max(1, int(math.ceil(earliest + rate_win - cur_ts)))
                return (
                    False,
                    f"当前 API 密钥请求过于频繁（{rate_win} 秒内限 {rate_cnt} 次），请 {retry_after} 秒后重试。",
                    retry_after,
                )

        _KEY_INFLIGHT[kid] = cur_inflight + 1
        q.append(cur_ts)
        return True, "", 0


def _release_key_concurrency(api_key: str) -> None:
    kid = quota_store.key_id(api_key)
    with _KEY_LIMIT_LOCK:
        cur = _KEY_INFLIGHT.get(kid, 0)
        if cur <= 1:
            _KEY_INFLIGHT.pop(kid, None)
        else:
            _KEY_INFLIGHT[kid] = cur - 1


def _make_once_releaser(api_key: str) -> Callable[[], None]:
    lock = threading.Lock()
    done = False

    def _release() -> None:
        nonlocal done
        with lock:
            if done:
                return
            done = True
        _release_key_concurrency(api_key)

    return _release


class _GuardedStreamingResponse(StreamingResponse):
    """确保流式响应在结束、报错或客户端尚未消费首包就断开时也能释放并发槽。"""

    def __init__(self, *args: Any, on_finish: Callable[[], None] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_finish = on_finish

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._on_finish is not None:
                self._on_finish()


@app.get("/__gateway/token-rate-defaults")
async def gateway_token_rate_defaults_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    return JSONResponse({"success": True, **quota_store.get_key_rate_defaults()})


@app.post("/__gateway/token-rate-defaults")
async def gateway_token_rate_defaults_set(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    try:
        conc = int(body.get("max_concurrency", 0) or 0) if "max_concurrency" in body else None
        cnt = int(body.get("rate_limit_count", 0) or 0) if "rate_limit_count" in body else None
        win = int(body.get("rate_limit_window", 60) or 60) if "rate_limit_window" in body else None
        in_tok = int(body.get("max_input_tokens", 0) or 0) if "max_input_tokens" in body else None
    except (ValueError, TypeError):
        return JSONResponse({"success": False, "message": "并发、限流与输入 Token 上限参数必须是整数"}, status_code=400)
    saved = quota_store.set_key_rate_defaults(
        max_concurrency=conc,
        rate_limit_count=cnt,
        rate_limit_window=win,
        max_input_tokens=in_tok,
    )
    return JSONResponse({"success": True, **saved})


def _estimate_text_tokens(text: str) -> float:
    if not text:
        return 0.0
    cjk = 0
    for ch in text:
        o = ord(ch)
        if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0x3000 <= o <= 0x303F or 0xFF00 <= o <= 0xFFEF:
            cjk += 1
    other = len(text) - cjk
    return cjk * 0.7 + other * 0.28


def _estimate_value_tokens(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, str):
        return _estimate_text_tokens(val)
    if isinstance(val, list):
        total = 0.0
        for item in val:
            if isinstance(item, dict):
                t = str(item.get("type") or "").lower()
                if t in ("image_url", "input_image", "image") or "inlineData" in item or "inline_data" in item:
                    total += 258.0
                    continue
                if isinstance(item.get("text"), str):
                    total += _estimate_text_tokens(item["text"])
                    continue
            total += _estimate_value_tokens(item)
        return total
    if isinstance(val, dict):
        total = 0.0
        for k, v in val.items():
            if k in ("data", "b64_json") and isinstance(v, str) and len(v) > 256:
                total += 258.0
            else:
                total += _estimate_value_tokens(v)
        return total
    return _estimate_text_tokens(str(val))


def _estimate_request_input_tokens(body: bytes) -> int:
    """毫秒级零依赖估算 OpenAI/Gemini 请求输入 Token 数。"""
    if not body:
        return 0
    try:
        obj = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        return 0
    if not isinstance(obj, dict):
        return 0
    total = 0.0
    messages = obj.get("messages")
    if isinstance(messages, list):
        for m in messages:
            total += 4.0
            if isinstance(m, dict):
                total += _estimate_value_tokens(m.get("content"))
                if m.get("tool_calls"):
                    total += _estimate_value_tokens(m.get("tool_calls"))
                if m.get("name"):
                    total += _estimate_text_tokens(str(m.get("name")))
    contents = obj.get("contents")
    if isinstance(contents, list):
        for c in contents:
            total += 4.0
            if isinstance(c, dict):
                total += _estimate_value_tokens(c.get("parts"))
    for extra_k in ("system", "systemInstruction", "system_instruction", "prompt", "input", "tools"):
        if extra_k in obj and obj[extra_k]:
            total += _estimate_value_tokens(obj[extra_k])
    return int(round(total))


def _rewrite_model_in_body(body: bytes, new_model: str) -> bytes:
    if not body or not new_model:
        return body
    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception:
        return body
    if not isinstance(obj, dict) or obj.get("model") == new_model:
        return body
    obj["model"] = new_model
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _rewrite_response_model_json(raw: bytes, display_model: str) -> bytes:
    if not raw or not display_model:
        return raw
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return raw
    if not isinstance(obj, dict) or "model" not in obj or obj.get("model") == display_model:
        return raw
    obj["model"] = display_model
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _rewrite_sse_model_chunk(chunk: bytes, display_model: str) -> bytes:
    if not chunk or not display_model or b'"model"' not in chunk:
        return chunk
    try:
        text = chunk.decode("utf-8")
    except Exception:
        return chunk
    lines = text.splitlines(keepends=True)
    changed = False
    out_lines: list[str] = []
    for line in lines:
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]" and '"model"' in payload:
                try:
                    obj = json.loads(payload)
                    if isinstance(obj, dict) and obj.get("model") and obj.get("model") != display_model:
                        obj["model"] = display_model
                        eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                        out_lines.append("data: " + json.dumps(obj, ensure_ascii=False) + eol)
                        changed = True
                        continue
                except Exception:
                    pass
        out_lines.append(line)
    return "".join(out_lines).encode("utf-8") if changed else chunk


_INSTABOX_PROC: subprocess.Popen[bytes] | None = None
_INSTABOX_PROC_MODE = ""
_INSTABOX_LOCK = threading.Lock()
_INSTABOX_LAST_ERR = ""


def _instabox_script_path(mode: str = "times") -> Path | None:
    name = "instabox_keepalive.py" if mode == "keepalive" else "instabox_scheduler.py"
    cand = Path(__file__).resolve().parent.parent / "keeper" / name
    return cand if cand.is_file() else None


def _mask_secret(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return s[:4] + "****" + s[-4:]


def _stop_instabox_scheduler() -> None:
    global _INSTABOX_PROC, _INSTABOX_PROC_MODE
    with _INSTABOX_LOCK:
        proc = _INSTABOX_PROC
        _INSTABOX_PROC = None
        _INSTABOX_PROC_MODE = ""
    if proc is not None:
        _terminate_proc(proc)


def _validate_instabox_times(raw: str) -> list[str]:
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    if not parts:
        raise ValueError("固定时刻表不能为空（示例：00:00,06:00,12:00,18:00）")
    cleaned: list[str] = []
    for p in parts:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", p)
        if not m:
            raise ValueError(f"无效时刻「{p}」，请用 24 小时制 HH:MM（例如 00:00,06:00,12:00,18:00）")
        h, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= h <= 23 and 0 <= mm <= 59):
            raise ValueError(f"时刻超出范围「{p}」")
        fmt = f"{h:02d}:{mm:02d}"
        if fmt not in cleaned:
            cleaned.append(fmt)
    return sorted(cleaned)


def _validate_instabox_interval(raw: str) -> str:
    text = (raw or "").strip()
    m = re.fullmatch(r"(\d+)\s*([smhd]?)", text, re.IGNORECASE)
    if not m or int(m.group(1)) <= 0:
        raise ValueError(f"无效间隔「{text}」，示例：6h、4h、360m、21600s")
    return f"{int(m.group(1))}{(m.group(2) or 's').lower()}"


def _validate_instabox_ping_interval(raw: Any) -> int:
    if isinstance(raw, bool):
        raise ValueError("心跳间隔必须为 60~1500 秒的正整数（须小于 1800 秒以防止 30 分钟空闲休眠）")
    try:
        text = str(raw).strip() if not isinstance(raw, int) else str(raw)
        if not text or not re.fullmatch(r"[+-]?\d+", text):
            raise ValueError("not int")
        val = int(text)
    except (ValueError, TypeError):
        raise ValueError(
            f"无效心跳间隔「{raw}」，请输入 60~1500 秒的正整数（须小于 1800 秒以防止 30 分钟空闲休眠）"
        )
    if val < 60 or val > 1500:
        raise ValueError(
            f"心跳间隔超出范围（{val} 秒），须在 60~1500 秒之间（须小于 1800 秒以防止 30 分钟空闲休眠）"
        )
    return val


def _resolve_instabox_ping_url(cfg: dict[str, Any] | None = None) -> str:
    explicit = str((cfg or {}).get("ping_url") or "").strip()
    if explicit:
        return explicit
    base = ""
    try:
        fd = quota_store.get_fixed_domain(include_secret=False)
        if isinstance(fd, dict):
            base = str(fd.get("url") or "").strip()
    except Exception:
        base = ""
    if not base:
        try:
            base = (_read_quick_url() or "").strip()
        except Exception:
            base = ""
    if not base:
        return ""
    return f"{base.rstrip('/')}/__gateway/health"


def _sync_instabox_scheduler_proc(*, restart_if_running: bool = False) -> dict[str, Any]:
    global _INSTABOX_PROC, _INSTABOX_PROC_MODE, _INSTABOX_LAST_ERR
    cfg = quota_store.get_instabox_scheduler_raw()
    mode = str(cfg.get("mode") or "times").strip().lower()
    if mode not in ("keepalive", "times", "interval"):
        mode = "times"
    ping_interval = int(cfg.get("ping_interval") or 600)
    ping_url_saved = str(cfg.get("ping_url") or "").strip()
    eff_ping_url = _resolve_instabox_ping_url(cfg)
    env_key = (os.getenv("INSTABOX_API_KEY") or "").strip()
    env_mid = (os.getenv("INSTABOX_MACHINE_ID") or "").strip()
    eff_key = cfg.get("api_key") or ("" if env_key.startswith(("ibk_your_", "your_")) else env_key)
    eff_mid = cfg.get("machine_id") or ("" if env_mid.startswith(("m_your_", "your_")) else env_mid)
    script = _instabox_script_path(mode)
    enabled = bool(cfg.get("enabled"))

    with _INSTABOX_LOCK:
        proc = _INSTABOX_PROC
        alive = proc is not None and proc.poll() is None
        if not enabled:
            if proc is not None:
                _INSTABOX_PROC = None
                _INSTABOX_PROC_MODE = ""
                _terminate_proc(proc)
            _INSTABOX_LAST_ERR = ""
            alive = False
        elif (restart_if_running or _INSTABOX_PROC_MODE != mode) and proc is not None:
            _INSTABOX_PROC = None
            _INSTABOX_PROC_MODE = ""
            _terminate_proc(proc)
            alive = False
        elif not alive and proc is not None:
            _INSTABOX_PROC = None
            _INSTABOX_PROC_MODE = ""
            proc = None

        if enabled and not alive and script is not None and eff_key and eff_mid:
            child_env = os.environ.copy()
            child_env["INSTABOX_SCHEDULER_ENABLED"] = "1"
            child_env["INSTABOX_API_KEY"] = eff_key
            child_env["INSTABOX_MACHINE_ID"] = eff_mid
            if mode == "keepalive":
                child_env["INSTABOX_KEEPALIVE_MODE"] = "keepalive"
                child_env["KEEPALIVE_PING_INTERVAL"] = str(ping_interval)
                if eff_ping_url:
                    child_env["RELAY_PING_URL"] = eff_ping_url
                else:
                    child_env.pop("RELAY_PING_URL", None)
                proxy_url = (os.getenv("RELAY_PROXY_URL") or "").strip()
                if proxy_url:
                    child_env["RELAY_PROXY_URL"] = proxy_url
            else:
                child_env["INSTABOX_KEEPALIVE_MODE"] = mode
                if cfg.get("schedule_tz"):
                    child_env["INSTABOX_SCHEDULE_TZ"] = str(cfg["schedule_tz"])
                if mode == "interval":
                    child_env["INSTABOX_RESTART_INTERVAL"] = str(cfg.get("restart_interval") or "6h")
                    child_env["INSTABOX_RESTART_TIMES"] = ""
                else:
                    child_env["INSTABOX_RESTART_INTERVAL"] = ""
                    child_env["INSTABOX_RESTART_TIMES"] = str(
                        cfg.get("restart_times") or "00:00,06:00,12:00,18:00"
                    )
            try:
                _INSTABOX_PROC = subprocess.Popen(
                    [sys.executable, str(script)],
                    cwd=str(script.parent.parent),
                    env=child_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_win_hidden_kwargs(),
                )
                _INSTABOX_PROC_MODE = mode
                _INSTABOX_LAST_ERR = ""
                proc = _INSTABOX_PROC
                alive = True
            except Exception as exc:  # noqa: BLE001
                _INSTABOX_LAST_ERR = f"启动调度进程失败: {exc}"
                _INSTABOX_PROC_MODE = ""
                proc = None
                alive = False

    if not enabled:
        status_note = "默认关闭（按需手动开启；常规空闲 30 分钟休眠无冷却，免费单次上限 480 分钟 / 8 小时）"
    elif alive:
        if mode == "keepalive":
            status_note = f"持续保活守护运行中（PID {proc.pid}，每 {ping_interval}s 心跳防 30 分钟休眠 + 满 8h 前自动续期）"
        else:
            status_note = f"后台定时重启守护运行中（PID {proc.pid}）"
    elif not eff_key or not eff_mid:
        status_note = "已开启偏好，请配置 InstaBox API Key 与实例 ID 后即可激活后台定时拉起"
    elif script is None:
        status_note = "已开启偏好（当前部署包不含本地 keeper 脚本；请在宿主机 .env 设 INSTABOX_SCHEDULER_ENABLED=1 运行 start-relay.ps1）"
    else:
        status_note = _INSTABOX_LAST_ERR or "已开启，等待触发"

    return {
        "enabled": enabled,
        "mode": mode,
        "restart_times": cfg.get("restart_times") or "00:00,06:00,12:00,18:00",
        "restart_interval": cfg.get("restart_interval") or "6h",
        "schedule_tz": cfg.get("schedule_tz") or "",
        "ping_interval": ping_interval,
        "ping_url": ping_url_saved,
        "machine_id": eff_mid,
        "has_api_key": bool(eff_key),
        "api_key_masked": _mask_secret(eff_key),
        "script_available": script is not None,
        "running": alive,
        "pid": proc.pid if (proc is not None and alive) else None,
        "status_note": status_note,
        "last_error": _INSTABOX_LAST_ERR,
    }


@app.get("/__gateway/instabox-scheduler")
async def gateway_instabox_scheduler_get(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    return JSONResponse({"success": True, **_sync_instabox_scheduler_proc(restart_if_running=False)})


@app.post("/__gateway/instabox-scheduler")
async def gateway_instabox_scheduler_set(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
    patch: dict[str, Any] = {}
    if "enabled" in body:
        patch["enabled"] = bool(body["enabled"])
    if "mode" in body:
        m = str(body["mode"] or "times").strip().lower()
        if m not in ("keepalive", "times", "interval"):
            return JSONResponse(
                {"success": False, "message": "mode 仅支持 keepalive、times 或 interval"},
                status_code=400,
            )
        patch["mode"] = m
    try:
        if "restart_times" in body and body["restart_times"] is not None:
            rt = str(body["restart_times"]).strip()
            if rt:
                patch["restart_times"] = ",".join(_validate_instabox_times(rt))
        if "restart_interval" in body and body["restart_interval"] is not None:
            ri = str(body["restart_interval"]).strip()
            if ri:
                patch["restart_interval"] = _validate_instabox_interval(ri)
        if "ping_interval" in body and body["ping_interval"] is not None:
            raw_pi = body["ping_interval"]
            if not (isinstance(raw_pi, str) and not raw_pi.strip()):
                patch["ping_interval"] = _validate_instabox_ping_interval(raw_pi)
        if "ping_url" in body and body["ping_url"] is not None:
            pu = str(body["ping_url"]).strip()
            if pu and not pu.lower().startswith(("http://", "https://")):
                raise ValueError("心跳地址必须以 http:// 或 https:// 开头（或留空自动检测）")
            patch["ping_url"] = pu
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    for k in ("schedule_tz", "machine_id", "api_key"):
        if k in body and body[k] is not None:
            patch[k] = str(body[k]).strip()

    quota_store.set_instabox_scheduler(patch)
    state = _sync_instabox_scheduler_proc(restart_if_running=True)
    return JSONResponse({"success": True, **state})


@app.post("/__gateway/instabox-scheduler/run-once")
async def gateway_instabox_scheduler_run_once(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    force_restart = False
    try:
        body = await request.json()
        if isinstance(body, dict):
            force_restart = bool(body.get("force_restart"))
    except Exception:
        force_restart = False
    cfg = quota_store.get_instabox_scheduler_raw()
    mode = str(cfg.get("mode") or "times").strip().lower()
    env_key = (os.getenv("INSTABOX_API_KEY") or "").strip()
    env_mid = (os.getenv("INSTABOX_MACHINE_ID") or "").strip()
    eff_key = cfg.get("api_key") or ("" if env_key.startswith(("ibk_your_", "your_")) else env_key)
    eff_mid = cfg.get("machine_id") or ("" if env_mid.startswith(("m_your_", "your_")) else env_mid)
    if not eff_key or not eff_mid:
        return JSONResponse(
            {"success": False, "message": "请先配置 InstaBox API Key 与实例 ID (m_...)"},
            status_code=400,
        )
    root_dir = str(Path(__file__).resolve().parent.parent)
    if root_dir not in sys.path:
        sys.path.insert(0, root_dir)
    try:
        proxy_url = (os.getenv("RELAY_PROXY_URL") or "").strip() or None
        if mode == "keepalive" and not force_restart:
            from keeper import instabox_keepalive as _ib_ka  # type: ignore

            eff_ping_url = _resolve_instabox_ping_url(cfg)

            def _do_keepalive_once():
                with httpx.Client(proxy=proxy_url, timeout=20.0) as hc:
                    return _ib_ka.run_keepalive_once(
                        hc,
                        api_key=eff_key,
                        machine_id=eff_mid,
                        ping_url=eff_ping_url or None,
                        proxy_url=proxy_url,
                    )

            res = await asyncio.to_thread(_do_keepalive_once)
            return JSONResponse(
                {
                    "success": True,
                    "machine_id": eff_mid,
                    "state": res.get("state"),
                    "action": res.get("action"),
                }
            )

        from keeper import instabox_scheduler as _ib_sched  # type: ignore

        def _do_once():
            with httpx.Client(proxy=proxy_url, timeout=20.0) as hc:
                return _ib_sched.restart_and_boot_relay(
                    hc,
                    api_key=eff_key,
                    machine_id=eff_mid,
                )

        m = await asyncio.to_thread(_do_once)
        return JSONResponse({"success": True, "machine_id": eff_mid, "state": m.get("state")})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"success": False, "message": f"触发失败: {exc}"}, status_code=502)


@app.get("/__gateway/update/status")
async def gateway_update_status(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    info = await asyncio.to_thread(repo_updater.get_local_version_info)
    return JSONResponse({"success": True, "busy": _UPDATE_LOCK.locked(), **info})


@app.post("/__gateway/update/check")
async def gateway_update_check(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    if _UPDATE_LOCK.locked():
        return JSONResponse(
            {"success": False, "message": "已有更新任务正在执行，请稍后再试"},
            status_code=409,
        )
    async with _UPDATE_LOCK:
        result = await asyncio.to_thread(repo_updater.check_repo_update)
    return JSONResponse({"success": not bool(result.get("error")), **result})


@app.post("/__gateway/update/apply")
async def gateway_update_apply(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    raw_body = await request.body()
    allow_autostash = False
    if raw_body and raw_body.strip():
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except Exception:
            return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"success": False, "message": "请求格式错误"}, status_code=400)
        allow_autostash = bool(body.get("allow_autostash", False))
    if _UPDATE_LOCK.locked():
        return JSONResponse(
            {"success": False, "message": "已有更新任务正在执行，请稍后再试"},
            status_code=409,
        )
    async with _UPDATE_LOCK:
        result = await asyncio.to_thread(
            repo_updater.apply_repo_update,
            allow_autostash=allow_autostash,
        )
    return JSONResponse(result)


@app.post("/__gateway/update/restart")
async def gateway_update_restart(request: Request) -> Response:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    if _UPDATE_LOCK.locked():
        return JSONResponse(
            {"success": False, "message": "仓库更新尚未完成，请稍后再重启"},
            status_code=409,
        )
    ok, msg = repo_updater.schedule_gateway_restart(Path(__file__).resolve())
    if not ok:
        return JSONResponse({"success": False, "message": msg}, status_code=400)
    return JSONResponse({"success": True, "message": "正在重启网关，请稍候 3~5 秒自动刷新..."})


@app.delete("/api/token/{token_id}")
async def api_token_delete(request: Request, token_id: int) -> Any:
    deny = _require_admin_api(request)
    if deny is not None:
        return deny
    ok = token_store.delete(token_id)
    _TOKEN_IDX_CACHE["at"] = 0.0
    if not ok:
        return JSONResponse({"success": False, "message": "密钥不存在"}, status_code=404)
    return {"success": True}


# ------------------------------------------------------------------ 模型短时连续报错熔断冷却

_MODEL_ERR_THRESHOLD = max(1, int(os.getenv("GATEWAY_MODEL_ERR_THRESHOLD", "3")))
_MODEL_ERR_WINDOW = max(10.0, float(os.getenv("GATEWAY_MODEL_ERR_WINDOW", "120")))
_MODEL_COOLDOWN_SEC = max(10.0, float(os.getenv("GATEWAY_MODEL_COOLDOWN_SEC", "300")))
_MODEL_CIRCUIT_MAX = 256
_MODEL_CIRCUIT: dict[str, dict[str, Any]] = {}


def _circuit_slot(model: str) -> str:
    return cache_store._base_model(model or "")


def _key_error_cooldown_enabled(tok: dict[str, Any] | None) -> bool:
    if tok is None:
        return True
    return token_store.normalize_error_cooldown(tok.get("error_cooldown"), default=True)


def _model_cooldown_remaining(model: str) -> int:
    slot = _circuit_slot(model)
    if not slot:
        return 0
    st = _MODEL_CIRCUIT.get(slot)
    if not st:
        return 0
    rem = float(st.get("cooldown_until") or 0) - time.time()
    if rem <= 0:
        return 0
    return int(rem) + 1


def _record_model_error(model: str, status_code: int = 502) -> int:
    """记录一次上游报错；短时间内连续报错达到阈值返回触发的冷却秒数，否则返回 0。"""
    if status_code in (400, 404, 422, 499):
        return 0
    slot = _circuit_slot(model)
    if not slot:
        return 0
    now = time.time()
    expired = [
        k
        for k, v in _MODEL_CIRCUIT.items()
        if k != slot
        and float(v.get("cooldown_until") or 0) <= now
        and not any(now - t <= _MODEL_ERR_WINDOW for t in (v.get("fails") or ()))
    ]
    for k in expired:
        _MODEL_CIRCUIT.pop(k, None)

    st = _MODEL_CIRCUIT.pop(slot, None) or {"fails": [], "cooldown_until": 0.0}
    fails = [t for t in st.get("fails", []) if now - t <= _MODEL_ERR_WINDOW]
    fails.append(now)
    if len(fails) >= _MODEL_ERR_THRESHOLD:
        st["fails"] = []
        st["cooldown_until"] = now + _MODEL_COOLDOWN_SEC
        result = int(_MODEL_COOLDOWN_SEC)
    else:
        st["fails"] = fails
        result = 0
    _MODEL_CIRCUIT[slot] = st

    limit = max(1, int(_MODEL_CIRCUIT_MAX))
    while len(_MODEL_CIRCUIT) > limit:
        oldest = next((k for k in _MODEL_CIRCUIT if k != slot), None)
        if oldest is None:
            break
        _MODEL_CIRCUIT.pop(oldest, None)
    return result


def _record_model_success(model: str) -> None:
    slot = _circuit_slot(model)
    if slot:
        _MODEL_CIRCUIT.pop(slot, None)


MY_QUOTA_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>我的额度查询 - Egg Relay</title>
<style>
  :root {
    --bg: #f5f7fa; --card: #fff; --border: #e5e7eb; --text: #111827; --muted: #6b7280;
    --brand: #2563eb; --input-bg: #fff; --input-bd: #d1d5db;
    --ok-bg: #dcfce7; --ok-fg: #166534; --warn-bg: #fef3c7; --warn-fg: #92400e;
    --err-bg: #fee2e2; --err-fg: #991b1b; --info-bg: #eff6ff; --info-fg: #1d4ed8;
    --badge-bg: #f3f4f6; --badge-fg: #374151;
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --bg: #0b1120; --card: #111827; --border: #283548; --text: #f1f5f9; --muted: #94a3b8;
    --input-bg: #0f172a; --input-bd: #334155;
    --ok-bg: rgba(16,185,129,.16); --ok-fg: #6ee7b7; --warn-bg: rgba(245,158,11,.16); --warn-fg: #fcd34d;
    --err-bg: rgba(239,68,68,.16); --err-fg: #fca5a5; --info-bg: rgba(59,130,246,.16); --info-fg: #93c5fd;
    --badge-bg: #1e293b; --badge-fg: #cbd5e1;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); padding: 28px 16px; }
  .wrap { max-width: 780px; margin: 0 auto; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 18px 20px; margin-bottom: 16px; }
  .hd-row { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }
  h1 { margin: 0 0 6px; font-size: 20px; }
  .sub { color: var(--muted); font-size: 13px; margin-bottom: 16px; }
  .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  input { flex: 1; min-width: 240px; padding: 10px 12px; border: 1px solid var(--input-bd); border-radius: 9px; font-size: 14px; font-family: ui-monospace, monospace; background: var(--input-bg); color: var(--text); }
  button { padding: 10px 18px; border-radius: 9px; border: 0; background: var(--brand); color: #fff; font-size: 14px; font-weight: 600; cursor: pointer; }
  button.ghost { padding: 6px 12px; font-size: 12px; background: var(--badge-bg); color: var(--text); border: 1px solid var(--border); }
  button:disabled { opacity: .6; cursor: default; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 10px; }
  th, td { padding: 9px 10px; border-bottom: 1px solid var(--border); text-align: left; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  .mono { font-family: ui-monospace, monospace; font-size: 12px; }
  .tag { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; }
  .ok { background: var(--ok-bg); color: var(--ok-fg); }
  .warn { background: var(--warn-bg); color: var(--warn-fg); }
  .err { background: var(--err-bg); color: var(--err-fg); }
  .info { background: var(--info-bg); color: var(--info-fg); }
  .muted-badge { background: var(--badge-bg); color: var(--badge-fg); }
  .hidden { display: none; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="hd-row">
      <div>
        <h1>我的 API 额度查询</h1>
        <div class="sub">输入你自己的 sk- 密钥，查看剩余调用次数、联网搜索权限与模型冷却状态</div>
      </div>
      <button type="button" id="btn-my-theme" class="ghost">🌙 暗夜</button>
    </div>
    <form id="f" class="row">
      <input id="k" type="password" placeholder="粘贴你的 sk-... 密钥" autocomplete="off" />
      <button id="btn" type="submit">查询额度</button>
    </form>
    <div id="msg" style="margin-top:10px;font-size:13px;color:#ef4444"></div>
  </div>
  <div id="res" class="card hidden"></div>
</div>
<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const MY_THEME_KEY = 'egg_relay_quota_theme';
function applyMyTheme(mode) {
  const m = mode === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', m);
  const b = $('btn-my-theme');
  if (b) b.textContent = m === 'dark' ? '☀️ 白天' : '🌙 暗夜';
}
(() => {
  let saved = '';
  try { saved = localStorage.getItem(MY_THEME_KEY) || ''; } catch {}
  if (!saved && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) saved = 'dark';
  applyMyTheme(saved || 'light');
  $('btn-my-theme')?.addEventListener('click', () => {
    const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    applyMyTheme(next);
    try { localStorage.setItem(MY_THEME_KEY, next); } catch {}
  });
})();
$('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  const key = $('k').value.trim();
  $('msg').textContent = '';
  $('res').classList.add('hidden');
  if (!key) { $('msg').textContent = '请输入 sk- 密钥'; return; }
  $('btn').disabled = true;
  try {
    const r = await fetch('/__gateway/my-quota', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({key})
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || !d.success) {
      let em = d.message || (d.error && d.error.message) || '';
      if (!em) {
        if (r.status === 502 || r.status === 503) em = `网关服务暂时不可用（HTTP ${r.status}）；解决方案：请检查网关是否正在运行后重试`;
        else if (r.status === 504 || r.status === 524) em = `查询请求超时（HTTP ${r.status}）；解决方案：请检查网络或隧道连通性后重试`;
        else em = `查询失败（HTTP ${r.status}）；解决方案：请确认 sk- 密钥是否正确后重试`;
      }
      throw new Error(em);
    }
    const st = d.stats || {};
    const rows = d.rows || [];
    const expText = (() => {
      if (!d.expires_at) return '永久有效';
      const dt = new Date(Number(d.expires_at) * 1000);
      const p = (n) => String(n).padStart(2, '0');
      const actMap = {delete: '到期删除', rotate_key: '到期换密', renew_quota: '到期刷新配额'};
      return `${dt.getFullYear()}-${p(dt.getMonth()+1)}-${p(dt.getDate())} ${p(dt.getHours())}:${p(dt.getMinutes())} (${actMap[d.expire_action] || '到期失效'})`;
    })();
    const rl = d.rate_limits || {};
    const rlParts = [];
    rlParts.push(rl.max_concurrency > 0 ? `并发 ${rl.inflight ?? 0}/${rl.max_concurrency}` : '并发不限');
    if (rl.rate_limit_count > 0) rlParts.push(`${rl.rate_limit_window || 60}s 内限 ${rl.rate_limit_count} 次 (近窗已用 ${rl.recent_requests ?? 0})`);
    if (rl.max_input_tokens > 0) rlParts.push(`单次输入上限 ${rl.max_input_tokens} tokens`);
    const rf = d.refresh || {};
    const rfText = rf.effective_mode === 'never'
      ? '不自动刷新'
      : rf.effective_mode === 'interval'
        ? `每 ${Math.round((rf.effective_interval_seconds || 86400) / 60)} 分钟重置`
        : `每天 ${rf.effective_daily_time || '16:00'} 自动刷新`;
    const scopeText = d.model_mode === 'whitelist' ? `仅限 ${(d.allowed_models || []).length} 个模型` : '全模型可用';
    const purposeBadge = d.purpose ? ` <span class="tag muted-badge" title="用途说明">${esc(d.purpose)}</span>` : '';
    $('res').innerHTML = `
      <div class="row" style="justify-content:space-between;margin-bottom:10px">
        <div><b>${esc(d.name)}</b>${purposeBadge} <span class="tag ${d.model_mode === 'whitelist' ? 'warn' : 'info'}">${esc(scopeText)}</span> <span class="tag ${d.allow_web_search ? 'ok' : 'warn'}">${d.allow_web_search ? '允许联网搜索' : '禁止联网搜索'}</span> <span class="tag ${d.error_cooldown === false ? 'muted-badge' : 'info'}">${d.error_cooldown === false ? '已关闭错误冷却' : '错误过多冷却'}</span> <span class="tag info">${esc(expText)}</span> <span class="tag info">${esc(rfText)}</span> <span class="tag muted-badge">${esc(rlParts.join(' · '))}</span></div>
        <div style="font-size:12px;color:var(--muted)">累计请求 ${esc(st.total ?? 0)} · 成功 ${esc(st.ok ?? 0)} · Token ${esc(st.total_tokens ?? 0)}</div>
      </div>
      <table>
        <thead><tr><th>模型</th><th>已用</th><th>上限</th><th>剩余</th><th>状态</th></tr></thead>
        <tbody>
          ${rows.map(m => {
            const qText = m.quota === -1 ? '不限' : esc(m.quota ?? 0);
            const rText = m.remaining === -1 ? '不限' : esc(m.remaining ?? 0);
            const avail = m.remaining === -1 || (m.remaining ?? 0) > 0;
            const dispModel = m.display_model || m.model;
            return `<tr>
            <td class="mono">${esc(dispModel)}</td>
            <td>${esc(m.used ?? 0)}</td>
            <td>${qText}</td>
            <td><b>${rText}</b></td>
            <td>${m.cooldown_remaining > 0 ? `<span class="tag warn">冷却中 ${esc(m.cooldown_remaining)}s</span>` : (avail ? '<span class="tag ok">可用</span>' : '<span class="tag err">已耗尽</span>')}</td>
          </tr>`;
          }).join('') || '<tr><td colspan="5">暂无模型数据</td></tr>'}
        </tbody>
      </table>`;
    $('res').classList.remove('hidden');
  } catch (err) {
    const raw = err && err.message ? String(err.message) : String(err || '');
    const low = raw.toLowerCase();
    if (low.includes('failed to fetch') || low.includes('networkerror') || low.includes('load failed')) {
      $('msg').textContent = `无法连接网关服务（网关进程可能未启动或网络已断开）；解决方案：请检查服务状态或刷新页面后重试（原始信息：${raw}）`;
    } else {
      $('msg').textContent = raw || '查询失败，请稍后重试';
    }
  } finally {
    $('btn').disabled = false;
  }
});
</script>
</body>
</html>"""


@app.get("/my")
async def my_quota_page(request: Request) -> Response:
    host = _host_of(request)
    slug = _slug_of(host)
    if slug and slug != ADMIN_SLUG:
        allowed = _allowed_slug()
        if allowed and slug != allowed:
            return _slug_reject("该地址已失效，请向管理员获取最新地址。")
    reject = _quick_guard(host, "GET", "my", request)
    if reject is not None:
        return reject
    return HTMLResponse(MY_QUOTA_HTML, headers={"Cache-Control": "no-store"})


@app.post("/__gateway/my-quota")
async def my_quota_api(request: Request) -> Response:
    host = _host_of(request)
    slug = _slug_of(host)
    if slug and slug != ADMIN_SLUG:
        allowed = _allowed_slug()
        if allowed and slug != allowed:
            return _slug_reject("该地址已失效，请向管理员获取最新地址。")
    reject = _quick_guard(host, "POST", "__gateway/my-quota", request)
    if reject is not None:
        return reject
    try:
        body = await request.json()
    except Exception:
        body = {}
    key = str((body or {}).get("key") or _api_key(request) or "").strip()
    tok = token_store.verify(key)
    if not tok:
        return JSONResponse({"success": False, "message": "密钥无效或已被禁用"}, status_code=401)
    known = await _fetch_known_models()
    summary = quota_store.summary(key, known)
    if token_store.normalize_model_mode(tok.get("model_mode")) == "whitelist":
        summary["rows"] = [
            r for r in (summary.get("rows") or []) if token_store.is_model_allowed(tok, str(r.get("model") or ""))
        ]
    cooldown_enabled = _key_error_cooldown_enabled(tok)
    aliases = quota_store.resolve_model_aliases(key)
    for m in summary.get("rows") or []:
        mname = str(m.get("model") or "")
        m["display_model"] = quota_store.apply_model_alias(mname, aliases)
        m["cooldown_remaining"] = (
            _model_cooldown_remaining(mname)
            if cooldown_enabled
            else 0
        )
    kid = quota_store.key_id(key)
    st = log_store.stats(kid)
    exp_ts = (tok or {}).get("expires_at")
    exp_action = str((tok or {}).get("expire_action") or "delete")
    act_label = {"delete": "到期删除", "rotate_key": "到期换新密钥", "renew_quota": "到期刷新周期配额"}.get(exp_action, exp_action)
    exp_text = (
        f"{datetime.fromtimestamp(int(exp_ts)).strftime('%Y-%m-%d %H:%M')}（{act_label}）"
        if exp_ts
        else "永久有效"
    )
    eff_rl = quota_store.resolve_key_rate_limits(tok)
    eff_rl_payload = {
        **eff_rl,
        "inflight": _key_inflight_count(key),
        "recent_requests": _key_recent_count(key, int(eff_rl["rate_limit_window"])),
    }
    return JSONResponse(
        {
            "success": True,
            "name": tok.get("name") or "",
            "purpose": token_store.normalize_purpose(tok.get("purpose")),
            "allow_web_search": bool(tok.get("allow_web_search", True)),
            "error_cooldown": cooldown_enabled,
            "model_mode": token_store.normalize_model_mode(tok.get("model_mode")),
            "allowed_models": token_store.normalize_allowed_models(tok.get("allowed_models")),
            "expires_at": exp_ts,
            "ttl_seconds": tok.get("ttl_seconds"),
            "expire_action": exp_action,
            "rate_limits": eff_rl_payload,
            "stats": st,
            **summary,
        }
    )


async def _serve_quota_query_model(
    api_key: str,
    tok: dict[str, Any] | None,
    stream: bool,
) -> Response:
    known = await _fetch_known_models()
    summary = quota_store.summary(api_key, known)
    is_wl = tok is not None and token_store.normalize_model_mode(tok.get("model_mode")) == "whitelist"
    if is_wl:
        summary["rows"] = [
            r for r in (summary.get("rows") or []) if token_store.is_model_allowed(tok, str(r.get("model") or ""))
        ]
    kid = quota_store.key_id(api_key)
    st = log_store.stats(kid)
    name = (tok or {}).get("name") or quota_store.key_preview(api_key)
    purpose = token_store.normalize_purpose((tok or {}).get("purpose"))
    search_flag = "允许" if (tok or {}).get("allow_web_search", True) else "禁止"
    cooldown_enabled = _key_error_cooldown_enabled(tok)
    cooldown_flag = "开启（连续报错自动冷却5分钟）" if cooldown_enabled else "关闭（不锁定模型）"
    allowed_cnt = len(token_store.normalize_allowed_models((tok or {}).get("allowed_models")))
    scope_flag = f"仅限勾选（{allowed_cnt} 个基础模型）" if is_wl else "全模型放开"
    exp_ts = (tok or {}).get("expires_at")
    exp_action = str((tok or {}).get("expire_action") or "delete")
    act_label = {"delete": "到期删除", "rotate_key": "到期换新密钥", "renew_quota": "到期刷新周期配额"}.get(exp_action, exp_action)
    exp_line = (
        f"{datetime.fromtimestamp(int(exp_ts)).strftime('%Y-%m-%d %H:%M')}（{act_label}）"
        if exp_ts
        else "永久有效"
    )
    eff_rl = quota_store.resolve_key_rate_limits(tok)
    conc_txt = f"{eff_rl['max_concurrency']} 并发" if eff_rl["max_concurrency"] > 0 else "并发不限"
    win_txt = (
        f"每 {eff_rl['rate_limit_window']} 秒最多 {eff_rl['rate_limit_count']} 次"
        if eff_rl["rate_limit_count"] > 0
        else "时间窗频率不限"
    )
    in_tok_txt = (
        f" · 单次输入上限 {eff_rl['max_input_tokens']} tokens"
        if int(eff_rl.get("max_input_tokens") or 0) > 0
        else ""
    )
    def_q = summary.get("default", 0)
    def_text = "不限" if def_q == quota_store.UNLIMITED else f"{def_q} 次"
    rf = summary.get("refresh") or {}
    if rf.get("effective_mode") == "never":
        rf_line = "不自动刷新（仅手动清零）"
    elif rf.get("effective_mode") == "interval":
        iv_s = int(rf.get("effective_interval_seconds") or 86400)
        rf_line = f"每 {iv_s // 3600} 小时重置" if iv_s % 3600 == 0 else f"每 {max(1, iv_s // 60)} 分钟重置"
    else:
        rf_line = f"每天 {rf.get('effective_daily_time') or '16:00'} 自动刷新重置"
    lines = [
        f"**密钥：{name}**",
        *([f"- 用途说明：{purpose}"] if purpose else []),
        f"- 可用模型范围：{scope_flag}",
        f"- 联网搜索权限：{search_flag}",
        f"- 错误过多冷却：{cooldown_flag}",
        f"- 有效期：{exp_line}",
        f"- 额度刷新：{rf_line}",
        f"- 并发与频率限制：{conc_txt} · {win_txt}{in_tok_txt}",
        f"- 默认每模型上限：{def_text}",
        f"- 累计调用：{st.get('total', 0)} 次（成功 {st.get('ok', 0)} 次，总 Token {st.get('total_tokens', 0)}）",
        "",
        "| 模型 | 已用 | 上限 | 剩余 | 状态 |",
        "|---|---:|---:|---:|---|",
    ]
    rows = summary.get("rows") or []
    aliases = quota_store.resolve_model_aliases(api_key)
    for m in rows:
        mname = str(m.get("model") or "")
        disp_name = quota_store.apply_model_alias(mname, aliases)
        cd = _model_cooldown_remaining(mname) if cooldown_enabled else 0
        q_val = m.get("quota", 0)
        rem_val = m.get("remaining", 0)
        q_text = "不限" if q_val == quota_store.UNLIMITED else str(q_val)
        rem_text = "不限" if rem_val == quota_store.UNLIMITED else str(rem_val)
        if cd > 0:
            status = f"冷却中 {cd}s"
        elif rem_val == quota_store.UNLIMITED or (rem_val or 0) > 0:
            status = "可用"
        else:
            status = "已耗尽"
        lines.append(f"| {disp_name} | {m.get('used', 0)} | {q_text} | {rem_text} | {status} |")
    if not rows:
        lines.append("| 暂无模型记录 | - | - | - | - |")
    text = "\n".join(lines)
    entry = {"text": text, "finish_reason": "stop", "usage": None}
    if not stream:
        return _cache_replay_response("查询额度", entry)

    async def _gen():
        frame = {
            "id": "chatcmpl-quota",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "查询额度",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
        }
        yield ("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n").encode("utf-8")
        end_frame = {
            "id": "chatcmpl-quota",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "查询额度",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        yield ("data: " + json.dumps(end_frame, ensure_ascii=False) + "\n\n").encode("utf-8")
        yield b"data: [DONE]\n\n"

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Egg-Quota-Check": "1"},
    )


# ------------------------------------------------------------------ 上游控制台反向代理 (/upstream)


def _rewrite_upstream_html(raw: bytes) -> bytes:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    if "__AISTUDIO_BASE__" not in text:
        inject = (
            "<script>window.__AISTUDIO_BASE__='/upstream';"
            "(function(){if(window.__EGG_CSRF_HOOK__)return;window.__EGG_CSRF_HOOK__=1;"
            "var of=window.fetch;if(!of)return;"
            "window.fetch=function(input,init){init=init||{};"
            "var m=String((init.method)||(input&&input.method)||'GET').toUpperCase();"
            "if(m!=='GET'&&m!=='HEAD'&&m!=='OPTIONS'){"
            "var cm=document.cookie.match(/(?:^|; )gw_csrf=([^;]*)/);"
            "if(cm){var h=new Headers(init.headers||(input&&input.headers)||undefined);"
            "if(!h.has('X-CSRF-Token'))h.set('X-CSRF-Token',decodeURIComponent(cm[1]));"
            "init=Object.assign({},init,{headers:h});}}"
            "return of.call(this,input,init);};})();</script>"
        )
        if "<head>" in text:
            text = text.replace("<head>", f"<head>\n    {inject}", 1)
        else:
            text = inject + text
    for prefix in ("/assets/", "/static/"):
        text = text.replace(f'"{prefix}', f'"/upstream{prefix}')
        text = text.replace(f"'{prefix}", f"'/upstream{prefix}")
    return text.encode("utf-8")


async def _handle_upstream_console(request: Request, subpath: str) -> Response:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _admin_cookie_ok(request):
        accept = (request.headers.get("accept") or "").lower()
        if request.method in ("GET", "HEAD") and "text/html" in accept:
            return RedirectResponse(url="/login", status_code=302)
        return JSONResponse({"success": False, "message": "未登录"}, status_code=401)
    csrf_deny = _check_admin_csrf(request)
    if csrf_deny is not None:
        return csrf_deny

    assert _client is not None
    clean_sub = subpath.lstrip("/")
    target = f"{UPSTREAM}/{clean_sub}" if clean_sub else f"{UPSTREAM}/"
    if request.url.query:
        target += "?" + request.url.query

    fwd = _fwd_headers(request)
    fwd.pop("cookie", None)
    fwd["X-Relay-Source"] = "sumo-gateway"
    has_auth = any(k.lower() == "authorization" for k in fwd)
    if not has_auth:
        tok = _upstream_admin_token()
        if tok:
            fwd["Authorization"] = f"Bearer {tok}"

    body = await request.body()
    try:
        resp = await _client.request(
            request.method,
            target,
            headers=fwd,
            content=body,
            timeout=60.0,
        )
    except Exception as exc:
        accept = (request.headers.get("accept") or "").lower()
        if request.method in ("GET", "HEAD") and "text/html" in accept:
            err_html = (
                "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
                "<body style='font-family:sans-serif;padding:36px;background:#f5f7fa;color:#111827'>"
                "<div style='max-width:560px;margin:40px auto;background:#fff;border:1px solid #e5e7eb;"
                "border-radius:14px;padding:24px'>"
                "<h2 style='margin:0 0 10px'>无法连接本地反代 (aistudio-api)</h2>"
                f"<p style='color:#6b7280;font-size:14px;line-height:1.6'>当前上游地址：<code>{html.escape(UPSTREAM)}</code><br>"
                f"错误信息：{html.escape(str(exc)[:200])}</p>"
                "<p style='font-size:13px;color:#4b5563'>请确认 aistudio-api 已启动，或检查 .env 中的 "
                "<code>GATEWAY_UPSTREAM</code> 配置。</p>"
                "<button onclick='location.reload()' style='padding:8px 16px;border:0;border-radius:8px;"
                "background:#2563eb;color:#fff;cursor:pointer'>重试连接</button>"
                "</div></body></html>"
            )
            return HTMLResponse(err_html, status_code=502)
        return _oa_error(502, _describe_gateway_exception(exc), "api_error")

    out_headers = _back_headers(resp)
    for k in list(out_headers.keys()):
        if k.lower() in ("x-frame-options", "content-security-policy", "content-length"):
            out_headers.pop(k, None)

    loc = out_headers.get("location") or out_headers.get("Location")
    if loc and loc.startswith("/") and not loc.startswith("//") and not loc.startswith("/upstream"):
        out_headers.pop("location", None)
        out_headers.pop("Location", None)
        out_headers["Location"] = "/upstream" + loc

    content = resp.content
    ctype = (resp.headers.get("content-type") or "").lower()
    if "text/html" in ctype:
        content = _rewrite_upstream_html(content)
        out_headers["Cache-Control"] = "no-store"

    return Response(
        content=content,
        status_code=resp.status_code,
        headers=out_headers,
    )


@app.api_route("/upstream", methods=["GET", "HEAD"])
async def upstream_root_redirect(request: Request) -> Response:
    if not _is_admin_entry(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _admin_cookie_ok(request):
        return RedirectResponse(url="/login", status_code=302)
    qs = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/upstream/{qs}", status_code=302)


@app.api_route(
    "/upstream/",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def upstream_root_proxy(request: Request) -> Response:
    return await _handle_upstream_console(request, "")


@app.api_route(
    "/upstream/{subpath:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def upstream_subpath_proxy(request: Request, subpath: str) -> Response:
    return await _handle_upstream_console(request, subpath)


# ------------------------------------------------------------------ 主代理


@app.api_route(
    "/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def proxy(request: Request, path: str) -> Response:
    assert _client is not None

    body = await request.body()
    headers = _fwd_headers(request)
    url = _target(path, request)
    method = request.method

    normalized = path.rstrip("/")
    is_chat = normalized.endswith("v1/chat/completions")

    # ---------- 朋友子域名：校验当天 slug + 只放行 /v1 ----------
    host = _host_of(request)
    slug = _slug_of(host)
    if slug and slug != ADMIN_SLUG:
        allowed = _allowed_slug()
        if allowed and slug != allowed:
            return _slug_reject("该地址已失效，请向管理员获取最新地址。")
        if method != "OPTIONS" and not normalized.startswith("v1/") and normalized not in ("my", "__gateway/my-quota", "__gateway/ping"):
            return _slug_reject("该地址只提供 /v1 API 服务。")

    # ---------- 临时域名（*.trycloudflare.com）：只认当前那一个，且只放行 /v1 ----------
    reject = _quick_guard(host, method, normalized, request)
    if reject is not None:
        return reject

    # ---------- 严格屏蔽未授权 /api/*、/config、/api-keys 等内部路径 ----------
    is_v1_route = normalized == "v1" or normalized.startswith("v1/") or is_chat
    if not is_v1_route:
        if _is_admin_entry(request) and method in ("GET", "HEAD") and normalized == "":
            if _admin_cookie_ok(request):
                return RedirectResponse(url="/admin", status_code=302)
            return RedirectResponse(url="/login", status_code=302)
        return JSONResponse({"error": "not found"}, status_code=404)

    wants_stream = False
    if is_chat and body:
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                wants_stream = bool(parsed.get("stream"))
        except Exception:
            pass

    # 思考强度强制改写（上游的 low 会被客户端传的 high 顶掉，这里兜住）
    if is_chat and body and FORCE_THINKING:
        body = _rewrite_thinking(body)

    # 流式补 include_usage，否则上游不回 usage，日志里 Token 永远是空的
    if is_chat and wants_stream and body:
        body = _ensure_stream_usage(body)

    api_key = _api_key(request)
    _verified_tok: dict[str, Any] | None = None
    if method != "OPTIONS" and (normalized.startswith("v1/") or is_chat):
        _verified_tok = token_store.verify(api_key)
        if not _verified_tok:
            return _oa_error(401, "无效或已禁用的 API 密钥", "authentication_error")

    # 仅在确认命中合法 /v1* API 路由并通过基础鉴权后计入总请求，避免 /、/favicon.ico、404、401 虚增
    if method != "OPTIONS":
        _stats["requests"] += 1

    if is_chat and body and _verified_tok is not None and not _verified_tok.get("allow_web_search", True):
        body = _strip_search_tools_from_body(body)

    headers = _upstream_headers(headers)
    requested_model = _model_of(body) if is_chat else ""
    requested_req_model = _request_model(normalized, body)
    aliases = quota_store.resolve_model_aliases(api_key)
    model = quota_store.resolve_model_alias(requested_model, aliases) if requested_model else ""
    req_model = quota_store.resolve_model_alias(requested_req_model, aliases) if requested_req_model else ""
    if is_chat and model and model != requested_model:
        body = _rewrite_model_in_body(body, model)
    elif not is_chat and req_model and req_model != requested_req_model:
        if requested_req_model in url:
            url = url.replace(requested_req_model, req_model, 1)
        if body:
            body = _rewrite_model_in_body(body, req_model)
    _t0 = time.time()
    _kid, _kname = _key_label(api_key) if api_key else ("anonymous", "")

    # ---------- 单 Key 模型白名单开关拦截（未开通的模型连同变体一并禁止） ----------
    if (
        method != "OPTIONS"
        and _verified_tok is not None
        and req_model
        and req_model != "查询额度"
        and not token_store.is_model_allowed(_verified_tok, req_model)
    ):
        base_disp = token_store.base_model_name(req_model) or req_model
        deny_msg = (
            f"当前密钥未开通模型「{base_disp}」的使用权限，请在管理后台「模型开关」中勾选放行。"
        )
        log_store.record(
            key_id=_kid,
            key_name=_kname,
            model=req_model,
            status=403,
            duration_ms=(time.time() - _t0) * 1000,
            error_type="model_not_allowed",
            error_message=deny_msg,
        )
        return _oa_error(403, deny_msg, "permission_error")

    # ---------- 单次最大输入 Token 限制（拦截在配额与并发占用之前，不消耗上游额度） ----------
    if (
        method == "POST"
        and _verified_tok is not None
        and body
        and (is_chat or ":generateContent" in normalized or ":streamGenerateContent" in normalized)
        and req_model != "查询额度"
        and _cache_base_model(model or req_model) is None
    ):
        eff_in_limit = int(quota_store.resolve_key_rate_limits(_verified_tok).get("max_input_tokens") or 0)
        if eff_in_limit > 0:
            est_in = _estimate_request_input_tokens(body)
            if est_in > eff_in_limit:
                in_msg = (
                    f"本次请求输入约 {est_in} tokens，已超过单次上限 {eff_in_limit} tokens，"
                    "请精简上下文或开启摘要后再试。"
                )
                log_store.record(
                    key_id=_kid,
                    key_name=_kname,
                    model=model or req_model,
                    status=400,
                    duration_ms=(time.time() - _t0) * 1000,
                    error_type="input_token_limit_exceeded",
                    error_message=in_msg,
                )
                return _oa_error(400, in_msg, "input_token_limit_exceeded")

    # ---------- 非 chat 路径：纯透传（POST 类生成路径同样受单 Key 并发/频率限制保护） ----------
    if not is_chat:
        _stats["passthrough"] += 1
        need_pt_limit = method == "POST" and _verified_tok is not None and bool(api_key)
        pt_release: Callable[[], None] | None = None
        if need_pt_limit:
            ok_rl, rl_msg, rl_retry = _try_acquire_key_limit(api_key, _verified_tok)
            if not ok_rl:
                return _oa_error(
                    429,
                    rl_msg,
                    "rate_limit_error",
                    extra_headers={"Retry-After": str(rl_retry)},
                )
            pt_release = _make_once_releaser(api_key)
        try:
            resp = await _client.request(method, url, headers=headers, content=body)
        except Exception as exc:  # noqa: BLE001
            return _oa_error(502, _describe_gateway_exception(exc), "api_error")
        finally:
            if pt_release is not None:
                pt_release()

        out_body = resp.content
        out_headers = _back_headers(resp)
        if resp.status_code >= 400:
            localized = _localize_error(out_body, resp.status_code)
            if localized is not None:
                out_body = localized
                out_headers["content-type"] = "application/json; charset=utf-8"
                out_headers["content-length"] = str(len(out_body))
        return Response(
            content=out_body,
            status_code=resp.status_code,
            headers=out_headers,
        )

    # ---------- 虚拟模型：查询额度（不消耗配额，不打上游） ----------
    if is_chat and model == "查询额度":
        q_resp = await _serve_quota_query_model(api_key, _verified_tok, wants_stream)
        log_store.record(
            key_id=_kid, key_name=_kname, model=model,
            status=200, duration_ms=(time.time() - _t0) * 1000,
            is_cache=True, is_stream=wants_stream,
        )
        return q_resp

    # ---------- 虚拟缓存模型：<model>-缓存 直接回放，不打上游 ----------
    if is_chat and model:
        base = _cache_base_model(model)
        if base is not None:
            cached_resp = await _serve_cached_model(api_key, base, model, wants_stream)
            log_store.record(
                key_id=_kid, key_name=_kname, model=model,
                status=cached_resp.status_code,
                duration_ms=(time.time() - _t0) * 1000,
                is_cache=True, is_stream=wants_stream,
                error_type="" if cached_resp.status_code == 200 else "invalid_request_error",
            )
            return cached_resp

    # ---------- 缓存重放（显式 arm，一次性；不占配额，必须在配额检查之前） ----------
    if not wants_stream:
        replay = cache_store.take(api_key, model)
        if replay:
            _stats["cache_replay"] += 1
            log_store.record(
                key_id=_kid, key_name=_kname, model=model,
                status=200, duration_ms=(time.time() - _t0) * 1000,
                is_cache=True, is_stream=False,
            )
            return _cache_replay_response(model, replay)

    # ---------- 模型连续报错熔断冷却检查 ----------
    cooldown_enabled = _key_error_cooldown_enabled(_verified_tok)
    if is_chat and model and cooldown_enabled:
        rem_cd = _model_cooldown_remaining(model)
        if rem_cd > 0:
            cd_msg = (
                f"模型「{model}」短时间内连续报错，已自动冷却禁用，"
                f"请 {rem_cd} 秒后重试（约 {max(1, (rem_cd + 59) // 60)} 分钟）。"
            )
            log_store.record(
                key_id=_kid, key_name=_kname, model=model,
                status=429, duration_ms=(time.time() - _t0) * 1000,
                error_type="model_cooldown",
                error_message=cd_msg,
            )
            return _oa_error(
                429,
                cd_msg,
                "model_cooldown",
                extra_headers={"Retry-After": str(rem_cd)},
            )

    # ---------- 模型次数配额（缓存回放不占配额） ----------
    if is_chat and model:
        allowed, used, quota = quota_store.check(api_key, model)
        if not allowed:
            log_store.record(
                key_id=_kid, key_name=_kname, model=model,
                status=429, duration_ms=(time.time() - _t0) * 1000,
                error_type="rate_limit_error",
                error_message=f"已用 {used} / 上限 {quota}",
                quota_used=used, quota_limit=quota,
            )
            return _oa_error(
                429,
                f"模型「{model}」的调用次数已用完（已用 {used} / 上限 {quota}）。",
                "rate_limit_error",
                extra_headers={"X-Gateway-Quota-Used": str(used), "X-Gateway-Quota-Limit": str(quota)},
            )

    # ---------- 单 Key 并发上限与时间窗频率限制（超限快速返回 429） ----------
    key_release: Callable[[], None] | None = None
    if _verified_tok is not None and api_key:
        ok_rl, rl_msg, rl_retry = _try_acquire_key_limit(api_key, _verified_tok)
        if not ok_rl:
            log_store.record(
                key_id=_kid, key_name=_kname, model=model,
                status=429, duration_ms=(time.time() - _t0) * 1000,
                error_type="rate_limit_error",
                error_message=rl_msg,
            )
            return _oa_error(
                429,
                rl_msg,
                "rate_limit_error",
                extra_headers={"Retry-After": str(rl_retry)},
            )
        key_release = _make_once_releaser(api_key)

    # ---------- 流式：透传 + SSE 注释心跳 + 收集正文 ----------
    if wants_stream:
        _stats["keepalive_stream"] += 1
        try:
            return _GuardedStreamingResponse(
                _sse_with_ping(
                    method, url, headers, body, api_key, model, _kid, _kname, _t0,
                    error_cooldown=cooldown_enabled,
                    on_finish=key_release,
                    display_model=(requested_model if requested_model and requested_model != model else ""),
                ),
                on_finish=key_release,
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    "X-Gateway-Mode": "sse-ping",
                },
            )
        except Exception:
            if key_release is not None:
                key_release()
            raise

    # ---------- 非流式：先直等 GRACE，超时转 "\\n" 保活 ----------
    task = asyncio.create_task(_client.request(method, url, headers=headers, content=body))
    handed_to_stream = False
    try:
        resp = await asyncio.wait_for(asyncio.shield(task), GRACE)
    except asyncio.TimeoutError:
        _stats["keepalive_nonstream"] += 1
        handed_to_stream = True
        slow_released = False

        def _release_slow_nonstream() -> None:
            nonlocal slow_released
            if slow_released:
                return
            slow_released = True
            if not task.done():
                task.cancel()
            if key_release is not None:
                key_release()

        return _GuardedStreamingResponse(
            _newline_keepalive(
                task, api_key, model, body, _kid, _kname, _t0,
                error_cooldown=cooldown_enabled,
                on_finish=_release_slow_nonstream,
            ),
            on_finish=_release_slow_nonstream,
            media_type="application/json",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Gateway-Mode": "newline-keepalive",
            },
        )
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
        with contextlib.suppress(BaseException):
            await task
        raise
    except Exception as exc:  # noqa: BLE001
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        err_msg = _describe_gateway_exception(exc)
        if is_chat and model:
            if cooldown_enabled:
                _record_model_error(model, 502)
            log_store.record(
                key_id=_kid,
                key_name=_kname,
                model=model,
                status=502,
                duration_ms=(time.time() - _t0) * 1000,
                is_cache=False,
                is_stream=False,
                error_type="api_error",
                error_message=err_msg[:300],
            )
        return _oa_error(502, err_msg, "api_error")
    finally:
        if not handed_to_stream and key_release is not None:
            key_release()

    out_body = resp.content
    usage = _save_from_response(api_key, model, resp, body, is_stream=False, content=out_body)
    if is_chat and resp.status_code < 400 and requested_model and requested_model != model:
        out_body = _rewrite_response_model_json(out_body, requested_model)
    if is_chat and resp.status_code >= 400:
        localized = _localize_error(out_body, resp.status_code)
        if localized is not None:
            out_body = localized
    if is_chat and model:
        err_type, err_msg = _error_fields(resp.status_code, resp.content)
        if resp.status_code >= 400:
            if cooldown_enabled:
                _record_model_error(model, resp.status_code)
        else:
            _record_model_success(model)
        log_store.record(
            key_id=_kid, key_name=_kname, model=model,
            status=resp.status_code,
            duration_ms=(time.time() - _t0) * 1000,
            is_cache=False, is_stream=False,
            error_type=err_type,
            error_message=err_msg,
            usage=usage,
        )
    out_headers = _back_headers(resp)
    if out_body is not resp.content:
        out_headers["content-type"] = "application/json; charset=utf-8"
        out_headers["content-length"] = str(len(out_body))
    return Response(
        content=out_body,
        status_code=resp.status_code,
        headers=out_headers,
    )


# ------------------------------------------------------------------ 缓存落库


def _save_from_response(
    api_key: str, model: str, resp: httpx.Response, body: bytes, *,
    is_stream: bool, content: bytes | None = None,
) -> dict[str, int] | None:
    """成功打到上游时记一次用量并存缓存，返回规范化 usage（拿不到返回 None）。

    正文为空（纯 tool_calls、空回复）不写缓存，但 usage 仍然要返回给调用日志。
    `content` 允许传入解包后的正文（分段模型），缓存与解析都以它为准。
    """
    if resp.status_code != 200 or not model:
        return None
    # 成功打到上游：记一次模型用量
    quota_store.consume(api_key, model)
    payload = resp.content if content is None else content
    try:
        text, finish, usage = cache_store.extract_reply(payload)
    except Exception:
        return None
    if text:
        try:
            cache_store.save(
                api_key,
                _cache_model_name(model),
                text,
                finish_reason=finish,
                usage=usage,
                request_hash=cache_store.request_hash(body),
                is_stream=is_stream,
            )
            _stats["cache_saved"] += 1
        except Exception:
            pass
    return usage


# ------------------------------------------------------------------ 保活实现


async def _newline_keepalive(
    task: "asyncio.Task[httpx.Response]", api_key: str, model: str, body: bytes,
    kid: str = "", kname: str = "", t0: float = 0.0, *, segmented: bool = False,
    error_cooldown: bool = True,
    on_finish: Callable[[], None] | None = None,
):
    """上游慢时用换行撑住连接，最后一次性补上完整 JSON，并顺手存缓存与日志。"""
    resp: httpx.Response | None = None
    usage: dict[str, int] | None = None
    fail = 0
    fail_msg = ""
    cancelled = False
    try:
        yield b"\n"
        while True:
            try:
                resp = await asyncio.wait_for(asyncio.shield(task), INTERVAL)
                break
            except asyncio.TimeoutError:
                _stats["ping_sent"] += 1
                yield b"\n"
        out = resp.content
        usage = _save_from_response(api_key, model, resp, body, is_stream=False, content=out)
        if resp.status_code >= 400:
            # 慢路径同样把上游错误对齐 aistudio-api 口径后再回给下游
            localized = _localize_error(out, resp.status_code)
            if localized is not None:
                out = localized
        yield out
    except asyncio.CancelledError:
        cancelled = True
        task.cancel()
        raise
    except GeneratorExit:
        # Starlette 在客户端提前断开时会对生成器 aclose()，不能当成上游 502
        cancelled = True
        if not task.done():
            task.cancel()
        raise
    except Exception as exc:  # noqa: BLE001
        fail = 502
        fail_msg = _describe_gateway_exception(exc)
        payload = json.dumps(
            {
                "error": {
                    "message": fail_msg,
                    "type": "api_error",
                    "code": 502,
                }
            },
            ensure_ascii=False,
        ).encode("utf-8")
        yield b"\n" + payload
    finally:
        if not task.done():
            task.cancel()
        if model:
            elapsed = ((time.time() - t0) * 1000) if t0 else 0.0
            if cancelled:
                status, err_type = 499, "client_closed"
                err_msg = (
                    f"下游客户端在 {elapsed/1000:.0f}s 时主动断开（换行保活期间，"
                    f"上游尚未返回）。常见原因：客户端请求超时、用户手动停止。"
                )
            elif fail:
                status, err_type, err_msg = fail, "api_error", fail_msg
            elif resp is None:
                status, err_type, err_msg = 502, "api_error", "上游在连接结束前没有返回任何数据"
            else:
                status = resp.status_code
                err_type, err_msg = _error_fields(status, resp.content)
            if not cancelled:
                if status >= 400:
                    if error_cooldown:
                        _record_model_error(model, status)
                else:
                    _record_model_success(model)
            log_store.record(
                key_id=kid, key_name=kname, model=model,
                status=status,
                duration_ms=elapsed,
                is_cache=False, is_stream=False,
                error_type=err_type,
                error_message=err_msg,
                usage=usage,
            )
        if on_finish is not None:
            on_finish()


_SSE_DONE_LINE_RE = re.compile(rb"^data:\s*\[DONE\]\s*$")


def _split_sse_done(payload: bytes) -> tuple[bytes, bytes]:
    """拆分 SSE 负载：仅扣留严格匹配 `data: [DONE]` 的结束行及其后空行，其余原样立即下发。"""
    keep = bytearray()
    done = bytearray()
    in_done_tail = False
    for raw_line in payload.splitlines(keepends=True):
        bare = raw_line.rstrip(b"\r\n")
        if _SSE_DONE_LINE_RE.match(bare):
            done.extend(raw_line)
            in_done_tail = True
            continue
        if in_done_tail and not bare.strip():
            done.extend(raw_line)
            continue
        in_done_tail = False
        keep.extend(raw_line)
    return bytes(keep), bytes(done)


async def _sse_with_ping(
    method: str, url: str, headers: dict[str, str], body: bytes,
    api_key: str, model: str,
    kid: str = "", kname: str = "", t0: float = 0.0,
    unwrapper: Any | None = None,
    error_cooldown: bool = True,
    on_finish: Callable[[], None] | None = None,
    display_model: str = "",
):
    """透传上游 SSE，等待期间插心跳；结束后把累计正文存进缓存。

    传入 `unwrapper`（流式扛截断-模型）时，上游字节先经它解包成普通 content，
    再发给下游并写进 `collected`，这样缓存与日志拿到的都是解包后的正文。
    """
    assert _client is not None
    queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
    collected = bytearray()
    upstream_status = 0
    upstream_raw = b""
    http_error: tuple[int, str, str] | None = None
    gateway_error = ""
    outcome: dict[str, Any] | None = None
    pending_done: bytes | None = b""

    async def reader() -> None:
        nonlocal upstream_status, upstream_raw
        try:
            async with _client.stream(method, url, headers=headers, content=body) as resp:
                if resp.status_code >= 400:
                    upstream_status = resp.status_code
                    upstream_raw = await resp.aread()
                    await queue.put(("err", upstream_raw))
                    return
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        out = unwrapper.feed(chunk) if unwrapper else chunk
                        if out:
                            collected.extend(out)
                            if display_model:
                                out = _rewrite_sse_model_chunk(out, display_model)
                            await queue.put(("data", out))
                if unwrapper:
                    tail = unwrapper.finish()
                    if tail:
                        collected.extend(tail)
                        await queue.put(("data", tail))
            await queue.put(("done", b""))
        except Exception as exc:  # noqa: BLE001
            await queue.put(("err", _describe_gateway_exception(exc).encode("utf-8", "ignore")))

    rt = asyncio.create_task(reader())
    cancelled = False
    try:
        while True:
            try:
                kind, payload = await asyncio.wait_for(queue.get(), INTERVAL)
            except asyncio.TimeoutError:
                _stats["ping_sent"] += 1
                yield b": ping\n\n"
                continue
            if kind == "done":
                break
            if kind == "err":
                pending_done = None
                if upstream_status >= 400:
                    http_error = _parse_upstream_error(upstream_raw, upstream_status)
                    code, err_type, msg = http_error
                else:
                    code, err_type = 502, "api_error"
                    msg = gateway_error = (
                        payload.decode("utf-8", "ignore").strip()
                        or "无法连接上游服务或连接异常中断；解决方案：请检查本地反代/独立上游运行状态及网络代理连通性后重试"
                    )
                frame = json.dumps(
                    {"error": {"message": msg, "type": err_type, "code": code}},
                    ensure_ascii=False,
                )
                yield ("data: " + frame + "\n\n").encode("utf-8")
                yield b"data: [DONE]\n\n"
                break
            # 只押后严格的 `data: [DONE]` 结束行：万一是空流，补发的错误帧必须排在它前面才可见；
            # 正文里出现 "[DONE]" 字面量时不能把整块丢弃。
            keep, done = _split_sse_done(payload)
            if done:
                pending_done = (pending_done or b"") + done
            if keep:
                yield keep

        # 流正常结束：HTTP 错误 / 网关错误 / 流内 error / 空流 / 正常
        if http_error:
            code, err_type, msg = http_error
            outcome = {
                "kind": "error", "status": code, "type": err_type, "msg": msg,
                "text": "", "finish": None, "usage": None,
            }
        elif gateway_error:
            outcome = {
                "kind": "error", "status": 502, "type": "api_error", "msg": gateway_error,
                "text": "", "finish": None, "usage": None,
            }
        else:
            outcome = _stream_outcome(bytes(collected))
            if outcome["kind"] == "empty" and not cancelled:
                frame = json.dumps(
                    {
                        "error": {
                            "message": "上游返回了空回复（没有正文也没有工具调用），请重试。",
                            "type": "empty_response",
                            "code": 502,
                        }
                    },
                    ensure_ascii=False,
                )
                yield ("data: " + frame + "\n\n").encode("utf-8")
        if pending_done:
            yield pending_done
    except asyncio.CancelledError:
        cancelled = True
        raise
    except GeneratorExit:
        cancelled = True
        raise
    finally:
        if not rt.done():
            rt.cancel()
        with contextlib.suppress(BaseException):
            await rt
        if model:
            elapsed = ((time.time() - t0) * 1000) if t0 else 0
            if outcome is None:
                if cancelled:
                    outcome = {
                        "kind": "cancelled", "status": 499, "type": "client_closed",
                        "msg": (
                            f"下游客户端在 {elapsed/1000:.0f}s 时主动断开（期间上游已返回 "
                            f"{len(collected)} 字节）。常见原因：客户端请求超时、用户手动停止、"
                            f"或提示词过大导致上游迟迟不吐字。"
                        ),
                        "text": "", "finish": None, "usage": None,
                    }
                else:
                    outcome = _stream_outcome(bytes(collected))
            log_store.record(
                key_id=kid, key_name=kname, model=model,
                status=outcome["status"],
                duration_ms=elapsed,
                is_cache=False, is_stream=True,
                error_type=outcome["type"],
                error_message=outcome["msg"],
                usage=outcome.get("usage"),
            )
            # 只有确实拿到正文或工具调用才算成功计次；报错/空流/中途断开都不扣配额
            if outcome["kind"] == "ok":
                _record_model_success(model)
                quota_store.consume(api_key, model)
            elif outcome["kind"] in ("error", "empty") and error_cooldown:
                _record_model_error(model, int(outcome.get("status") or 502))
            if outcome["kind"] == "ok":
                if outcome["text"]:
                    try:
                        cache_store.save(
                            api_key, _cache_model_name(model), outcome["text"],
                            finish_reason=outcome["finish"],
                            usage=outcome.get("usage"),
                            request_hash=cache_store.request_hash(body),
                            is_stream=True,
                        )
                        _stats["cache_saved"] += 1
                    except Exception:
                        pass
        if on_finish is not None:
            on_finish()


if __name__ == "__main__":
    import uvicorn

    bind_host = os.getenv("GATEWAY_HOST", "127.0.0.1").strip() or "127.0.0.1"
    ts_ips, lan_ips = _collect_local_ips()
    print(f"[gateway] admin console: http://127.0.0.1:{GATEWAY_PORT}/admin", flush=True)
    if bind_host == "0.0.0.0":
        for ip in ts_ips + lan_ips:
            print(f"[gateway] admin console (network): http://{ip}:{GATEWAY_PORT}/admin", flush=True)

    uvicorn.run(
        app,
        host=bind_host,
        port=GATEWAY_PORT,
        log_level=os.getenv("GATEWAY_LOG_LEVEL", "info"),
        access_log=False,
    )
