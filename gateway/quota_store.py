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

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_DATA: dict[str, Any] = {}
_LOADED = False

UNLIMITED = -1
_CONFIG_KEY = "__config__"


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
    }


def _normalize_key_rate_defaults(raw: object) -> dict[str, int]:
    base = _default_key_rate_defaults()
    if not isinstance(raw, dict):
        return base
    for k in ("max_concurrency", "rate_limit_count"):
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


def _default_instabox_scheduler() -> dict[str, Any]:
    env_enabled = (os.getenv("INSTABOX_SCHEDULER_ENABLED") or "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    env_times = (os.getenv("INSTABOX_RESTART_TIMES") or "").strip() or "00:00,06:00,12:00,18:00"
    env_interval = (os.getenv("INSTABOX_RESTART_INTERVAL") or "").strip()
    return {
        "enabled": env_enabled,
        "mode": "interval" if env_interval else "times",
        "restart_times": env_times,
        "restart_interval": env_interval or "6h",
        "schedule_tz": (os.getenv("INSTABOX_SCHEDULE_TZ") or "").strip(),
        "machine_id": (os.getenv("INSTABOX_MACHINE_ID") or "").strip(),
        "api_key": "",
    }


def _normalize_instabox_scheduler(raw: object) -> dict[str, Any]:
    base = _default_instabox_scheduler()
    if not isinstance(raw, dict):
        return base
    if "enabled" in raw and isinstance(raw.get("enabled"), bool):
        base["enabled"] = bool(raw["enabled"])
    mode = str(raw.get("mode") or "").strip().lower()
    if mode in ("times", "interval"):
        base["mode"] = mode
    for key in ("restart_times", "restart_interval", "schedule_tz", "machine_id"):
        if key in raw and raw.get(key) is not None:
            val = str(raw.get(key)).strip()
            if val or key in ("schedule_tz", "machine_id"):
                base[key] = val
    if isinstance(raw.get("api_key"), str):
        base["api_key"] = raw["api_key"].strip()
    return base


def _config() -> dict[str, Any]:
    cfg = _DATA.get(_CONFIG_KEY)
    if not isinstance(cfg, dict):
        cfg = {
            "model_defaults": {},
            "fallback_default": default_quota(),
            "key_rate_defaults": _default_key_rate_defaults(),
            "instabox_scheduler": _default_instabox_scheduler(),
            "updated_at": 0,
        }
        _DATA[_CONFIG_KEY] = cfg
    cfg.setdefault("model_defaults", {})
    cfg.setdefault("fallback_default", default_quota())
    cfg["key_rate_defaults"] = _normalize_key_rate_defaults(cfg.get("key_rate_defaults"))
    cfg["instabox_scheduler"] = _normalize_instabox_scheduler(cfg.get("instabox_scheduler"))
    return cfg


def _persist() -> None:
    if not enabled():
        return
    try:
        path = storage_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        raw = json.dumps(_DATA, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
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
                        "updated_at": item.get("updated_at") or 0,
                    }
                continue
            if isinstance(item, dict):
                raw_default = item.get("default", None)
                _DATA[str(k)] = {
                    "default": (None if raw_default is None else int(raw_default)),
                    "models": dict(item.get("models") or {}),
                    "used": dict(item.get("used") or {}),
                    "preview": item.get("preview") or "",
                    "updated_at": item.get("updated_at") or 0,
                }
    return max(0, len(_DATA) - (1 if _CONFIG_KEY in _DATA else 0))


def _slot(kid: str, preview: str | None = None) -> dict[str, Any]:
    item = _DATA.get(kid)
    if item is None or not isinstance(item, dict) or kid == _CONFIG_KEY:
        item = {
            "default": None,
            "models": {},
            "used": {},
            "preview": preview or "",
            "updated_at": time.time(),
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


def set_instabox_scheduler(patch: dict[str, Any]) -> dict[str, Any]:
    """更新并持久化 InstaBox 自动重启保活配置。"""
    with _LOCK:
        cfg = _config()
        cur = dict(cfg["instabox_scheduler"])
        if "enabled" in patch and patch["enabled"] is not None:
            cur["enabled"] = bool(patch["enabled"])
        if "mode" in patch and patch["mode"] in ("times", "interval"):
            cur["mode"] = str(patch["mode"])
        for k in ("restart_times", "restart_interval", "schedule_tz", "machine_id"):
            if k in patch and patch[k] is not None:
                cur[k] = str(patch[k]).strip()
        if "api_key" in patch and patch["api_key"] is not None:
            raw_k = str(patch["api_key"]).strip()
            if "*" not in raw_k:
                cur["api_key"] = raw_k
        cur = _normalize_instabox_scheduler(cur)
        cfg["instabox_scheduler"] = cur
        cfg["updated_at"] = time.time()
        _persist()
        return dict(cur)


def set_key_rate_defaults(
    *,
    max_concurrency: int | None = None,
    rate_limit_count: int | None = None,
    rate_limit_window: int | None = None,
) -> dict[str, int]:
    """保存全局默认单 Key 并发与时间窗请求限制。"""
    with _LOCK:
        cfg = _config()
        cur = dict(cfg["key_rate_defaults"])
        if max_concurrency is not None:
            cur["max_concurrency"] = max(0, int(max_concurrency))
        if rate_limit_count is not None:
            cur["rate_limit_count"] = max(0, int(rate_limit_count))
        if rate_limit_window is not None:
            cur["rate_limit_window"] = max(1, int(rate_limit_window))
        cfg["key_rate_defaults"] = cur
        cfg["updated_at"] = time.time()
        _persist()
        return dict(cur)


def resolve_key_rate_limits(tok: dict[str, Any] | None) -> dict[str, Any]:
    """按单 Key 覆写 (-1=明确不限 / >0=固定值 / None=跟随全局) 解析最终生效限制。"""
    g = get_key_rate_defaults()
    t_conc = tok.get("max_concurrency") if isinstance(tok, dict) else None
    t_cnt = tok.get("rate_limit_count") if isinstance(tok, dict) else None
    t_win = tok.get("rate_limit_window") if isinstance(tok, dict) else None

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

    eff_win = int(t_win) if isinstance(t_win, int) and t_win > 0 else int(g["rate_limit_window"])
    return {
        "max_concurrency": eff_conc,
        "rate_limit_count": eff_cnt,
        "rate_limit_window": max(1, eff_win),
        "custom_max_concurrency": t_conc,
        "custom_rate_limit_count": t_cnt,
        "custom_rate_limit_window": t_win,
    }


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
        _persist()
        return {
            "model_defaults": dict(cfg["model_defaults"]),
            "fallback_default": int(cfg["fallback_default"]),
        }


def set_fallback_default(n: int) -> dict[str, Any]:
    with _LOCK:
        cfg = _config()
        cfg["fallback_default"] = int(n)
        cfg["updated_at"] = time.time()
        _persist()
        return {
            "model_defaults": dict(cfg["model_defaults"]),
            "fallback_default": int(cfg["fallback_default"]),
        }


# ---------------------------------------------------------------- 单 key 操作


def get(api_key: str) -> dict[str, Any]:
    kid = key_id(api_key)
    with _LOCK:
        item = _slot(kid, key_preview(api_key))
        cfg = _config()
        eff_default = (
            int(item["default"])
            if item.get("default") is not None
            else int(cfg["fallback_default"])
        )
        return {
            "key_id": kid,
            "preview": item.get("preview") or "",
            "default": eff_default,
            "models": dict(item["models"]),
            "used": dict(item["used"]),
        }


def set_default(api_key: str, n: int | None) -> dict[str, Any]:
    """设置单个密钥的默认上限；n=None 表示恢复跟随全局兜底。"""
    kid = key_id(api_key)
    with _LOCK:
        item = _slot(kid, key_preview(api_key))
        item["default"] = None if n is None else int(n)
        item["updated_at"] = time.time()
        _persist()
    return get(api_key)


def set_model(api_key: str, model: str, n: int) -> dict[str, Any]:
    kid = key_id(api_key)
    base = _base_model(model)
    with _LOCK:
        item = _slot(kid, key_preview(api_key))
        item["models"][base] = int(n)
        item["updated_at"] = time.time()
        _persist()
    return get(api_key)


def remove_model(api_key: str, model: str) -> dict[str, Any]:
    kid = key_id(api_key)
    base = _base_model(model)
    with _LOCK:
        item = _slot(kid, key_preview(api_key))
        item["models"].pop(base, None)
        item["updated_at"] = time.time()
        _persist()
    return get(api_key)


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


def check(api_key: str, model: str) -> tuple[bool, int, int]:
    """返回 (是否放行, 已用, 配额)。配额 -1 时永远放行。"""
    if not enabled():
        return True, 0, UNLIMITED
    base = _base_model(model)
    kid = key_id(api_key)
    q = quota_for(api_key, model)
    with _LOCK:
        item = _DATA.get(kid)
        used = 0
        if isinstance(item, dict):
            used = int(item.get("used", {}).get(base, 0))
    if q == UNLIMITED:
        return True, used, q
    return used < q, used, q


def consume(api_key: str, model: str) -> None:
    if not enabled():
        return
    kid = key_id(api_key)
    base = _base_model(model)
    with _LOCK:
        item = _slot(kid, key_preview(api_key))
        item["used"][base] = int(item["used"].get(base, 0)) + 1
        item["updated_at"] = time.time()
        _persist()


def reset(api_key: str, model: str | None = None) -> dict[str, Any]:
    kid = key_id(api_key)
    with _LOCK:
        item = _slot(kid, key_preview(api_key))
        if model:
            item["used"].pop(_base_model(model), None)
        else:
            item["used"].clear()
        item["updated_at"] = time.time()
        _persist()
    return get(api_key)


def migrate_key(
    old_api_key: str, new_api_key: str, *, reset_used: bool = True
) -> bool:
    """将旧密钥的个性化配额配置迁移到新密钥（换新密钥时调用）。"""
    old_kid = key_id(old_api_key)
    new_kid = key_id(new_api_key)
    if not old_kid or not new_kid or old_kid == new_kid:
        return False
    with _LOCK:
        old_item = _DATA.pop(old_kid, None)
        if isinstance(old_item, dict):
            _DATA[new_kid] = {
                "default": old_item.get("default"),
                "models": dict(old_item.get("models") or {}),
                "used": {} if reset_used else dict(old_item.get("used") or {}),
                "preview": key_preview(new_api_key),
                "updated_at": time.time(),
            }
            _persist()
            return True
    return False


def delete_key(api_key: str) -> bool:
    """删除指定密钥的配额槽位。"""
    kid = key_id(api_key)
    if not kid or kid == _CONFIG_KEY:
        return False
    with _LOCK:
        removed = _DATA.pop(kid, None)
        if removed is not None:
            _persist()
            return True
    return False


def summary(api_key: str, known_models: list[str] | None = None) -> dict[str, Any]:
    """给管理界面用：每个模型一行（有效配额 + 来源 + 已用 + 剩余）。"""
    kid = key_id(api_key)
    with _LOCK:
        item = _slot(kid, key_preview(api_key))
        cfg = _config()
        item_snap = {
            "default": item.get("default"),
            "models": dict(item["models"]),
            "used": dict(item["used"]),
            "preview": item.get("preview") or "",
        }
        cfg_snap = {
            "model_defaults": dict(cfg["model_defaults"]),
            "fallback_default": int(cfg["fallback_default"]),
        }

    models: set[str] = set()
    for m in list(item_snap["models"].keys()) + list(item_snap["used"].keys()):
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

    rows = []
    for m in sorted(models):
        q, src = _resolve_effective(item_snap, m, cfg_snap)
        u = int(item_snap["used"].get(m, 0))
        rows.append(
            {
                "model": m,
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
        "fallback_default": fallback,
        "rows": rows,
        "total_used": sum(int(v) for v in item_snap["used"].values()),
    }


def list_all_keys() -> list[dict[str, Any]]:
    with _LOCK:
        cfg = _config()
        fallback = int(cfg["fallback_default"])
        out = []
        for kid, item in _DATA.items():
            if kid == _CONFIG_KEY or not isinstance(item, dict):
                continue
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
                    "updated_at": item.get("updated_at") or 0,
                }
            )
    out.sort(key=lambda x: x["updated_at"], reverse=True)
    return out
