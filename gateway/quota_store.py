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


def _config() -> dict[str, Any]:
    cfg = _DATA.get(_CONFIG_KEY)
    if not isinstance(cfg, dict):
        cfg = {"model_defaults": {}, "fallback_default": default_quota(), "updated_at": 0}
        _DATA[_CONFIG_KEY] = cfg
    cfg.setdefault("model_defaults", {})
    cfg.setdefault("fallback_default", default_quota())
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
