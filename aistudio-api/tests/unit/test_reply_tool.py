"""Unit tests for streaming anti-truncation (reply_tool) single-turn parallel injection and cache saving."""

from __future__ import annotations

import asyncio
import json

from fastapi.responses import JSONResponse, StreamingResponse

from aistudio_api.api.routes_openai import _wrap_segmented_response
from aistudio_api.application import reply_tool, response_cache


def test_inject_reply_tool_enforces_single_turn_parallel_and_tool_choice():
    """无其他工具时应强制 tool_choice 到 final，并在规则中明确单轮并行发完、禁止等回执。"""
    raw = json.dumps(
        {
            "model": "流式扛截断-gemini-4-carbon",
            "messages": [{"role": "user", "content": "写一段长文"}],
            "stream": True,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    out_bytes, injected = reply_tool.inject_reply_tool(raw, real_model="gemini-4-carbon")
    assert injected is True
    data = json.loads(out_bytes.decode("utf-8"))
    assert data["model"] == "gemini-4-carbon"
    assert data["tool_choice"] == {"type": "function", "function": {"name": "final"}}
    assert len(data["tools"]) == 1
    assert data["tools"][0]["function"]["name"] == "final"
    sys_msg = data["messages"][0]["content"]
    assert "一次性连续并行" in sys_msg
    assert "Single-turn parallel calls" in sys_msg
    assert "绝对不要只调用 1 次" in sys_msg
    assert "禁止出现空行" not in sys_msg
    assert "with no blank lines" not in sys_msg
    assert "保留" in sys_msg
    tail_msg = data["messages"][-1]["content"]
    assert "一次性连续并行调用全部" in tail_msg
    assert "不要空行" not in tail_msg

    # 客户端自带其他工具时保留原有工具且不强行覆写 tool_choice 为仅 final
    raw_with_tools = json.dumps(
        {
            "model": "流式扛截断-gemini-4-carbon",
            "messages": [{"role": "user", "content": "查数据库并回复"}],
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "table_sql", "parameters": {"type": "object"}},
                }
            ],
            "tool_choice": "auto",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    out2, injected2 = reply_tool.inject_reply_tool(raw_with_tools, real_model="gemini-4-carbon")
    assert injected2 is True
    data2 = json.loads(out2.decode("utf-8"))
    assert data2["tool_choice"] == "auto"
    assert {t["function"]["name"] for t in data2["tools"]} == {"table_sql", "final"}


def test_wrap_segmented_response_saves_unwrapped_text_to_response_cache(tmp_path, monkeypatch):
    """流式与非流式解包后的正文都应正确写入 response_cache（归一到基础模型名）。"""
    cache_file = tmp_path / "response_cache.json"
    monkeypatch.setenv("AISTUDIO_RESPONSE_CACHE", "1")
    monkeypatch.setenv("AISTUDIO_RESPONSE_CACHE_FILE", str(cache_file))
    response_cache.clear()

    # 1) 非流式并行多段 final 解包并写缓存
    nonstream_payload = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gemini-4-carbon",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_0",
                            "type": "function",
                            "function": {
                                "name": "final",
                                "arguments": json.dumps(
                                    {"idx": 0, "content": "第一段正文。", "more": True},
                                    ensure_ascii=False,
                                ),
                            },
                        },
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "final",
                                "arguments": json.dumps(
                                    {"idx": 1, "content": "第二段正文。", "more": False},
                                    ensure_ascii=False,
                                ),
                            },
                        },
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
    }

    async def _run_nonstream():
        resp = JSONResponse(content=nonstream_payload)
        wrapped = await _wrap_segmented_response(resp, "流式扛截断-gemini-4-carbon", False)
        body = json.loads(wrapped.body.decode("utf-8"))
        assert body["choices"][0]["message"]["content"] == "第一段正文。\n\n第二段正文。"
        assert body["choices"][0]["finish_reason"] == "stop"

    asyncio.run(_run_nonstream())
    cached_ns = response_cache.peek("gemini-4-carbon")
    assert cached_ns is not None
    assert cached_ns["text"] == "第一段正文。\n\n第二段正文。"
    assert cached_ns["finish_reason"] == "stop"

    # 2) 流式并行多段 final 解包并写缓存
    response_cache.clear()
    sse_chunks = [
        "data: "
        + json.dumps(
            {
                "id": "chatcmpl-s1",
                "object": "chat.completion.chunk",
                "created": 1700000001,
                "model": "gemini-4-neon",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_s0",
                                    "type": "function",
                                    "function": {
                                        "name": "final",
                                        "arguments": json.dumps(
                                            {"idx": 0, "content": "流式段一。", "more": True},
                                            ensure_ascii=False,
                                        ),
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            ensure_ascii=False,
        )
        + "\n\n",
        "data: "
        + json.dumps(
            {
                "id": "chatcmpl-s1",
                "object": "chat.completion.chunk",
                "created": 1700000001,
                "model": "gemini-4-neon",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 1,
                                    "id": "call_s1",
                                    "type": "function",
                                    "function": {
                                        "name": "final",
                                        "arguments": json.dumps(
                                            {"idx": 1, "content": "流式段二。", "more": False},
                                            ensure_ascii=False,
                                        ),
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            ensure_ascii=False,
        )
        + "\n\n",
        "data: "
        + json.dumps(
            {
                "id": "chatcmpl-s1",
                "object": "chat.completion.chunk",
                "created": 1700000001,
                "model": "gemini-4-neon",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            },
            ensure_ascii=False,
        )
        + "\n\n",
        "data: [DONE]\n\n",
    ]

    async def _run_stream():
        async def _src():
            for c in sse_chunks:
                yield c.encode("utf-8")

        resp = StreamingResponse(_src(), media_type="text/event-stream")
        wrapped = await _wrap_segmented_response(resp, "流式扛截断-gemini-4-neon", True)
        collected = b""
        async for part in wrapped.body_iterator:
            collected += part if isinstance(part, (bytes, bytearray)) else str(part).encode("utf-8")
        text_out = collected.decode("utf-8")
        assert "流式段一。" in text_out
        assert "流式段二。" in text_out
        assert '"finish_reason": "stop"' in text_out

    asyncio.run(_run_stream())
    cached_s = response_cache.peek("gemini-4-neon")
    assert cached_s is not None
    assert cached_s["text"] == "流式段一。\n\n流式段二。"
    assert cached_s["finish_reason"] == "stop"


def test_segmented_unwrap_preserves_blank_lines_and_avoids_duplicate_newlines():
    """段内空行必须完整保留；相邻分段自带换行时不重复叠加成多余空行。"""
    # 非流式：段内含 \n\n，且段尾已带 \n 或 \n\n
    payload = {
        "id": "chatcmpl-nl",
        "object": "chat.completion",
        "created": 1700000002,
        "model": "gemini-4-carbon",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c0",
                            "type": "function",
                            "function": {
                                "name": "final",
                                "arguments": json.dumps(
                                    {"idx": 0, "content": "第一段。\n\n第二段。\n", "more": True},
                                    ensure_ascii=False,
                                ),
                            },
                        },
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "final",
                                "arguments": json.dumps(
                                    {"idx": 1, "content": "第三段。\n\n", "more": True},
                                    ensure_ascii=False,
                                ),
                            },
                        },
                        {
                            "id": "c2",
                            "type": "function",
                            "function": {
                                "name": "final",
                                "arguments": json.dumps(
                                    {"idx": 2, "content": "\n第四段。\n\n第五段。", "more": False},
                                    ensure_ascii=False,
                                ),
                            },
                        },
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    unwrapped = json.loads(
        reply_tool.unwrap_nonstream_response(
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "流式扛截断-gemini-4-carbon",
        ).decode("utf-8")
    )
    assert (
        unwrapped["choices"][0]["message"]["content"]
        == "第一段。\n\n第二段。\n\n第三段。\n\n\n第四段。\n\n第五段。"
    )

    # 流式：跨分片保留段内 \n\n，段间不重复叠加
    u = reply_tool.SseSegmentedUnwrapper("流式扛截断-gemini-4-carbon")
    for idx, content in enumerate(
        ["第一段。\n\n第二段。\n", "第三段。\n\n", "第四段。\n\n第五段。"]
    ):
        frame = (
            "data: "
            + json.dumps(
                {
                    "id": "chatcmpl-s-nl",
                    "object": "chat.completion.chunk",
                    "created": 1700000002,
                    "model": "gemini-4-carbon",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": idx,
                                        "id": f"call_{idx}",
                                        "type": "function",
                                        "function": {
                                            "name": "final",
                                            "arguments": json.dumps(
                                                {"idx": idx, "content": content, "more": idx < 2},
                                                ensure_ascii=False,
                                            ),
                                        },
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                },
                ensure_ascii=False,
            )
            + "\n\n"
        )
        u.feed(frame.encode("utf-8"))
    u.feed(b"data: [DONE]\n\n")
    u.finish()
    assert u.collected_text == "第一段。\n\n第二段。\n\n第三段。\n\n第四段。\n\n第五段。"
