"""ST Reply Tool（liushikang）服务端核心：把长回复拆成多段 `final` 工具调用，网关侧再拼回纯文本。

为什么放在网关：
    aistudio-api / New API 只认 OpenAI 协议，让朋友在客户端装「分段回复」工具链不现实。
    网关认识 `分段-<模型>` 前缀，就能在请求里注入 `final` 工具、在响应里把
    tool_calls 还原成普通 content —— 朋友端完全无感。

请求侧：
    `inject_reply_tool()` 注入工具定义 + 中英双语 System 规则 + Depth-0 尾锚点，
    并把 body 里的 model 改回真实模型名（New API 只认真实模型）。

响应侧：
    非流式 `unwrap_nonstream_response()`；
    流式 `SseSegmentedUnwrapper`（跨 TCP 分片、逐帧增量还原）。
"""

from __future__ import annotations

import codecs
import json
import time
from typing import Any

SEGMENTED_PREFIX = "流式扛截断-"

# 不同客户端的工具命名空间写法
REPLY_TOOL_NAMES = ("final", "default_api:final", "defaultapi:final")

# 分段长度约束（写进工具描述与 System 规则）
SEGMENT_SOFT_MIN = 120
SEGMENT_SOFT_MAX = 260
SEGMENT_HARD_MAX = 320


def split_segmented_model(model: str) -> tuple[str, bool]:
    """`流式扛截断-x` → (`x`, True)；其他模型原样返回。"""
    text = str(model or "")
    if text.startswith(SEGMENTED_PREFIX):
        return text[len(SEGMENTED_PREFIX):], True
    return text, False


def is_reply_tool_name(name: object) -> bool:
    """识别 final 工具的几种写法。"""
    return str(name or "").strip().lower() in REPLY_TOOL_NAMES


def _is_reply_name_prefix(name: str) -> bool:
    """名字还没传完（如 'fi'）时先别急着判定。"""
    low = str(name or "").strip().lower()
    return bool(low) and any(n.startswith(low) for n in REPLY_TOOL_NAMES)


# ------------------------------------------------------------------ 请求侧注入

REPLY_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "final",
        "description": (
            "提交最终回复的一段正文。你必须在当前这一轮回复内一次性连续并行发出全部 "
            "final 分段调用（idx=0, 1, 2, ...）直到整篇回复写完，绝不要调用一次就停下来等待工具回执。"
            f"每段默认 {SEGMENT_SOFT_MIN}-{SEGMENT_SOFT_MAX} 字，硬上限 {SEGMENT_HARD_MAX} 字，"
            "请按自然段边界切分，并完整保留正文原本的段落换行与空行（\\n\\n）格式，不要删除或合并空行。"
            "同轮未到最后一段时 more=true，整篇最后一段设 more=false。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "idx": {"type": "integer", "description": "分段序号，从 0 开始递增"},
                "content": {
                    "type": "string",
                    "description": (
                        f"该段正文，{SEGMENT_SOFT_MIN}-{SEGMENT_SOFT_MAX} 字（硬上限 "
                        f"{SEGMENT_HARD_MAX} 字），完整保留原有的段落换行与空行（\\n\\n）"
                    ),
                },
                "more": {
                    "type": "boolean",
                    "description": "同轮后续是否还有更多并行 final 分段；仅最后一段设为 false",
                },
            },
            "required": ["idx", "content", "more"],
        },
    },
}

SYSTEM_RULES = (
    "【分段回复工具 · 必须遵守（单轮并行全部发完）】\n"
    "1. 给用户的最终正文必须通过 `final` 工具分段提交，不要直接写在普通 assistant 消息里。\n"
    "2. **必须在当前这一轮回复内，一次性连续并行调用全部 `final`（idx=0, 1, 2, ...）把完整回复全部输出完毕**；"
    "服务端不会发起第二轮工具回执，**绝对不要只调用 1 次 `final` 就停下来等待返回值**。\n"
    f"3. 每个 `final` 调用提交一段正文：默认 {SEGMENT_SOFT_MIN}-{SEGMENT_SOFT_MAX} 字，"
    f"硬上限 {SEGMENT_HARD_MAX} 字，尽量在自然段边界切分，不要在句子中间硬切。\n"
    "4. **必须完整保留正文原本的换行与空行格式**：自然段之间、对话之间、Markdown/标签块之间原本该有的空行（`\\n\\n`）与单换行（`\\n`）一律照常保留，绝对不要为了凑分段而删除或合并空行。\n"
    "5. `idx` 从 0 开始递增；同轮后续还有分段时 `more=true`，仅整篇回复的最后一段设 `more=false`。\n"
    "6. 客户端若还提供了其他工具，你可以正常使用；但最终回复仍要走 `final`。\n"
    "[Reply tool rules - Single-turn parallel calls] Output the ENTIRE final answer in THIS single turn "
    "by emitting ALL `final` tool calls consecutively in parallel (idx=0, 1, 2, ...). "
    "DO NOT stop after one `final` call to wait for a tool response (there is NO follow-up turn). "
    f"Keep each segment {SEGMENT_SOFT_MIN}-{SEGMENT_SOFT_MAX} chars (hard limit {SEGMENT_HARD_MAX}), "
    "split at paragraph boundaries, PRESERVE all original line breaks and blank lines (\\n\\n) inside content, "
    "set more=true for earlier segments, and set more=false ONLY on the final segment."
)

TAIL_ANCHOR = (
    "（Depth-0 尾锚点）请现在开始，在**当前这一轮内一次性连续并行调用全部 `final` 工具**提交完整回复"
    "（不要发完第一段就停下等回执，服务端无第二轮）："
    f"每段 {SEGMENT_SOFT_MIN}-{SEGMENT_SOFT_MAX} 字，硬上限 {SEGMENT_HARD_MAX} 字，"
    "按自然段切分并完整保留原有空行（\\n\\n）与换行，不要吞掉空行；把所有段落全部发完，最后一段把 more 设为 false。"
)


def _client_tool_name(tool: object) -> str:
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function")
    if isinstance(fn, dict):
        return str(fn.get("name") or "")
    return str(tool.get("name") or "")


def _has_client_final_tool(obj: dict[str, Any]) -> bool:
    tools = obj.get("tools")
    if not isinstance(tools, list):
        return False
    return any(is_reply_tool_name(_client_tool_name(t)) for t in tools)


def _tool_choice_none(obj: dict[str, Any]) -> bool:
    choice = obj.get("tool_choice")
    return isinstance(choice, str) and choice.strip().lower() == "none"


def _should_inject(obj: dict[str, Any]) -> bool:
    """冲突检查：只要有一条不满足就放弃注入（但模型名照改）。"""
    messages = obj.get("messages")
    if not isinstance(messages, list) or not messages:
        return False

    response_format = obj.get("response_format")
    if isinstance(response_format, dict):
        fmt = str(response_format.get("type") or "").strip().lower()
        if fmt and fmt != "text":
            return False

    choice = obj.get("tool_choice")
    if isinstance(choice, str) and choice.strip().lower() == "required":
        return False
    if isinstance(choice, dict):
        # 指定了具体 function（或 required）就不要抢
        if choice.get("function") or choice.get("name"):
            return False
        if str(choice.get("type") or "").strip().lower() == "required":
            return False

    # 客户端自己声明了 final：只有 tool_choice="none" 时才接管（那种情况会清空旧工具）
    if _has_client_final_tool(obj) and not _tool_choice_none(obj):
        return False
    return True


def _append_system_rules(obj: dict[str, Any]) -> None:
    messages = obj["messages"]
    index = None
    for i, msg in enumerate(messages):
        if isinstance(msg, dict) and str(msg.get("role") or "") == "system":
            index = i
    if index is None:
        messages.insert(0, {"role": "system", "content": SYSTEM_RULES})
        return
    msg = messages[index]
    content = msg.get("content")
    if isinstance(content, str):
        msg["content"] = (content + "\n\n" + SYSTEM_RULES) if content.strip() else SYSTEM_RULES
    elif isinstance(content, list):
        # 多模态 system：追加一个文本分片，别破坏原有结构
        content.append({"type": "text", "text": SYSTEM_RULES})
    else:
        msg["content"] = SYSTEM_RULES


def _append_tail_anchor(obj: dict[str, Any]) -> None:
    """Depth-0 尾锚点：末尾补一条 user 轮，逼模型立刻走 final。"""
    obj["messages"].append({"role": "user", "content": TAIL_ANCHOR})


def _apply_injection(obj: dict[str, Any]) -> None:
    if _tool_choice_none(obj):
        # 客户端明确说别用工具：清空旧工具后改为强制 final
        obj["tools"] = []
        obj["tool_choice"] = "auto"
    tools = obj.get("tools")
    if not isinstance(tools, list):
        tools = []
    other_tools = [t for t in tools if not is_reply_tool_name(_client_tool_name(t))]
    tools = [*other_tools, REPLY_TOOL_SPEC]
    obj["tools"] = tools
    # 仅当请求中没有其他自定义工具时，强制走 final 工具，避免模型忽略规则直接输出普通文本
    if not other_tools:
        obj["tool_choice"] = {"type": "function", "function": {"name": "final"}}
    _append_system_rules(obj)
    _append_tail_anchor(obj)


def inject_reply_tool(body: bytes, *, real_model: str) -> tuple[bytes, bool]:
    """给请求注入 final 工具；返回 (新 body, 是否真的注入了)。

    无论是否注入，只要 body 是可解析的 JSON，都会把 model 改成 real_model
    （`流式扛截断-x` 只是给网关看的，上游不认识）。
    """
    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception:
        return body, False
    if not isinstance(obj, dict):
        return body, False

    obj["model"] = real_model
    injected = False
    try:
        if _should_inject(obj):
            _apply_injection(obj)
            injected = True
    except Exception:
        injected = False

    try:
        return json.dumps(obj, ensure_ascii=False).encode("utf-8"), injected
    except Exception:
        return body, False


# ------------------------------------------------------------------ 增量正文提取


class IncrementalContentExtractor:
    """从增量 JSON 文本里提取 `"content"` 字符串，边收边吐。

    典型输入是 tool_call.arguments 的分片：
        '{"idx":0,"cont' + 'ent":"你好\\n世界","more":false}'
    必须容忍跨分片的转义（`\\"`、`\\\\`、`\\u4e2d`），并允许 content 前后出现任意字段。
    """

    SEEK_KEY = "seek_key"
    IN_KEY = "in_key"
    SEEK_COLON = "seek_colon"
    SEEK_VAL = "seek_val"
    SKIP_VAL = "skip_val"
    IN_VAL = "in_val"
    DONE = "done"

    _ESCAPES = {
        '"': '"',
        "\\": "\\",
        "/": "/",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
    }

    def __init__(self) -> None:
        self.state = self.SEEK_KEY
        self.found = False      # 见过 "content" 键
        self.complete = False   # content 字符串已闭合
        self._key: list[str] = []
        self._esc = False
        self._uni: str | None = None
        self._pending_high: int | None = None
        self._skip_esc = False
        self._skip_depth = 0
        self._skip_str = False

    # -------------------------------------------------- 对外
    def feed(self, text: str) -> str:
        out: list[str] = []
        for ch in text or "":
            self._step(ch, out)
        return "".join(out)

    def finalize(self) -> str:
        """流结束时兜底：把挂起的代理对补成替换符，残缺的 \\u 直接丢弃。"""
        out: list[str] = []
        self._flush_high(out)
        if self.state == self.IN_VAL:
            self.state = self.DONE
        return "".join(out)

    # -------------------------------------------------- 内部
    def _flush_high(self, out: list[str]) -> None:
        if self._pending_high is not None:
            self._pending_high = None
            out.append("\ufffd")

    def _flush_unicode(self, out: list[str]) -> None:
        raw, self._uni = self._uni, None
        try:
            cp = int(raw or "", 16)
        except ValueError:
            return
        if 0xD800 <= cp <= 0xDBFF:
            self._flush_high(out)
            self._pending_high = cp
            return
        if 0xDC00 <= cp <= 0xDFFF and self._pending_high is not None:
            high = self._pending_high
            self._pending_high = None
            out.append(chr(0x10000 + ((high - 0xD800) << 10) + (cp - 0xDC00)))
            return
        self._flush_high(out)
        out.append(chr(cp))

    def _step(self, ch: str, out: list[str]) -> None:
        if self.state == self.IN_VAL:
            if self._uni is not None:
                self._uni += ch
                if len(self._uni) == 4:
                    self._flush_unicode(out)
                return
            if self._esc:
                self._esc = False
                if ch == "u":
                    self._uni = ""
                else:
                    out.append(self._ESCAPES.get(ch, ch))
                return
            if ch == "\\":
                self._esc = True
            elif ch == '"':
                self.state = self.DONE
                self.complete = True
                self._flush_high(out)
            else:
                out.append(ch)
            return

        if self.state == self.SEEK_KEY:
            if ch in " \t\r\n,":
                return
            if ch == '"':
                self._key = []
                self._esc = False
                self.state = self.IN_KEY
            elif ch == "}":
                self.state = self.DONE
            return

        if self.state == self.IN_KEY:
            if self._esc:
                self._key.append(ch)
                self._esc = False
            elif ch == "\\":
                self._esc = True
            elif ch == '"':
                self.state = self.SEEK_COLON
            else:
                self._key.append(ch)
            return

        if self.state == self.SEEK_COLON:
            if ch == ":":
                self.state = self.SEEK_VAL
            return

        if self.state == self.SEEK_VAL:
            if ch in " \t\r\n":
                return
            if ch == '"':
                if "".join(self._key) == "content":
                    self.found = True
                    self._esc = False
                    self._uni = None
                    self.state = self.IN_VAL
                else:
                    self.state = self.SKIP_VAL
                    self._skip_str = True
                    self._skip_esc = False
            elif ch in "{[":
                self.state = self.SKIP_VAL
                self._skip_depth = 1
                self._skip_str = False
            elif ch == "}":
                self.state = self.DONE
            else:
                self.state = self.SKIP_VAL
                self._skip_depth = 0
                self._skip_str = False
            return

        if self.state == self.SKIP_VAL:
            if self._skip_str:
                if self._skip_esc:
                    self._skip_esc = False
                elif ch == "\\":
                    self._skip_esc = True
                elif ch == '"':
                    self._skip_str = False
                    if self._skip_depth == 0:
                        self.state = self.SEEK_KEY
                return
            if self._skip_depth > 0:
                if ch == '"':
                    self._skip_str = True
                elif ch in "{[":
                    self._skip_depth += 1
                elif ch in "}]":
                    self._skip_depth -= 1
                    if self._skip_depth == 0:
                        self.state = self.SEEK_KEY
                return
            if ch == ",":
                self.state = self.SEEK_KEY
            elif ch == "}":
                self.state = self.DONE
            return


# ------------------------------------------------------------------ 响应侧解包


def _dump(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _final_content(arguments: object) -> str:
    """从 final 调用的 arguments 里取 content。"""
    parsed: object = arguments
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except Exception:
            return ""
    if not isinstance(parsed, dict):
        return ""
    content = parsed.get("content")
    return content if isinstance(content, str) else ""


def _split_tool_calls(tool_calls: list[Any]) -> tuple[list[str], list[Any]]:
    finals: list[str] = []
    others: list[Any] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        if is_reply_tool_name(fn.get("name")):
            content = _final_content(fn.get("arguments"))
            if content:
                finals.append(content)
        else:
            others.append(tc)
    return finals, others


def _count_trailing_newlines(text: str) -> int:
    count = 0
    i = len(text) - 1
    while i >= 0 and text[i] in ("\n", "\r"):
        if text[i] == "\n":
            count += 1
        i -= 1
    return count


def _count_leading_newlines(text: str) -> int:
    count = 0
    i = 0
    n = len(text)
    while i < n and text[i] in ("\n", "\r"):
        if text[i] == "\n":
            count += 1
        i += 1
    return count


def _join_segments(parts: list[str]) -> str:
    """按自然段拼接多段正文：段间保证至少有空行（\\n\\n），但不重复叠加已有换行。"""
    non_empty = [p for p in parts if p]
    if not non_empty:
        return ""
    out = [non_empty[0]]
    tail_nl = _count_trailing_newlines(non_empty[0])
    for part in non_empty[1:]:
        head_nl = _count_leading_newlines(part)
        need = max(0, 2 - (tail_nl + head_nl))
        if need:
            out.append("\n" * need)
        out.append(part)
        tail_nl = _count_trailing_newlines(part)
    return "".join(out)


def unwrap_nonstream_response(raw: bytes, requested_model: str) -> bytes:
    """非流式：把 final 工具调用还原成 message.content。"""
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return raw
    if not isinstance(obj, dict):
        return raw
    obj["model"] = requested_model

    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices:
        return _dump(obj)
    choice = choices[0]
    if not isinstance(choice, dict):
        return _dump(obj)
    message = choice.get("message")
    if not isinstance(message, dict):
        return _dump(obj)
    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, list) or not tool_calls:
        return _dump(obj)

    finals, others = _split_tool_calls(tool_calls)
    if finals:
        base = message.get("content")
        parts: list[str] = []
        if isinstance(base, str) and base.strip():
            parts.append(base)
        parts.extend(finals)
        message["content"] = _join_segments(parts)

    if others:
        message["tool_calls"] = others
    else:
        message.pop("tool_calls", None)
        if choice.get("finish_reason") == "tool_calls":
            choice["finish_reason"] = "stop"
    return _dump(obj)


class SseSegmentedUnwrapper:
    """有状态 SSE 解包器：把 final 工具调用还原成普通 content 增量。"""

    def __init__(self, requested_model: str) -> None:
        self.requested_model = requested_model
        self._buf = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")("ignore")
        # index -> {name, ext, pending, decided, new_index, started, id}
        self._calls: dict[int, dict[str, Any]] = {}
        self._nonfinal_seq = 0
        self._segments = 0
        self._tail_newlines = 0
        self._has_nonfinal = False
        self._finish_sent = False
        self._collected_parts: list[str] = []
        self._last_finish_reason: str | None = None
        self._last_usage: dict[str, Any] | None = None
        self._saw_error = False

    @property
    def collected_text(self) -> str:
        return "".join(self._collected_parts)

    @property
    def finish_reason(self) -> str | None:
        return self._last_finish_reason

    @property
    def usage(self) -> dict[str, Any] | None:
        return self._last_usage

    @property
    def saw_error(self) -> bool:
        return self._saw_error

    # -------------------------------------------------- 对外
    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        self._buf += self._decoder.decode(chunk)
        out: list[str] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            out.append(self._handle_line(line))
        return "".join(out).encode("utf-8")

    def finish(self) -> bytes:
        out: list[str] = []
        if self._buf:
            out.append(self._handle_line(self._buf))
            self._buf = ""
        rest = self._decoder.decode(b"", final=True)
        if rest:
            out.append(rest)
        out.append(self._flush_all())
        out.append(self._flush_undecided())
        return "".join(out).encode("utf-8")

    # -------------------------------------------------- 行/帧
    def _emit(self, obj: dict[str, Any]) -> str:
        return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

    def _handle_line(self, line: str) -> str:
        if line.startswith("data:"):
            return self._handle_data(line[5:].strip())
        return line + "\n"

    def _content_frame(self, text: str, base: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": base.get("id") or "chatcmpl-segmented",
            "object": "chat.completion.chunk",
            "created": base.get("created") or int(time.time()),
            "model": self.requested_model,
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
        }

    def _handle_data(self, payload: str) -> str:
        if payload == "[DONE]":
            frames = [self._flush_all()]
            if not self._finish_sent and not self._has_nonfinal:
                # 上游没给 finish_reason（常见于截断），补一个 stop 再收尾
                frames.append(self._finish_frame())
                self._finish_sent = True
            frames.append(self._emit_done())
            return "".join(frames)
        try:
            obj = json.loads(payload)
        except Exception:
            return "data: " + payload + "\n"
        if not isinstance(obj, dict):
            return "data: " + payload + "\n"

        if "error" in obj or not obj.get("choices"):
            if "error" in obj:
                self._saw_error = True
            if isinstance(obj.get("usage"), dict):
                self._last_usage = obj["usage"]
            if "model" in obj:
                obj["model"] = self.requested_model
            return self._emit(obj)

        if isinstance(obj.get("usage"), dict):
            self._last_usage = obj["usage"]
        obj["model"] = self.requested_model

        text_parts: list[str] = []
        new_choices: list[dict[str, Any]] = []
        saw_tool_finish = False

        for choice in obj["choices"]:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            new_delta: dict[str, Any] = {}
            for key in ("role", "content", "reasoning_content"):
                if delta.get(key) is not None:
                    new_delta[key] = delta[key]
            if isinstance(new_delta.get("content"), str) and new_delta["content"]:
                self._collected_parts.append(new_delta["content"])
                self._update_tail_newlines(new_delta["content"])

            tool_calls = delta.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                pieces, out_tools = self._process_tool_calls(tool_calls)
                if pieces:
                    joined = "".join(pieces)
                    text_parts.append(joined)
                    self._collected_parts.append(joined)
                if out_tools:
                    new_delta["tool_calls"] = out_tools

            finish = choice.get("finish_reason")
            if finish == "tool_calls":
                saw_tool_finish = True
            new_choices.append(
                {
                    "index": choice.get("index", 0),
                    "delta": new_delta,
                    "finish_reason": finish,
                }
            )

        frames: list[str] = []
        if text_parts:
            frames.append(self._emit(self._content_frame("".join(text_parts), obj)))

        if saw_tool_finish:
            flushed = self._flush_all()
            if flushed:
                frames.append(flushed)
            if not self._has_nonfinal:
                for choice in new_choices:
                    if choice.get("finish_reason") == "tool_calls":
                        choice["finish_reason"] = "stop"

        if any(c["delta"] or c.get("finish_reason") for c in new_choices):
            obj["choices"] = new_choices
            frames.append(self._emit(obj))
            for c in new_choices:
                fr = c.get("finish_reason")
                if fr:
                    self._finish_sent = True
                    self._last_finish_reason = str(fr)
        return "".join(frames)

    # -------------------------------------------------- 工具调用
    def _new_call(self) -> dict[str, Any]:
        return {
            "name": "",
            "ext": None,
            "pending": [],
            "decided": False,
            "new_index": None,
            "started": False,
            "id": None,
        }

    def _update_tail_newlines(self, text: str) -> None:
        if not text:
            return
        if all(ch in ("\n", "\r") for ch in text):
            self._tail_newlines += text.count("\n")
        else:
            self._tail_newlines = _count_trailing_newlines(text)

    def _feed_final(self, st: dict[str, Any], text: str) -> str:
        """喂给 extractor，返回本次新增的纯文本（不含 SSE 包装）。"""
        if not text or st["ext"] is None:
            return ""
        chunk = st["ext"].feed(text)
        if not chunk:
            return ""
        if not st["started"]:
            st["started"] = True
            if self._segments > 0:
                head_nl = _count_leading_newlines(chunk)
                need = max(0, 2 - (self._tail_newlines + head_nl))
                if need:
                    chunk = ("\n" * need) + chunk
            self._segments += 1
        self._update_tail_newlines(chunk)
        return chunk

    def _process_tool_calls(
        self, tool_calls: list[Any]
    ) -> tuple[list[str], list[dict[str, Any]]]:
        pieces: list[str] = []
        out_tools: list[dict[str, Any]] = []
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            idx = tc.get("index", 0)
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name_part = str(fn.get("name") or "")
            args_part = str(fn.get("arguments") or "")

            st = self._calls.setdefault(idx, self._new_call())
            if tc.get("id") and not st["id"]:
                st["id"] = tc.get("id")
            if name_part:
                st["name"] += name_part

            if not st["decided"]:
                name = st["name"]
                if is_reply_tool_name(name):
                    st["decided"] = True
                    st["ext"] = IncrementalContentExtractor()
                    buffered = "".join(st["pending"])
                    st["pending"] = []
                    pieces.append(self._feed_final(st, buffered + args_part))
                elif _is_reply_name_prefix(name):
                    if args_part:
                        st["pending"].append(args_part)
                else:
                    st["decided"] = True
                    st["new_index"] = self._nonfinal_seq
                    self._nonfinal_seq += 1
                    self._has_nonfinal = True
                    args = "".join(st["pending"]) + args_part
                    st["pending"] = []
                    out_tools.append(self._nonfinal_tc(st, args, first=True))
                continue

            if st["ext"] is not None:
                pieces.append(self._feed_final(st, args_part))
            elif args_part:
                out_tools.append(
                    {
                        "index": st["new_index"],
                        "type": "function",
                        "function": {"arguments": args_part},
                    }
                )
        return pieces, out_tools

    def _nonfinal_tc(self, st: dict[str, Any], args: str, *, first: bool) -> dict[str, Any]:
        fn: dict[str, Any] = {}
        if first and st["name"]:
            fn["name"] = st["name"]
        if args:
            fn["arguments"] = args
        tc: dict[str, Any] = {"index": st["new_index"], "type": "function", "function": fn}
        if first and st["id"]:
            tc["id"] = st["id"]
        return tc

    # -------------------------------------------------- 收尾
    def _flush_all(self) -> str:
        frames: list[str] = []
        for idx in sorted(self._calls):
            st = self._calls[idx]
            ext = st.get("ext")
            if ext is None:
                continue
            text = ext.finalize()
            if not text:
                continue
            if not st["started"]:
                st["started"] = True
                if self._segments > 0:
                    head_nl = _count_leading_newlines(text)
                    need = max(0, 2 - (self._tail_newlines + head_nl))
                    if need:
                        text = ("\n" * need) + text
                self._segments += 1
            self._update_tail_newlines(text)
            self._collected_parts.append(text)
            frames.append(
                self._emit(
                    self._content_frame(
                        text, {"id": "chatcmpl-segmented", "created": int(time.time())}
                    )
                )
            )
        return "".join(frames)

    def _flush_undecided(self) -> str:
        frames: list[str] = []
        for idx in sorted(self._calls):
            st = self._calls[idx]
            if st["decided"] or not st["pending"]:
                continue
            st["decided"] = True
            st["new_index"] = self._nonfinal_seq
            self._nonfinal_seq += 1
            args = "".join(st["pending"])
            st["pending"] = []
            frames.append(
                self._emit(
                    {
                        "id": "chatcmpl-segmented",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": self.requested_model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"tool_calls": [self._nonfinal_tc(st, args, first=True)]},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            )
        return "".join(frames)

    def _emit_done(self) -> str:
        return "data: [DONE]\n\n"

    def _finish_frame(self) -> str:
        return self._emit(
            {
                "id": "chatcmpl-segmented",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": self.requested_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        )
