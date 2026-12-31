"""下游联网搜索（Google Search）全局开关配置。

存储：``data/search_config.json``
默认开启（``allow_web_search = True``）；关闭后自动剥离下游请求中的搜索工具声明。
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any

from aistudio_api.config import resolve_data_dir
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("search_settings")

_lock = threading.Lock()
_cache: dict[str, Any] | None = None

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


def _storage_path() -> Path:
    return resolve_data_dir() / "search_config.json"


def key_id(api_key: str) -> str:
    raw = (api_key or "").strip()
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def load() -> dict[str, Any]:
    global _cache
    with _lock:
        if _cache is not None:
            return {"allow_web_search": bool(_cache.get("allow_web_search", True)), "keys": dict(_cache.get("keys") or {})}
    path = _storage_path()
    cfg: dict[str, Any] = {"allow_web_search": True, "keys": {}}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if "allow_web_search" in data:
                    cfg["allow_web_search"] = bool(data["allow_web_search"])
                raw_keys = data.get("keys")
                if isinstance(raw_keys, dict):
                    cfg["keys"] = {str(k): bool(v) for k, v in raw_keys.items()}
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取联网搜索配置失败，用默认值: %s", exc)
    with _lock:
        _cache = cfg
    return {"allow_web_search": bool(cfg["allow_web_search"]), "keys": dict(cfg["keys"])}


def save(cfg: dict[str, Any]) -> dict[str, Any]:
    global _cache
    cur = load()
    keys = cfg.get("keys") if isinstance(cfg.get("keys"), dict) else cur["keys"]
    normalized = {
        "allow_web_search": bool(cfg.get("allow_web_search", cur["allow_web_search"])),
        "keys": {str(k): bool(v) for k, v in keys.items()},
    }
    path = _storage_path()
    try:
        atomic_write_json(path, normalized)
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存联网搜索配置失败: %s", exc)
    with _lock:
        _cache = normalized
    logger.info("联网搜索开关已更新: allow_web_search=%s", normalized["allow_web_search"])
    return {"allow_web_search": normalized["allow_web_search"], "keys": dict(normalized["keys"])}


def get_key_web_search(api_key: str) -> bool:
    kid = key_id(api_key)
    if not kid:
        return True
    keys = load().get("keys") or {}
    return bool(keys.get(kid, True))


def set_key_web_search(api_key: str, allowed: bool | None = None) -> bool:
    kid = key_id(api_key)
    if not kid:
        return True
    cur = load()
    keys = dict(cur.get("keys") or {})
    next_val = (not bool(keys.get(kid, True))) if allowed is None else bool(allowed)
    keys[kid] = next_val
    save({"allow_web_search": cur["allow_web_search"], "keys": keys})
    return next_val


def is_web_search_allowed(api_key: str | None = None) -> bool:
    cfg = load()
    if not bool(cfg.get("allow_web_search", True)):
        return False
    if api_key:
        kid = key_id(api_key)
        if kid:
            return bool((cfg.get("keys") or {}).get(kid, True))
    return True


def strip_search_tools_openai(
    body: dict[str, Any], *, api_key: str | None = None
) -> dict[str, Any]:
    """当关闭联网搜索时，剥离 OpenAI 请求体中的联网搜索工具声明。"""
    if is_web_search_allowed(api_key):
        return body
    out = dict(body)
    out.pop("web_search_options", None)
    tools = out.get("tools")
    if isinstance(tools, list):
        kept = []
        for tool in tools:
            if not isinstance(tool, dict):
                kept.append(tool)
                continue
            t_type = str(tool.get("type") or "").strip().lower()
            if t_type in _SEARCH_TOOL_TYPES:
                continue
            cleaned = {k: v for k, v in tool.items() if k not in _SEARCH_NATIVE_KEYS}
            if not cleaned:
                continue
            kept.append(cleaned)
        if kept:
            out["tools"] = kept
        else:
            out.pop("tools", None)
    return out


def strip_search_tools_gemini(
    payload: dict[str, Any], *, api_key: str | None = None
) -> dict[str, Any]:
    """当关闭联网搜索时，剥离 Gemini 原生请求体中的 googleSearch 工具声明。"""
    if is_web_search_allowed(api_key):
        return payload
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return payload
    out = dict(payload)
    kept = []
    for tool in tools:
        if not isinstance(tool, dict):
            kept.append(tool)
            continue
        cleaned = {k: v for k, v in tool.items() if k not in _SEARCH_NATIVE_KEYS}
        if cleaned:
            kept.append(cleaned)
    if kept:
        out["tools"] = kept
    else:
        out.pop("tools", None)
    return out
