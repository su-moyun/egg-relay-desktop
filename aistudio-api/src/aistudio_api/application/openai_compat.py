"""OpenAI 兼容层：/v1/chat/completions 与 /v1/models。

本项目原生只有 Gemini 协议（`/v1beta/...`），SillyTavern / Cherry Studio / NextChat 这类
客户端若选 "OpenAI" 提供方就打不进来。本模块做双向翻译：

    OpenAI 请求  →  Gemini 请求（复用现有 service / 抗截断 / 强制工具 / 账号轮换）
    Gemini 响应  →  OpenAI 响应（含 SSE 流）

关键约束（Gemini 侧真实要求，实测 400 报错得出）：
回放工具调用历史时，`functionCall` part 必须带 `thoughtSignature`，否则上游报
"Function call is missing a thought_signature in functionCall parts"。
OpenAI 协议里没有这个字段，所以本模块采用两层缓解：
1. 用 tool_call_id 做键将 name + signature 持久化到 `data/tool_signatures.json`（重启不丢），
   同时兼容客户端透传的 `extra_content.google.thought_signature` / `thoughtSignature`；
2. 跨端、历史导入或缓存淘汰仍缺少签名时，为该轮首个 `functionCall` 注入 Gemini 官方
   兼容占位签名 `skip_thought_signature_validator`（实测 AI Studio RPC 接受并返回 200）。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncGenerator, Iterable
from pathlib import Path
from typing import Any

from aistudio_api.config import DEFAULT_TEXT_MODEL, resolve_data_dir
from aistudio_api.infrastructure.gateway.grounding import (
    build_openai_annotations,
    merge_grounding_metadata,
)
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("openai_compat")

_FINISH_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "LENGTH": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "MALFORMED_FUNCTION_CALL": "tool_calls",
    "OTHER": "stop",
}

# OpenAI 生态里「内置工具」的 type 名 → Gemini 原生 tool 结构
_BUILTIN_TOOL_TYPES: dict[str, dict[str, Any]] = {
    "google_search": {"googleSearch": {}},
    "google_search_retrieval": {"googleSearch": {}},
    "web_search": {"googleSearch": {}},
    "google_search_and_image_search": {"googleSearch": {"searchTypes": {"webSearch": {}, "imageSearch": {}}}},
    "image_search": {"googleSearch": {"searchTypes": {"imageSearch": {}}}},
    "web_search_preview": {"googleSearch": {}},
    "web_search_preview_2025_03_11": {"googleSearch": {}},
    "web_search_20250305": {"googleSearch": {}},
    "google_maps": {"googleMaps": {}},
    "url_context": {"urlContext": {}},
    "code_execution": {"codeExecution": {}},
}

_DEFAULT_FALLBACK_SIGNATURE = "skip_thought_signature_validator"
_SAVE_DEBOUNCE_SEC = 1.0

# tool_call_id -> {"name": str, "signature": str | None}
_CACHE_LOCK = threading.Lock()
_TOOL_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
_TOOL_CACHE_LIMIT = 4096
_CACHE_LOADED = False
_CACHE_DIRTY = False
_SAVE_TIMER: threading.Timer | None = None


def tool_cache_storage_path() -> Path:
    """工具签名缓存文件路径（支持 AISTUDIO_TOOL_SIGNATURES_FILE 覆盖）。"""
    raw = (os.getenv("AISTUDIO_TOOL_SIGNATURES_FILE") or "").strip()
    if raw:
        return Path(raw)
    return resolve_data_dir() / "tool_signatures.json"


def _persist_tool_cache_enabled() -> bool:
    raw = os.getenv("AISTUDIO_TOOL_SIGNATURES_PERSIST")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _fallback_thought_signature() -> str | None:
    """历史 tool_calls 缺签名时的兜底签名（设为 0/off/none 可禁用）。"""
    raw = os.getenv("AISTUDIO_THOUGHT_SIGNATURE_FALLBACK")
    if raw is None or not raw.strip():
        return _DEFAULT_FALLBACK_SIGNATURE
    val = raw.strip()
    if val.lower() in {"0", "false", "no", "off", "none"}:
        return None
    return val


def _cancel_save_timer_locked() -> None:
    global _SAVE_TIMER
    if _SAVE_TIMER is not None:
        _SAVE_TIMER.cancel()
        _SAVE_TIMER = None


def _schedule_save_locked() -> None:
    global _SAVE_TIMER
    if not _persist_tool_cache_enabled():
        return
    if _SAVE_TIMER is not None:
        return
    timer = threading.Timer(_SAVE_DEBOUNCE_SEC, save_tool_cache)
    timer.daemon = True
    _SAVE_TIMER = timer
    timer.start()


def _write_cache_snapshot(items: list[tuple[str, dict[str, Any]]]) -> None:
    if not _persist_tool_cache_enabled():
        return
    payload = {
        "entries": [
            {
                "id": call_id,
                "name": str(entry.get("name") or ""),
                "signature": entry.get("signature"),
            }
            for call_id, entry in items
        ]
    }
    path = tool_cache_storage_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, payload, compact=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存工具签名缓存失败 (%s): %s", path, exc)


def save_tool_cache(*, force: bool = False) -> None:
    """将工具调用签名缓存原子落盘。"""
    global _CACHE_DIRTY
    with _CACHE_LOCK:
        _cancel_save_timer_locked()
        if not force and not _CACHE_DIRTY:
            return
        items = list(_TOOL_CACHE.items())
        _CACHE_DIRTY = False
    _write_cache_snapshot(items)


def load_tool_cache(*, force: bool = False) -> int:
    """从磁盘加载工具签名缓存（按从旧到新顺序恢复 LRU）。"""
    global _CACHE_LOADED, _CACHE_DIRTY
    with _CACHE_LOCK:
        if _CACHE_LOADED and not force:
            return len(_TOOL_CACHE)
        _cancel_save_timer_locked()
        _TOOL_CACHE.clear()
        _CACHE_LOADED = True
        _CACHE_DIRTY = False

    if not _persist_tool_cache_enabled():
        return 0
    path = tool_cache_storage_path()
    if not path.is_file():
        return 0
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取工具签名缓存失败 (%s): %s", path, exc)
        return 0

    raw_entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
        for item in raw["entries"]:
            if not isinstance(item, dict):
                continue
            call_id = str(item.get("id") or "").strip()
            if not call_id:
                continue
            sig = item.get("signature")
            sig_val = str(sig).strip() if isinstance(sig, str) and sig.strip() else None
            raw_entries.append(
                (call_id, {"name": str(item.get("name") or ""), "signature": sig_val})
            )
    elif isinstance(raw, dict):
        for call_id, item in raw.items():
            if not isinstance(item, dict):
                continue
            cid = str(call_id or "").strip()
            if not cid:
                continue
            sig = item.get("signature")
            sig_val = str(sig).strip() if isinstance(sig, str) and sig.strip() else None
            raw_entries.append(
                (cid, {"name": str(item.get("name") or ""), "signature": sig_val})
            )

    with _CACHE_LOCK:
        for cid, entry in raw_entries[-_TOOL_CACHE_LIMIT:]:
            _TOOL_CACHE[cid] = entry
        count = len(_TOOL_CACHE)
    logger.info("已加载工具签名缓存: path=%s, 条数=%d", path, count)
    return count


def reset_tool_cache(*, clear_disk: bool = False) -> None:
    """重置工具签名缓存（主要用于单元测试隔离）。"""
    global _CACHE_LOADED, _CACHE_DIRTY
    with _CACHE_LOCK:
        _cancel_save_timer_locked()
        _TOOL_CACHE.clear()
        _CACHE_LOADED = True
        _CACHE_DIRTY = False
    if clear_disk:
        path = tool_cache_storage_path()
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass


def _ensure_cache_loaded() -> None:
    with _CACHE_LOCK:
        if _CACHE_LOADED:
            return
    load_tool_cache()


def _remember_tool(call_id: str, name: str, signature: str | None) -> None:
    global _CACHE_DIRTY
    cid = str(call_id or "").strip()
    if not cid:
        return
    _ensure_cache_loaded()
    norm_sig = str(signature).strip() if isinstance(signature, str) and signature.strip() else None
    norm_name = str(name or "")
    with _CACHE_LOCK:
        prev = _TOOL_CACHE.get(cid)
        # 流式补录或部分重复分片不得用 None 覆盖已捕获的真实签名
        effective_sig = norm_sig if norm_sig is not None else (prev or {}).get("signature")
        effective_name = norm_name or str((prev or {}).get("name") or "")
        new_entry = {"name": effective_name, "signature": effective_sig}
        changed = prev != new_entry
        _TOOL_CACHE[cid] = new_entry
        _TOOL_CACHE.move_to_end(cid)
        while len(_TOOL_CACHE) > _TOOL_CACHE_LIMIT:
            _TOOL_CACHE.popitem(last=False)
            changed = True
        if changed:
            _CACHE_DIRTY = True
            _schedule_save_locked()


def _recall_tool(call_id: str) -> dict[str, Any] | None:
    cid = str(call_id or "").strip()
    if not cid:
        return None
    _ensure_cache_loaded()
    with _CACHE_LOCK:
        item = _TOOL_CACHE.get(cid)
        if item is not None:
            _TOOL_CACHE.move_to_end(cid)
            return dict(item)
        return None


# ------------------------------------------------------------ 请求：OpenAI → Gemini


def _content_to_parts(content: object) -> list[dict[str, Any]]:
    """OpenAI message.content（字符串或分段数组）→ Gemini parts。"""
    if isinstance(content, str):
        return [{"text": content}] if content.strip() else []
    if not isinstance(content, list):
        return []
    parts: list[dict[str, Any]] = []
    for item in content:
        if isinstance(item, str):
            if item.strip():
                parts.append({"text": item})
            continue
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind in {"text", "input_text"} and isinstance(item.get("text"), str):
            if item["text"].strip():
                parts.append({"text": item["text"]})
        elif kind in {"image_url", "input_image"}:
            image = item.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if not isinstance(url, str):
                continue
            if url.startswith("data:"):
                header, _, payload = url.partition(",")
                mime = header[5:].split(";")[0] or "image/png"
                if payload:
                    parts.append(
                        {"inlineData": {"mimeType": mime, "data": payload}}
                    )
            else:
                raise ValueError(
                    f"暂不支持非 data URL 的远程图片输入，请转为 base64 data URL: {url[:64]}"
                )
    return parts


def _merge_content(contents: list[dict[str, Any]], role: str, parts: list[dict[str, Any]]) -> None:
    """相邻同角色合并：Gemini 要求 user/model 交替，客户端常连发多条同角色消息。"""
    if not parts:
        return
    if contents and contents[-1].get("role") == role:
        contents[-1]["parts"].extend(parts)
        return
    contents.append({"role": role, "parts": parts})


def _tool_response_obj(content: object) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        text = content.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
                return {"result": parsed}
            except ValueError:
                pass
        return {"result": content}
    return {"result": ""}


def _parse_tool_args(raw_args: object) -> dict[str, Any]:
    """把 OpenAI 工具参数字符串或字典安全解析为 Gemini args 对象。"""
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        if not raw_args.strip():
            return {}
        try:
            parsed = json.loads(raw_args)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError:
            return {"raw": raw_args}
    return {}


def _extract_call_signature(
    call: dict[str, Any], message: dict[str, Any] | None = None
) -> str | None:
    """从客户端透传的 OpenAI tool_call / extra_content 中提取真实 thoughtSignature。"""
    candidates: list[object] = [
        call.get("thoughtSignature"),
        call.get("thought_signature"),
    ]
    extra = call.get("extra_content")
    if isinstance(extra, dict):
        google_extra = extra.get("google")
        if isinstance(google_extra, dict):
            candidates.extend(
                [
                    google_extra.get("thought_signature"),
                    google_extra.get("thoughtSignature"),
                ]
            )
    if message is not None:
        candidates.extend(
            [
                message.get("thoughtSignature"),
                message.get("thought_signature"),
            ]
        )
    for val in candidates:
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _turn_has_signed_function_call(
    contents: list[dict[str, Any]], pending_parts: list[dict[str, Any]]
) -> bool:
    """判断当前将被合并的 model 轮次里是否已有带签名的 functionCall。"""
    existing = (
        contents[-1].get("parts", [])
        if contents and contents[-1].get("role") == "model"
        else []
    )
    for part in (*existing, *pending_parts):
        if isinstance(part, dict) and "functionCall" in part and part.get("thoughtSignature"):
            return True
    return False


def _build_gemini_fc_part(
    *,
    name: str,
    raw_args: object,
    call_id: str,
    explicit_sig: str | None,
    turn_has_signed_fc: bool,
) -> tuple[dict[str, Any], bool]:
    """构造 Gemini functionCall part，按 透传 > 磁盘缓存 > 官方占位 补齐签名。"""
    part: dict[str, Any] = {
        "functionCall": {"name": name, "args": _parse_tool_args(raw_args)}
    }
    signature = explicit_sig
    if not signature and call_id:
        cached = _recall_tool(call_id)
        raw_cached = (cached or {}).get("signature")
        if isinstance(raw_cached, str) and raw_cached.strip():
            signature = raw_cached.strip()
    if not signature and not turn_has_signed_fc:
        signature = _fallback_thought_signature()
        if signature:
            logger.debug(
                "历史工具调用缺少 thoughtSignature，使用兜底标记: name=%s, id=%s",
                name,
                call_id or "-",
            )
    if signature:
        part["thoughtSignature"] = signature
        turn_has_signed_fc = True
    return part, turn_has_signed_fc


_THINKING_LEVEL_MAP: dict[str, str] = {
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
}
_THINKING_DISABLE_VALUES = frozenset({"none", "off", "disable", "disabled"})


def _first_bool(sources: tuple[object, ...], keys: tuple[str, ...]) -> bool | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            if isinstance(value, bool):
                return value
    return None


def _first_str(sources: tuple[object, ...], keys: tuple[str, ...]) -> str | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


def _first_int(sources: tuple[object, ...], keys: tuple[str, ...]) -> int | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _map_thinking_level(raw: str | None) -> str | None:
    if not raw:
        return None
    return _THINKING_LEVEL_MAP.get(raw.strip().lower())


def _extract_openai_thinking_config(
    body: dict[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    """从 OpenAI 兼容请求中提取思考配置，返回 (Gemini thinkingConfig, 是否隐藏思考)。"""
    raw_extra = body.get("extra_body")
    extra: dict[str, Any] = raw_extra if isinstance(raw_extra, dict) else {}
    raw_google = extra.get("google")
    google: dict[str, Any] = raw_google if isinstance(raw_google, dict) else {}
    raw_google_tc = google.get("thinking_config") or google.get("thinkingConfig")
    google_tc: dict[str, Any] = (
        raw_google_tc if isinstance(raw_google_tc, dict) else {}
    )

    raw_thinking_obj = body.get("thinking")
    if not isinstance(raw_thinking_obj, dict):
        raw_thinking_obj = extra.get("thinking")
    thinking_obj: dict[str, Any] = (
        raw_thinking_obj if isinstance(raw_thinking_obj, dict) else {}
    )

    raw_type = str(thinking_obj.get("type") or "").strip().lower() if thinking_obj else ""

    sources: tuple[object, ...] = (thinking_obj, body, extra, google_tc)
    raw_include = _first_bool(
        sources, ("include_thoughts", "includeThoughts")
    )
    raw_level = _first_str(sources, ("thinking_level", "thinkingLevel"))
    raw_budget = _first_int(
        sources,
        ("thinking_budget", "thinkingBudget", "budget_tokens", "budgetTokens"),
    )

    raw_effort: str | None = None
    for value in (
        body.get("reasoning_effort"),
        extra.get("reasoning_effort"),
        body.get("reasoning", {}).get("effort")
        if isinstance(body.get("reasoning"), dict)
        else None,
        extra.get("reasoning", {}).get("effort")
        if isinstance(extra.get("reasoning"), dict)
        else None,
        thinking_obj.get("reasoning_effort"),
        thinking_obj.get("effort"),
    ):
        if isinstance(value, str) and value.strip():
            raw_effort = value.strip()
            break

    def _explicit_disable() -> tuple[dict[str, Any] | None, bool]:
        effective_include = raw_include if isinstance(raw_include, bool) else False
        return (
            {"includeThoughts": effective_include, "thinkingBudget": 0},
            not effective_include,
        )

    if (
        raw_type == "disabled"
        or (raw_effort is not None and raw_effort.lower() in _THINKING_DISABLE_VALUES)
        or (raw_level is not None and raw_level.lower() in _THINKING_DISABLE_VALUES)
        or (raw_budget == 0 and raw_type != "adaptive")
    ):
        return _explicit_disable()

    if raw_type == "enabled":
        raw_tokens = thinking_obj.get("budget_tokens")
        if raw_tokens is None:
            raw_tokens = thinking_obj.get("budgetTokens")
        tokens = (
            raw_tokens
            if isinstance(raw_tokens, int) and not isinstance(raw_tokens, bool)
            else None
        )
        if tokens == 0:
            return _explicit_disable()
        if tokens is not None:
            effective_include = (
                raw_include if isinstance(raw_include, bool) else True
            )
            return (
                {
                    "includeThoughts": effective_include,
                    "thinkingBudget": int(tokens),
                },
                not effective_include,
            )
        mapped = _map_thinking_level(raw_level) or _map_thinking_level(raw_effort)
        if mapped is None:
            mapped = "high"
        effective_include = raw_include if isinstance(raw_include, bool) else True
        return (
            {"includeThoughts": effective_include, "thinkingLevel": mapped},
            not effective_include,
        )

    if raw_type == "adaptive":
        mapped = _map_thinking_level(raw_effort) or "high"
        effective_include = raw_include if isinstance(raw_include, bool) else True
        return (
            {"includeThoughts": effective_include, "thinkingLevel": mapped},
            not effective_include,
        )

    if raw_level is not None:
        mapped = _map_thinking_level(raw_level)
        if mapped is not None:
            cfg: dict[str, Any] = {"thinkingLevel": mapped}
            if isinstance(raw_include, bool):
                cfg["includeThoughts"] = raw_include
            return cfg, raw_include is False

    if raw_budget is not None and raw_budget != 0:
        cfg = {"thinkingBudget": int(raw_budget)}
        if isinstance(raw_include, bool):
            cfg["includeThoughts"] = raw_include
        return cfg, raw_include is False

    if raw_effort is not None:
        mapped = _map_thinking_level(raw_effort)
        if mapped is not None:
            cfg = {"thinkingLevel": mapped}
            if isinstance(raw_include, bool):
                cfg["includeThoughts"] = raw_include
            return cfg, raw_include is False

    if raw_include is False:
        return {"includeThoughts": False}, True

    return None, False


def openai_to_gemini_request(
    body: dict[str, Any],
    *,
    api_key: str | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """把 OpenAI Chat Completions 请求转成 Gemini 请求字典。"""
    model = str(body.get("model") or DEFAULT_TEXT_MODEL).removeprefix("models/")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages 不能为空")

    system_chunks: list[str] = []
    contents: list[dict[str, Any]] = []

    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        if role in {"system", "developer"}:
            text = message.get("content")
            if isinstance(text, str) and text.strip():
                system_chunks.append(text)
            elif isinstance(text, list):
                system_chunks.extend(
                    part["text"]
                    for part in _content_to_parts(text)
                    if isinstance(part.get("text"), str)
                )
            continue

        if role == "assistant":
            parts: list[dict[str, Any]] = _content_to_parts(message.get("content"))
            turn_has_fc_sig = _turn_has_signed_function_call(contents, parts)
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                for call in tool_calls:
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function")
                    if not isinstance(fn, dict):
                        continue
                    part, turn_has_fc_sig = _build_gemini_fc_part(
                        name=str(fn.get("name") or ""),
                        raw_args=fn.get("arguments"),
                        call_id=str(call.get("id") or ""),
                        explicit_sig=_extract_call_signature(call),
                        turn_has_signed_fc=turn_has_fc_sig,
                    )
                    parts.append(part)
            elif isinstance(message.get("function_call"), dict):
                fn = message["function_call"]
                part, turn_has_fc_sig = _build_gemini_fc_part(
                    name=str(fn.get("name") or ""),
                    raw_args=fn.get("arguments"),
                    call_id=str(fn.get("id") or message.get("id") or ""),
                    explicit_sig=_extract_call_signature(fn, message),
                    turn_has_signed_fc=turn_has_fc_sig,
                )
                parts.append(part)
            _merge_content(contents, "model", parts)
            continue

        if role in {"tool", "function"}:
            name = str(message.get("name") or "")
            call_id = str(message.get("tool_call_id") or "")
            cached = _recall_tool(call_id)
            if not name and cached:
                name = str(cached.get("name") or "")
            if not name:
                name = "unknown_tool"
            response_obj = _tool_response_obj(message.get("content"))
            _merge_content(
                contents,
                "user",
                [{"functionResponse": {"name": name, "response": response_obj}}],
            )
            continue

        _merge_content(contents, "user", _content_to_parts(message.get("content")))

    if not contents:
        raise ValueError("messages 转换后没有可用的对话内容")

    gemini: dict[str, Any] = {"contents": contents}
    if system_chunks:
        gemini["systemInstruction"] = {
            "role": "system",
            "parts": [{"text": "\n\n".join(system_chunks)}],
        }

    gen_config: dict[str, Any] = {}
    for src, dst in (
        ("temperature", "temperature"),
        ("top_p", "topP"),
        ("top_k", "topK"),
        ("seed", "seed"),
    ):
        value = body.get(src)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            gen_config[dst] = value
    max_tokens = body.get("max_completion_tokens") or body.get("max_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        gen_config["maxOutputTokens"] = max_tokens
    stop = body.get("stop")
    if isinstance(stop, str) and stop:
        gen_config["stopSequences"] = [stop]
    elif isinstance(stop, list) and stop:
        gen_config["stopSequences"] = [str(s) for s in stop if str(s)]

    thinking_config, suppress_reasoning = _extract_openai_thinking_config(body)
    if thinking_config is not None:
        gen_config["thinkingConfig"] = thinking_config

    response_format = body.get("response_format")
    if isinstance(response_format, dict) and response_format.get("type") in {
        "json_object",
        "json_schema",
    }:
        gen_config["responseMimeType"] = "application/json"
        schema = response_format.get("json_schema")
        if isinstance(schema, dict) and isinstance(schema.get("schema"), dict):
            gen_config["responseSchema"] = schema["schema"]

    if gen_config:
        gemini["generationConfig"] = gen_config

    from aistudio_api.application import search_settings

    body = search_settings.strip_search_tools_openai(body, api_key=api_key)
    has_web_search_options = isinstance(body.get("web_search_options"), dict)
    tools = body.get("tools")
    declared: list[str] = []
    declarations: list[dict[str, Any]] = []
    builtin_tools: list[dict[str, Any]] = []
    if isinstance(tools, list):
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            # OpenAI 生态里内置工具用 type 标识（有些网关这么写）；
            # 之前只认 type=="function"，导致 {"type":"google_search"} 被整条丢弃，
            # 客户端以为开了搜索，上游根本没收到 tools。
            _t = tool.get("type")
            if isinstance(_t, str) and _t.lower() in _BUILTIN_TOOL_TYPES:
                mapped_builtin = _BUILTIN_TOOL_TYPES[_t.lower()]
                if mapped_builtin not in builtin_tools:
                    builtin_tools.append(mapped_builtin)
                continue
            # 也容忍直接把 Gemini 原生结构塞进 OpenAI 请求（有些客户端这么干）
            if any(
                k in tool
                for k in (
                    "googleSearch",
                    "google_search",
                    "googleSearchRetrieval",
                    "urlContext",
                    "codeExecution",
                    "googleMaps",
                )
            ):
                _native = {
                    k: tool[k]
                    for k in (
                        "googleSearch",
                        "googleSearchRetrieval",
                        "urlContext",
                        "codeExecution",
                        "googleMaps",
                    )
                    if k in tool
                }
                if "google_search" in tool:
                    _native["googleSearch"] = tool["google_search"]
                if "googleSearchRetrieval" in _native:
                    _native["googleSearch"] = _native.pop("googleSearchRetrieval")
                if _native:
                    if _native not in builtin_tools:
                        builtin_tools.append(_native)
                    continue
            fn = tool.get("function") if tool.get("type") == "function" else tool
            if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
                continue
            decl: dict[str, Any] = {"name": fn["name"]}
            if isinstance(fn.get("description"), str):
                decl["description"] = fn["description"]
            params = fn.get("parameters")
            if isinstance(params, dict) and params:
                decl["parameters"] = params
            declarations.append(decl)
            declared.append(fn["name"])
    if has_web_search_options and not any(
        "googleSearch" in item for item in builtin_tools
    ):
        builtin_tools.append({"googleSearch": {}})

    merged_tools: list[dict[str, Any]] = []
    if declarations:
        merged_tools.append({"functionDeclarations": declarations})
    merged_tools.extend(builtin_tools)
    if merged_tools:
        gemini["tools"] = merged_tools
        tool_cfg: dict[str, Any] = {}
        choice = body.get("tool_choice")
        if declarations or choice is not None:
            if choice == "none":
                tool_cfg["functionCallingConfig"] = {"mode": "NONE"}
            elif choice == "required":
                tool_cfg["functionCallingConfig"] = {"mode": "ANY"}
            elif isinstance(choice, dict):
                fn = choice.get("function") if "function" in choice else choice
                name = fn.get("name") if isinstance(fn, dict) else None
                if isinstance(name, str) and name:
                    tool_cfg["functionCallingConfig"] = {
                        "mode": "ANY",
                        "allowedFunctionNames": [name],
                    }
                else:
                    tool_cfg["functionCallingConfig"] = {"mode": "ANY"}
            else:
                tool_cfg["functionCallingConfig"] = {"mode": "AUTO"}
        if declarations and builtin_tools:
            tool_cfg["includeServerSideToolInvocations"] = True
        if tool_cfg:
            gemini["toolConfig"] = tool_cfg

    meta = {
        "declared_tools": declared,
        "model": model,
        "suppress_reasoning": suppress_reasoning,
    }
    return model, gemini, meta


# ------------------------------------------------------------ 响应：Gemini → OpenAI


def _gemini_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return []
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        return []
    content = candidate.get("content")
    if not isinstance(content, dict):
        return []
    parts = content.get("parts")
    return [p for p in parts if isinstance(p, dict)] if isinstance(parts, list) else []


def _split_parts_with_signatures(
    payload: dict[str, Any],
) -> tuple[str, str, list[dict[str, Any]], list[tuple[str, str, str | None]], str | None]:
    """返回 (正文, 思考正文, tool_calls, [(call_id, name, sig)], 末尾独立 thoughtSignature)。"""
    text_out: list[str] = []
    think_out: list[str] = []
    calls: list[dict[str, Any]] = []
    call_sigs: list[tuple[str, str, str | None]] = []
    pending_standalone_sig: str | None = None

    for part in _gemini_parts(payload):
        text = part.get("text")
        if isinstance(text, str) and text:
            (think_out if part.get("thought") else text_out).append(text)
            pending_standalone_sig = None

        fc = part.get("functionCall")
        raw_sig = part.get("thoughtSignature")
        part_sig = str(raw_sig).strip() if isinstance(raw_sig, str) and raw_sig.strip() else None

        if isinstance(fc, dict):
            name = str(fc.get("name") or "")
            args = fc.get("args")
            call_id = str(fc.get("id") or fc.get("call_id") or "")
            if not call_id:
                call_id = "call_" + uuid.uuid4().hex[:24]
            arguments = (
                json.dumps(args, ensure_ascii=False)
                if isinstance(args, (dict, list))
                else str(args or "{}")
            )
            calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }
            )
            effective_sig = part_sig or pending_standalone_sig
            if not part_sig and pending_standalone_sig:
                pending_standalone_sig = None
            _remember_tool(call_id, name, effective_sig)
            call_sigs.append((call_id, name, effective_sig))
        elif part_sig and not (isinstance(text, str) and text):
            # 独立 thoughtSignature part 可能位于同包 functionCall 前或后
            attached = False
            for idx, (cid, cname, csig) in enumerate(call_sigs):
                if csig is None:
                    _remember_tool(cid, cname, part_sig)
                    call_sigs[idx] = (cid, cname, part_sig)
                    attached = True
                    break
            if not attached:
                pending_standalone_sig = part_sig

    return "".join(text_out), "".join(think_out), calls, call_sigs, pending_standalone_sig


def _split_parts(
    payload: dict[str, Any],
) -> tuple[str, str, list[dict[str, Any]]]:
    """返回 (正文, 思考正文, tool_calls[OpenAI 格式])。"""
    text, reasoning, calls, _call_sigs, _trailing_sig = _split_parts_with_signatures(payload)
    return text, reasoning, calls


def _usage_openai(payload: dict[str, Any]) -> dict[str, Any]:
    usage = payload.get("usageMetadata")
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt = int(usage.get("promptTokenCount") or 0)
    candidates = int(usage.get("candidatesTokenCount") or 0)
    thoughts = int(usage.get("thoughtsTokenCount") or 0)
    completion = candidates + thoughts
    # 上游 totalTokenCount 不含思考 token，直接用会出现 total < completion，
    # 客户端算账会错，这里按 OpenAI 语义重算。
    result: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if thoughts > 0:
        result["completion_tokens_details"] = {"reasoning_tokens": thoughts}
    return result


def _thinking_as_content() -> bool:
    """上游只给思考时，是否把它当正文兜底返回（默认开）。"""
    raw = os.getenv("AISTUDIO_THINKING_AS_CONTENT")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}

def _block_reason(payload: dict[str, Any]) -> str | None:
    """提示词被拦截时 Gemini 不回 candidates，只给 promptFeedback。"""
    feedback = payload.get("promptFeedback")
    if isinstance(feedback, dict):
        reason = feedback.get("blockReason")
        if isinstance(reason, str) and reason:
            return reason
    return None


def gemini_to_openai(
    payload: dict[str, Any],
    model: str,
    *,
    suppress_reasoning: bool = False,
) -> dict[str, Any]:
    text, reasoning, calls = _split_parts(payload)
    if suppress_reasoning:
        reasoning = ""
    candidates = payload.get("candidates") or [{}]
    finish_raw = candidates[0].get("finishReason") if candidates else None
    finish = "tool_calls" if calls else _FINISH_MAP.get(str(finish_raw or "STOP"), "stop")
    if _block_reason(payload):
        finish = "content_filter"

    # 兜底：上游只产出了思考、没有可见正文时，把思考当正文返回。
    # 否则客户端会收到 content="" 的空回复（SillyTavern 表现为「收不到回复」）。
    if not text and reasoning and _thinking_as_content():
        logger.info(
            "上游只返回思考内容，已作为正文兜底: model=%s, %d 字",
            model,
            len(reasoning),
        )
        text = reasoning
        reasoning = ""

    message: dict[str, Any] = {"role": "assistant", "content": text or ""}
    if reasoning:
        message["reasoning_content"] = reasoning
    if calls:
        message["tool_calls"] = calls
        message["content"] = text or ""
    candidate0 = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
    grounding = candidate0.get("groundingMetadata")
    annotations = build_openai_annotations(
        grounding if isinstance(grounding, dict) else None,
        _gemini_parts(payload),
    )
    if annotations:
        message["annotations"] = annotations
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:24],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": f"models/{model}" if not model.startswith("models/") else model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish,
                "logprobs": None,
            }
        ],
        "usage": _usage_openai(payload),
    }


def _chunk(
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-stream",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {"index": 0, "delta": delta, "finish_reason": finish_reason, "logprobs": None}
        ],
    }


def sse(data: object) -> str:
    return "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"


def _parse_gemini_sse(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    if not text.startswith("data:"):
        return None
    body = text[5:].strip()
    if not body or body == "[DONE]":
        return None
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def openai_stream(
    gemini_sse: Iterable[str] | AsyncGenerator[str, None],
    model: str,
    *,
    suppress_reasoning: bool = False,
) -> AsyncGenerator[str, None]:
    """把 Gemini SSE 文本流转成 OpenAI chat.completion.chunk 流。

    关键：上游错误（Gemini 以 `data: {"error": ...}` 形式下发）必须转成 OpenAI
    的 error 帧，否则客户端只会收到一个空 delta + finish=stop，表现为「空回」。
    """
    finish_reason: str | None = None
    tool_buffer: list[dict[str, Any]] = []
    unsigned_tools: list[tuple[str, str]] = []
    pending_stream_sig: str | None = None
    reasoning_buf: list[str] = []
    visible_text_buf: list[str] = []
    merged_grounding: dict[str, object] | None = None
    emitted_finish = False
    usage_sent = False
    saw_error = False
    produced = False

    async def iterate() -> AsyncGenerator[dict[str, Any], None]:
        nonlocal finish_reason, saw_error
        if hasattr(gemini_sse, "__aiter__"):
            async for item in gemini_sse:  # type: ignore[union-attr]
                payload = _parse_gemini_sse(_as_text(item))
                if payload is not None:
                    yield payload
        else:
            for item in gemini_sse:  # type: ignore[union-attr]
                payload = _parse_gemini_sse(_as_text(item))
                if payload is not None:
                    yield payload

    async for payload in iterate():
        error = payload.get("error")
        if isinstance(error, dict) or error:
            message = (
                str(error.get("message"))
                if isinstance(error, dict) and error.get("message")
                else str(error)
            )
            code = error.get("code") if isinstance(error, dict) else None
            logger.warning("OpenAI 流式收到上游错误: %s", message)
            yield sse(
                {
                    "error": {
                        "message": message,
                        "type": "upstream_error",
                        "code": code,
                    }
                }
            )
            saw_error = True
            break

        text, reasoning, calls, call_sigs, trailing_sig = _split_parts_with_signatures(payload)
        if reasoning:
            pending_stream_sig = None
            if not suppress_reasoning:
                reasoning_buf.append(reasoning)
                yield sse(_chunk(model, {"reasoning_content": reasoning}))
        if text:
            produced = True
            visible_text_buf.append(text)
            pending_stream_sig = None
            yield sse(_chunk(model, {"content": text}))
        payload_candidates = payload.get("candidates") or []
        if payload_candidates and isinstance(payload_candidates[0], dict):
            chunk_grounding = payload_candidates[0].get("groundingMetadata")
            if isinstance(chunk_grounding, dict):
                merged_grounding = merge_grounding_metadata(
                    merged_grounding, chunk_grounding
                )
        if calls:
            produced = True
            base_idx = len(tool_buffer)
            for offset, (call, (cid, cname, csig)) in enumerate(
                zip(calls, call_sigs, strict=True)
            ):
                if csig is None:
                    if pending_stream_sig:
                        _remember_tool(cid, cname, pending_stream_sig)
                        pending_stream_sig = None
                    else:
                        unsigned_tools.append((cid, cname))
                tool_buffer.append(call)
                yield sse(
                    _chunk(
                        model,
                        {
                            "tool_calls": [
                                {
                                    "index": base_idx + offset,
                                    "id": call["id"],
                                    "type": "function",
                                    "function": call["function"],
                                }
                            ]
                        },
                    )
                )
        if trailing_sig:
            if unsigned_tools:
                cid, cname = unsigned_tools.pop(0)
                _remember_tool(cid, cname, trailing_sig)
            else:
                pending_stream_sig = trailing_sig
        if payload.get("usageMetadata") and not usage_sent:
            usage_sent = True
            yield sse(
                {
                    "id": "chatcmpl-stream",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [],
                    "usage": _usage_openai(payload),
                }
            )
        candidates = payload.get("candidates") or []
        if candidates and candidates[0].get("finishReason"):
            finish_reason = candidates[0].get("finishReason")
        if _block_reason(payload) and finish_reason is None:
            finish_reason = "SAFETY"

    if saw_error:
        yield "data: [DONE]\n\n"
        return

    if not produced:
        if reasoning_buf:
            if not suppress_reasoning and _thinking_as_content():
                fallback_text = "".join(reasoning_buf)
                logger.info(
                    "OpenAI 流式仅收到思考内容，按兜底策略转正文输出: model=%s, %d 字",
                    model,
                    len(fallback_text),
                )
                yield sse(_chunk(model, {"content": fallback_text}))
        else:
            # 上游既没报错也没给任何有效输出：明确告知，避免客户端拿到一个空回复。
            logger.warning(
                "OpenAI 流式收到空回复: model=%s, finish=%s", model, finish_reason
            )
            yield sse(
                {
                    "error": {
                        "message": (
                            "上游返回了空回复（没有正文也没有工具调用），"
                            f"finish_reason={finish_reason or 'None'}。请重试或更换模型。"
                        ),
                        "type": "empty_response",
                        "code": 502,
                    }
                }
            )
            yield "data: [DONE]\n\n"
            return

    if merged_grounding and visible_text_buf:
        annotations = build_openai_annotations(
            merged_grounding,
            [{"text": "".join(visible_text_buf)}],
        )
        if annotations:
            yield sse(_chunk(model, {"annotations": annotations}))
    if tool_buffer:
        yield sse(_chunk(model, {}, "tool_calls"))
        emitted_finish = True
    if not emitted_finish:
        mapped = _FINISH_MAP.get(str(finish_reason or "STOP"), "stop")
        yield sse(_chunk(model, {}, mapped))
    yield "data: [DONE]\n\n"


def _as_text(item: object) -> str:
    """SSE 分片可能是 str 也可能是 bytes，统一解码成文本。"""
    if isinstance(item, bytes):
        return item.decode("utf-8", "replace")
    if isinstance(item, bytearray):
        return bytes(item).decode("utf-8", "replace")
    return str(item)
