"""按模型缓存「最近一次成功响应」，并支持一次性「重放」。

用途（用户需求）：
    在请求明细里展开某条记录 → 把它的正文存为该模型的「下次响应」。
    之后**下一次**调用该模型时不再打 Google，直接把缓存内容发回去。

设计：
- 每个模型（按真实模型名，忽略 ``抗截断-`` 前缀）保留**最新一次成功响应**的正文。
- 手动 arm 后，下一次请求命中缓存并**自动解除**（一次性），避免客户端一直拿旧内容。
- arm 有 TTL（默认 30 分钟），过期自动失效，防止忘了关。
- 落盘到 ``data/response_cache.json``，重启不丢；arm 状态也一并保存。

环境变量：
    AISTUDIO_RESPONSE_CACHE=1        是否启用（0 关闭）
    AISTUDIO_RESPONSE_CACHE_TTL=1800 arm 有效期（秒）
    AISTUDIO_RESPONSE_CACHE_FILE=...  存储路径
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from aistudio_api.config import resolve_data_dir
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("response_cache")

SAVE_DELAY = 1.0

_lock = threading.Lock()
_write_lock = threading.Lock()
CACHE_SUFFIX = "-缓存"
# {model: {"text": str, "finish_reason": str|None, "usage": dict|None,
#          "entry_id": int|None, "saved_at": float, "armed_at": float|None}}
_cache: dict[str, dict[str, Any]] = {}
_loaded = False
_dirty = False
_save_timer: threading.Timer | None = None


def split_cache_model(model: str) -> tuple[str, bool]:
    raw = (model or "").strip()
    if raw.endswith(CACHE_SUFFIX) and len(raw) > len(CACHE_SUFFIX):
        return raw[: -len(CACHE_SUFFIX)], True
    return raw, False


def normalize_model(model: str) -> str:
    """剥除 流式扛截断- / 抗截断- / -缓存，还原基础模型名。"""
    from aistudio_api.application.model_alias import split_model_alias
    from aistudio_api.application.reply_tool import split_segmented_model

    base, _ = split_cache_model(model)
    base, _ = split_segmented_model(base)
    base, _ = split_model_alias(base)
    return base


def enabled() -> bool:
    raw = os.getenv("AISTUDIO_RESPONSE_CACHE")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def ttl_seconds() -> int:
    raw = os.getenv("AISTUDIO_RESPONSE_CACHE_TTL")
    if raw is None or not raw.strip():
        return 1800
    try:
        return max(0, int(raw.strip()))
    except ValueError:
        return 1800


def storage_path() -> Path:
    raw = (os.getenv("AISTUDIO_RESPONSE_CACHE_FILE") or "").strip()
    if raw:
        return Path(raw)
    return resolve_data_dir() / "response_cache.json"


def _snapshot_locked() -> dict[str, dict[str, Any]]:
    snap: dict[str, dict[str, Any]] = {}
    for model, item in _cache.items():
        copied = dict(item)
        if isinstance(copied.get("usage"), dict):
            copied["usage"] = dict(copied["usage"])
        snap[model] = copied
    return snap


def _cancel_timer_locked() -> None:
    global _save_timer
    if _save_timer is not None:
        _save_timer.cancel()
        _save_timer = None


def _persist(snapshot_data: dict[str, dict[str, Any]] | None = None) -> None:
    global _dirty
    if not enabled():
        return
    if snapshot_data is None:
        with _lock:
            _cancel_timer_locked()
            snapshot_data = _snapshot_locked()
            _dirty = False
    with _write_lock:
        try:
            atomic_write_json(storage_path(), snapshot_data, compact=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("保存响应缓存失败 (%s): %s", storage_path(), exc)


def _schedule_persist() -> None:
    """防抖落盘：SAVE_DELAY 秒内多次写入合并为一次，到期后在锁外写盘。"""
    global _save_timer
    if not enabled():
        return
    with _lock:
        if _save_timer is not None:
            _save_timer.cancel()
        timer = threading.Timer(SAVE_DELAY, flush)
        timer.daemon = True
        _save_timer = timer
        timer.start()


def flush() -> None:
    """取消挂起的防抖定时器，并在锁外对当前缓存快照立即落盘。"""
    global _dirty
    with _lock:
        had_timer = _save_timer is not None
        _cancel_timer_locked()
        if not enabled():
            _dirty = False
            return
        if not _loaded and not _dirty and not had_timer and not _cache:
            return
        snap = _snapshot_locked()
        _dirty = False
    _persist(snap)


atexit.register(flush)


def load() -> int:
    """启动时恢复。arm 状态保留（受 TTL 约束）。"""
    global _cache, _loaded
    with _lock:
        if _loaded:
            return len(_cache)
        _loaded = True
    if not enabled():
        return 0
    path = storage_path()
    if not path.is_file():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取响应缓存失败 (%s): %s", path, exc)
        return 0
    if isinstance(data, dict):
        with _lock:
            for model, item in data.items():
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    _cache[str(model)] = item
    logger.info("已加载响应缓存: path=%s, 模型数=%d", path, len(_cache))
    return len(_cache)


def save(
    model: str,
    text: str,
    *,
    finish_reason: str | None = None,
    usage: dict[str, Any] | None = None,
    entry_id: int | None = None,
) -> None:
    """记录某模型最近一次成功响应的正文。"""
    global _dirty
    if not enabled() or not text:
        return
    key = model or "-"
    with _lock:
        prev = _cache.get(key) or {}
        _cache[key] = {
            "text": text,
            "finish_reason": finish_reason or prev.get("finish_reason"),
            "usage": usage or prev.get("usage"),
            "entry_id": entry_id if entry_id is not None else prev.get("entry_id"),
            "saved_at": time.time(),
            # 覆盖缓存时保留已有的 arm（用户可能先 arm 再被新响应刷新）
            "armed_at": prev.get("armed_at"),
        }
        _dirty = True
    _schedule_persist()


def arm(model: str, entry_id: int | None = None) -> dict[str, Any] | None:
    """把该模型的缓存标记为「下一次请求直接返回」。

    ``entry_id`` 不为空时，用该记录对应的缓存（仅当它就是这个模型的最新一条）。
    """
    global _dirty
    key = model or "-"
    with _lock:
        item = _cache.get(key)
        if not item:
            return None
        if entry_id is not None and item.get("entry_id") not in (None, entry_id):
            # 请求的不是最新那条，拒绝（避免误用旧内容）
            return None
        item["armed_at"] = time.time()
        _dirty = True
        out = dict(item)
    flush()
    return out


def disarm(model: str) -> bool:
    global _dirty
    key = model or "-"
    with _lock:
        item = _cache.get(key)
        if not item:
            return False
        item["armed_at"] = None
        _dirty = True
    flush()
    return True


def clear(model: str | None = None) -> None:
    global _dirty
    with _lock:
        if model:
            _cache.pop(model, None)
        else:
            _cache.clear()
        _dirty = True
    flush()


def _armed(item: dict[str, Any]) -> bool:
    armed_at = item.get("armed_at")
    if not armed_at:
        return False
    ttl = ttl_seconds()
    if ttl and time.time() - float(armed_at) > ttl:
        return False
    return True


def peek(model: str) -> dict[str, Any] | None:
    """查看该模型的缓存（不消费 arm）。"""
    key = model or "-"
    with _lock:
        item = _cache.get(key)
        if not item:
            return None
        out = dict(item)
        out["armed"] = _armed(item)
        return out


def take(model: str) -> dict[str, Any] | None:
    """若已 arm 且未过期，返回缓存内容并**解除 arm**（一次性）。"""
    global _dirty
    if not enabled():
        return None
    key = model or "-"
    with _lock:
        item = _cache.get(key)
        if not item or not _armed(item):
            return None
        item["armed_at"] = None
        _dirty = True
        out = dict(item)
        out["armed"] = False
    flush()
    return out


def snapshot() -> list[dict[str, Any]]:
    """给前端用的列表：每个模型一条。"""
    with _lock:
        items = []
        for model, item in _cache.items():
            items.append(
                {
                    "model": model,
                    "chars": len(item.get("text") or ""),
                    "entry_id": item.get("entry_id"),
                    "saved_at": item.get("saved_at"),
                    "armed": _armed(item),
                    "preview": (item.get("text") or "")[:120],
                }
            )
    items.sort(key=lambda x: x.get("saved_at") or 0, reverse=True)
    return items


# ---------------------------------------------------------------- 文本提取


def _text_from_gemini_obj(obj: dict[str, Any]) -> tuple[str, str | None]:
    out: list[str] = []
    finish = None
    cands = obj.get("candidates")
    if isinstance(cands, list) and cands and isinstance(cands[0], dict):
        cand = cands[0]
        reason = cand.get("finishReason")
        if isinstance(reason, str):
            finish = reason
        content = cand.get("content")
        if isinstance(content, dict):
            for part in content.get("parts") or []:
                if not isinstance(part, dict) or part.get("thought"):
                    continue
                txt = part.get("text")
                if isinstance(txt, str):
                    out.append(txt)
    return "".join(out), finish


def _text_from_openai_obj(obj: dict[str, Any]) -> tuple[str, str | None]:
    finish = None
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices:
        return "", None
    choice = choices[0]
    if not isinstance(choice, dict):
        return "", None
    reason = choice.get("finish_reason")
    if isinstance(reason, str):
        finish = reason
    for holder in (choice.get("delta"), choice.get("message")):
        if isinstance(holder, dict):
            content = holder.get("content")
            if isinstance(content, str):
                return content, finish
    return "", finish


def build_gemini_payload(
    text: str, finish: str | None, usage: dict[str, Any] | None
) -> dict[str, Any]:
    """把缓存内容包装成标准 Gemini 响应字典。"""
    payload: dict[str, Any] = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": text}]},
                "finishReason": finish or "STOP",
                "index": 0,
            }
        ]
    }
    if usage:
        payload["usageMetadata"] = usage
    return payload


def extract_text(raw: str) -> tuple[str, str | None]:
    """从响应原文里提取「助手正文」和 finishReason。

    同时兼容：
      - 非流式 JSON（Gemini ``candidates`` / OpenAI ``choices.message``）
      - SSE 流（逐帧累加 ``parts.text`` / ``delta.content``）
    """
    if not raw:
        return "", None

    stripped = raw.strip()
    # 先按整体 JSON 试
    if stripped.startswith("{") and '"data:' not in stripped[:20]:
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                if "candidates" in obj:
                    return _text_from_gemini_obj(obj)
                if "choices" in obj:
                    return _text_from_openai_obj(obj)
        except ValueError:
            pass

    # 按 SSE 逐帧解析
    texts: list[str] = []
    finish: str | None = None
    for line in stripped.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(obj, dict) or "error" in obj:
            continue
        if "candidates" in obj:
            t, f = _text_from_gemini_obj(obj)
        elif "choices" in obj:
            t, f = _text_from_openai_obj(obj)
        else:
            continue
        if t:
            texts.append(t)
        if f:
            finish = f
    return "".join(texts), finish
