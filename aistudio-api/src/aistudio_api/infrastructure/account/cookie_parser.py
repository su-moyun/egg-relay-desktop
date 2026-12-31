"""解析 Google 账号 Cookie（支持 JSON 数组、Netscape 格式与 Header KV），并提供多账号探活。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

from aistudio_api.infrastructure.utils.common import mask_email
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("cookie_parser")

DEFAULT_API_KEY = "AIzaSyDdP816MREB3SkjZO04QXbjsigfcI0GWOs"
DEFAULT_EXT_BIN = "CAASAUIwATgEQABQBFgDYgJKUHAAeAGQAQCYAQE="
DEFAULT_ORIGIN = "https://aistudio.google.com"
DEFAULT_USER_AGENT = "grpc-web-javascript/0.1"
DEFAULT_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:152.0) Gecko/20100101 Firefox/152.0"
)

BENEFIT_TIER_TO_NAME: dict[int, str] = {
    0: "Free",
    1: "Pro",
    2: "Ultra",
    3: "Plus",
}

BENEFIT_TIER_TO_HEADER: dict[str, str] = {
    "Pro": "TIER1",
    "Pro_Trial": "TIER1",
    "Ultra": "TIER2",
    "Ultra_Trial": "TIER2",
    "Ultra_20X": "TIER2",
    "Plus": "TIER0",
}

_CANONICAL_TIERS: dict[str, str] = {
    "free": "Free",
    "plus": "Plus",
    "pro": "Pro",
    "pro_trial": "Pro_Trial",
    "pro-trial": "Pro_Trial",
    "pro trial": "Pro_Trial",
    "pro-t": "Pro_Trial",
    "protrial": "Pro_Trial",
    "ultra": "Ultra",
    "ultra_trial": "Ultra_Trial",
    "ultra-trial": "Ultra_Trial",
    "ultra trial": "Ultra_Trial",
    "ultra_20x": "Ultra_20X",
}


def is_trial_tier(tier: str | None) -> bool:
    """Return True when the normalized tier represents a Trial subscription."""
    return normalize_benefit_tier(tier).endswith("_Trial")


def normalize_benefit_tier(tier: str | None) -> str:
    """Normalize benefit tier string into canonical name (Free / Plus / Pro_Trial / Pro / Ultra_Trial / Ultra / Ultra_20X)."""
    if not tier:
        return "Free"
    return _CANONICAL_TIERS.get(tier.strip().lower(), "Free")


def _repair_jspb_sparse_arrays(text: str) -> str:
    """将 JSPB 响应中非字符串字面量内的稀疏数组空槽位（如 [2,,1]、[,null,0]、[2,]）补齐为 null。"""
    out: list[str] = []
    in_string = False
    escaped = False
    last_significant = ""

    for ch in text:
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
                last_significant = '"'
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            last_significant = '"'
        elif ch == ",":
            if last_significant in ("[", ","):
                out.append("null")
            out.append(",")
            last_significant = ","
        elif ch == "]":
            if last_significant == ",":
                out.append("null")
            out.append("]")
            last_significant = "]"
        else:
            out.append(ch)
            if not ch.isspace():
                last_significant = ch

    return "".join(out)


def parse_benefit_tier_response(raw_data: object) -> str:
    """解析 GetAiStudioBenefitTier 响应数组为标准权益名称 (Free / Pro_Trial / Pro / Ultra_Trial / Ultra / Plus)。"""
    if isinstance(raw_data, str):
        text = raw_data.strip().removeprefix(")]}'").strip()
        text = _repair_jspb_sparse_arrays(text)
        try:
            raw_data = json.loads(text)
        except Exception:
            return "Free"
    if not isinstance(raw_data, list) or not raw_data or raw_data[0] is None:
        return "Free"
    val = raw_data[0]
    if isinstance(val, bool):
        return "Free"
    if isinstance(val, (int, float)):
        base_tier = BENEFIT_TIER_TO_NAME.get(int(val), "Free")
        # Field 3 (index 2): paid flag; 0 / False denotes Trial (e.g. PRO TRIAL), null/absent defaults to paid
        is_trial = False
        if len(raw_data) > 2 and raw_data[2] is not None:
            paid_flag = raw_data[2]
            if paid_flag is False or (
                isinstance(paid_flag, (int, float))
                and not isinstance(paid_flag, bool)
                and int(paid_flag) == 0
            ):
                is_trial = True
        if is_trial and base_tier == "Pro":
            return "Pro_Trial"
        if is_trial and base_tier == "Ultra":
            return "Ultra_Trial"
        return base_tier
    return "Free"


def get_tier_header_value(tier: str | None) -> str | None:
    """根据账号权益等级返回对应的 X-AIStudio-G1-Tier 请求头取值。"""
    if not tier:
        return None
    clean = normalize_benefit_tier(tier)
    return BENEFIT_TIER_TO_HEADER.get(clean)


# 外部导入时过滤的遥测与设备绑定 Cookie。
DISCARDABLE_IMPORT_COOKIE_NAMES: frozenset[str] = frozenset(
    {
        "_ga",
        "_gid",
        "_gat",
        "_gcl_au",
        "1P_JAR",
        "DV",
        "AEC",
        "NID",
        "OSID",
        "__Secure-OSID",
    }
)

ACCOUNT_HOST_ONLY_COOKIES: frozenset[str] = frozenset(
    {
        "LSID",
        "__Host-1PLSID",
        "__Host-3PLSID",
        "__Host-GAPS",
        "ACCOUNT_CHOOSER",
    }
)

_ALLOWED_HOST_COOKIES: frozenset[str] = frozenset(
    {
        "__Host-1PLSID",
        "__Host-3PLSID",
    }
)

MINIMAL_COOKIE_WHITELIST: frozenset[str] = frozenset(
    {
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "__Secure-1PSID",
        "__Secure-3PSID",
        "__Secure-1PAPISID",
        "__Secure-3PAPISID",
        "__Secure-1PSIDTS",
        "__Secure-3PSIDTS",
        "SIDCC",
        "__Secure-1PSIDCC",
        "__Secure-3PSIDCC",
    }
)

ROTATE_COOKIE_WHITELIST: frozenset[str] = (
    MINIMAL_COOKIE_WHITELIST | ACCOUNT_HOST_ONLY_COOKIES
)

ROTATING_SESSION_COOKIE_NAMES: tuple[str, ...] = (
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "SIDCC",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
)

DBSC_COOKIE_NAMES: tuple[str, ...] = (
    "__Secure-1PSIDRTS",
    "__Secure-3PSIDRTS",
)


def has_dbsc_cookies(raw_or_dict: object) -> bool:
    """检测 Cookie 中是否包含 Chrome/Edge DBSC 设备绑定凭据 (__Secure-1PSIDRTS / 3PSIDRTS)。"""
    cookie_dict = _ensure_cookie_dict(raw_or_dict)
    return any(cookie_dict.get(name) for name in DBSC_COOKIE_NAMES)


_SESSION_COOKIE_NAMES: tuple[str, ...] = (
    "__Secure-1PSID",
    "SID",
    "__Secure-3PSID",
)

_SIGNING_COOKIE_NAMES: tuple[str, ...] = (
    "SAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PAPISID",
    "APISID",
)


def _ensure_cookie_dict(raw_or_dict: object) -> dict[str, str]:
    """将任意原始 Cookie 文本、存储结构或键值字典归一化为非空字符串字典。"""
    if isinstance(raw_or_dict, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_or_dict.items()
    ):
        return {k.strip(): v.strip() for k, v in raw_or_dict.items() if k.strip() and v.strip()}
    return parse_raw_cookies(raw_or_dict)


def has_minimal_login_cookies(raw_or_dict: object) -> tuple[bool, list[str]]:
    """校验解析后是否同时包含会话 Cookie 与签名 Cookie，返回 (ok, missing_groups)。"""
    cookie_dict = _ensure_cookie_dict(raw_or_dict)
    missing_groups: list[str] = []
    if not any(cookie_dict.get(name) for name in _SESSION_COOKIE_NAMES):
        missing_groups.append("session")
    if not any(cookie_dict.get(name) for name in _SIGNING_COOKIE_NAMES):
        missing_groups.append("signing")
    return (len(missing_groups) == 0, missing_groups)


def filter_minimal_cookies(
    cookies: dict[str, str], *, include_account_host: bool = False
) -> dict[str, str]:
    """过滤保留核心鉴权 Cookie；默认排除 accounts.google.com 专属 Cookie。"""
    allowed = (
        ROTATE_COOKIE_WHITELIST if include_account_host else MINIMAL_COOKIE_WHITELIST
    )
    return {k: v for k, v in cookies.items() if k in allowed and v}


def compute_session_anchor(cookies: dict[str, str]) -> str:
    """提取浏览器会话锚点（用于识别同一窗口下的多登子账号 u/0..u/N）。"""
    if not cookies:
        return ""
    return (
        cookies.get("SAPISID")
        or cookies.get("__Secure-3PAPISID")
        or cookies.get("__Secure-1PAPISID")
        or cookies.get("SID")
        or cookies.get("__Secure-3PSID")
        or ""
    )


def apply_set_cookies(
    cookies: dict[str, str],
    set_cookie_headers: list[str] | tuple[str, ...],
) -> list[str]:
    """将 HTTP 响应 Set-Cookie 头合并至 cookies 字典，返回发生变更的 Cookie 名称列表。"""
    updated: list[str] = []
    if not set_cookie_headers:
        return updated
    for raw in set_cookie_headers:
        if not raw or not isinstance(raw, str):
            continue
        parts = [s.strip() for s in raw.split(";")]
        if not parts or not parts[0]:
            continue
        nv, attrs = parts[0], parts[1:]
        eq = nv.find("=")
        if eq <= 0:
            continue
        name = nv[:eq].strip()
        val = nv[eq + 1 :].strip()
        if not name or not val or val == "deleted":
            continue
        if name not in ROTATE_COOKIE_WHITELIST:
            continue
        attr_str = "; ".join(attrs)
        if re.search(r"domain=[^;]*gstatic\.com", attr_str, re.IGNORECASE):
            continue
        if re.search(r"expires=[^;]*19[789]\d", attr_str, re.IGNORECASE):
            continue
        if re.search(r"max-age\s*=\s*(?:0|-\d+)", attr_str, re.IGNORECASE):
            continue
        if cookies.get(name) != val:
            cookies[name] = val
            updated.append(name)
    return updated


def _cookie_domain_priority(item: dict[str, object]) -> int:
    """Cookie 域名优先级：根域 `.google.com` > `aistudio.google.com` > 其他子域。"""
    dom = str(item.get("domain") or "").strip().lower().lstrip(".")
    if not dom or dom == "google.com":
        return 3
    if dom == "aistudio.google.com":
        return 2
    if dom.endswith(".google.com"):
        return 1
    return 0


def _populate_cookies_from_items(items: list[object]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    priorities: dict[str, int] = {}
    for item in items:
        if not (
            isinstance(item, dict)
            and item.get("name")
            and item.get("value") is not None
        ):
            continue
        k = str(item["name"]).strip()
        v = str(item["value"]).strip()
        if not k or not v:
            continue
        prio = _cookie_domain_priority(item)
        if k not in parsed or prio >= priorities.get(k, -1):
            parsed[k] = v
            priorities[k] = prio
    return parsed


def parse_raw_cookies(raw: object) -> dict[str, str]:
    """万能 Cookie 解析器，支持：
    1. JSON 数组（EditThisCookie / Cookie-Editor 导出：`[{"name": "...", "value": "..."}, ...]`）
    2. JSON 对象（`{"cookies": [...]}` 或 `{"cookies": {"k": "v"}}`）
    3. Netscape / curl 格式（7 列 Tab 分隔）
    4. HTTP 请求头格式（`Cookie: k1=v1; k2=v2` 或带换行的多行键值对）
    """
    parsed: dict[str, str] = {}
    if not raw:
        return parsed

    text = raw.strip() if isinstance(raw, str) else json.dumps(raw)

    if re.match(r"^cookie:\s*", text, re.IGNORECASE):
        text = re.sub(r"^cookie:\s*", "", text, flags=re.IGNORECASE)

    # 1. 尝试 JSON 格式
    if text.startswith(("{", "[")):
        try:
            obj = json.loads(text)
            if isinstance(obj, list):
                parsed = _populate_cookies_from_items(obj)
                if parsed:
                    return parsed
            elif isinstance(obj, dict):
                if isinstance(obj.get("cookie"), str):
                    text = obj["cookie"]
                elif isinstance(obj.get("cookies"), str):
                    text = obj["cookies"]
                elif isinstance(obj.get("cookies"), list):
                    parsed = _populate_cookies_from_items(obj["cookies"])
                    if parsed:
                        return parsed
                elif isinstance(obj.get("cookies"), dict):
                    for k, v in obj["cookies"].items():
                        if k and v is not None:
                            parsed[str(k).strip()] = str(v).strip()
                    return parsed
        except Exception:
            pass

    # 2. 按行与分号拆分解析
    lines = re.split(r"[\r\n;]+", text)
    ignored_keys = {
        "domain",
        "path",
        "expires",
        "samesite",
        "secure",
        "httponly",
        "priority",
        "hostonly",
    }

    for line in lines:
        trimmed = line.strip()
        if not trimmed or trimmed.startswith("#"):
            continue

        # Netscape 7 列 Tab 分隔
        if "\t" in trimmed:
            cols = trimmed.split("\t")
            if len(cols) >= 7:
                k = cols[5].strip() if len(cols) > 5 else ""
                v = cols[6].strip() if len(cols) > 6 else ""
                if k and v and k.lower() not in ignored_keys:
                    parsed[k] = v
                continue

        # 标准 KV：name=value
        if "=" in trimmed:
            k, _, v = trimmed.partition("=")
            k = k.strip()
            v = v.strip()
            k = re.sub(r"^cookie:\s*", "", k, flags=re.IGNORECASE)
            if (v.startswith('"') and v.endswith('"')) or (
                v.startswith("'") and v.endswith("'")
            ):
                v = v[1:-1]
            if k and v and k.lower() not in ignored_keys:
                parsed[k] = v

    return parsed


def calculate_sapisid_hash(
    cookies: dict[str, str], origin: str = DEFAULT_ORIGIN
) -> str:
    """计算 Google SAPISIDHASH 鉴权头部。"""
    sapisid = (
        cookies.get("SAPISID")
        or cookies.get("__Secure-3PAPISID")
        or cookies.get("APISID")
        or ""
    )
    if not sapisid:
        return ""

    ts = int(time.time())

    def calc_hash(val: str) -> str:
        return hashlib.sha1(f"{ts} {val} {origin}".encode()).hexdigest()

    parts = [f"SAPISIDHASH {ts}_{calc_hash(sapisid)}"]
    one = cookies.get("__Secure-1PAPISID") or sapisid
    parts.append(f"SAPISID1PHASH {ts}_{calc_hash(one)}")
    three = cookies.get("__Secure-3PAPISID") or sapisid
    parts.append(f"SAPISID3PHASH {ts}_{calc_hash(three)}")
    return " ".join(parts)


def build_makersuite_headers(
    cookies: dict[str, str] | None = None,
    *,
    auth_user: str = "0",
    tier: str | None = None,
    include_visit_id: bool = False,
) -> dict[str, str]:
    """Build standard Google AI Studio MakerSuiteService RPC headers."""
    headers: dict[str, str] = {
        "Content-Type": "application/json+protobuf",
        "X-User-Agent": DEFAULT_USER_AGENT,
        "X-Goog-Api-Key": DEFAULT_API_KEY,
        "X-Goog-AuthUser": str(auth_user or "0"),
        "X-Goog-Ext-519733851-bin": DEFAULT_EXT_BIN,
        "Origin": DEFAULT_ORIGIN,
        "Referer": f"{DEFAULT_ORIGIN}/",
        "User-Agent": DEFAULT_BROWSER_USER_AGENT,
    }
    if include_visit_id:
        headers["X-AIStudio-Visit-Id"] = f"v1_{uuid.uuid4()}"
    tier_header = get_tier_header_value(tier)
    if tier_header:
        headers["X-AIStudio-G1-Tier"] = tier_header
    if cookies:
        auth_header = calculate_sapisid_hash(cookies)
        if auth_header:
            headers["Authorization"] = auth_header
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
    return headers


def parse_cookie_string(
    raw: object, *, discard_transient: bool = True
) -> dict[str, object]:
    """将任意格式 Cookie 解析为紧凑的持久化字典结构 `{"cookies": [{"name": ..., "value": ...}]}`。"""
    cookie_dict = parse_raw_cookies(raw)
    cookies: list[dict[str, str]] = []
    for name, value in cookie_dict.items():
        if name.startswith("__Host-") and name not in _ALLOWED_HOST_COOKIES:
            continue
        if discard_transient and (
            name in DISCARDABLE_IMPORT_COOKIE_NAMES
            or name.startswith(("_ga_", "_gcl_"))
        ):
            continue
        cookies.append({"name": name, "value": value})
    return {"cookies": cookies}


def get_auth_user_from_meta(auth_file: str | Path | None) -> str:
    """Read auth_user index from meta.json adjacent to auth_file."""
    if auth_file:
        try:
            meta_path = Path(auth_file).parent / "meta.json"
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                return str(meta.get("auth_user") or "0")
        except Exception:
            pass
    return "0"


def get_cookie_id_from_meta(auth_file: str | Path | None) -> str:
    """读取导入代际；旧版元数据缺少 cookie_id 时使用空串。"""
    if auth_file:
        try:
            meta_path = Path(auth_file).parent / "meta.json"
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                return str(meta.get("cookie_id") or "")
        except Exception:
            pass
    return ""


def get_tier_from_meta(auth_file: str | Path | None) -> str:
    """Read benefit tier from meta.json adjacent to auth_file."""
    if auth_file:
        try:
            meta_path = Path(auth_file).parent / "meta.json"
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                return normalize_benefit_tier(str(meta.get("tier") or "Free"))
        except Exception:
            pass
    return "Free"


def load_cookies_from_auth_file(auth_file: str | Path | None) -> dict[str, str]:
    """Read cookies from auth_file into a name-value dictionary."""
    if not auth_file:
        return {}
    path = Path(auth_file)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cookies = data.get("cookies") or []
        if isinstance(cookies, list):
            return {
                str(c.get("name") or ""): str(c.get("value") or "")
                for c in cookies
                if isinstance(c, dict) and c.get("name")
            }
        if isinstance(cookies, dict):
            return {str(k): str(v) for k, v in cookies.items() if k}
    except Exception as e:
        logger.warning("读取 Cookie 文件失败 (%s): %s", auth_file, e)
    return {}


def parse_emails_from_ogs_html(
    html_text: str, default_auth_user: str = "0"
) -> dict[str, str]:
    """从 Google OGS Widget 或 AI Studio HTML 中提取 u/{index} 对应的真实邮箱字典。"""
    mapping: dict[str, str] = {}
    if not html_text:
        return mapping
    m_primary = re.search(r'"oPEP7c"\s*:\s*"([^"@\s]+@[^"\s]+)"', html_text)
    if m_primary:
        mapping[str(default_auth_user)] = m_primary.group(1).strip().lower()
    for m in re.finditer(
        r'data-au="(\d+)"\s+data-email="([^"@\s]+@[^"\s]+)"', html_text
    ):
        mapping[m.group(1)] = m.group(2).strip().lower()
    for m in re.finditer(
        r'data-email="([^"@\s]+@[^"\s]+)"\s+data-au="(\d+)"', html_text
    ):
        mapping[m.group(2)] = m.group(1).strip().lower()
    return mapping


async def probe_account_emails_map(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str]:
    """通过 Google OneGoogleWidget / AI Studio 页面探测全部已登录子账号的邮箱映射。"""
    cookie_dict = (
        raw_or_dict
        if isinstance(raw_or_dict, dict)
        and all(isinstance(v, str) for v in raw_or_dict.values())
        else parse_raw_cookies(raw_or_dict)
    )
    if not cookie_dict:
        return {}

    import httpx

    from aistudio_api.config import settings

    u_index = str(auth_user or "0")
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookie_dict.items())
    headers = {
        "User-Agent": DEFAULT_BROWSER_USER_AGENT,
        "Cookie": cookie_header,
    }

    async def _do_fetch(http_client: httpx.AsyncClient) -> dict[str, str]:
        resp = await http_client.get(
            f"https://ogs.google.com/u/{u_index}/widget/account",
            headers=headers,
        )
        if resp.status_code == 200:
            emails = parse_emails_from_ogs_html(resp.text, u_index)
            if emails:
                return emails
        resp_ai = await http_client.get(
            f"https://aistudio.google.com/u/{u_index}/prompts/new_chat",
            headers=headers,
        )
        if resp_ai.status_code == 200:
            return parse_emails_from_ogs_html(resp_ai.text, u_index)
        return {}

    try:
        if client is not None:
            return await _do_fetch(client)
        async with httpx.AsyncClient(
            timeout=8.0,
            proxy=settings.proxy_url,
            trust_env=not bool(settings.proxy_url),
            follow_redirects=True,
        ) as new_client:
            return await _do_fetch(new_client)
    except Exception as e:
        logger.debug("探测子账号 u/%s 邮箱失败: %s", u_index, e)
    return {}


async def probe_account_email(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """探测单个指定 auth_user 的登录邮箱。"""
    u_index = str(auth_user or "0")
    emails_map = await probe_account_emails_map(
        raw_or_dict, auth_user=u_index, client=client
    )
    if u_index in emails_map:
        return emails_map[u_index]
    if u_index != "0":
        root_map = await probe_account_emails_map(
            raw_or_dict, auth_user="0", client=client
        )
        if u_index in root_map:
            return root_map[u_index]
    return None


async def probe_account_benefit_tier_detail(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
) -> tuple[str | None, str, int | None]:
    """通过 GetAiStudioBenefitTier RPC 探测订阅权益等级并返回 (tier_or_None, error_reason, http_status)。"""
    u_index = str(auth_user or "0")
    cookie_dict = _ensure_cookie_dict(raw_or_dict)
    if not cookie_dict:
        reason = "未解析到有效的 Google Cookie，无法探测订阅等级"
        logger.warning("探测子账号 u/%s 权益等级失败: %s", u_index, reason)
        return None, reason, None

    import httpx

    from aistudio_api.config import settings

    headers = build_makersuite_headers(
        filter_minimal_cookies(cookie_dict),
        auth_user=u_index,
        include_visit_id=True,
    )
    tier_url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GetAiStudioBenefitTier"

    def _parse_tier_http_response(
        resp: httpx.Response,
    ) -> tuple[str | None, str, int | None]:
        if resp.status_code == 200:
            text = resp.text.strip().removeprefix(")]}'").strip()
            repaired = _repair_jspb_sparse_arrays(text)
            try:
                parsed_json = json.loads(repaired)
            except Exception as parse_err:
                reason = f"订阅等级响应解析异常（可能未登录或上游返回非 JSON 数据）: {parse_err}"
                logger.warning(
                    "探测子账号 u/%s 权益等级解析失败 (HTTP 200): %s",
                    u_index,
                    parse_err,
                )
                return None, reason, 200
            if not isinstance(parsed_json, list):
                reason = "订阅等级响应格式异常（上游未返回预期数组结构）"
                logger.warning(
                    "探测子账号 u/%s 权益等级响应格式异常 (HTTP 200): type=%s",
                    u_index,
                    type(parsed_json).__name__,
                )
                return None, reason, 200
            return parse_benefit_tier_response(parsed_json), "", 200
        if resp.status_code in (401, 403):
            reason = (
                f"Google 鉴权失败 (HTTP {resp.status_code})，"
                "Cookie 可能已失效或缺少 HttpOnly 核心凭据（如 __Secure-1PSID / SAPISID）"
            )
            logger.warning("探测子账号 u/%s 权益等级失败: %s", u_index, reason)
            return None, reason, resp.status_code
        reason = f"上游订阅等级接口返回异常状态码 HTTP {resp.status_code}"
        logger.warning("探测子账号 u/%s 权益等级失败: %s", u_index, reason)
        return None, reason, resp.status_code

    try:
        if client is not None:
            resp = await client.post(tier_url, headers=headers, content="[]")
            return _parse_tier_http_response(resp)
        async with httpx.AsyncClient(
            timeout=8.0,
            proxy=settings.proxy_url,
            trust_env=not bool(settings.proxy_url),
        ) as new_cli:
            resp = await new_cli.post(tier_url, headers=headers, content="[]")
            return _parse_tier_http_response(resp)
    except httpx.TimeoutException as e:
        reason = f"请求 Google 订阅等级接口超时（请检查代理或网络连接）: {e}"
        logger.warning("探测子账号 u/%s 权益等级超时: %s", u_index, e)
        return None, reason, None
    except httpx.RequestError as e:
        reason = f"连接 Google 订阅等级接口失败（请检查代理设置与网络连通性）: {e}"
        logger.warning("探测子账号 u/%s 权益等级网络异常: %s", u_index, e)
        return None, reason, None
    except Exception as e:
        reason = f"探测订阅等级发生异常: {e}"
        logger.warning("探测子账号 u/%s 权益等级失败: %s", u_index, e)
        return None, reason, None


async def probe_account_benefit_tier(
    raw_or_dict: object,
    auth_user: str = "0",
    *,
    client: httpx.AsyncClient | None = None,
    default: str | None = "Free",
) -> str | None:
    """通过 GetAiStudioBenefitTier RPC 探测指定子账号的订阅权益等级。"""
    tier, _error_reason, _status = await probe_account_benefit_tier_detail(
        raw_or_dict,
        auth_user=auth_user,
        client=client,
    )
    return tier if tier is not None else default


async def probe_aistudio_session(
    raw_or_dict: object,
    *,
    client: httpx.AsyncClient | None = None,
    user_agent: str | None = None,
) -> tuple[bool, str]:
    """探测 AI Studio 登录会话是否仍然存活。

    访问 https://aistudio.google.com/（不跟随重定向）：
    - 200 OK：会话存活 -> (True, "ok")
    - 302 跳转至 /welcome 或 ServiceLogin：会话已登出/失效 -> (False, "signed_out")
    - 其他状态或网络抖动：默认视为存活，避免误杀有效凭据。
    """
    cookie_dict = (
        raw_or_dict
        if isinstance(raw_or_dict, dict)
        and all(isinstance(v, str) for v in raw_or_dict.values())
        else parse_raw_cookies(raw_or_dict)
    )
    min_cookies = filter_minimal_cookies(cookie_dict)
    if not min_cookies:
        return False, "no_cookies"

    import httpx

    from aistudio_api.config import settings

    cookie_header = "; ".join(f"{k}={v}" for k, v in min_cookies.items())
    headers = {
        "Cookie": cookie_header,
        "User-Agent": user_agent or DEFAULT_BROWSER_USER_AGENT,
    }

    async def _do_probe(http_client: httpx.AsyncClient) -> tuple[bool, str]:
        resp = await http_client.get(
            "https://aistudio.google.com/",
            headers=headers,
            follow_redirects=False,
        )
        if 300 <= resp.status_code < 400:
            loc = resp.headers.get("location") or ""
            if re.search(
                r"/welcome\b|ServiceLogin|accounts\.google\.com", loc, re.IGNORECASE
            ):
                return False, "signed_out"
            return True, "redirect"
        if resp.status_code == 200:
            return True, "ok"
        return True, f"http_{resp.status_code}"

    try:
        if client is not None:
            return await _do_probe(client)
        async with httpx.AsyncClient(
            timeout=10.0,
            proxy=settings.proxy_url,
            trust_env=not bool(settings.proxy_url),
            follow_redirects=False,
        ) as new_client:
            return await _do_probe(new_client)
    except Exception as e:
        return True, f"probe_error:{e}"


async def rotate_google_cookies(
    cookies: dict[str, str],
    *,
    client: httpx.AsyncClient | None = None,
    user_agent: str | None = None,
    timeout: float = 15.0,
) -> dict[str, object]:
    """调用 accounts.google.com/RotateCookies 刷新短效滚动凭据 (__Secure-1PSIDTS / SIDCC)。

    若调用成功，原地更新传入的 cookies 字典并返回 {"ok": True, "status": 200, "updated": [...]}。
    """
    if not cookies:
        return {"ok": False, "status": 0, "updated": []}

    has_rotation_seed = any(
        cookies.get(k)
        for k in (
            "LSID",
            "__Host-1PLSID",
            "__Host-3PLSID",
            "__Secure-1PSIDTS",
            "__Secure-3PSIDTS",
        )
    )
    if not has_rotation_seed:
        return {"ok": False, "status": 0, "updated": [], "skipped": "missing_seed"}

    import httpx

    from aistudio_api.config import settings

    rotate_cookies_map = filter_minimal_cookies(cookies, include_account_host=True)
    cookie_header = "; ".join(f"{k}={v}" for k, v in rotate_cookies_map.items())
    if not cookie_header:
        return {"ok": False, "status": 0, "updated": []}

    effective_ua = user_agent or DEFAULT_BROWSER_USER_AGENT
    headers = {
        "Cookie": cookie_header,
        "User-Agent": effective_ua,
        "Content-Type": "application/json",
        "Origin": "https://accounts.google.com",
        "Referer": "https://accounts.google.com/RotateCookiesPage",
    }
    body = '[null,"-1234567890",0]'

    async def _do_rotate(http_client: httpx.AsyncClient) -> dict[str, object]:
        resp = await http_client.post(
            "https://accounts.google.com/RotateCookies",
            headers=headers,
            content=body,
        )
        set_cookies = resp.headers.get_list("set-cookie")
        updated = apply_set_cookies(cookies, set_cookies)
        return {
            "ok": resp.status_code == 200,
            "status": resp.status_code,
            "updated": updated,
        }

    try:
        if client is not None:
            return await _do_rotate(client)
        async with httpx.AsyncClient(
            timeout=timeout,
            proxy=settings.proxy_url,
            trust_env=not bool(settings.proxy_url),
        ) as new_client:
            return await _do_rotate(new_client)
    except Exception as e:
        logger.debug("请求 RotateCookies 失败: %s", e)
        return {"ok": False, "status": 0, "updated": [], "error": str(e)}


def format_probe_failure_detail(
    diagnostics: dict[str, object] | None,
    *,
    default: str = "未探测到有效已登录 Google 账号",
) -> str:
    """将探活失败诊断转化为可直接展示给用户的中文原因与建议。"""
    if not diagnostics:
        return default
    status_code = diagnostics.get("status_code")
    error = str(diagnostics.get("error") or "").strip()
    reason = str(diagnostics.get("reason") or "").strip()
    proxy_used = bool(diagnostics.get("proxy_used"))
    if reason == "empty_cookies":
        return f"{default}：未解析到任何有效 Cookie（请确认已登录 AI Studio 后重试）"
    if status_code == 401:
        return (
            f"{default}：上游鉴权返回 HTTP 401（Cookie 可能尚未生效、已过期，"
            "或当前代理 IP/地区与登录时不一致；请刷新页面重试或重新登录）"
        )
    if error:
        proxy_tip = (
            "请检查当前代理节点是否可用（AISTUDIO_PROXY）"
            if proxy_used
            else "若本机通过 Clash/v2rayN 等系统代理访问 Google，请在设置中配置上游代理地址"
        )
        return f"{default}：后端探活请求异常（{error}），{proxy_tip}"
    if isinstance(status_code, int) and status_code > 0:
        return f"{default}：后端探活返回 HTTP {status_code}（请检查网络/代理或稍后重试）"
    return default


async def probe_google_accounts_infinite(
    raw_or_dict: object,
    *,
    max_fails_in_a_row: int = 1,
    diagnostics: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    """一路向下探测多账号登录索引（u/0, u/1, u/2...），直到探测失败为止。

    Returns:
        有效账号列表，例如 [{"auth_user": "0", "status_code": 200, "name": "Google Account (u/0)"}, ...]
    """
    cookie_dict = parse_raw_cookies(raw_or_dict)
    if not cookie_dict:
        if diagnostics is not None:
            diagnostics["reason"] = "empty_cookies"
        return []

    import httpx

    from aistudio_api.config import settings

    # 使用最小核心鉴权 Cookie 发起探活，避免 accounts.google.com 等子域专属 Cookie 干扰请求；
    # 若过滤后缺少核心凭据则回退原始字典。
    minimal_cookies = filter_minimal_cookies(cookie_dict)
    probe_cookies = (
        minimal_cookies
        if (
            any(minimal_cookies.get(n) for n in _SESSION_COOKIE_NAMES)
            and any(minimal_cookies.get(n) for n in _SIGNING_COOKIE_NAMES)
        )
        else cookie_dict
    )
    proxy_url = settings.proxy_url
    if diagnostics is not None:
        diagnostics["proxy_used"] = bool(proxy_url)

    valid_accounts: list[dict[str, object]] = []

    auth_user_idx = 0
    consecutive_failures = 0
    async with httpx.AsyncClient(
        timeout=10.0,
        proxy=proxy_url,
        trust_env=not bool(proxy_url),
    ) as client:
        emails_map = await probe_account_emails_map(
            cookie_dict, auth_user="0", client=client
        )
        while True:
            u_index = str(auth_user_idx)
            headers = build_makersuite_headers(
                probe_cookies,
                auth_user=u_index,
                include_visit_id=True,
            )
            url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/ListModels"
            try:
                resp = await client.post(url, headers=headers, content="[]")
                # 200 (OK), 400 (Bad Request on param but authed), 403 (Forbidden/Permission/Quota) 均表示此账号 Session 存在
                # 401 表示该 auth_user 未登录或 Session 无效
                if resp.status_code in (200, 400, 403):
                    consecutive_failures = 0
                    detected_tier = "Free"
                    tier_url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GetAiStudioBenefitTier"
                    for tier_attempt in range(2):
                        try:
                            tier_resp = await client.post(
                                tier_url, headers=headers, content="[]"
                            )
                            if tier_resp.status_code == 200:
                                detected_tier = parse_benefit_tier_response(
                                    tier_resp.text
                                )
                                break
                            logger.warning(
                                "批量探活子账号 u/%s 获取订阅等级返回 HTTP %d (第 %d/2 次)",
                                u_index,
                                tier_resp.status_code,
                                tier_attempt + 1,
                            )
                            if tier_resp.status_code == 401 or tier_attempt >= 1:
                                break
                        except Exception as tier_err:
                            logger.warning(
                                "批量探活子账号 u/%s 获取订阅等级异常 (第 %d/2 次): %s",
                                u_index,
                                tier_attempt + 1,
                                tier_err,
                            )
                            if tier_attempt >= 1:
                                break
                        await asyncio.sleep(0.2)
                    detected_email = emails_map.get(u_index)
                    if not detected_email:
                        try:
                            extra_map = await probe_account_emails_map(
                                cookie_dict, auth_user=u_index, client=client
                            )
                            emails_map.update(extra_map)
                            detected_email = emails_map.get(u_index)
                        except Exception:
                            pass
                    valid_accounts.append(
                        {
                            "auth_user": u_index,
                            "status_code": resp.status_code,
                            "name": f"Google Account (u/{u_index})",
                            "email": detected_email,
                            "tier": detected_tier,
                        }
                    )
                    logger.info(
                        "探活子账号 u/%s 成功: 状态码=%d, 邮箱=%s, 等级=%s",
                        u_index,
                        resp.status_code,
                        mask_email(detected_email) if detected_email else "无",
                        detected_tier,
                    )
                elif resp.status_code == 401:
                    consecutive_failures += 1
                    if diagnostics is not None and not valid_accounts:
                        diagnostics["status_code"] = 401
                    logger.debug("子账号 u/%s 未授权 (HTTP 401)", u_index)
                else:
                    consecutive_failures += 1
                    if diagnostics is not None and not valid_accounts:
                        diagnostics["status_code"] = resp.status_code
                    logger.debug(
                        "子账号 u/%s 探活返回 HTTP %d", u_index, resp.status_code
                    )
            except Exception as e:
                consecutive_failures += 1
                if diagnostics is not None and not valid_accounts:
                    diagnostics["error"] = f"{type(e).__name__}: {e}"
                logger.warning("子账号 u/%s 探活请求异常: %s", u_index, e)

            if consecutive_failures >= max_fails_in_a_row:
                break

            auth_user_idx += 1

    return valid_accounts
