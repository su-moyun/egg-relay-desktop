"""按 (API Key, 模型) 的调用次数配额，支持「模型级默认值」。

三级取值，从高到低：
    1. 该 key 对该模型的个性化设置      （最优先）
    2. 全局「模型默认配额」             （每个模型可以有自己的默认值）
    3. 全局兜底默认值                   （没配过的模型用这个）

这样新建密钥时不用一个个设，直接继承「模型默认配额」那套模板即可。

配额语义：
    -1 表示不限制。

计数口径：
    只有真正打到上游、拿到 200 的调用才 +1。
    网关直接回放的 -缓存 模型不计次。
    抗截断-xxx 与 xxx 共用同一个槽。

环境变量：
    GATEWAY_QUOTA=1                是否启用（0 关闭，关闭后一律放行）
    GATEWAY_QUOTA_FILE=...         存储路径，默认 ./cache/quotas.json
    GATEWAY_QUOTA_DEFAULT=100      兜底默认次数
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

SAVE_DELAY = 1.0

_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()
_DATA: dict[str, Any] = {}
_LOADED = False
_DIRTY = False
_SAVE_TIMER: threading.Timer | None = None

UNLIMITED = -1
_CONFIG_KEY = "__config__"
_DEFAULT_REFRESH_TIME = "16:00"
_DEFAULT_REFRESH_INTERVAL = 86400


def enabled() -> bool:
    raw = os.getenv("GATEWAY_QUOTA")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def default_quota() -> int:
    raw = os.getenv("GATEWAY_QUOTA_DEFAULT")
    if raw is None or not raw.strip():
        return 100
    try:
        return int(raw.strip())
    except ValueError:
        return 100


def storage_path() -> Path:
    raw = (os.getenv("GATEWAY_QUOTA_FILE") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent / "cache" / "quotas.json"


def key_id(api_key: str) -> str:
    if not api_key:
        return "anonymous"
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def key_preview(api_key: str) -> str:
    """给人看的脱敏标识：只保留末 4 位。"""
    if not api_key:
        return "(无)"
    if len(api_key) <= 8:
        return "sk-****"
    return "sk-****" + api_key[-4:]


def _base_model(model: str) -> str:
    """流式扛截断-xxx / 抗截断-xxx 与 xxx 共用同一个配额槽。"""
    text = str(model or "")
    for prefix in ("流式扛截断-", "抗截断-"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text


def _env_nonneg_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _default_key_rate_defaults() -> dict[str, int]:
    return {
        "max_concurrency": _env_nonneg_int("GATEWAY_KEY_MAX_CONCURRENCY", 0),
        "rate_limit_count": _env_nonneg_int("GATEWAY_KEY_RATE_LIMIT_COUNT", 0),
        "rate_limit_window": max(1, _env_nonneg_int("GATEWAY_KEY_RATE_LIMIT_WINDOW", 60)),
        "max_input_tokens": _env_nonneg_int("GATEWAY_KEY_MAX_INPUT_TOKENS", 0),
    }


def _normalize_key_rate_defaults(raw: object) -> dict[str, int]:
    base = _default_key_rate_defaults()
    if not isinstance(raw, dict):
        return base
    for k in ("max_concurrency", "rate_limit_count", "max_input_tokens"):
        v = raw.get(k)
        if v is not None and not isinstance(v, bool):
            try:
                base[k] = max(0, int(v))
            except (ValueError, TypeError):
                pass
    w = raw.get("rate_limit_window")
    if w is not None and not isinstance(w, bool):
        try:
            base["rate_limit_window"] = max(1, int(w))
        except (ValueError, TypeError):
            pass
    return base


_ALIAS_PREFIXES = ("流式扛截断-", "抗截断-")
_ALIAS_SUFFIXES = ("-缓存", "-cache")


def _split_model_affixes(model_name: str) -> tuple[str, str, str]:
    """拆分模型前缀（抗截断-/流式扛截断-）与后缀（-缓存/-cache），返回 (prefix, base, suffix)。"""
    raw = str(model_name or "").strip()
    if not raw or raw == "查询额度":
        return "", raw, ""
    prefix = ""
    rest = raw
    for p in _ALIAS_PREFIXES:
        if rest.startswith(p):
            prefix = p
            rest = rest[len(p):]
            break
    suffix = ""
    for s in _ALIAS_SUFFIXES:
        if rest.endswith(s) and len(rest) > len(s):
            suffix = s
            rest = rest[:-len(s)]
            break
    return prefix, rest, suffix


def _normalize_model_aliases(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    seen_targets: set[str] = set()
    for k, v in raw.items():
        base = _base_model(str(k or "").strip())
        alias = str(v or "").strip()
        if not base or not alias or base == "查询额度" or alias == "查询额度" or alias == base:
            continue
        if alias in seen_targets:
            continue
        seen_targets.add(alias)
        out[base] = alias
    return out


def _default_instabox_scheduler() -> dict[str, Any]:
    env_enabled = (os.getenv("INSTABOX_SCHEDULER_ENABLED") or "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    env_times = (os.getenv("INSTABOX_RESTART_TIMES") or "").strip() or "00:00,06:00,12:00,18:00"
    env_interval = (os.getenv("INSTABOX_RESTART_INTERVAL") or "").strip()
    env_keepalive_mode = (os.getenv("INSTABOX_KEEPALIVE_MODE") or "").strip().lower()
    if env_keepalive_mode == "keepalive":
        default_mode = "keepalive"
    elif env_interval:
        default_mode = "interval"
    else:
        default_mode = "times"
    try:
        raw_ping = int((os.getenv("KEEPALIVE_PING_INTERVAL") or "600").strip() or "600")
    except (ValueError, TypeError):
        raw_ping = 600
    ping_interval = max(60, min(1500, raw_ping))
    return {
        "enabled": env_enabled,
        "mode": default_mode,
        "restart_times": env_times,
        "restart_interval": env_interval or "6h",
        "schedule_tz": (os.getenv("INSTABOX_SCHEDULE_TZ") or "").strip(),
        "machine_id": (os.getenv("INSTABOX_MACHINE_ID") or "").strip(),
        "api_key": "",
        "ping_interval": ping_interval,
        "ping_url": (os.getenv("RELAY_PING_URL") or "").strip(),
    }


def _normalize_instabox_scheduler(raw: object) -> dict[str, Any]:
    base = _default_instabox_scheduler()
    if not isinstance(raw, dict):
        return base
    if "enabled" in raw and isinstance(raw.get("enabled"), bool):
        base["enabled"] = bool(raw["enabled"])
    mode = str(raw.get("mode") or "").strip().lower()
    if mode in ("keepalive", "times", "interval"):
        base["mode"] = mode
    for key in ("restart_times", "restart_interval", "schedule_tz", "machine_id"):
        if key in raw and raw.get(key) is not None:
            val = str(raw.get(key)).strip()
            if val or key in ("schedule_tz", "machine_id"):
                base[key] = val
    if isinstance(raw.get("api_key"), str):
        base["api_key"] = raw["api_key"].strip()
    if (
        "ping_interval" in raw
        and raw.get("ping_interval") is not None
        and not isinstance(raw.get("ping_interval"), bool)
    ):
        try:
            base["ping_interval"] = max(60, min(1500, int(raw["ping_interval"])))
        except (ValueError, TypeError):
            pass
    if "ping_url" in raw and raw.get("ping_url") is not None:
        base["ping_url"] = str(raw.get("ping_url")).strip()
    return base


def _normalize_daily_time(raw: object, default: str = _DEFAULT_REFRESH_TIME) -> str:
    text = str(raw or "").strip()
    if ":" in text:
        parts = text.split(":", 1)
        try:
            hh = int(parts[0])
            mm = int(parts[1])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return f"{hh:02d}:{mm:02d}"
        except (ValueError, TypeError):
            pass
    return default


def _default_quota_refresh() -> dict[str, Any]:
    env_mode = (os.getenv("GATEWAY_QUOTA_REFRESH_MODE") or "").strip().lower()
    mode = env_mode if env_mode in ("daily", "interval", "never") else "daily"
    daily_time = _normalize_daily_time(os.getenv("GATEWAY_QUOTA_REFRESH_TIME"), _DEFAULT_REFRESH_TIME)
    iv = max(60, _env_nonneg_int("GATEWAY_QUOTA_REFRESH_INTERVAL", _DEFAULT_REFRESH_INTERVAL) or _DEFAULT_REFRESH_INTERVAL)
    return {
        "mode": mode,
        "daily_time": daily_time,
        "interval_seconds": iv,
    }


def _normalize_quota_refresh(raw: object, *, allow_inherit: bool = False) -> dict[str, Any] | None:
    if raw is None:
        return None if allow_inherit else _default_quota_refresh()
    if not isinstance(raw, dict):
        return None if allow_inherit else _default_quota_refresh()
    raw_mode = str(raw.get("mode") or "").strip().lower()
    if allow_inherit and raw_mode in ("", "inherit", "global", "default"):
        return None
    base = _default_quota_refresh()
    if raw_mode in ("daily", "interval", "never"):
        base["mode"] = raw_mode
    if "daily_time" in raw and raw.get("daily_time") is not None:
        base["daily_time"] = _normalize_daily_time(raw.get("daily_time"), base["daily_time"])
    if "interval_seconds" in raw and raw.get("interval_seconds") is not None and not isinstance(raw.get("interval_seconds"), bool):
        try:
            base["interval_seconds"] = max(60, int(raw.get("interval_seconds")))
        except (ValueError, TypeError):
            pass
    return base


def _refresh_bounds(eff_cfg: dict[str, Any], now_ts: float, last_ref: float) -> tuple[float | None, float | None]:
    """返回 (最近已过触发边界时间戳, 下一次触发边界时间戳)。"""
    mode = str(eff_cfg.get("mode") or "daily")
    if mode == "never":
        return None, None
    if mode == "interval":
        iv = max(60, int(eff_cfg.get("interval_seconds") or _DEFAULT_REFRESH_INTERVAL))
        anchor = float(last_ref or now_ts)
        next_ts = anchor + iv
        if now_ts >= next_ts:
            steps = int((now_ts - anchor) // iv)
            latest_ts = anchor + steps * iv
            return latest_ts, latest_ts + iv
        return None, next_ts
    # daily
    t_str = _normalize_daily_time(eff_cfg.get("daily_time"), _DEFAULT_REFRESH_TIME)
    hh, mm = (int(x) for x in t_str.split(":", 1))
    dt = datetime.fromtimestamp(now_ts)
    today_anchor = dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
    latest_dt = today_anchor if dt >= today_anchor else (today_anchor - timedelta(days=1))
    next_dt = latest_dt + timedelta(days=1)
    return latest_dt.timestamp(), next_dt.timestamp()


def _refresh_slot_if_due(
    item: dict[str, Any], cfg: dict[str, Any], now_ts: float
) -> tuple[bool, float | None]:
    """按有效刷新策略检查单条配额槽是否到期；到期则清零 used 并推进 last_refresh_at。"""
    key_cfg = _normalize_quota_refresh(item.get("refresh"), allow_inherit=True)
    eff_cfg = key_cfg if key_cfg is not None else _normalize_quota_refresh(cfg.get("quota_refresh"))
    assert eff_cfg is not None
    raw_last = item.get("last_refresh_at")
    last_ref = float(raw_last) if isinstance(raw_last, (int, float)) and raw_last > 0 else float(item.get("updated_at") or now_ts)
    mode = str(eff_cfg.get("mode") or "daily")
    if mode == "never":
        if not item.get("last_refresh_at"):
            item["last_refresh_at"] = last_ref
        return False, None

    latest_ts, next_ts = _refresh_bounds(eff_cfg, now_ts, last_ref)
    dirty = False
    if mode == "interval":
        if latest_ts is not None:
            if item.get("used"):
                item["used"].clear()
                item["updated_at"] = now_ts
                dirty = True
            item["last_refresh_at"] = latest_ts
            return dirty, next_ts
        if not item.get("last_refresh_at"):
            item["last_refresh_at"] = last_ref
        return False, next_ts

    # daily: last_ref < latest_ts 说明跨越了最近一次每日重置时间点
    if latest_ts is not None and last_ref < latest_ts:
        if item.get("used"):
            item["used"].clear()
            item["updated_at"] = now_ts
            dirty = True
        item["last_refresh_at"] = now_ts if dirty else latest_ts
    elif not item.get("last_refresh_at"):
        item["last_refresh_at"] = last_ref
    return dirty, next_ts


def _default_fixed_domain() -> dict[str, Any]:
    return {
        "url": "",
        "mode": "external",
        "tunnel_token": "",
        "protocol": "auto",
        "connected_at": 0,
        "last_check": None,
    }


def _normalize_fixed_domain(raw: object) -> dict[str, Any]:
    base = _default_fixed_domain()
    if not isinstance(raw, dict):
        return base
    base["url"] = str(raw.get("url") or "").strip().rstrip("/")
    mode = str(raw.get("mode") or "").strip().lower()
    base["mode"] = mode if mode in ("external", "cf_tunnel") else "external"
    base["tunnel_token"] = str(raw.get("tunnel_token") or "").strip()
    proto = str(raw.get("protocol") or "").strip().lower()
    base["protocol"] = proto if proto in ("auto", "quic", "http2") else "auto"
    try:
        base["connected_at"] = int(raw.get("connected_at") or 0)
    except (TypeError, ValueError):
        base["connected_at"] = 0
    lc = raw.get("last_check")
    base["last_check"] = dict(lc) if isinstance(lc, dict) else None
    return base


def _mask_secret_token(tok: str) -> str:
    s = (tok or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        return s[:2] + "****"
    return s[:4] + "****" + s[-4:]


def _format_fixed_domain(cfg_fd: dict[str, Any], *, include_secret: bool = False) -> dict[str, Any]:
    norm = _normalize_fixed_domain(cfg_fd)
    url = norm["url"]
    tok = norm["tunnel_token"]
    out: dict[str, Any] = {
        "url": url,
        "api_url": f"{url}/v1" if url else "",
        "mode": norm["mode"],
        "protocol": norm["protocol"],
        "has_tunnel_token": bool(tok),
        "tunnel_token_masked": _mask_secret_token(tok),
        "connected_at": norm["connected_at"],
        "last_check": dict(norm["last_check"]) if isinstance(norm["last_check"], dict) else None,
    }
    if include_secret:
        out["tunnel_token"] = tok
    return out


def _config() -> dict[str, Any]:
    cfg = _DATA.get(_CONFIG_KEY)
    if not isinstance(cfg, dict):
        cfg = {
            "model_defaults": {},
            "fallback_default": default_quota(),
            "key_rate_defaults": _default_key_rate_defaults(),
            "instabox_scheduler": _default_instabox_scheduler(),
            "quota_refresh": _default_quota_refresh(),
            "fixed_domain": _default_fixed_domain(),
            "model_aliases": {},
            "updated_at": 0,
        }
        _DATA[_CONFIG_KEY] = cfg
    cfg.setdefault("model_defaults", {})
    cfg.setdefault("fallback_default", default_quota())
    cfg["key_rate_defaults"] = _normalize_key_rate_defaults(cfg.get("key_rate_defaults"))
    cfg["instabox_scheduler"] = _normalize_instabox_scheduler(cfg.get("instabox_scheduler"))
    cfg["quota_refresh"] = _normalize_quota_refresh(cfg.get("quota_refresh"))
    cfg["fixed_domain"] = _normalize_fixed_domain(cfg.get("fixed_domain"))
    cfg["model_aliases"] = _normalize_model_aliases(cfg.get("model_aliases"))
    return cfg


def _mark_dirty_locked() -> None:
    global _DIRTY
    _DIRTY = True


def _serialize_locked() -> bytes:
    return json.dumps(_DATA, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _cancel_timer_locked() -> None:
    global _SAVE_TIMER
    if _SAVE_TIMER is not None:
        _SAVE_TIMER.cancel()
        _SAVE_TIMER = None


def _persist(raw: bytes | None = None) -> None:
    """将快照原子写入磁盘；未传 raw 时先在锁内准备字节，再在锁外执行磁盘 I/O。"""
    global _DIRTY
    if not enabled():
        return
    if raw is None:
        with _LOCK:
            _cancel_timer_locked()
            raw = _serialize_locked()
            _DIRTY = False
    with _WRITE_LOCK:
        try:
            path = storage_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, raw)
            finally:
                os.close(fd)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        except Exception:
            pass


def _schedule_persist() -> None:
    """防抖落盘：SAVE_DELAY 秒内多次写入合并为一次，到期后在锁外落盘。"""
    global _SAVE_TIMER
    if not enabled():
        return
    with _LOCK:
        if _SAVE_TIMER is not None:
            _SAVE_TIMER.cancel()
        timer = threading.Timer(SAVE_DELAY, flush)
        timer.daemon = True
        _SAVE_TIMER = timer
        timer.start()


def flush() -> None:
    """取消挂起的防抖定时器并立即在锁外快照写盘。"""
    global _DIRTY
    with _LOCK:
        had_timer = _SAVE_TIMER is not None
        _cancel_timer_locked()
        if not enabled():
            _DIRTY = False
            return
        if not _LOADED and not _DIRTY and not had_timer and not _DATA:
            return
        raw = _serialize_locked()
        _DIRTY = False
    _persist(raw)


atexit.register(flush)


def _resolve_effective(
    item: dict[str, Any] | None, base_model: str, cfg: dict[str, Any]
) -> tuple[int, str]:
    """统一配额优先级解析：(有效配额, 来源)。"""
    if isinstance(item, dict) and base_model in (item.get("models") or {}):
        return int(item["models"][base_model]), "personal"
    if base_model in (cfg.get("model_defaults") or {}):
        return int(cfg["model_defaults"][base_model]), "model_default"
    if isinstance(item, dict) and item.get("default") is not None:
        return int(item["default"]), "fallback"
    return int(cfg["fallback_default"]), "fallback"


def load() -> int:
    global _LOADED
    with _LOCK:
        if _LOADED:
            return len(_DATA)
        _LOADED = True
    if not enabled():
        return 0
    path = storage_path()
    if not path.is_file():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    with _LOCK:
        for k, item in data.items():
            if k == _CONFIG_KEY:
                if isinstance(item, dict):
                    _DATA[_CONFIG_KEY] = {
                        "model_defaults": dict(item.get("model_defaults") or {}),
                        "fallback_default": int(item.get("fallback_default", default_quota())),
                        "key_rate_defaults": _normalize_key_rate_defaults(item.get("key_rate_defaults")),
                        "instabox_scheduler": _normalize_instabox_scheduler(item.get("instabox_scheduler")),
                        "quota_refresh": _normalize_quota_refresh(item.get("quota_refresh")),
                        "fixed_domain": _normalize_fixed_domain(item.get("fixed_domain")),
                        "updated_at": item.get("updated_at") or 0,
                    }
                continue
            if isinstance(item, dict):
                raw_default = item.get("default", None)
                _DATA[str(k)] = {
                    "default": (None if raw_default is None else int(raw_default)),
                    "models": dict(item.get("models") or {}),
                    "used": dict(item.get("used") or {}),
                    "refresh": _normalize_quota_refresh(item.get("refresh"), allow_inherit=True),
                    "last_refresh_at": item.get("last_refresh_at") or item.get("updated_at") or 0,
                    "preview": item.get("preview") or "",
                    "updated_at": item.get("updated_at") or 0,
                }
    return max(0, len(_DATA) - (1 if _CONFIG_KEY in _DATA else 0))


def _slot(kid: str, preview: str | None = None, *, now_ts: float | None = None) -> dict[str, Any]:
    item = _DATA.get(kid)
    cur_ts = time.time() if now_ts is None else float(now_ts)
    if item is None or not isinstance(item, dict) or kid == _CONFIG_KEY:
        item = {
            "default": None,
            "models": {},
            "used": {},
            "refresh": None,
            "last_refresh_at": cur_ts,
            "preview": preview or "",
            "updated_at": cur_ts,
        }
        _DATA[kid] = item
    elif preview:
        item["preview"] = preview
    return item


# ---------------------------------------------------------------- 模型默认配额（全局模板）


def get_model_defaults() -> dict[str, Any]:
    with _LOCK:
        cfg = _config()
        return {
            "model_defaults": dict(cfg["model_defaults"]),
            "fallback_default": int(cfg["fallback_default"]),
        }


def get_key_rate_defaults() -> dict[str, int]:
    """读取全局新密钥默认的并发限制与时间窗请求限制（0 表示不限）。"""
    with _LOCK:
        cfg = _config()
        return dict(cfg["key_rate_defaults"])


def get_instabox_scheduler_raw() -> dict[str, Any]:
    """读取 InstaBox 自动重启保活配置（默认关闭；开启后默认 6h / 每日四次 00:00,06:00,12:00,18:00）。"""
    with _LOCK:
        cfg = _config()
        return dict(cfg["instabox_scheduler"])


def get_fixed_domain(*, include_secret: bool = False) -> dict[str, Any]:
    """读取已绑定的自有固定域名配置。"""
    with _LOCK:
        cfg = _config()
        return _format_fixed_domain(cfg["fixed_domain"], include_secret=include_secret)


def set_fixed_domain(patch: dict[str, Any]) -> dict[str, Any]:
    """保存自有固定域名连接配置（url / mode / tunnel_token / protocol / last_check）。"""
    with _LOCK:
        cfg = _config()
        cur = dict(cfg["fixed_domain"])
        if "url" in patch and patch["url"] is not None:
            cur["url"] = str(patch["url"]).strip().rstrip("/")
        if "mode" in patch and patch["mode"] is not None:
            m = str(patch["mode"]).strip().lower()
            if m in ("external", "cf_tunnel"):
                cur["mode"] = m
        if "protocol" in patch and patch["protocol"] is not None:
            p = str(patch["protocol"]).strip().lower()
            if p in ("auto", "quic", "http2"):
                cur["protocol"] = p
        if patch.get("clear_token"):
            cur["tunnel_token"] = ""
        elif "tunnel_token" in patch and patch["tunnel_token"] is not None:
            raw_tok = str(patch["tunnel_token"]).strip()
            if raw_tok and "*" not in raw_tok:
                cur["tunnel_token"] = raw_tok
        if "connected_at" in patch and patch["connected_at"] is not None:
            cur["connected_at"] = int(patch["connected_at"])
        if "last_check" in patch:
            cur["last_check"] = dict(patch["last_check"]) if isinstance(patch["last_check"], dict) else None
        norm = _normalize_fixed_domain(cur)
        cfg["fixed_domain"] = norm
        cfg["updated_at"] = time.time()
        _mark_dirty_locked()
        result = _format_fixed_domain(norm, include_secret=False)
    flush()
    return result


def clear_fixed_domain() -> dict[str, Any]:
    """清除已绑定的自有固定域名配置。"""
    with _LOCK:
        cfg = _config()
        cfg["fixed_domain"] = _default_fixed_domain()
        cfg["updated_at"] = time.time()
        _mark_dirty_locked()
        result = _format_fixed_domain(cfg["fixed_domain"], include_secret=False)
    flush()
    return result


def update_fixed_domain_check(check_result: dict[str, Any]) -> dict[str, Any]:
    """仅更新最近一次固定域名连通性检测结果。"""
    with _LOCK:
        cfg = _config()
        cur = dict(cfg["fixed_domain"])
        cur["last_check"] = dict(check_result) if isinstance(check_result, dict) else None
        cfg["fixed_domain"] = _normalize_fixed_domain(cur)
        cfg["updated_at"] = time.time()
        _mark_dirty_locked()
        result = _format_fixed_domain(cfg["fixed_domain"], include_secret=False)
    flush()
    return result


def set_instabox_scheduler(patch: dict[str, Any]) -> dict[str, Any]:
    """更新并持久化 InstaBox 自动重启保活配置。"""
    with _LOCK:
        cfg = _config()
        cur = dict(cfg["instabox_scheduler"])
        if "enabled" in patch and patch["enabled"] is not None:
            cur["enabled"] = bool(patch["enabled"])
        if "mode" in patch and patch["mode"] is not None:
            m = str(patch["mode"]).strip().lower()
            if m in ("keepalive", "times", "interval"):
                cur["mode"] = m
        for k in ("restart_times", "restart_interval", "schedule_tz", "machine_id", "ping_url"):
            if k in patch and patch[k] is not None:
                cur[k] = str(patch[k]).strip()
        if (
            "ping_interval" in patch
            and patch["ping_interval"] is not None
            and not isinstance(patch["ping_interval"], bool)
        ):
            try:
                cur["ping_interval"] = max(60, min(1500, int(patch["ping_interval"])))
            except (ValueError, TypeError):
                pass
        if "api_key" in patch and patch["api_key"] is not None:
            raw_k = str(patch["api_key"]).strip()
            if "*" not in raw_k:
                cur["api_key"] = raw_k
        cur = _normalize_instabox_scheduler(cur)
        cfg["instabox_scheduler"] = cur
        cfg["updated_at"] = time.time()
        _mark_dirty_locked()
        result = dict(cur)
    flush()
    return result


def set_key_rate_defaults(
    *,
    max_concurrency: int | None = None,
    rate_limit_count: int | None = None,
    rate_limit_window: int | None = None,
    max_input_tokens: int | None = None,
) -> dict[str, int]:
    """保存全局默认单 Key 并发、时间窗请求频率与单次最大输入 Token 限制。"""
    with _LOCK:
        cfg = _config()
        cur = dict(cfg["key_rate_defaults"])
        if max_concurrency is not None:
            cur["max_concurrency"] = max(0, int(max_concurrency))
        if rate_limit_count is not None:
            cur["rate_limit_count"] = max(0, int(rate_limit_count))
        if rate_limit_window is not None:
            cur["rate_limit_window"] = max(1, int(rate_limit_window))
        if max_input_tokens is not None:
            cur["max_input_tokens"] = max(0, int(max_input_tokens))
        cfg["key_rate_defaults"] = cur
        cfg["updated_at"] = time.time()
        _mark_dirty_locked()
        result = dict(cur)
    flush()
    return result


def resolve_key_rate_limits(tok: dict[str, Any] | None) -> dict[str, Any]:
    """按单 Key 覆写 (-1=明确不限 / >0=固定值 / None=跟随全局) 解析最终生效限制。"""
    g = get_key_rate_defaults()
    t_conc = tok.get("max_concurrency") if isinstance(tok, dict) else None
    t_cnt = tok.get("rate_limit_count") if isinstance(tok, dict) else None
    t_win = tok.get("rate_limit_window") if isinstance(tok, dict) else None
    t_in_tok = tok.get("max_input_tokens") if isinstance(tok, dict) else None

    if t_conc == -1:
        eff_conc = 0
    elif isinstance(t_conc, int) and t_conc > 0:
        eff_conc = t_conc
    else:
        eff_conc = int(g["max_concurrency"])

    if t_cnt == -1:
        eff_cnt = 0
    elif isinstance(t_cnt, int) and t_cnt > 0:
        eff_cnt = t_cnt
    else:
        eff_cnt = int(g["rate_limit_count"])

    if t_in_tok == -1:
        eff_in_tok = 0
    elif isinstance(t_in_tok, int) and t_in_tok > 0:
        eff_in_tok = t_in_tok
    else:
        eff_in_tok = int(g.get("max_input_tokens", 0))

    eff_win = int(t_win) if isinstance(t_win, int) and t_win > 0 else int(g["rate_limit_window"])
    return {
        "max_concurrency": eff_conc,
        "rate_limit_count": eff_cnt,
        "rate_limit_window": max(1, eff_win),
        "max_input_tokens": eff_in_tok,
        "custom_max_concurrency": t_conc,
        "custom_rate_limit_count": t_cnt,
        "custom_rate_limit_window": t_win,
        "custom_max_input_tokens": t_in_tok,
    }


def get_model_aliases() -> dict[str, str]:
    with _LOCK:
        return dict(_config().get("model_aliases") or {})


def get_key_model_aliases(api_key: str) -> dict[str, str]:
    """返回单个密钥自己的自定义模型别名覆写（不含全局默认）。"""
    kid = key_id(api_key)
    if not kid or kid == _CONFIG_KEY:
        return {}
    with _LOCK:
        item = _DATA.get(kid)
        if not isinstance(item, dict):
            return {}
        return dict(item.get("model_aliases") or {})


def resolve_model_aliases(api_key: str | None = None) -> dict[str, str]:
    """解析指定密钥最终生效的模型别名映射（单密钥覆写优先于全局；覆写为原模型名则强制恢复原名）。"""
    with _LOCK:
        eff = dict(_config().get("model_aliases") or {})
        if api_key:
            kid = key_id(api_key)
            item = _DATA.get(kid) if kid and kid != _CONFIG_KEY else None
            if isinstance(item, dict):
                personal = item.get("model_aliases") or {}
                if isinstance(personal, dict):
                    for real_base, alias in personal.items():
                        rb = _base_model(str(real_base or "").strip())
                        al = str(alias or "").strip()
                        if not rb:
                            continue
                        if not al or al == rb:
                            eff.pop(rb, None)
                        else:
                            eff[rb] = al
        return eff


def set_key_model_aliases(
    api_key: str, aliases: dict[str, Any], *, merge: bool = False
) -> dict[str, str]:
    """保存单个密钥的自定义模型显示名覆写；空字符串/None 表示取消覆写并跟随全局默认。"""
    if not isinstance(aliases, dict):
        raise ValueError("model_aliases 必须是对象")
    kid = key_id(api_key)
    if not kid or kid == _CONFIG_KEY:
        raise ValueError("无效的密钥")
    now_ts = time.time()
    with _LOCK:
        item = _slot(kid, key_preview(api_key), now_ts=now_ts)
        global_map = dict(_config().get("model_aliases") or {})
        personal_map = dict(item.get("model_aliases") or {}) if merge else {}
        for k, v in aliases.items():
            real_base = _base_model(str(k or "").strip())
            if not real_base or real_base == "查询额度":
                continue
            alias = str(v or "").strip() if v is not None else ""
            if not alias:
                personal_map.pop(real_base, None)
                continue
            if alias == "查询额度":
                raise ValueError("不能将模型重命名为系统保留名「查询额度」")
            if alias.startswith(_ALIAS_PREFIXES) or alias.endswith(_ALIAS_SUFFIXES):
                raise ValueError(f"自定义名称「{alias}」不能以抗截断-/流式扛截断-开头或以-缓存结尾")
            if alias == real_base and real_base not in global_map:
                personal_map.pop(real_base, None)
            else:
                personal_map[real_base] = alias

        # 校验该密钥最终生效的映射不存在重名冲突
        eff = dict(global_map)
        for rb, al in personal_map.items():
            if al == rb:
                eff.pop(rb, None)
            else:
                eff[rb] = al
        seen: dict[str, str] = {}
        for rb, al in eff.items():
            if al in seen and seen[al] != rb:
                raise ValueError(f"自定义名称「{al}」重复（与 {seen[al]} 冲突）")
            seen[al] = rb

        if personal_map:
            item["model_aliases"] = personal_map
        else:
            item.pop("model_aliases", None)
        item["updated_at"] = now_ts
        _mark_dirty_locked()
        result = dict(personal_map)
    flush()
    return result


def set_model_aliases(aliases: dict[str, Any], *, merge: bool = False) -> dict[str, str]:
    """保存自定义模型显示名映射（真实基础模型名 -> 自定义名）；禁止重名或保留字。"""
    if not isinstance(aliases, dict):
        raise ValueError("model_aliases 必须是对象")
    with _LOCK:
        cfg = _config()
        base_map = dict(cfg.get("model_aliases") or {}) if merge else {}
        for k, v in aliases.items():
            real_base = _base_model(str(k or "").strip())
            if not real_base or real_base == "查询额度":
                continue
            alias = str(v or "").strip() if v is not None else ""
            if not alias or alias == real_base:
                base_map.pop(real_base, None)
                continue
            if alias == "查询额度":
                raise ValueError("不能将模型重命名为系统保留名「查询额度」")
            if alias.startswith(_ALIAS_PREFIXES) or alias.endswith(_ALIAS_SUFFIXES):
                raise ValueError(f"自定义名称「{alias}」不能以抗截断-/流式扛截断-开头或以-缓存结尾")
            base_map[real_base] = alias

        seen: dict[str, str] = {}
        for real_base, alias in base_map.items():
            if alias in seen and seen[alias] != real_base:
                raise ValueError(f"自定义名称「{alias}」重复（与 {seen[alias]} 冲突）")
            seen[alias] = real_base

        cfg["model_aliases"] = base_map
        cfg["updated_at"] = time.time()
        _mark_dirty_locked()
        result = dict(base_map)
    flush()
    return result


def apply_model_alias(model_name: str, aliases: dict[str, str] | None = None) -> str:
    """将真实模型名（含抗截断-/流式扛截断-/-缓存变体）映射为自定义显示名。"""
    raw = str(model_name or "").strip()
    if not raw or raw == "查询额度":
        return raw
    amap = get_model_aliases() if aliases is None else aliases
    if not amap:
        return raw
    prefix, base, suffix = _split_model_affixes(raw)
    mapped = amap.get(base)
    if not mapped:
        return raw
    return f"{prefix}{mapped}{suffix}"


def resolve_model_alias(model_name: str, aliases: dict[str, str] | None = None) -> str:
    """将客户端传入的自定义显示名（含前缀/后缀变体）反向还原为真实上游模型名。"""
    raw = str(model_name or "").strip()
    if not raw or raw == "查询额度":
        return raw
    amap = get_model_aliases() if aliases is None else aliases
    if not amap:
        return raw
    prefix, base, suffix = _split_model_affixes(raw)
    for real_base, alias in amap.items():
        if alias == base:
            return f"{prefix}{real_base}{suffix}"
    return raw


def set_model_default(model: str, n: int | None) -> dict[str, Any]:
    """设置某个模型的全局默认配额；n=None 表示删除该模型的默认，回落兜底值。"""
    base = _base_model(model)
    with _LOCK:
        cfg = _config()
        if n is None:
            cfg["model_defaults"].pop(base, None)
        else:
            cfg["model_defaults"][base] = int(n)
        cfg["updated_at"] = time.time()
        _mark_dirty_locked()
        result = {
            "model_defaults": dict(cfg["model_defaults"]),
            "fallback_default": int(cfg["fallback_default"]),
        }
    flush()
    return result


def _describe_refresh_locked(
    item: dict[str, Any] | None, cfg: dict[str, Any], now_ts: float
) -> dict[str, Any]:
    global_cfg = _normalize_quota_refresh(cfg.get("quota_refresh"))
    assert global_cfg is not None
    key_cfg = _normalize_quota_refresh(item.get("refresh"), allow_inherit=True) if isinstance(item, dict) else None
    eff_cfg = key_cfg if key_cfg is not None else global_cfg
    inherited = key_cfg is None
    last_ref = (
        float(item.get("last_refresh_at") or item.get("updated_at") or now_ts)
        if isinstance(item, dict)
        else now_ts
    )
    _, next_ts = _refresh_bounds(eff_cfg, now_ts, last_ref)
    return {
        "mode": "inherit" if inherited else eff_cfg["mode"],
        "daily_time": eff_cfg["daily_time"],
        "interval_seconds": int(eff_cfg["interval_seconds"]),
        "inherited": inherited,
        "effective_mode": eff_cfg["mode"],
        "effective_daily_time": eff_cfg["daily_time"],
        "effective_interval_seconds": int(eff_cfg["interval_seconds"]),
        "global_mode": global_cfg["mode"],
        "global_daily_time": global_cfg["daily_time"],
        "global_interval_seconds": int(global_cfg["interval_seconds"]),
        "last_refresh_at": int(last_ref) if isinstance(item, dict) and last_ref > 0 else None,
        "next_refresh_at": int(next_ts) if next_ts is not None else None,
    }


def describe_refresh_state(
    api_key: str | None = None, *, now: float | None = None
) -> dict[str, Any]:
    """返回全局或指定密钥当前的配额自动刷新规则与下次刷新时间。"""
    now_ts = time.time() if now is None else float(now)
    kid = key_id(api_key) if api_key else ""
    dirty = False
    with _LOCK:
        cfg = _config()
        item = None
        if kid:
            item = _slot(kid, key_preview(api_key or ""), now_ts=now_ts)
            if _refresh_slot_if_due(item, cfg, now_ts)[0]:
                _mark_dirty_locked()
                dirty = True
        result = _describe_refresh_locked(item, cfg, now_ts)
    if dirty:
        flush()
    return result


def set_refresh_config(
    patch: dict[str, Any], *, now: float | None = None
) -> dict[str, Any]:
    """设置全局默认配额自动刷新策略（默认每天 16:00）。"""
    now_ts = time.time() if now is None else float(now)
    with _LOCK:
        cfg = _config()
        cur = dict(cfg["quota_refresh"])
        merged = {**cur, **(patch or {})}
        norm = _normalize_quota_refresh(merged, allow_inherit=False)
        assert norm is not None
        cfg["quota_refresh"] = norm
        cfg["updated_at"] = now_ts
        if norm["mode"] == "interval":
            for k, slot in _DATA.items():
                if k == _CONFIG_KEY or not isinstance(slot, dict):
                    continue
                if slot.get("refresh") is None:
                    slot["last_refresh_at"] = now_ts
        _mark_dirty_locked()
        result = _describe_refresh_locked(None, cfg, now_ts)
    flush()
    return result


def set_key_refresh_config(
    api_key: str, patch: dict[str, Any] | None, *, now: float | None = None
) -> dict[str, Any]:
    """设置单密钥的配额刷新策略（传 None 或 mode=inherit 表示跟随全局）。"""
    now_ts = time.time() if now is None else float(now)
    kid = key_id(api_key)
    with _LOCK:
        cfg = _config()
        item = _slot(kid, key_preview(api_key), now_ts=now_ts)
        raw_mode = str((patch or {}).get("mode") or "").strip().lower()
        if patch is None or raw_mode in ("", "inherit", "global", "default"):
            item["refresh"] = None
        else:
            prev = _normalize_quota_refresh(item.get("refresh"), allow_inherit=True) or dict(cfg["quota_refresh"])
            merged = {**prev, **patch}
            item["refresh"] = _normalize_quota_refresh(merged, allow_inherit=False)
            if item["refresh"] and item["refresh"]["mode"] == "interval":
                item["last_refresh_at"] = now_ts
        item["updated_at"] = now_ts
        _refresh_slot_if_due(item, cfg, now_ts)
        _mark_dirty_locked()
        result = _describe_refresh_locked(item, cfg, now_ts)
    flush()
    return result


def sweep_due_refreshes(*, now: float | None = None) -> int:
    """巡检所有密钥配额槽，到达刷新点时自动清零已用次数。"""
    now_ts = time.time() if now is None else float(now)
    reset_count = 0
    with _LOCK:
        cfg = _config()
        for k, item in _DATA.items():
            if k == _CONFIG_KEY or not isinstance(item, dict):
                continue
            dirty, _ = _refresh_slot_if_due(item, cfg, now_ts)
            if dirty:
                reset_count += 1
        if reset_count > 0:
            _mark_dirty_locked()
    if reset_count > 0:
        flush()
    return reset_count


def set_fallback_default(n: int) -> dict[str, Any]:
    with _LOCK:
        cfg = _config()
        cfg["fallback_default"] = int(n)
        cfg["updated_at"] = time.time()
        _mark_dirty_locked()
        result = {
            "model_defaults": dict(cfg["model_defaults"]),
            "fallback_default": int(cfg["fallback_default"]),
        }
    flush()
    return result


# ---------------------------------------------------------------- 单 key 操作


def get(api_key: str, *, now: float | None = None) -> dict[str, Any]:
    kid = key_id(api_key)
    now_ts = time.time() if now is None else float(now)
    dirty = False
    with _LOCK:
        item = _slot(kid, key_preview(api_key), now_ts=now_ts)
        cfg = _config()
        if _refresh_slot_if_due(item, cfg, now_ts)[0]:
            _mark_dirty_locked()
            dirty = True
        eff_default = (
            int(item["default"])
            if item.get("default") is not None
            else int(cfg["fallback_default"])
        )
        result = {
            "key_id": kid,
            "preview": item.get("preview") or "",
            "default": eff_default,
            "models": dict(item["models"]),
            "used": dict(item["used"]),
            "refresh": _describe_refresh_locked(item, cfg, now_ts),
        }
    if dirty:
        flush()
    return result


def set_default(api_key: str, n: int | None, *, now: float | None = None) -> dict[str, Any]:
    """设置单个密钥的默认上限；n=None 表示恢复跟随全局兜底。"""
    kid = key_id(api_key)
    now_ts = time.time() if now is None else float(now)
    with _LOCK:
        item = _slot(kid, key_preview(api_key), now_ts=now_ts)
        item["default"] = None if n is None else int(n)
        item["updated_at"] = now_ts
        _mark_dirty_locked()
    flush()
    return get(api_key, now=now_ts)


def set_model(api_key: str, model: str, n: int, *, now: float | None = None) -> dict[str, Any]:
    kid = key_id(api_key)
    base = _base_model(model)
    now_ts = time.time() if now is None else float(now)
    with _LOCK:
        item = _slot(kid, key_preview(api_key), now_ts=now_ts)
        item["models"][base] = int(n)
        item["updated_at"] = now_ts
        _mark_dirty_locked()
    flush()
    return get(api_key, now=now_ts)


def remove_model(api_key: str, model: str, *, now: float | None = None) -> dict[str, Any]:
    kid = key_id(api_key)
    base = _base_model(model)
    now_ts = time.time() if now is None else float(now)
    with _LOCK:
        item = _slot(kid, key_preview(api_key), now_ts=now_ts)
        item["models"].pop(base, None)
        item["updated_at"] = now_ts
        _mark_dirty_locked()
    flush()
    return get(api_key, now=now_ts)


def effective_quota(api_key: str, model: str) -> tuple[int, str]:
    """返回 (配额, 来源)。来源：personal / model_default / fallback。"""
    base = _base_model(model)
    kid = key_id(api_key)
    with _LOCK:
        item = _DATA.get(kid)
        cfg = _config()
        return _resolve_effective(item if isinstance(item, dict) else None, base, cfg)


def quota_for(api_key: str, model: str) -> int:
    return effective_quota(api_key, model)[0]


def check(api_key: str, model: str, *, now: float | None = None) -> tuple[bool, int, int]:
    """返回 (是否放行, 已用, 配额)。配额 -1 时永远放行；到期自动刷新清零。"""
    if not enabled():
        return True, 0, UNLIMITED
    base = _base_model(model)
    kid = key_id(api_key)
    now_ts = time.time() if now is None else float(now)
    dirty = False
    with _LOCK:
        item = _DATA.get(kid)
        cfg = _config()
        if isinstance(item, dict):
            if _refresh_slot_if_due(item, cfg, now_ts)[0]:
                _mark_dirty_locked()
                dirty = True
            used = int(item.get("used", {}).get(base, 0))
        else:
            used = 0
        q, _ = _resolve_effective(item if isinstance(item, dict) else None, base, cfg)
    if dirty:
        flush()
    if q == UNLIMITED:
        return True, used, q
    return used < q, used, q


def consume(api_key: str, model: str, *, now: float | None = None) -> None:
    if not enabled():
        return
    kid = key_id(api_key)
    base = _base_model(model)
    now_ts = time.time() if now is None else float(now)
    with _LOCK:
        item = _slot(kid, key_preview(api_key), now_ts=now_ts)
        cfg = _config()
        _refresh_slot_if_due(item, cfg, now_ts)
        item["used"][base] = int(item["used"].get(base, 0)) + 1
        item["updated_at"] = now_ts
        _mark_dirty_locked()
    _schedule_persist()


def reset(api_key: str, model: str | None = None, *, now: float | None = None) -> dict[str, Any]:
    kid = key_id(api_key)
    now_ts = time.time() if now is None else float(now)
    with _LOCK:
        item = _slot(kid, key_preview(api_key), now_ts=now_ts)
        if model:
            item["used"].pop(_base_model(model), None)
        else:
            item["used"].clear()
            item["last_refresh_at"] = now_ts
        item["updated_at"] = now_ts
        _mark_dirty_locked()
    flush()
    return get(api_key, now=now_ts)


def migrate_key(
    old_api_key: str, new_api_key: str, *, reset_used: bool = True
) -> bool:
    """将旧密钥的个性化配额配置迁移到新密钥（换新密钥时调用）。"""
    old_kid = key_id(old_api_key)
    new_kid = key_id(new_api_key)
    if not old_kid or not new_kid or old_kid == new_kid:
        return False
    now_ts = time.time()
    migrated = False
    with _LOCK:
        old_item = _DATA.pop(old_kid, None)
        if isinstance(old_item, dict):
            _DATA[new_kid] = {
                "default": old_item.get("default"),
                "models": dict(old_item.get("models") or {}),
                "model_aliases": dict(old_item.get("model_aliases") or {}),
                "used": {} if reset_used else dict(old_item.get("used") or {}),
                "refresh": _normalize_quota_refresh(old_item.get("refresh"), allow_inherit=True),
                "last_refresh_at": now_ts if reset_used else (old_item.get("last_refresh_at") or now_ts),
                "preview": key_preview(new_api_key),
                "updated_at": now_ts,
            }
            _mark_dirty_locked()
            migrated = True
    if migrated:
        flush()
        return True
    return False


def delete_key(api_key: str) -> bool:
    """删除指定密钥的配额槽位。"""
    kid = key_id(api_key)
    if not kid or kid == _CONFIG_KEY:
        return False
    deleted = False
    with _LOCK:
        removed = _DATA.pop(kid, None)
        if removed is not None:
            _mark_dirty_locked()
            deleted = True
    if deleted:
        flush()
        return True
    return False


def summary(
    api_key: str, known_models: list[str] | None = None, *, now: float | None = None
) -> dict[str, Any]:
    """给管理界面用：每个模型一行（有效配额 + 来源 + 已用 + 剩余 + 自动刷新规则）。"""
    kid = key_id(api_key)
    now_ts = time.time() if now is None else float(now)
    dirty = False
    with _LOCK:
        item = _slot(kid, key_preview(api_key), now_ts=now_ts)
        cfg = _config()
        if _refresh_slot_if_due(item, cfg, now_ts)[0]:
            _mark_dirty_locked()
            dirty = True
        refresh_info = _describe_refresh_locked(item, cfg, now_ts)
        item_snap = {
            "default": item.get("default"),
            "models": dict(item["models"]),
            "model_aliases": dict(item.get("model_aliases") or {}),
            "used": dict(item["used"]),
            "preview": item.get("preview") or "",
        }
        cfg_snap = {
            "model_defaults": dict(cfg["model_defaults"]),
            "model_aliases": dict(cfg.get("model_aliases") or {}),
            "fallback_default": int(cfg["fallback_default"]),
        }
    if dirty:
        flush()

    models: set[str] = set()
    for m in list(item_snap["models"].keys()) + list(item_snap["used"].keys()) + list(item_snap["model_aliases"].keys()):
        models.add(_base_model(m))
    if known_models:
        for m in known_models:
            models.add(_base_model(m))

    fallback = cfg_snap["fallback_default"]
    eff_default = (
        int(item_snap["default"])
        if item_snap.get("default") is not None
        else fallback
    )
    global_aliases = cfg_snap["model_aliases"]
    personal_aliases = item_snap["model_aliases"]
    eff_aliases = dict(global_aliases)
    for rb, al in personal_aliases.items():
        if not al or al == rb:
            eff_aliases.pop(rb, None)
        else:
            eff_aliases[rb] = al

    rows = []
    for m in sorted(models):
        q, src = _resolve_effective(item_snap, m, cfg_snap)
        u = int(item_snap["used"].get(m, 0))
        rows.append(
            {
                "model": m,
                "alias": personal_aliases.get(m, ""),
                "global_alias": global_aliases.get(m, ""),
                "effective_alias": eff_aliases.get(m, ""),
                "display_model": apply_model_alias(m, eff_aliases),
                "quota": q,
                "used": u,
                "remaining": (UNLIMITED if q == UNLIMITED else max(0, q - u)),
                "source": src,
                "personal": src == "personal",
            }
        )
    return {
        "key_id": kid,
        "preview": item_snap["preview"],
        "default": eff_default,
        "model_defaults": cfg_snap["model_defaults"],
        "model_aliases": personal_aliases,
        "global_model_aliases": global_aliases,
        "effective_model_aliases": eff_aliases,
        "fallback_default": fallback,
        "refresh": refresh_info,
        "rows": rows,
        "total_used": sum(int(v) for v in item_snap["used"].values()),
    }


def list_all_keys(*, now: float | None = None) -> list[dict[str, Any]]:
    now_ts = time.time() if now is None else float(now)
    with _LOCK:
        cfg = _config()
        any_dirty = False
        fallback = int(cfg["fallback_default"])
        out = []
        for kid, item in _DATA.items():
            if kid == _CONFIG_KEY or not isinstance(item, dict):
                continue
            if _refresh_slot_if_due(item, cfg, now_ts)[0]:
                any_dirty = True
            eff_default = (
                int(item["default"])
                if item.get("default") is not None
                else fallback
            )
            out.append(
                {
                    "key_id": kid,
                    "preview": item.get("preview") or "",
                    "default": eff_default,
                    "custom_models": len(item.get("models") or {}),
                    "total_used": sum(int(v) for v in (item.get("used") or {}).values()),
                    "refresh": _describe_refresh_locked(item, cfg, now_ts),
                    "updated_at": item.get("updated_at") or 0,
                }
            )
        if any_dirty:
            _mark_dirty_locked()
    if any_dirty:
        flush()
    out.sort(key=lambda x: x["updated_at"], reverse=True)
    return out
