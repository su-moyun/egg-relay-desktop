"""思考控制、联网搜索与 grounding 元数据兼容层单元测试。"""

from __future__ import annotations

import asyncio
import json

import pytest

from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application import openai_compat
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.application.search_settings import strip_search_tools_openai
from aistudio_api.infrastructure.gateway.grounding import (
    GroundingAccumulator,
    build_openai_annotations,
    merge_grounding_metadata,
)
from aistudio_api.infrastructure.gateway.wire_parser import (
    WIRE_CANDIDATE_GROUNDING_METADATA,
    parse_response_chunk,
    parse_text_output,
)


@pytest.fixture(autouse=True)
def _allow_search(monkeypatch: pytest.MonkeyPatch):
    from aistudio_api.application import search_settings

    monkeypatch.setattr(
        search_settings, "is_web_search_allowed", lambda api_key=None: True
    )


def _openai_body(**overrides):
    body = {
        "model": "gemini-4-argon",
        "messages": [{"role": "user", "content": "hi"}],
    }
    body.update(overrides)
    return body


def _collect_stream(chunks, model="gemini-4-argon", **kwargs):
    async def _run():
        return [
            frame
            async for frame in openai_compat.openai_stream(chunks, model, **kwargs)
        ]

    return asyncio.run(_run())


def _sse_payloads(frames):
    payloads = []
    for frame in frames:
        text = frame.strip()
        if not text.startswith("data:"):
            continue
        body = text[5:].strip()
        if not body or body == "[DONE]":
            continue
        payloads.append(json.loads(body))
    return payloads


# ------------------------------------------------------------------ 1. OpenAI 思考请求转换


def test_openai_thinking_disabled_suppresses_reasoning():
    _, gemini, meta = openai_compat.openai_to_gemini_request(
        _openai_body(thinking={"type": "disabled"})
    )
    assert gemini["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": False,
        "thinkingBudget": 0,
    }
    assert meta["suppress_reasoning"] is True

    _, gemini2, meta2 = openai_compat.openai_to_gemini_request(
        _openai_body(thinking={"type": "disabled"}, include_thoughts=True)
    )
    assert gemini2["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingBudget": 0,
    }
    assert meta2["suppress_reasoning"] is False


def test_openai_thinking_enabled_with_budget_tokens():
    _, gemini, meta = openai_compat.openai_to_gemini_request(
        _openai_body(thinking={"type": "enabled", "budget_tokens": 2048})
    )
    assert gemini["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingBudget": 2048,
    }
    assert meta["suppress_reasoning"] is False

    _, gemini_neg, _ = openai_compat.openai_to_gemini_request(
        _openai_body(thinking={"type": "enabled", "budget_tokens": -1})
    )
    assert gemini_neg["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingBudget": -1,
    }

    _, gemini_zero, meta_zero = openai_compat.openai_to_gemini_request(
        _openai_body(thinking={"type": "enabled", "budget_tokens": 0})
    )
    assert gemini_zero["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": False,
        "thinkingBudget": 0,
    }
    assert meta_zero["suppress_reasoning"] is True


def test_openai_thinking_enabled_without_budget_defaults_to_high():
    _, gemini, meta = openai_compat.openai_to_gemini_request(
        _openai_body(thinking={"type": "enabled"})
    )
    assert gemini["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingLevel": "high",
    }
    assert meta["suppress_reasoning"] is False


def test_openai_thinking_adaptive_maps_reasoning_effort():
    _, gemini, meta = openai_compat.openai_to_gemini_request(
        _openai_body(thinking={"type": "adaptive", "reasoning_effort": "medium"})
    )
    assert gemini["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingLevel": "medium",
    }
    assert meta["suppress_reasoning"] is False

    _, gemini_default, _ = openai_compat.openai_to_gemini_request(
        _openai_body(thinking={"type": "adaptive"})
    )
    assert gemini_default["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingLevel": "high",
    }


def test_openai_reasoning_effort_none_disables_and_suppresses():
    _, gemini, meta = openai_compat.openai_to_gemini_request(
        _openai_body(reasoning_effort="none")
    )
    assert gemini["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": False,
        "thinkingBudget": 0,
    }
    assert meta["suppress_reasoning"] is True

    _, gemini_minimal, _ = openai_compat.openai_to_gemini_request(
        _openai_body(reasoning_effort="minimal")
    )
    assert gemini_minimal["generationConfig"]["thinkingConfig"] == {
        "thinkingLevel": "low"
    }


def test_openai_extra_body_thinking_and_google_thinking_config():
    _, gemini, meta = openai_compat.openai_to_gemini_request(
        _openai_body(
            extra_body={"thinking": {"type": "enabled", "budget_tokens": 512}}
        )
    )
    assert gemini["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingBudget": 512,
    }
    assert meta["suppress_reasoning"] is False

    _, gemini_google, meta_google = openai_compat.openai_to_gemini_request(
        _openai_body(
            extra_body={
                "google": {
                    "thinking_config": {
                        "includeThoughts": False,
                        "thinkingBudget": 1024,
                    }
                }
            }
        )
    )
    assert gemini_google["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": 1024,
        "includeThoughts": False,
    }
    assert meta_google["suppress_reasoning"] is True


def test_openai_include_thoughts_false_only_suppresses():
    _, gemini, meta = openai_compat.openai_to_gemini_request(
        _openai_body(include_thoughts=False)
    )
    assert gemini["generationConfig"]["thinkingConfig"] == {"includeThoughts": False}
    assert meta["suppress_reasoning"] is True

    _, gemini_none, meta_none = openai_compat.openai_to_gemini_request(_openai_body())
    assert "thinkingConfig" not in gemini_none.get("generationConfig", {})
    assert meta_none["suppress_reasoning"] is False


# ------------------------------------------------------------------ 2. Gemini 请求规范化


def test_normalize_gemini_thinking_wire_outputs(monkeypatch: pytest.MonkeyPatch):
    from aistudio_api.application import thinking_settings

    monkeypatch.setattr(thinking_settings, "level_for", lambda _model: "")

    cases = [
        ({"thinkingLevel": "NONE"}, [0, 0]),
        ({"thinkingLevel": "NONE", "includeThoughts": True}, [1, 0]),
        ({"includeThoughts": False}, [0]),
        ({"thinkingBudget": 2048}, [1, 2048]),
        ({"thinkingLevel": "HIGH"}, [1, None, None, 3]),
        ({"thinkingLevel": "HIGH", "mode": 0}, [0, None, None, 3]),
        ({}, None),
        ({"includeThoughts": True}, None),
    ]
    for thinking_config, expected in cases:
        req = GeminiGenerateContentRequest.model_validate(
            {
                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                "generationConfig": {"thinkingConfig": thinking_config},
            }
        )
        normalized = normalize_gemini_request(req, "models/gemini-3.8-flash")
        if expected is None:
            assert normalized.generation_config_overrides is None
        else:
            assert normalized.generation_config_overrides == {
                "thinking_config": expected
            }


def test_normalize_gemini_panel_off_and_explicit_client_config(
    monkeypatch: pytest.MonkeyPatch,
):
    from aistudio_api.application import thinking_settings

    monkeypatch.setattr(thinking_settings, "level_for", lambda _model: "off")

    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "generationConfig": {"temperature": 0.7},
        }
    )
    normalized = normalize_gemini_request(req, "models/gemini-3.8-flash")
    assert normalized.generation_config_overrides == {
        "temperature": 0.7,
        "thinking_config": [0, 0],
    }

    # 客户端显式 thinkingConfig 优先于面板 off
    req_explicit = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}},
        }
    )
    normalized_explicit = normalize_gemini_request(
        req_explicit, "models/gemini-3.8-flash"
    )
    assert normalized_explicit.generation_config_overrides == {
        "thinking_config": [1, None, None, 3]
    }

    # 显式 reasoning_effort 关闭值
    for effort in ("NONE", "OFF", "DISABLE", "DISABLED", "0"):
        req_effort = GeminiGenerateContentRequest.model_validate(
            {
                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                "generationConfig": {"temperature": 0.7},
                "reasoning_effort": effort,
            }
        )
        normalized_effort = normalize_gemini_request(
            req_effort, "models/gemini-3.8-flash"
        )
        assert normalized_effort.generation_config_overrides == {
            "temperature": 0.7,
            "thinking_config": [0, 0],
        }


# ------------------------------------------------------------------ 3. 隐藏思考输出


def _thinking_payload():
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"text": "hidden thinking", "thought": True},
                        {"text": "visible answer"},
                    ],
                },
                "finishReason": "STOP",
            }
        ]
    }


def test_gemini_to_openai_suppress_reasoning():
    normal = openai_compat.gemini_to_openai(_thinking_payload(), "gemini-4-argon")
    normal_msg = normal["choices"][0]["message"]
    assert normal_msg["reasoning_content"] == "hidden thinking"
    assert normal_msg["content"] == "visible answer"

    suppressed = openai_compat.gemini_to_openai(
        _thinking_payload(), "gemini-4-argon", suppress_reasoning=True
    )
    suppressed_msg = suppressed["choices"][0]["message"]
    assert "reasoning_content" not in suppressed_msg
    assert suppressed_msg["content"] == "visible answer"

    # 仅思考无正文：默认兜底成正文；隐藏时不触发兜底
    only_thought = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": "only thought", "thought": True}],
                },
                "finishReason": "STOP",
            }
        ]
    }
    fallback = openai_compat.gemini_to_openai(only_thought, "gemini-4-argon")
    assert fallback["choices"][0]["message"]["content"] == "only thought"
    assert "reasoning_content" not in fallback["choices"][0]["message"]

    hidden = openai_compat.gemini_to_openai(
        only_thought, "gemini-4-argon", suppress_reasoning=True
    )
    hidden_msg = hidden["choices"][0]["message"]
    assert hidden_msg["content"] == ""
    assert "reasoning_content" not in hidden_msg


def test_openai_stream_suppress_reasoning(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AISTUDIO_THINKING_AS_CONTENT", raising=False)

    def _sse(parts, finish=None):
        cand = {"content": {"role": "model", "parts": parts}}
        if finish:
            cand["finishReason"] = finish
        return "data: " + json.dumps({"candidates": [cand]}) + "\n\n"

    chunks = [
        _sse([{"text": "hidden thinking", "thought": True}]),
        _sse([{"text": "visible answer"}]),
        _sse([], finish="STOP"),
    ]

    normal_frames = _collect_stream(chunks)
    normal_payloads = _sse_payloads(normal_frames)
    assert any(
        p.get("choices")
        and p["choices"][0]["delta"].get("reasoning_content") == "hidden thinking"
        for p in normal_payloads
    )

    suppressed_frames = _collect_stream(chunks, suppress_reasoning=True)
    suppressed_text = "".join(suppressed_frames)
    assert "reasoning_content" not in suppressed_text
    assert "hidden thinking" not in suppressed_text
    suppressed_payloads = _sse_payloads(suppressed_frames)
    assert any(
        p.get("choices")
        and p["choices"][0]["delta"].get("content") == "visible answer"
        for p in suppressed_payloads
    )

    # 仅思考内容：隐藏时不得作为正文兜底泄漏
    thought_only = [
        _sse([{"text": "secret thought", "thought": True}]),
        _sse([], finish="STOP"),
    ]
    hidden_frames = _collect_stream(thought_only, suppress_reasoning=True)
    hidden_text = "".join(hidden_frames)
    assert "secret thought" not in hidden_text
    assert "reasoning_content" not in hidden_text


# ------------------------------------------------------------------ 4. 联网搜索工具


def _function_tool():
    return {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "get weather",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
            },
        },
    }


def test_web_search_options_alone_adds_google_search():
    _, gemini, _ = openai_compat.openai_to_gemini_request(
        _openai_body(web_search_options={})
    )
    assert gemini["tools"] == [{"googleSearch": {}}]
    assert "toolConfig" not in gemini


def test_web_search_options_with_function_tools_sets_server_side_flag():
    _, gemini, meta = openai_compat.openai_to_gemini_request(
        _openai_body(web_search_options={}, tools=[_function_tool()])
    )
    assert gemini["tools"] == [
        {
            "functionDeclarations": [
                {
                    "name": "get_weather",
                    "description": "get weather",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                    },
                }
            ]
        },
        {"googleSearch": {}},
    ]
    assert gemini["toolConfig"] == {
        "functionCallingConfig": {"mode": "AUTO"},
        "includeServerSideToolInvocations": True,
    }
    assert meta["declared_tools"] == ["get_weather"]


@pytest.mark.parametrize(
    "tool_type",
    ["web_search_preview", "web_search_preview_2025_03_11", "web_search_20250305"],
)
def test_web_search_preview_tool_types_map_to_google_search(tool_type: str):
    _, gemini, _ = openai_compat.openai_to_gemini_request(
        _openai_body(tools=[{"type": tool_type}])
    )
    assert gemini["tools"] == [{"googleSearch": {}}]
    assert "toolConfig" not in gemini


def test_web_search_deduplicates_google_search():
    _, gemini, _ = openai_compat.openai_to_gemini_request(
        _openai_body(
            web_search_options={},
            tools=[{"type": "web_search"}, {"googleSearch": {}}],
        )
    )
    assert gemini["tools"] == [{"googleSearch": {}}]


def test_strip_search_tools_openai_when_disabled(monkeypatch: pytest.MonkeyPatch):
    from aistudio_api.application import search_settings

    monkeypatch.setattr(
        search_settings, "is_web_search_allowed", lambda api_key=None: False
    )
    body = _openai_body(
        web_search_options={},
        tools=[
            {"type": "web_search_preview"},
            {"type": "web_search_preview_2025_03_11"},
            {"type": "web_search_20250305"},
            _function_tool(),
        ],
    )
    stripped = strip_search_tools_openai(body)
    assert "web_search_options" not in stripped
    assert stripped["tools"] == [_function_tool()]

    _, gemini, _ = openai_compat.openai_to_gemini_request(body)
    assert gemini["tools"] == [
        {
            "functionDeclarations": [
                {
                    "name": "get_weather",
                    "description": "get weather",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                    },
                }
            ]
        }
    ]
    assert gemini["toolConfig"] == {"functionCallingConfig": {"mode": "AUTO"}}


# ------------------------------------------------------------------ 5. Grounding 与 annotations


def test_grounding_accumulator_incremental_deltas():
    wire1 = [
        ["rendered-1", "sdk-1"],
        [[["https://a.example/1", "Title A"]]],
        [[[0, 0, 3, "abc"], [0], [0.9]]],
        None,
        ["query one"],
    ]
    wire2 = [
        ["rendered-2", "sdk-2"],
        [
            [["https://b.example/2", "Title B"]],
            [["https://a.example/1", "Title A"]],
        ],
        # slot 0 (from wire1) = Title A (idx 0), slot 1 = Title B (idx 1), slot 2 = Title A (idx 0)
        [[[0, 0, 2, "ab"], [1, 0, 2], [0.8, 0.7, 0.6]]],
        None,
        ["query two", "query one"],
    ]
    acc = GroundingAccumulator()
    delta1 = acc.add(wire1)
    assert delta1 == {
        "searchEntryPoint": {"renderedContent": "rendered-1", "sdkBlob": "sdk-1"},
        "groundingChunks": [{"web": {"uri": "https://a.example/1", "title": "Title A"}}],
        "groundingSupports": [
            {
                "segment": {
                    "partIndex": 0,
                    "startIndex": 0,
                    "endIndex": 3,
                    "text": "abc",
                },
                "groundingChunkIndices": [0],
                "confidenceScores": [0.9],
            }
        ],
        "webSearchQueries": ["query one"],
    }

    delta2 = acc.add(wire2)
    assert delta2 == {
        "searchEntryPoint": {"renderedContent": "rendered-2", "sdkBlob": "sdk-2"},
        "groundingChunks": [{"web": {"uri": "https://b.example/2", "title": "Title B"}}],
        "groundingSupports": [
            {
                "segment": {
                    "partIndex": 0,
                    "startIndex": 0,
                    "endIndex": 2,
                    "text": "ab",
                },
                "groundingChunkIndices": [1, 0],
            }
        ],
        "webSearchQueries": ["query two"],
    }
    assert acc.add(wire2) is None
    assert acc.to_dict() == {
        "searchEntryPoint": {"renderedContent": "rendered-2", "sdkBlob": "sdk-2"},
        "groundingChunks": [
            {"web": {"uri": "https://a.example/1", "title": "Title A"}},
            {"web": {"uri": "https://b.example/2", "title": "Title B"}},
        ],
        "groundingSupports": [
            {
                "segment": {
                    "partIndex": 0,
                    "startIndex": 0,
                    "endIndex": 3,
                    "text": "abc",
                },
                "groundingChunkIndices": [0],
                "confidenceScores": [0.9],
            },
            {
                "segment": {
                    "partIndex": 0,
                    "startIndex": 0,
                    "endIndex": 2,
                    "text": "ab",
                },
                "groundingChunkIndices": [1, 0],
            },
        ],
        "webSearchQueries": ["query one", "query two"],
    }


def test_grounding_accumulator_omits_mismatched_confidence():
    wire = [
        None,
        [[["https://a.example/1", None]]],
        [[[0, 0, 1, "a"], [0], [0.5, 0.6]]],
    ]
    acc = GroundingAccumulator()
    delta = acc.add(wire)
    assert delta is not None
    support = delta["groundingSupports"][0]
    assert support["groundingChunkIndices"] == [0]
    assert "confidenceScores" not in support
    assert delta["groundingChunks"] == [{"web": {"uri": "https://a.example/1"}}]


def _candidate_wire(text: str, grounding_wire: list[object] | None = None):
    raw_content = [[[None, text]], "model"]
    raw_candidate: list[object] = [raw_content, 1, None, None, None, None, None]
    if grounding_wire is not None:
        while len(raw_candidate) <= WIRE_CANDIDATE_GROUNDING_METADATA:
            raw_candidate.append(None)
        raw_candidate[WIRE_CANDIDATE_GROUNDING_METADATA] = grounding_wire
    return [raw_candidate]


def test_parse_response_chunk_and_text_output_with_grounding():
    grounding_wire = [
        ["rendered", "sdk"],
        [[["https://a.example/1", "Title A"]]],
        [[[0, 0, 5, "hello"], [0], [0.9]]],
        None,
        ["q1"],
    ]
    chunk = [_candidate_wire("hello", grounding_wire)]
    parsed = parse_response_chunk(chunk)
    assert parsed.text == "hello"
    assert parsed.raw_grounding == grounding_wire
    assert parsed.grounding_metadata == {
        "searchEntryPoint": {"renderedContent": "rendered", "sdkBlob": "sdk"},
        "groundingChunks": [{"web": {"uri": "https://a.example/1", "title": "Title A"}}],
        "groundingSupports": [
            {
                "segment": {
                    "partIndex": 0,
                    "startIndex": 0,
                    "endIndex": 5,
                    "text": "hello",
                },
                "groundingChunkIndices": [0],
                "confidenceScores": [0.9],
            }
        ],
        "webSearchQueries": ["q1"],
    }

    raw = json.dumps([[ [_candidate_wire("hello", grounding_wire)] ]])
    output = parse_text_output(raw)
    assert output.text == "hello"
    assert output.grounding_metadata == parsed.grounding_metadata


def test_build_openai_annotations_utf8_offsets_and_part_alignment():
    grounding = {
        "groundingChunks": [
            {"web": {"uri": "https://a.example/1", "title": "Title A"}},
            {"web": {"uri": "https://b.example/2"}},
        ],
        "groundingSupports": [
            {
                "segment": {
                    "partIndex": 1,
                    "startIndex": 3,
                    "endIndex": 9,
                    "text": "好世",
                },
                "groundingChunkIndices": [0],
            },
            {
                "segment": {
                    "partIndex": 1,
                    "startIndex": 3,
                    "endIndex": 9,
                    "text": "好世",
                },
                "groundingChunkIndices": [0],
            },
            {
                "segment": {
                    "partIndex": 1,
                    "startIndex": 0,
                    "endIndex": 12,
                    "text": "你好世界",
                },
                "groundingChunkIndices": [1],
            },
            # 非法 UTF-8 边界（切在多字节字符中间）应跳过
            {
                "segment": {"partIndex": 1, "startIndex": 1, "endIndex": 6},
                "groundingChunkIndices": [0],
            },
            # segment.text 不匹配应跳过
            {
                "segment": {
                    "partIndex": 1,
                    "startIndex": 3,
                    "endIndex": 9,
                    "text": "不对",
                },
                "groundingChunkIndices": [0],
            },
        ],
    }
    parts = [
        {"text": "思考内容", "thought": True},
        {"text": "你好世界abc"},
    ]
    annotations = build_openai_annotations(grounding, parts)
    assert annotations == [
        {
            "type": "url_citation",
            "url_citation": {
                "url": "https://a.example/1",
                "title": "Title A",
                "start_index": 1,
                "end_index": 3,
            },
        },
        {
            "type": "url_citation",
            "url_citation": {
                "url": "https://b.example/2",
                "title": "",
                "start_index": 0,
                "end_index": 4,
            },
        },
    ]
    assert build_openai_annotations(None, parts) == []

    # 多段可见文本 part 时，后续 part 的字符偏移需累加前面可见文本长度
    multi_parts = [
        {"text": "思考", "thought": True},
        {"text": "前缀"},
        {"text": "世界"},
    ]
    multi_grounding = {
        "groundingChunks": [
            {"web": {"uri": "https://c.example/3", "title": "Title C"}}
        ],
        "groundingSupports": [
            {
                "segment": {
                    "partIndex": 2,
                    "startIndex": 0,
                    "endIndex": 6,
                    "text": "世界",
                },
                "groundingChunkIndices": [0],
            }
        ],
    }
    assert build_openai_annotations(multi_grounding, multi_parts) == [
        {
            "type": "url_citation",
            "url_citation": {
                "url": "https://c.example/3",
                "title": "Title C",
                "start_index": 2,
                "end_index": 4,
            },
        }
    ]


def test_gemini_to_openai_emits_annotations():
    payload = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": "你好世界abc"}]},
                "finishReason": "STOP",
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"uri": "https://a.example/1", "title": "Title A"}}
                    ],
                    "groundingSupports": [
                        {
                            "segment": {
                                "partIndex": 0,
                                "startIndex": 3,
                                "endIndex": 9,
                                "text": "好世",
                            },
                            "groundingChunkIndices": [0],
                        }
                    ],
                },
            }
        ]
    }
    result = openai_compat.gemini_to_openai(payload, "gemini-4-argon")
    assert result["choices"][0]["message"]["annotations"] == [
        {
            "type": "url_citation",
            "url_citation": {
                "url": "https://a.example/1",
                "title": "Title A",
                "start_index": 1,
                "end_index": 3,
            },
        }
    ]


def test_openai_stream_merges_incremental_grounding_and_emits_annotations():
    def _sse(parts, grounding=None, finish=None):
        cand: dict[str, object] = {
            "content": {"role": "model", "parts": parts}
        }
        if grounding is not None:
            cand["groundingMetadata"] = grounding
        if finish:
            cand["finishReason"] = finish
        return "data: " + json.dumps({"candidates": [cand]}) + "\n\n"

    delta1 = {
        "groundingChunks": [
            {"web": {"uri": "https://a.example/1", "title": "Title A"}}
        ],
        "groundingSupports": [
            {
                "segment": {
                    "partIndex": 0,
                    "startIndex": 0,
                    "endIndex": 6,
                    "text": "你好",
                },
                "groundingChunkIndices": [0],
            }
        ],
        "webSearchQueries": ["q1"],
    }
    delta2 = {
        "groundingChunks": [
            {"web": {"uri": "https://b.example/2", "title": "Title B"}}
        ],
        "groundingSupports": [
            {
                "segment": {
                    "partIndex": 0,
                    "startIndex": 6,
                    "endIndex": 12,
                    "text": "世界",
                },
                "groundingChunkIndices": [1],
            }
        ],
        "webSearchQueries": ["q2", "q1"],
    }
    chunks = [
        _sse([{"text": "你好"}], grounding=delta1),
        _sse([{"text": "世界abc"}], grounding=delta2, finish="STOP"),
    ]
    frames = _collect_stream(chunks)
    payloads = _sse_payloads(frames)
    annotation_payloads = [
        p["choices"][0]["delta"]["annotations"]
        for p in payloads
        if p.get("choices") and "annotations" in p["choices"][0]["delta"]
    ]
    assert annotation_payloads == [
        [
            {
                "type": "url_citation",
                "url_citation": {
                    "url": "https://a.example/1",
                    "title": "Title A",
                    "start_index": 0,
                    "end_index": 2,
                },
            },
            {
                "type": "url_citation",
                "url_citation": {
                    "url": "https://b.example/2",
                    "title": "Title B",
                    "start_index": 2,
                    "end_index": 4,
                },
            },
        ]
    ]
    # annotations 必须在 finish chunk 之前发出
    finish_index = next(
        i
        for i, p in enumerate(payloads)
        if p.get("choices") and p["choices"][0].get("finish_reason")
    )
    annotation_index = next(
        i
        for i, p in enumerate(payloads)
        if p.get("choices") and "annotations" in p["choices"][0]["delta"]
    )
    assert annotation_index < finish_index


def test_merge_grounding_metadata():
    base = {
        "searchEntryPoint": {"renderedContent": "old"},
        "groundingChunks": [{"web": {"uri": "https://a.example/1"}}],
        "groundingSupports": [{"segment": {"partIndex": 0}}],
        "webSearchQueries": ["q1"],
    }
    delta = {
        "searchEntryPoint": {"renderedContent": "new"},
        "groundingChunks": [{"web": {"uri": "https://b.example/2"}}],
        "groundingSupports": [{"segment": {"partIndex": 1}}],
        "webSearchQueries": ["q2", "q1"],
    }
    merged = merge_grounding_metadata(base, delta)
    assert merged == {
        "searchEntryPoint": {"renderedContent": "new"},
        "groundingChunks": [
            {"web": {"uri": "https://a.example/1"}},
            {"web": {"uri": "https://b.example/2"}},
        ],
        "groundingSupports": [
            {"segment": {"partIndex": 0}},
            {"segment": {"partIndex": 1}},
        ],
        "webSearchQueries": ["q1", "q2"],
    }
    assert merge_grounding_metadata(None, None) is None
    assert merge_grounding_metadata(base, None) == base
    assert merge_grounding_metadata(None, delta) == delta
