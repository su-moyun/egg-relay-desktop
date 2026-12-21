"""Unified Chinese error formatting helpers for the Egg Relay desktop app.

Every user-facing error produced by the desktop backend follows a consistent
format:

    中文原因；解决方案：具体可执行建议（原始信息：可选技术详情）

Formatting is idempotent: if a message already contains ``；解决方案：`` (or
``解决方案：``), it is returned as-is without double wrapping. Embedded log
paths are preserved so click-to-copy log extraction in the Hub UI keeps
working reliably.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

import httpx

__all__ = [
    "format_error",
    "humanize_error",
    "is_humanized_error",
    "sanitize_error_raw",
]

_SOLUTION_MARKER = "；解决方案："
_DEFAULT_MAX_RAW_LEN = 360

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_HTML_TAG_RE = re.compile(
    r"<!doctype\s+html|<html\b|<head\b|<body\b|<title\b", re.IGNORECASE
)
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_STRIP_RE = re.compile(r"<[^>]+>")
_URL_CRED_RE = re.compile(r"((?:https?|socks5h?)://)([^:@/\s]+:[^@/\s]+@)", re.IGNORECASE)
_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b", re.IGNORECASE)
_LOG_PATH_HINT_RE = re.compile(
    r"(?:[A-Za-z]:(?:\\|/)+|/)[^\r\n\"'`{}\[\]()（）,;；，。！？】]+\.(?:log|txt)",
    re.IGNORECASE,
)

_CATEGORY_SOLUTIONS: dict[str, str] = {
    "proxy": "请检查代理地址格式、代理软件运行状态与节点连通性后重试",
    "aistudio": "请确认本地 AI 服务运行正常且桌面代理可访问 Google 后重试，必要时导出诊断日志排查",
    "login": "请重试登录，或切换「内嵌登录窗口」/「独立 Edge」/「粘贴 Cookie JSON」方式导入",
    "tunnel": "请检查网络连通性、切换隧道协议（HTTP/2 / QUIC）或调整隧道代理模式后重试，并查看 cloudflared 日志",
    "gateway": "请确认本地网关服务运行正常后刷新页面重试，必要时查看 gateway.log 排查",
    "update": "请检查本机网络与代理设置后重试，或点击「打开下载页」从官方 GitHub Releases 手动下载",
    "clipboard": "请手动选中内容按 Ctrl+C 复制，或关闭占用剪贴板的工具后重试",
    "folder": "请确认对应目录存在且未被安全软件拦截，必要时重启应用自动重建目录",
    "supervisor": "请稍候数秒刷新页面，若持续异常请查看 supervisor.log 或重启桌面应用",
    "desktop": "请刷新页面后重试；若持续失败，请导出脱敏诊断报告排查",
}

_CATEGORY_REASONS: dict[str, str] = {
    "proxy": "网络代理操作失败",
    "aistudio": "本地 AI 服务操作失败",
    "login": "Google 登录采集失败",
    "tunnel": "公网隧道操作失败",
    "gateway": "本地网关操作失败",
    "update": "检查或应用更新失败",
    "clipboard": "写入系统剪贴板失败",
    "folder": "打开目标目录失败",
    "supervisor": "读取或控制本地服务状态失败",
    "desktop": "桌面快捷助手操作失败",
}


def is_humanized_error(message: Any) -> bool:
    """Return True when ``message`` already carries a Chinese solution clause."""
    text = str(message or "")
    return _SOLUTION_MARKER in text or "解决方案：" in text


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _extract_html_summary(text: str) -> str:
    match = _HTML_TITLE_RE.search(text)
    if match:
        title = re.sub(r"\s+", " ", html.unescape(match.group(1))).strip()
        if title:
            return title
    cleaned = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    cleaned = _HTML_STRIP_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", html.unescape(cleaned)).strip()


def sanitize_error_raw(raw: Any, *, max_len: int = _DEFAULT_MAX_RAW_LEN) -> str:
    """Normalize and redact raw technical details for the ``（原始信息：...）`` tail."""
    if raw is None:
        return ""
    if isinstance(raw, BaseException):
        exc_msg = str(raw).strip()
        exc_name = type(raw).__name__
        if not exc_msg:
            text = exc_name
        elif isinstance(raw, (httpx.HTTPError, OSError)) and exc_name.lower() not in exc_msg.lower():
            text = f"{exc_name}: {exc_msg}"
        else:
            text = exc_msg
    else:
        text = str(raw).strip()
    if not text:
        return ""

    if _HTML_TAG_RE.search(text):
        text = _extract_html_summary(text) or "HTML Error Page"

    text = _URL_CRED_RE.sub(r"\g<1>***@", text)
    text = re.sub(r"\s+", " ", text).strip()

    limit = max(60, int(max_len))
    if len(text) <= limit:
        return text

    # Preserve embedded log paths even when truncating long error strings.
    log_match = _LOG_PATH_HINT_RE.search(text)
    if log_match and log_match.end() > limit:
        path_snippet = log_match.group(0)
        head_budget = max(40, limit - len(path_snippet) - 10)
        return f"{text[:head_budget].rstrip()}... {path_snippet}"

    return text[: limit - 3].rstrip() + "..."


def format_error(
    reason: str,
    solution: str,
    raw: Any = None,
    *,
    include_raw: bool = True,
    max_raw_len: int = _DEFAULT_MAX_RAW_LEN,
) -> str:
    """Build a unified ``中文原因；解决方案：...（原始信息：...）`` error string."""
    clean_reason = str(reason or "").strip().rstrip("；;。.,:：") or "操作失败"
    clean_solution = str(solution or "").strip().rstrip("；;。") or (
        "请稍后重试，若持续失败请导出诊断日志排查"
    )
    if include_raw and raw is not None:
        raw_text = sanitize_error_raw(raw, max_len=max_raw_len)
        raw_norm = raw_text.rstrip("；;。.,:：")
        if raw_text and raw_norm != clean_reason:
            return f"{clean_reason}；解决方案：{clean_solution}（原始信息：{raw_text}）"
    return f"{clean_reason}；解决方案：{clean_solution}"


def _extract_http_status(text: str, status_code: int | None) -> int | None:
    match = _HTTP_STATUS_RE.search(text)
    if match:
        try:
            code = int(match.group(1))
            if 400 <= code <= 599:
                return code
        except ValueError:
            pass
    if status_code is not None and 400 <= int(status_code) <= 599:
        return int(status_code)
    return None


def _http_status_hint(code: int, category: str) -> tuple[str, str] | None:
    if code == 401:
        return (
            "认证失败或访问令牌无效（HTTP 401）",
            "请刷新页面或重启桌面应用以刷新本地凭据，并确认服务密码配置一致",
        )
    if code == 403:
        if category == "update":
            return (
                "GitHub 访问受限或触发频率限制（HTTP 403）",
                "请稍等数分钟后重试，或切换代理节点 / 点击「打开下载页」手动下载",
            )
        return (
            "请求被服务端拒绝（HTTP 403）",
            "请检查本机权限、代理节点或目标服务访问策略后重试",
        )
    if code == 404:
        if category == "update":
            return (
                "未找到可下载的更新发布版本（HTTP 404）",
                "请稍后再试，或点击「打开下载页」查看官方 GitHub Releases",
            )
        return (
            "请求的接口或资源不存在（HTTP 404）",
            "请确认目标对象未被删除且服务版本一致后刷新重试",
        )
    if code == 429:
        return (
            "请求过于频繁触发限流（HTTP 429）",
            "请稍候数秒后重试，或切换代理节点降低请求频率",
        )
    if code == 500:
        return (
            "服务端内部处理异常（HTTP 500）",
            "请查看对应服务日志或导出脱敏诊断报告排查后重试",
        )
    if code == 502:
        return (
            "本地网关或上游服务返回异常（HTTP 502）",
            "请检查本地 AI 反代与网关进程是否运行正常，并确认代理连通性后重试",
        )
    if code == 503:
        return (
            "服务暂时不可用（HTTP 503）",
            "请稍候数秒等待服务启动或恢复后重试",
        )
    if code in (504, 524):
        return (
            f"代理或隧道等待响应超时（HTTP {code}）",
            "请检查本机网络代理、隧道连通性或服务负载后重试",
        )
    return None


def _match_specific_rule(
    err_or_msg: Any,
    raw_text: str,
    low: str,
    *,
    category: str,
    context: str,
    status_code: int | None,
) -> tuple[str, str, bool] | None:
    """Return ``(reason, solution, include_raw)`` for recognized errors."""
    # 1. HTML error page from upstream/proxy
    raw_original = str(err_or_msg or "") if not isinstance(err_or_msg, BaseException) else str(err_or_msg)
    if _HTML_TAG_RE.search(raw_original):
        title = _extract_html_summary(raw_original) or (
            f"HTTP {status_code}" if status_code else "错误页"
        )
        return (
            f"服务端返回异常错误页（{title}）",
            _CATEGORY_SOLUTIONS.get(category)
            or "请检查本地服务、网络代理或隧道状态后刷新重试",
            True,
        )

    # 2. Desktop hub security / lifecycle / busy states
    if "仅允许通过本机回环地址访问" in raw_text:
        return (
            "仅允许通过本机回环地址访问快捷助手",
            "请通过 127.0.0.1 或 localhost 在本机访问桌面快捷助手",
            False,
        )
    if "拒绝跨站请求" in raw_text:
        return (
            "拒绝跨站请求",
            "请仅在桌面快捷助手窗口内执行操作，勿从外部网页发起请求",
            False,
        )
    if "缺少桌面助手令牌" in raw_text or "桌面助手令牌无效" in raw_text:
        return (
            "桌面助手访问令牌缺失或已失效",
            "请刷新当前快捷助手页面，或从系统托盘重新打开快捷助手",
            False,
        )
    if "已有登录采集任务正在进行" in raw_text:
        return (
            "已有登录采集任务正在进行",
            "请在已打开的登录窗口完成操作，或等待当前任务结束后再试",
            False,
        )
    if "本地 ai 服务尚未就绪" in low or "aistudio-api worker 未运行" in low:
        return (
            "本地 AI 服务尚未就绪",
            "请稍候数秒等待服务启动完成，或查看 aistudio-api.log / supervisor.log 排查",
            False,
        )
    if "网关服务尚未就绪" in low or "gateway worker 未运行" in low:
        return (
            "本地网关服务尚未就绪",
            "请稍候数秒等待网关启动完成，或查看 gateway.log / supervisor.log 排查",
            False,
        )

    # 3. Tunnel / cloudflared errors
    is_tunnel = category == "tunnel" or any(
        kw in low
        for kw in (
            "quick-url",
            "quick_tunnel",
            "quick-gw",
            "named-gw",
            "cf_tunnel",
            "fixed-domain",
            "cloudflared",
            "trycloudflare",
            "隧道",
            "固定域名",
        )
    )
    if is_tunnel:
        if "隧道协议必须是" in raw_text:
            return (
                "隧道协议参数无效",
                "请在下拉框中选择 auto、quic 或 http2 后重试",
                False,
            )
        if "隧道代理模式必须是" in raw_text:
            return (
                "隧道代理模式参数无效",
                "请在下拉框中选择直连（direct）或跟随代理（follow）后重试",
                False,
            )
        if "quic" in low or "no recent network activity" in low:
            return (
                "公网隧道 QUIC (UDP) 连接超时",
                "请在隧道协议下拉框切换为 HTTP/2 重试，或开启代理软件 TUN 模式",
                True,
            )
        if any(kw in low for kw in ("tls", "ssl", "handshake", "certificate", "x509")):
            return (
                "公网隧道 TLS 握手或证书校验失败",
                "请检查系统时间是否准确、代理是否开启 HTTPS 解密，或切换隧道协议重试",
                True,
            )
        if any(kw in low for kw in ("20 秒内没拿到", "timeout", "timed out", "超时", "504", "524")):
            return (
                "获取公网隧道地址超时",
                "请切换隧道协议（HTTP/2 / QUIC）或调整隧道代理模式，并查看 cloudflared 日志排查",
                True,
            )
        return (
            context or "公网隧道启动或连接失败",
            _CATEGORY_SOLUTIONS["tunnel"],
            True,
        )

    # 4. Updater-specific errors
    if "源码运行模式" in raw_text:
        return (
            "当前为源码运行模式，不支持自动覆盖更新",
            "请在项目目录执行 git pull 更新源码并重启应用",
            False,
        )
    if "仅支持 windows" in low:
        return (
            "自动替换更新目前仅支持 Windows 客户端",
            "请点击「打开下载页」手动下载并安装最新版本",
            False,
        )
    if "非受信任" in raw_text:
        return (
            "已拦截非受信任的更新重定向地址",
            "出于安全原因已中止下载，请点击「打开下载页」从官方 GitHub Releases 手动下载",
            True,
        )
    if "sha-256" in low or "sha256sums" in low:
        return (
            "更新包 SHA-256 完整性校验失败",
            "文件可能损坏或缺少官方校验文件，请重新下载，或点击「打开下载页」手动核验安装",
            True,
        )
    if "非法路径" in raw_text:
        return (
            "更新压缩包包含非法路径，已中止解压",
            "出于安全原因已拒绝安装，请重新下载或点击「打开下载页」手动获取",
            True,
        )
    if "rate limit" in low or "频率限制" in raw_text:
        return (
            "GitHub API 触发频率限制",
            "请稍等数分钟后重试，或切换代理节点 / 点击「打开下载页」手动下载",
            True,
        )

    # 5. Cookie capture / Google login / CDP / WebView2
    if "未找到本机 edge 或 chrome" in low or "浏览器可执行文件不存在" in raw_text:
        return (
            "未找到可用的本机 Edge 或 Chrome 浏览器",
            "请先安装 Microsoft Edge，或改用「内嵌登录窗口」/「粘贴 Cookie JSON」方式导入",
            True,
        )
    if "登录凭据" in raw_text or "sapisid" in low:
        return (
            "Cookie 中缺少有效的 Google 登录凭据（SID 与 SAPISID 系列）",
            "请先在浏览器中登录 Google AI Studio 并进入主界面，再重新提取或粘贴完整 Cookie",
            False,
        )
    if "cookie 列表为空" in low or "请粘贴有效的 cookie json" in low:
        return (
            "Cookie 列表为空或格式无效",
            "请使用 Cookie-Editor 或配套浏览器扩展在 aistudio.google.com 导出 JSON 后完整粘贴",
            False,
        )
    if "未探测到有效已登录 google 账号" in low:
        return (
            "未探测到有效已登录 Google 账号",
            "请确认已在浏览器完成 Google AI Studio 登录且会话未过期，同时检查桌面代理能否正常访问 Google 后重试",
            True,
        )
    if "websockets" in low:
        return (
            "缺少 websockets 依赖，无法通过 CDP 读取浏览器 Cookie",
            "请安装 websockets 依赖后重试，或改用「内嵌登录窗口」/「粘贴 Cookie JSON」导入",
            True,
        )
    if any(kw in low for kw in ("cdp", "/json/version", "/json/list", "websocketdebuggerurl", "调试端口")):
        return (
            "浏览器调试接口 (CDP) 连接或通信失败",
            "请关闭残留的调试浏览器进程后重试，或改用「内嵌登录窗口」登录导入",
            True,
        )

    # 6. Proxy validation & network exceptions
    if any(
        kw in raw_text
        for kw in (
            "不支持的代理协议",
            "代理地址缺少主机名",
            "代理地址包含空白字符",
            "代理端口无效",
            "代理端口超出范围",
            "代理地址格式无效",
        )
    ):
        return (
            "代理地址格式无效",
            "请按 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080 格式填写正确的协议、主机与端口（1-65535）",
            True,
        )
    if "代理模式必须是" in raw_text:
        return (
            "代理模式参数无效",
            "请选择「自动检测系统代理 (auto)」、「自定义代理 (custom)」或「直连 (direct)」",
            False,
        )
    if "自定义代理地址不能为空" in raw_text:
        return (
            "自定义代理地址不能为空",
            "请填写代理地址（如 http://127.0.0.1:7897），或切换为自动检测系统代理 / 直连",
            False,
        )

    if isinstance(err_or_msg, httpx.ProxyError) or any(
        kw in low
        for kw in ("proxyerror", "proxy error", "tunnel connection failed", "socks", "代理连接失败")
    ):
        return (
            context or "代理连接失败，无法通过当前代理访问目标服务",
            "请确认代理软件已启动、端口与协议（http/socks5）填写正确且当前代理节点可用",
            True,
        )

    if isinstance(err_or_msg, (httpx.TimeoutException, TimeoutError)) or any(
        kw in low
        for kw in ("readtimeout", "connecttimeout", "pooltimeout", "timed out", "timeout", "超时")
    ):
        sol = (
            _CATEGORY_SOLUTIONS["update"]
            if category == "update"
            else "请检查本机网络与代理节点延迟，确认目标服务可正常访问后重试"
        )
        return (context or "连接或等待响应超时", sol, True)

    if any(
        kw in low
        for kw in (
            "ssl",
            "tls",
            "handshake",
            "certificate",
            "x509",
            "eof occurred in violation of protocol",
        )
    ):
        return (
            context or "TLS/SSL 安全连接建立失败",
            "请检查系统时间是否准确、代理节点是否稳定，以及代理是否启用了异常 HTTPS 解密",
            True,
        )

    if isinstance(
        err_or_msg,
        (httpx.ConnectError, ConnectionRefusedError),
    ) or any(
        kw in low
        for kw in (
            "connecterror",
            "connection refused",
            "all connection attempts failed",
            "10061",
            "getaddrinfo",
            "name or service not known",
            "nodename nor servname",
            "网络连接失败",
        )
    ):
        sol = (
            _CATEGORY_SOLUTIONS["update"]
            if category == "update"
            else "请检查网络连接、DNS 解析、代理软件运行状态以及目标本地服务是否已启动"
        )
        return (context or "网络连接失败，无法到达目标地址", sol, True)

    if isinstance(
        err_or_msg,
        (httpx.RemoteProtocolError, httpx.ProtocolError, ConnectionResetError, BrokenPipeError),
    ) or any(
        kw in low
        for kw in ("remoteprotocolerror", "connection reset", "10054", "broken pipe")
    ):
        return (
            context or "网络连接被远端中途断开",
            "请检查代理节点稳定性、本地服务状态或防火墙拦截设置后重试",
            True,
        )

    # 7. Filesystem / permissions / JSON / keys / clipboard
    if isinstance(err_or_msg, PermissionError) or any(
        kw in low for kw in ("permission denied", "access is denied", "拒绝访问", "winerror 5")
    ):
        return (
            context or "系统权限不足或目标文件被占用",
            "请关闭可能占用文件的程序、检查杀毒软件拦截，或尝试以管理员身份运行后重试",
            True,
        )
    if isinstance(err_or_msg, FileNotFoundError) or "目录不存在" in raw_text or "文件不存在" in raw_text:
        return (
            raw_text if _has_cjk(raw_text) else (context or "目标文件或目录不存在"),
            "请确认目录或文件已创建且未被移动/删除，必要时重启应用自动重建目录",
            not _has_cjk(raw_text),
        )
    if isinstance(err_or_msg, json.JSONDecodeError) or any(
        kw in raw_text for kw in ("请求体必须是有效的 JSON", "请求体必须是 JSON 对象")
    ):
        return (
            "请求数据格式无效（非合法 JSON）",
            "请刷新页面后重试，或检查输入内容是否为完整的 JSON 格式",
            not _has_cjk(raw_text),
        )
    if "密钥名称不能为空" in raw_text:
        return (
            "密钥名称不能为空",
            "请输入便于识别的密钥备注名称后重试",
            False,
        )
    if "缺少有效的密钥 id" in low or "密钥不存在" in raw_text:
        return (
            "未找到对应的 API 密钥",
            "请刷新页面确认该密钥未被删除后重试",
            False,
        )
    if "没有可更新的密钥字段" in raw_text:
        return (
            "未提供需要更新的密钥设置",
            "请至少修改一项密钥配置后再点击保存",
            False,
        )
    if "剪贴板" in raw_text or category == "clipboard":
        return (
            context or (raw_text if _has_cjk(raw_text) else "写入系统剪贴板失败"),
            _CATEGORY_SOLUTIONS["clipboard"],
            True,
        )

    # 8. HTTP status code hint
    http_code = _extract_http_status(raw_text, status_code)
    if http_code is not None:
        hint = _http_status_hint(http_code, category)
        if hint is not None:
            reason, sol = hint
            if context and context not in reason:
                reason = f"{context}（{reason}）"
            return (reason, sol, True)

    return None


def humanize_error(
    err_or_msg: Any,
    *,
    category: str = "",
    context: str = "",
    status_code: int | None = None,
    default_solution: str = "",
) -> str:
    """Convert any exception or error message into unified Chinese error format.

    Output format:
        ``中文原因；解决方案：...``
        or
        ``中文原因；解决方案：...（原始信息：...）``
    """
    cat = str(category or "").strip().lower()
    ctx = str(context or "").strip().rstrip("；;。.,:：")

    raw_str = str(err_or_msg or "").strip() if not isinstance(err_or_msg, BaseException) else str(err_or_msg).strip()
    if raw_str and is_humanized_error(raw_str):
        return raw_str

    raw_text = sanitize_error_raw(err_or_msg)
    fallback_solution = (
        str(default_solution or "").strip()
        or _CATEGORY_SOLUTIONS.get(cat)
        or _CATEGORY_SOLUTIONS["desktop"]
    )
    fallback_reason = ctx or _CATEGORY_REASONS.get(cat) or "操作失败"

    if not raw_text:
        return format_error(fallback_reason, fallback_solution)

    matched = _match_specific_rule(
        err_or_msg,
        raw_text,
        raw_text.lower(),
        category=cat,
        context=ctx,
        status_code=status_code,
    )
    if matched is not None:
        reason, solution, include_raw = matched
        return format_error(reason, solution, raw=raw_text if include_raw else None)

    if _has_cjk(raw_text):
        if ctx and ctx not in raw_text:
            return format_error(ctx, fallback_solution, raw=raw_text)
        return format_error(raw_text, fallback_solution, include_raw=False)

    return format_error(fallback_reason, fallback_solution, raw=raw_text)
