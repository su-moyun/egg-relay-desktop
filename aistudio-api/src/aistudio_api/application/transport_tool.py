"""抗截断方案 B：工具包裹（transport-tool）。

思路（沿用 ken050210/vertex-streaming-anti-truncation 的设计）：
合成一个「只负责搬运文本」的函数 `transport_text`，用 `toolConfig.mode=ANY` 强制模型调用它，
让正文写进 `functionCall.args.content`；网关再把这段参数还原成普通 text part 交给客户端。

注：历史上的 `continuation`（`续写-`）方案已移除，长正文流式分段请使用 `reply_tool.py`（`流式扛截断-`）。

实测（本机 AI Studio Wire 链路，gemini-3.5-flash-lite）：

- `functionCall.args` **整块到达**，不是增量流式（一次响应只有 2 个 SSE data 行，
  第 1 行就带完整 args）。所以流式包裹的效果是「最后一次性吐出全文」，不是逐字。
- 参数通道确实能承载长正文：实测一次 1316 字全部落在 `args.content` 里。
"""

from __future__ import annotations

import re
import json
import os
from typing import Any

from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("transport_tool")

DEFAULT_TOOL_NAME = "transport_text"

TRANSPORT_INSTRUCTION = (
    "Transport format for this reply: call {tool} exactly once. Put the entire "
    "user-visible answer in its content string, preserving all requested formatting, "
    "markup, language and sections. The function only transports text and performs no "
    "external action. This transport does not change the task. Do not add unsolicited "
    "commentary about this transport, tool selection or serialization. Once the "
    "requested content is complete, end the call without repeating finished content "
    "or adding filler. Preserve repetition explicitly requested by the task."
)

# ---------------------------------------------------------------- 占位标记
#
# 目的：让上游在开始生成正文之前先吐一小段普通文本，使连接尽早有真实字节流动，
# 减少「请求已发出、响应零字节」的空闲时长（实测能把首字节从 8~12 秒提前到 1~4 秒）。
#
# 这个标记对用户不可见，服务端在还原正文时剥离。
# 关掉：AISTUDIO_TRANSPORT_MARKER=0
TRANSPORT_MARKER = "[[AISTUDIO_GENERATING]]"

MARKER_INSTRUCTION = (
    "Before you call the tool, first output this exact marker as plain text on its own "
    f"line: {TRANSPORT_MARKER}\n"
    "Only the marker itself on that line, nothing else. Then make the tool call with the "
    "full answer. The marker is a transport-level signal and is stripped before the user "
    "sees the reply, so never repeat it inside the tool content."
)


def marker_enabled() -> bool:
    raw = os.getenv("AISTUDIO_TRANSPORT_MARKER")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


# 模型不一定逐字复述标记——实测出现过 `[[AISTUD_GENERATING]]`（少一个 I）。
# 所以匹配要放宽：允许 1~2 个方括号、AISTUD 后面任意字符、以及空格/下划线差异。
_MARKER_RE = re.compile(
    r"\[{1,2}\s*AISTUD[A-Z0-9_ ]*GENERATING\s*\]{1,2}",
    re.IGNORECASE,
)


def strip_marker(text: str) -> str:
    """把占位标记（含模型的变体写法）从文本里去掉。"""
    if not text:
        return text
    if TRANSPORT_MARKER not in text and "GENERATING" not in text.upper():
        return text
    return _MARKER_RE.sub("", text)


# 剥离标记后剩余不超过这个长度、且原本含标记的文本段，视为纯噪音整段丢弃。
# （实测模型偶尔会在标记后面跟着几个无意义字符，如 '[[AISTUDIO_GENERATING]]פלד'）
MARKER_NOISE_MAX = 5


def _looks_like_marker_text(text: str) -> bool:
    up = text.upper()
    return "GENERATING" in up and "AISTUD" in up


def _is_marker_noise(original: str, cleaned: str) -> bool:
    return _looks_like_marker_text(original) and len(cleaned.strip()) <= MARKER_NOISE_MAX


def _clean_text_part(part: dict[str, Any]) -> dict[str, Any] | None:
    """清洗一个文本段：剥标记、丢噪音。返回 None 表示整段该丢。"""
    text = part.get("text")
    if not isinstance(text, str):
        return part
    if not _looks_like_marker_text(text):
        return part
    cleaned = strip_marker(text)
    if _is_marker_noise(text, cleaned):
        return None
    return {**part, "text": cleaned}


def _build_instruction(tool_name: str) -> str:
    """组装工具包裹指令。

    占位标记的要求必须和工具指令写在**同一条 user message** 里——
    拆成两条独立 user 消息会让模型输出 ``MALFORMED_FUNCTION_CALL``（实测）。

    标记要求放在最前面并写成「输出格式」的一部分，比放在末尾成功率更高。
    """
    if marker_enabled():
        head = (
            "Output format (strict, two parts, both required):\n"
            f"1. First output exactly this line as plain text: {TRANSPORT_MARKER}\n"
            f"2. Then call {tool_name} exactly once with the full user-visible answer "
            "in its content string.\n"
            "Do not skip part 1, do not skip part 2, do not put the marker inside the "
            "tool content.\n\n"
        )
        return head + TRANSPORT_INSTRUCTION.format(tool=tool_name)
    return TRANSPORT_INSTRUCTION.format(tool=tool_name)


def _strip_leading_noise(text: str) -> str:
    """丢掉开头连续的「非 ASCII 可打印 / 非中文 / 非空白」字符。

    模型偶尔会在标记后面吐几个乱码（如 ``פלلاع``），这些不该出现在正文里。
    """
    if not text:
        return text
    i = 0
    while i < len(text) and i < 8:
        ch = text[i]
        if ch.isascii() or "\u4e00" <= ch <= "\u9fff" or ch.isspace():
            break
        i += 1
    return text[i:] if i else text


class MarkerStripper:
    """流式场景的标记剥离器。

    标记可能被拆成多个 SSE 帧（``'[[AIST'`` + ``'UDIO_GENERATING]]'``），
    所以先缓冲，确认不是标记前缀再原样放行。
    """

    def __init__(self, marker: str = TRANSPORT_MARKER) -> None:
        self.marker = marker
        self._buf = ""
        self._settled = False  # True 表示已确定不再是标记，后续直接放行

    # 攒够这么多字符就判定一次，避免一帧一帧地做前缀比较
    # （模型经常输出标记的变体，精确前缀匹配会漏掉）
    # 攒够这么多字符（或看到标记结束符）就判定一次
    _PROBE = 40

    def feed(self, text: str) -> str:
        if not text:
            return text
        if self._settled:
            return text
        self._buf += text
        if len(self._buf) < self._PROBE and "]]" not in self._buf:
            # 还不够判断，先攒着（避免把标记切成两半漏出去）
            return ""
        out = _strip_leading_noise(_MARKER_RE.sub("", self._buf))
        self._buf = ""
        self._settled = True
        return out

    def flush(self) -> str:
        """流结束时把残留缓冲吐出来（同样要清标记和噪音）。"""
        out = _strip_leading_noise(_MARKER_RE.sub("", self._buf))
        self._buf = ""
        self._settled = True
        return out

_TOOL_DECLARATION = {
    "name": DEFAULT_TOOL_NAME,
    "description": (
        "Deliver the complete user-visible reply as text; end the call when the "
        "requested content is complete."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "content": {
                "type": "STRING",
                "description": (
                    "The requested reply itself, preserving its language, sections, "
                    "formatting and markup."
                ),
            }
        },
        "required": ["content"],
    },
}


def transport_tool_name() -> str:
    return (os.getenv("AISTUDIO_TRANSPORT_TOOL_NAME") or DEFAULT_TOOL_NAME).strip() or (
        DEFAULT_TOOL_NAME
    )


def _client_declares_functions(payload: dict[str, Any]) -> bool:
    """客户端自带函数声明时不能用包裹：会跟它自己的工具选择冲突。"""
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        decls = tool.get("functionDeclarations") or tool.get("function_declarations")
        if isinstance(decls, list) and decls:
            return True
    return False


def prepare_transport_tool(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """注入合成工具并强制调用。返回 (改写后的请求, 工具名或 None)。"""
    if _client_declares_functions(payload):
        logger.debug("客户端已声明函数，跳过工具包裹")
        return payload, None

    tool_name = transport_tool_name()
    prepared = json.loads(json.dumps(payload))

    declaration = json.loads(json.dumps(_TOOL_DECLARATION))
    declaration["name"] = tool_name
    existing_tools = prepared.get("tools")
    if isinstance(existing_tools, list):
        # 内置工具（googleSearch 等）与合成函数可共存
        existing_tools.append({"functionDeclarations": [declaration]})
    else:
        prepared["tools"] = [{"functionDeclarations": [declaration]}]

    prepared["toolConfig"] = {
        "functionCallingConfig": {
            "mode": "ANY",
            "allowedFunctionNames": [tool_name],
        }
    }

    contents = prepared.get("contents")
    if not isinstance(contents, list):
        contents = []
        prepared["contents"] = contents
    contents.append(
        {
            "role": "user",
            "parts": [{"text": _build_instruction(tool_name)}],
        }
    )
    logger.info(
        "工具包裹已启用: tool=%s, 占位标记=%s", tool_name, "开" if marker_enabled() else "关"
    )
    return prepared, tool_name


def _parts_of(payload: dict[str, Any]) -> list[dict[str, Any]]:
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


def _content_from_args(args: object) -> str:
    """从 args 里取 content 字段，容忍字符串化 JSON 与截断。"""
    if isinstance(args, dict):
        value = args.get("content")
        if isinstance(value, str):
            return value
        if value is not None:
            return json.dumps(value, ensure_ascii=False)
        return ""
    if isinstance(args, str):
        text = args.strip()
        if not text:
            return ""
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                value = parsed.get("content")
                return value if isinstance(value, str) else ""
        except ValueError:
            pass
        # 截断的 JSON：尽量把 "content": "..." 里的内容抠出来
        marker = '"content"'
        idx = text.find(marker)
        if idx >= 0:
            rest = text[idx + len(marker) :].lstrip()
            if rest.startswith(":"):
                rest = rest[1:].lstrip()
            if rest.startswith('"'):
                return _decode_partial_json_string(rest[1:])
        return text
    return ""


def _decode_partial_json_string(raw: str) -> str:
    """把一段可能被截断的 JSON 字符串体解码成文本（遇到不完整转义就停）。"""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == '"':
            break
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            break
        esc = raw[i + 1]
        mapping = {
            '"': '"',
            "\\": "\\",
            "/": "/",
            "b": "\b",
            "f": "\f",
            "n": "\n",
            "r": "\r",
            "t": "\t",
        }
        if esc in mapping:
            out.append(mapping[esc])
            i += 2
            continue
        if esc == "u":
            if i + 6 > n:
                break
            hex_part = raw[i + 2 : i + 6]
            try:
                out.append(chr(int(hex_part, 16)))
            except ValueError:
                break
            i += 6
            continue
        out.append(esc)
        i += 2
    return "".join(out)


def restore_transport_response(
    payload: dict[str, Any], tool_name: str
) -> dict[str, Any]:
    """把 functionCall(tool_name).args.content 还原成 text part。"""
    restored = json.loads(json.dumps(payload))
    candidates = restored.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return restored
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        return restored
    content = candidate.get("content")
    if not isinstance(content, dict):
        return restored
    parts = content.get("parts")
    if not isinstance(parts, list):
        return restored

    new_parts: list[dict[str, Any]] = []
    carried: list[dict[str, Any]] = []
    found = False
    for part in parts:
        if not isinstance(part, dict):
            continue
        call = part.get("functionCall")
        if isinstance(call, dict) and call.get("name") == tool_name:
            found = True
            text = _content_from_args(call.get("args"))
            if text:
                new_parts.append({"text": strip_marker(text)})
            if part.get("thoughtSignature"):
                carried.append({"thoughtSignature": part["thoughtSignature"]})
            continue
        # 普通文本段：剥标记、丢噪音
        cleaned_part = _clean_text_part(part)
        if cleaned_part is None:
            continue
        new_parts.append(cleaned_part)

    if not found:
        # 没找到包裹工具调用（模型没听话 / MALFORMED_FUNCTION_CALL 等）：
        # 至少把占位标记剥掉，绝不把它泄漏给客户端。
        cleaned_parts: list[dict[str, Any]] = []
        for part in parts:
            cp = _clean_text_part(part)
            if cp is not None:
                cleaned_parts.append(cp)
        content["parts"] = cleaned_parts
        return restored

    content["parts"] = new_parts + carried
    reason = candidate.get("finishReason")
    if isinstance(reason, str) and reason.upper() in {"STOP", "TOOL_CALLS", "MAX_TOKENS"}:
        candidate["finishReason"] = "STOP" if reason.upper() == "TOOL_CALLS" else reason
    logger.info(
        "工具包裹还原: %d 段 → 正文 %d 字",
        len(parts),
        sum(len(p.get("text", "")) for p in new_parts if isinstance(p.get("text"), str)),
    )
    return restored


def extract_stream_text(payload: dict[str, Any], tool_name: str) -> str:
    """从流式 chunk 里取出包裹的正文片段。"""
    out: list[str] = []
    for part in _parts_of(payload):
        call = part.get("functionCall")
        if isinstance(call, dict) and call.get("name") == tool_name:
            text = _content_from_args(call.get("args"))
            if text:
                out.append(text)
    return "".join(out)


def has_transport_call(payload: dict[str, Any], tool_name: str) -> bool:
    for part in _parts_of(payload):
        call = part.get("functionCall")
        if isinstance(call, dict) and call.get("name") == tool_name:
            return True
    return False


def _as_text(item: object) -> str:
    if isinstance(item, bytes):
        return item.decode("utf-8", "replace")
    if isinstance(item, bytearray):
        return bytes(item).decode("utf-8", "replace")
    return str(item)


def _parse_sse(raw: str) -> dict[str, Any] | None:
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


async def stream_with_transport_tool(
    body_iterator: Any,
    tool_name: str,
) -> Any:
    """逐 chunk 把包裹工具的 functionCall 改写成 text part。

    模型没调用包裹工具时（例如被安全策略拦下、或客户端强制了别的工具），
    该 chunk 原样透传，不会丢内容。
    """
    saw_transport = False
    stripper = MarkerStripper() if marker_enabled() else None
    async for chunk in body_iterator:
        raw = _as_text(chunk)
        payload = _parse_sse(raw)
        if payload is None:
            yield chunk
            continue

        parts = _parts_of(payload)
        if not any(
            isinstance(p.get("functionCall"), dict)
            and p["functionCall"].get("name") == tool_name
            for p in parts
        ):
            # 没有包裹工具调用的帧：可能是占位标记，先剥掉再决定要不要转发
            if stripper is not None and parts:
                kept: list[dict[str, Any]] = []
                for part in parts:
                    if isinstance(part.get("text"), str):
                        cleaned = stripper.feed(part["text"])
                        if not cleaned:
                            continue
                        kept.append({**part, "text": cleaned})
                    else:
                        kept.append(part)
                if not kept:
                    # 整帧都是标记，直接丢掉，不发给客户端
                    continue
                content = payload["candidates"][0].setdefault("content", {})
                content["parts"] = kept

            candidates = payload.get("candidates")
            if (
                saw_transport
                and isinstance(candidates, list)
                and candidates
                and isinstance(candidates[0], dict)
                and str(candidates[0].get("finishReason") or "").upper() == "TOOL_CALLS"
            ):
                candidates[0]["finishReason"] = "STOP"
                yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
                continue
            yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
            continue

        saw_transport = True
        new_parts: list[dict[str, Any]] = []
        carried: list[dict[str, Any]] = []
        for part in parts:
            call = part.get("functionCall")
            if isinstance(call, dict) and call.get("name") == tool_name:
                text = _content_from_args(call.get("args"))
                if text:
                    new_parts.append({"text": strip_marker(text)})
                if part.get("thoughtSignature"):
                    carried.append({"thoughtSignature": part["thoughtSignature"]})
                continue
            cp = _clean_text_part(part)
            if cp is not None:
                new_parts.append(cp)
        content = payload["candidates"][0].setdefault("content", {})
        content["parts"] = new_parts + carried
        candidate = payload["candidates"][0]
        if str(candidate.get("finishReason") or "").upper() == "TOOL_CALLS":
            candidate["finishReason"] = "STOP"
        yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

    # 流结束：把剥离器缓冲里剩下的字符吐出来（如果有）
    if stripper is not None:
        tail = stripper.flush()
        if tail.strip():
            tail_payload = {
                "candidates": [
                    {"content": {"role": "model", "parts": [{"text": tail}]}, "index": 0}
                ]
            }
            yield "data: " + json.dumps(tail_payload, ensure_ascii=False) + "\n\n"

