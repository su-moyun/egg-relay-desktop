"""OpenAI 兼容接口的模型白名单。

用户可以在后台页面上勾选「哪些模型允许出现在 ``/v1/models`` 里」，
不勾选的模型客户端就看不到（减少下拉框噪音，避免误选贵的模型）。

存储：``data/model_filter.json``

```json
{
  "mode": "versions",            // versions | explicit | all
  "versions": ["3.6", "3.8", "4"],
  "models": []
}
```

- ``versions``  —— 按版本号前缀过滤（默认）
- ``explicit``  —— 只允许 ``models`` 里列出的真实模型名
- ``all``       —— 不做过滤

环境变量 ``AISTUDIO_OPENAI_MODEL_VERSIONS`` 只在**没有存过配置**时作为初始默认；
一旦在页面上保存过，以文件为准（``all`` 或空字符串表示放开）。
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from aistudio_api.config import resolve_data_dir
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("model_filter")

DEFAULT_VERSIONS = ("3.6", "3.8", "4")
DEFAULT_WHITELIST_MODELS = (
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-helium",
)
_lock = threading.Lock()
_cache: dict[str, Any] | None = None


def _storage_path() -> Path:
    return resolve_data_dir() / "model_filter.json"


def _default_config() -> dict[str, Any]:
    raw = os.getenv("AISTUDIO_OPENAI_MODEL_VERSIONS")
    if raw is None or not raw.strip():
        return {
            "mode": "explicit",
            "versions": list(DEFAULT_VERSIONS),
            "models": list(DEFAULT_WHITELIST_MODELS),
            "sort_by": "released_desc",
            "apply_order_to_v1": False,
        }
    text = raw.strip()
    if text.lower() in {"all", "*", "any"}:
        return {
            "mode": "all",
            "versions": [],
            "models": [],
            "sort_by": "released_desc",
            "apply_order_to_v1": False,
        }
    versions = [v.strip() for v in text.split(",") if v.strip()]
    return {
        "mode": "versions",
        "versions": versions,
        "models": [],
        "sort_by": "released_desc",
        "apply_order_to_v1": False,
    }


def _normalize_sort_by(raw: object) -> str:
    val = str(raw or "").strip().lower()
    if val in {"version", "version_desc", "versions"}:
        return "version_desc"
    return "released_desc"


def load() -> dict[str, Any]:
    """读配置（带内存缓存）。"""
    global _cache
    with _lock:
        if _cache is not None:
            return dict(_cache)
    path = _storage_path()
    cfg: dict[str, Any]
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            cfg = {
                "mode": str(data.get("mode") or "versions"),
                "versions": [str(v) for v in (data.get("versions") or [])],
                "models": [str(m) for m in (data.get("models") or [])],
                "sort_by": _normalize_sort_by(data.get("sort_by")),
                "apply_order_to_v1": bool(data.get("apply_order_to_v1", False)),
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取模型过滤配置失败，用默认值: %s", exc)
            cfg = _default_config()
    else:
        cfg = _default_config()
    with _lock:
        _cache = cfg
    return dict(cfg)


def save(cfg: dict[str, Any]) -> dict[str, Any]:
    """保存配置。非法值会被规整。"""
    global _cache
    mode = str(cfg.get("mode") or "versions").lower()
    if mode not in {"versions", "explicit", "all"}:
        mode = "versions"
    normalized = {
        "mode": mode,
        "versions": sorted({str(v).strip() for v in (cfg.get("versions") or []) if str(v).strip()}),
        "models": sorted({str(m).strip() for m in (cfg.get("models") or []) if str(m).strip()}),
        "sort_by": _normalize_sort_by(cfg.get("sort_by")),
        "apply_order_to_v1": bool(cfg.get("apply_order_to_v1", False)),
    }
    path = _storage_path()
    try:
        atomic_write_json(path, normalized)
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存模型过滤配置失败: %s", exc)
    with _lock:
        _cache = normalized
    logger.info(
        "模型过滤已更新: mode=%s versions=%s explicit=%d sort=%s",
        normalized["mode"],
        normalized["versions"],
        len(normalized["models"]),
        normalized["sort_by"],
    )
    return dict(normalized)


def is_allowed(base_model: str) -> bool:
    """``base_model`` 是去掉抗截断前缀后的真实模型名（支持 `4系/5系/4.x` 整代通配）。"""
    cfg = load()
    mode = cfg["mode"]
    if mode == "all":
        return True
    name = (base_model or "").strip().removeprefix("models/").lower()
    if mode == "explicit":
        return name in {m.lower() for m in cfg["models"]}

    from aistudio_api.application import model_catalog

    custom_entry = None
    for cid, centry in model_catalog.load_custom_models().items():
        if cid.lower() == name:
            custom_entry = centry
            break
    override_series = str(custom_entry.get("series_override") or "") if custom_entry else ""
    info = model_catalog.classify_model_version(name, override_series=override_series or None)
    model_ver = str(info["version"]).lower()
    model_major = str(info["major"]).lower()
    model_series = str(info["series_key"]).lower()

    for ver in cfg["versions"]:
        v = ver.strip().lower()
        if not v:
            continue
        if v in {"其他", "other"}:
            if model_ver == "其他":
                return True
            continue
        m_series = re.fullmatch(r"(?:major:)?(\d+)(?:系|\.x)", v)
        if m_series:
            if model_major == m_series.group(1):
                return True
            continue
        if model_ver == v or model_series == v:
            return True
    return False


def invalidate() -> None:
    """清掉内存缓存（配置文件被外部修改时用）。"""
    global _cache
    with _lock:
        _cache = None
