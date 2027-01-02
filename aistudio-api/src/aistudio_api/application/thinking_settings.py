"""按模型区分的思考强度（thinking level）默认值。

Gemini 的 ``thinkingConfig.thinkingLevel`` 控制模型回答前「想多久」：

- ``off``     —— 不思考（发 thinkingBudget=0；注意部分模型仍会有少量思考）
- ``minimal`` —— 最小
- ``low``     —— 低（原始默认）
- ``medium``  —— 中
- ``high``    —— 高

**按模型配置**：每个模型可以单独指定档位，没指定的走 ``default``。
只在客户端自己没有传 ``reasoningEffort`` / ``thinkingConfig`` 时生效。

存储：``data/thinking_config.json``

```json
{
  "default": "low",
  "models": {
    "gemini-4-hydrogen": "off",
    "gemini-3.5-flash-lite": "low"
  }
}
```
"""

from __future__ import annotations

from contextvars import ContextVar, Token
import json
import threading
from pathlib import Path
from typing import Any

from aistudio_api.config import resolve_data_dir
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("thinking")

LEVELS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high")
DEFAULT_LEVEL = "low"

_lock = threading.Lock()
_cache: dict[str, Any] | None = None
_request_source_var: ContextVar[str] = ContextVar("aistudio_thinking_source", default="local")


def _normalize_source(raw: object) -> str:
    val = str(raw or "").strip().lower()
    if val in ("relay", "中转站", "gateway", "sumo-gateway"):
        return "relay"
    return "local"


def begin_request_source(source: object) -> Token[str]:
    return _request_source_var.set(_normalize_source(source))


def end_request_source(token: Token[str]) -> None:
    _request_source_var.reset(token)


def current_request_source() -> str:
    return _request_source_var.get()


def _storage_path() -> Path:
    return resolve_data_dir() / "thinking_config.json"


def _normalize_level(raw: object, fallback: str = DEFAULT_LEVEL) -> str:
    value = str(raw or "").strip().lower()
    return value if value in LEVELS else fallback


def _normalize_profile(raw: object, fallback_default: str = DEFAULT_LEVEL) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"default": fallback_default, "models": {}}
    default_level = _normalize_level(raw.get("default"), fallback_default)
    models: dict[str, str] = {}
    raw_models = raw.get("models")
    if isinstance(raw_models, dict):
        for name, lv in raw_models.items():
            key = str(name or "").strip()
            if not key:
                continue
            norm = str(lv or "").strip().lower()
            if norm in LEVELS:
                models[key] = norm
    return {"default": default_level, "models": models}


def load() -> dict[str, Any]:
    global _cache
    with _lock:
        if _cache is not None:
            return {
                "default": _cache["default"],
                "models": dict(_cache["models"]),
                "relay": {
                    "default": _cache["relay"]["default"],
                    "models": dict(_cache["relay"]["models"]),
                },
                "levels": list(LEVELS),
            }
    path = _storage_path()
    local_prof = {"default": DEFAULT_LEVEL, "models": {}}
    relay_prof: dict[str, Any] | None = None
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                local_prof = _normalize_profile(data, DEFAULT_LEVEL)
                if isinstance(data.get("relay"), dict):
                    relay_prof = _normalize_profile(data.get("relay"), local_prof["default"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取思考强度配置失败，用默认 %s: %s", DEFAULT_LEVEL, exc)
    if relay_prof is None:
        # 旧配置升级时默认继承原有配置，避免行为突变；保存后两者完全独立
        relay_prof = {
            "default": local_prof["default"],
            "models": dict(local_prof["models"]),
        }
    cfg = {
        "default": local_prof["default"],
        "models": local_prof["models"],
        "relay": relay_prof,
    }
    with _lock:
        _cache = cfg
    return {
        "default": cfg["default"],
        "models": dict(cfg["models"]),
        "relay": {
            "default": cfg["relay"]["default"],
            "models": dict(cfg["relay"]["models"]),
        },
        "levels": list(LEVELS),
    }


def save(cfg: dict[str, Any]) -> dict[str, Any]:
    global _cache
    prev = load()
    local_prof = _normalize_profile(cfg, prev["default"])
    if isinstance(cfg.get("relay"), dict):
        relay_prof = _normalize_profile(cfg.get("relay"), prev["relay"]["default"])
    else:
        relay_prof = {
            "default": prev["relay"]["default"],
            "models": dict(prev["relay"]["models"]),
        }
    payload = {
        "default": local_prof["default"],
        "models": local_prof["models"],
        "relay": relay_prof,
    }

    path = _storage_path()
    try:
        atomic_write_json(path, payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存思考强度配置失败: %s", exc)
    with _lock:
        _cache = payload
    logger.info(
        "思考强度已更新: 本地 default=%s(%d个单独), 中转站 default=%s(%d个单独)",
        local_prof["default"],
        len(local_prof["models"]),
        relay_prof["default"],
        len(relay_prof["models"]),
    )
    return {
        "default": payload["default"],
        "models": dict(payload["models"]),
        "relay": {
            "default": payload["relay"]["default"],
            "models": dict(payload["relay"]["models"]),
        },
        "levels": list(LEVELS),
    }


def _normalize_model_name(model: str | None) -> str:
    if not model:
        return ""
    name = str(model).strip()
    # 剥掉 抗截断-/续写- 等别名前缀（虽然路由层已剥过一次，这里兜底）
    try:
        from aistudio_api.application.model_alias import split_model_alias

        name = split_model_alias(name)[0]
    except Exception:  # noqa: BLE001
        pass
    if name.startswith("models/"):
        name = name[7:]
    return name.lower()


def level_for(model: str | None, *, source: str | None = None) -> str:
    """取该模型在指定来源（local=本地直连 / relay=中转站）下生效的思考强度（``off`` 表示发 budget=0）。"""
    cfg = load()
    src = _normalize_source(source) if source is not None else current_request_source()
    prof = cfg["relay"] if src == "relay" else cfg
    key = _normalize_model_name(model)
    if key:
        models = prof["models"]
        if key in models:
            return models[key]
        # 容忍 "gemini-4-hydrogen-001" 这类后缀变体
        for name, lv in models.items():
            if key.startswith(name) or name.startswith(key):
                return lv
    return prof["default"]


def default_level() -> str:
    """全局默认档位（兼容旧调用）。"""
    return load()["default"]


def invalidate() -> None:
    global _cache
    with _lock:
        _cache = None
