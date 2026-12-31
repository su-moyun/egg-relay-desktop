"""OpenAI 兼容路由：/v1/chat/completions、/v1/models。

内部完全复用 Gemini 服务层（账号轮换、WAA 签名、抗截断、强制工具保障），
只在出入口做协议翻译。错误也按 OpenAI 形状返回，避免客户端解析失败。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import aclosing
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from aistudio_api.application.model_alias import split_model_alias
from aistudio_api.application import moon_upstream, reply_tool, request_log, response_cache
from aistudio_api.application.api_service_gemini import (
    _RequestStreamingResponse,
    _do_generate_content,
    handle_gemini_generate_content,
)
from aistudio_api.application.openai_compat import (
    _FINISH_MAP,
    _chunk,
    _split_parts,
    gemini_to_openai,
    openai_stream,
    openai_to_gemini_request,
    sse,
)
from aistudio_api.application.tool_guard import apply_forced_tool_hint
from aistudio_api.application.transport_tool import (
    prepare_transport_tool,
    restore_transport_response,
    stream_with_transport_tool,
)
from aistudio_api.application.output_policy import apply_output_policy
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.utils.logger import get_logger

from .dependencies import _extract_request_token, get_client, get_runtime_state
from .schemas import GeminiGenerateContentRequest
from .state import RuntimeState

logger = get_logger("routes.openai")
router = APIRouter()


def _stream_preflight_seconds() -> float:
    """流式首包预检窗口（秒）：窗口内若直接报错，返回真实 HTTP 错误码而非 200。"""
    raw = (os.getenv("AISTUDIO_STREAM_PREFLIGHT_SEC") or "").strip()
    if not raw:
        return 8.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 8.0


def _upstream_model_prefix(is_segmented: bool, mode: str | None) -> str:
    """独立上游请求要带在模型名前的别名前缀。

    - 分段回复（流式扛截断-）：交给上游自己的「流式扛截断-」模型跑多轮，
      本地不再注入 final 工具、也不再解包；
    - 工具包裹（抗截断-）：沿用原来的「抗截断-」透传；
    - 其余：原样。
    """
    if is_segmented:
        return reply_tool.SEGMENTED_PREFIX
    if mode == "transport_tool":
        return "抗截断-"
    return ""


def _extract_sse_error(chunk: str) -> tuple[int, str, str] | None:
    """识别 openai_stream 产出的单帧 SSE error 载荷。"""
    text = chunk.strip()
    if not text.startswith("data:"):
        return None
    body = text[5:].strip()
    if not body or body == "[DONE]":
        return None
    try:
        obj = json.loads(body)
    except ValueError:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("error"), dict):
        return None
    err = obj["error"]
    raw_code = err.get("code")
    code = int(raw_code) if isinstance(raw_code, int) and raw_code >= 400 else 502
    err_type = str(err.get("type") or "upstream_error")
    msg = str(err.get("message") or "上游返回错误")
    return code, err_type, msg


def _openai_error(status: int, message: str, err_type: str = "invalid_request_error"):
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": err_type, "code": status}},
    )


def _payload_has_content(payload: dict[str, Any]) -> bool:
    """判断 Gemini 响应里是否有可交付内容（正文 / 思考 / 工具调用 / 图片）。"""
    for candidate in payload.get("candidates") or []:
        content = candidate.get("content") if isinstance(candidate, dict) else None
        for part in (content or {}).get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("text"):
                return True
            if part.get("functionCall") or part.get("inlineData"):
                return True
    return False


_BLOCK_FINISH = {
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "IMAGE_SAFETY",
}


def _is_blocked(payload: dict[str, Any]) -> bool:
    """被安全策略拦截不是「空回复」，要原样返回 content_filter，不能当错误重试。"""
    feedback = payload.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        return True
    for candidate in payload.get("candidates") or []:
        if isinstance(candidate, dict) and str(
            candidate.get("finishReason") or ""
        ).upper() in _BLOCK_FINISH:
            return True
    return False


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _localize_openai_error_message(exc: Exception, msg: str) -> str:
    """把 OpenAI 兼容层常见英文报错包装成「中文原因 + 解决方案（原始信息）」。

    注意：只处理返回给客户端的文案，不改变 classify_gemini_error_payload 的返回值。
    """
    from aistudio_api.domain.errors import (
        AccountRestrictedError,
        AccountVerificationRequiredError,
        AuthError,
        RequestError,
        SessionExpiredError,
        TransportError,
        UsageLimitExceeded,
    )

    text = (msg or "").strip()
    low = text.lower()
    if not text:
        return text
    if "解决方案：" in text:
        return text

    if isinstance(exc, SessionExpiredError) or (
        "all accounts have expired sessions" in low
    ):
        reason = "所有账号的登录会话均已过期（Cookie 失效或缺少有效登录态）。"
        solution = (
            "请重新导入有效的账号 Cookie（更新登录态）后重试；"
            "若仍提示过期，请确认账号在浏览器中仍处于登录状态且未被风控登出。"
        )
    elif isinstance(exc, AccountVerificationRequiredError):
        reason = "账号需要先在 AI Studio 完成身份验证。"
        solution = (
            "请在浏览器登录该 Google 账号并访问 aistudio.google.com/verify-account "
            "完成验证，然后重新导入 Cookie 后重试。"
        )
    elif isinstance(exc, AccountRestrictedError):
        reason = "账号或所在地区被上游服务限制。"
        solution = (
            "请更换网络节点/代理地区或更换其他可用账号；"
            "并确认账号未被 Google 服务级限制。"
        )
    elif isinstance(exc, AuthError):
        reason = "账号认证或权限校验失败。"
        solution = (
            "请检查或重新导入有效的账号 Cookie，确认账号有权限访问该模型且未受地区/服务限制，"
            "必要时切换或新增其他账号。"
        )
    elif isinstance(exc, UsageLimitExceeded):
        reason = (
            "账号触发日配额耗尽。" if ("daily" in low or "per day" in low) else "账号触发用量限制或配额耗尽。"
        )
        solution = (
            "请稍后重试、降低请求频率或并发；若为日配额耗尽，请等待配额重置，"
            "或切换/添加其他可用账号。"
        )
    elif isinstance(exc, TransportError):
        reason = "与上游 Google 服务的传输连接失败或中断。"
        solution = (
            "请稍后重试；若持续失败，请检查本机网络/代理能否稳定访问 Google，"
            "并确认网关服务与签名组件（如 waa-signer）运行正常。"
        )
    elif isinstance(exc, RequestError):
        if exc.status == 429 or "quota" in low or "rate limit" in low:
            reason = "上游配额耗尽或请求过于频繁。"
            solution = (
                "请稍后重试、降低请求频率或并发；必要时切换/添加其他可用账号。"
            )
        elif exc.status in (401, 403):
            reason = "账号认证失败或没有访问权限。"
            solution = (
                "请检查或重新导入有效的账号 Cookie，并确认账号可访问该模型。"
            )
        elif exc.status in (502, 503, 504):
            reason = "上游服务繁忙或暂时不可用。"
            solution = "请稍后重试、降低请求频率，或切换模型/账号。"
        else:
            reason = "上游拒绝了本次请求。"
            solution = (
                "请检查请求参数与模型名是否正确；若为账号或地区问题，请更换账号/代理节点。"
            )
    elif isinstance(exc, ValueError):
        reason = "请求参数无效或不受支持。"
        solution = (
            "请检查模型名、messages 内容格式（图片需为 base64 data URL）、"
            "工具与函数调用参数是否符合 OpenAI 兼容规范后重试。"
        )
    elif text and not _has_cjk(text):
        reason = "上游请求失败。"
        solution = (
            "请稍后重试；若持续失败，请查看原始信息并检查请求参数、账号状态与网络/代理设置。"
        )
    else:
        return text

    return f"{reason}解决方案：{solution}（原始信息：{text}）"


def _localize_request_value_error(message: str) -> str:
    """openai_to_gemini_request 的 ValueError 若为纯英文，补充中文原因与解决方案。"""
    text = (message or "").strip()
    if not text:
        return "请求参数无效。解决方案：请检查请求体是否为合法 OpenAI 格式后重试。"
    if _has_cjk(text) or "解决方案：" in text:
        return text
    return (
        f"请求参数无效：{text}。"
        "解决方案：请检查 messages 是否为空、content 类型是否合法、图片是否为 base64 data URL，"
        "以及 tools/工具调用参数是否符合 OpenAI 兼容格式后重试。"
    )


def _as_message(exc: Exception) -> tuple[int, str, str]:
    from aistudio_api.application.api_service_gemini import (
        classify_gemini_error_payload,
    )

    code, msg, status_str = classify_gemini_error_payload(exc)
    msg = _localize_openai_error_message(exc, msg)
    err_type = {
        "UNAUTHENTICATED": "authentication_error",
        "PERMISSION_DENIED": "permission_error",
        "RESOURCE_EXHAUSTED": "rate_limit_error",
        "INVALID_ARGUMENT": "invalid_request_error",
    }.get(status_str, "api_error")
    return code, msg, err_type


async def _wrap_segmented_response(
    resp: Response,
    display_model: str,
    stream: bool,
) -> Response:
    """将上游返回的 final 工具调用还原成普通文本响应。"""
    if getattr(resp, "status_code", 200) >= 400:
        return resp
    if not stream:
        raw = getattr(resp, "body", b"")
        if not isinstance(raw, (bytes, bytearray)):
            return resp
        unwrapped = reply_tool.unwrap_nonstream_response(bytes(raw), requested_model=display_model)
        try:
            parsed = json.loads(unwrapped.decode("utf-8"))
            if isinstance(parsed, dict) and not parsed.get("error"):
                choices = parsed.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    text = msg.get("content") if isinstance(msg, dict) else None
                    if isinstance(text, str) and text:
                        response_cache.save(
                            response_cache.normalize_model(display_model),
                            text,
                            finish_reason=str(choices[0].get("finish_reason") or "stop"),
                            usage=parsed.get("usage") if isinstance(parsed.get("usage"), dict) else None,
                        )
        except Exception:  # noqa: BLE001
            pass
        headers = {
            k: v for k, v in resp.headers.items()
            if k.lower() not in {"content-length", "content-encoding"}
        }
        return Response(
            content=unwrapped,
            status_code=resp.status_code,
            media_type="application/json",
            headers=headers,
        )

    body_iter = getattr(resp, "body_iterator", None)
    if body_iter is None:
        return resp
    unwrapper = reply_tool.SseSegmentedUnwrapper(requested_model=display_model)

    async def _unwrapped_sse():
        try:
            async for chunk in body_iter:
                raw_chunk = (
                    bytes(chunk)
                    if isinstance(chunk, (bytes, bytearray))
                    else str(chunk).encode("utf-8")
                )
                out = unwrapper.feed(raw_chunk)
                if out:
                    yield out
            tail = unwrapper.finish()
            if tail:
                yield tail
            if not unwrapper.saw_error and unwrapper.collected_text:
                response_cache.save(
                    response_cache.normalize_model(display_model),
                    unwrapper.collected_text,
                    finish_reason=unwrapper.finish_reason or "stop",
                    usage=unwrapper.usage,
                )
        finally:
            if hasattr(body_iter, "aclose"):
                await body_iter.aclose()

    headers = {
        k: v for k, v in resp.headers.items()
        if k.lower() not in {"content-length", "content-encoding"}
    }
    headers.setdefault("Cache-Control", "no-cache")
    headers.setdefault("X-Accel-Buffering", "no")
    return StreamingResponse(
        _unwrapped_sse(),
        status_code=resp.status_code,
        media_type="text/event-stream",
        headers=headers,
    )


def _cached_openai_response(
    model_name: str, cached: dict[str, Any], stream: bool
) -> Response:
    payload = response_cache.build_gemini_payload(
        cached["text"], cached.get("finish_reason"), cached.get("usage")
    )
    if not stream:
        return JSONResponse(
            content=gemini_to_openai(payload, model_name),
            headers={"X-Aistudio-Cache": "hit"},
        )

    async def _cached_sse():
        text = cached["text"]
        if text:
            yield sse(_chunk(model_name, {"content": text}))
        yield sse(
            _chunk(
                model_name,
                {},
                _FINISH_MAP.get(str(cached.get("finish_reason") or "STOP").upper(), "stop"),
            )
        )
        if cached.get("usage"):
            yield sse(
                {
                    "id": "chatcmpl-stream",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model_name,
                    "choices": [],
                    "usage": cached["usage"],
                }
            )
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        _cached_sse(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Aistudio-Cache": "hit",
        },
    )


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    runtime_state: RuntimeState = Depends(get_runtime_state),
):
    try:
        body: Any = await request.json()
    except Exception:
        return _openai_error(400, "请求体不是合法 JSON")
    if not isinstance(body, dict):
        return _openai_error(400, "请求体必须是 JSON 对象")

    orig_model = str(body.get("model") or "")
    req_api_key = _extract_request_token(request)
    stream = bool(body.get("stream"))
    _, is_cache_model = response_cache.split_cache_model(orig_model)
    if is_cache_model:
        lookup_model = response_cache.normalize_model(orig_model)
        cached = response_cache.peek(lookup_model)
        if not cached or not cached.get("text"):
            return _openai_error(
                404,
                f"模型 {lookup_model} 暂无本地直连缓存，请先直连请求一次后再使用「{orig_model}」",
            )
        logger.info(
            "响应缓存命中(缓存模型·OpenAI): model=%s -> %s, %d 字",
            orig_model,
            lookup_model,
            len(cached["text"]),
        )
        return _cached_openai_response(orig_model, cached, stream)

    segmented_real, is_segmented = reply_tool.split_segmented_model(orig_model)
    segmented_injected = False
    # 独立上游自带「流式扛截断-」模型（上游内部自己会跑完 final 工具的多轮循环）。
    # 命中独立上游时不再本地注入/解包单轮工具，直接把「流式扛截断-」前缀透传给上游处理。
    upstream_handles_segmented = is_segmented and (
        moon_upstream.match_upstream(split_model_alias(segmented_real)[0]) is not None
    )
    if is_segmented:
        body = dict(body)
        body["model"] = segmented_real
        if not upstream_handles_segmented:
            raw_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            injected_bytes, segmented_injected = reply_tool.inject_reply_tool(
                raw_bytes, real_model=segmented_real
            )
            if segmented_injected:
                body = json.loads(injected_bytes.decode("utf-8"))

    raw_model = str(body.get("model") or "")
    real_model, mode = split_model_alias(raw_model)
    stream = bool(body.get("stream"))
    matched_upstream = moon_upstream.match_upstream(real_model)
    if matched_upstream is not None:
        uname = str(matched_upstream.get("name") or matched_upstream.get("id") or "upstream")
        tier = str(matched_upstream.get("prefix") or "").rstrip("-") or "upstream"
        request_log.set_request_account(
            f"upstream:{matched_upstream['id']}", f"{uname}独立上游", tier=tier
        )
        from aistudio_api.application import search_settings

        up_body = search_settings.strip_search_tools_openai(body, api_key=req_api_key)
        up_prefix = _upstream_model_prefix(is_segmented, mode)
        resp = await moon_upstream.forward_openai_chat(
            up_body, real_model, upstream=matched_upstream, upstream_prefix=up_prefix
        )
        if is_segmented and segmented_injected:
            return await _wrap_segmented_response(resp, orig_model, stream)
        return resp

    client = get_client()
    try:
        model, gemini_payload, _meta = openai_to_gemini_request(body, api_key=req_api_key)
    except ValueError as exc:
        return _openai_error(400, _localize_request_value_error(str(exc)))

    # 先剥别名：轮换与上游调用都用真实模型名
    real_model, mode = split_model_alias(model)
    if real_model != model:
        logger.debug("模型别名: %s → %s（抗截断=%s）", model, real_model, mode)
    model = real_model

    # 命中「重放缓存」：直接把缓存正文按 OpenAI 形状返回，不打上游
    cached = response_cache.take(model)
    if cached:
        logger.info("响应缓存命中(重放·OpenAI): model=%s, %d 字", model, len(cached["text"]))
        return _cached_openai_response(model, cached, stream)

    if mode != "transport_tool":
        hinted, applied = apply_forced_tool_hint(gemini_payload)
        if applied is not None:
            gemini_payload = hinted
    gemini_payload, enforced = apply_output_policy(gemini_payload, model=model)
    if enforced:
        logger.debug("OpenAI 兼容层输出长度策略: %s → maxOutputTokens=%d", model, enforced)
    model_path = model if model.startswith("models/") else f"models/{model}"

    transport_name: str | None = None
    if mode == "transport_tool":
        gemini_payload, transport_name = prepare_transport_tool(gemini_payload)

    if not stream:
        # 重试与切号预算由 _do_generate_content 内部统一控制，外层不再二次套循环放大。
        try:
            req = GeminiGenerateContentRequest.model_validate(gemini_payload)
            res = await _do_generate_content(model_path, req, client)
            payload = res.model_dump(by_alias=True, exclude_none=True)
            if transport_name:
                payload = restore_transport_response(payload, transport_name)
        except Exception as exc:  # noqa: BLE001
            code, msg, err_type = _as_message(exc)
            return _openai_error(code, msg, err_type)
        if not _payload_has_content(payload) and not _is_blocked(payload):
            return _openai_error(
                502,
                "上游返回了空回复（没有正文也没有工具调用）。请重试或更换模型。",
                "empty_response",
            )
        result = gemini_to_openai(
            payload,
            model,
            suppress_reasoning=bool(_meta.get("suppress_reasoning")),
        )
        _content = (result["choices"][0]["message"].get("content") or "")
        _vis, _think, _calls = _split_parts(payload)
        logger.info(
            "OpenAI 非流式响应: model=%s, 正文 %d 字（可见 %d / 思考 %d）, 工具 %d, finish=%s",
            model,
            len(_content),
            len(_vis),
            len(_think),
            len(_calls),
            result["choices"][0].get("finish_reason"),
        )
        resp = JSONResponse(
            content=result, headers={"X-Aistudio-Chars": str(len(_content))}
        )
        if is_segmented and segmented_injected:
            return await _wrap_segmented_response(resp, orig_model, False)
        return resp

    try:
        req = GeminiGenerateContentRequest.model_validate(gemini_payload)
        response = await handle_gemini_generate_content(
            model_path, req, client, stream=True
        )
    except Exception as exc:  # noqa: BLE001
        code, msg, err_type = _as_message(exc)
        return _openai_error(code, msg, err_type)

    body_iterator = getattr(response, "body_iterator", None)
    if body_iterator is None:
        return _openai_error(500, "上游未返回可流式响应", "api_error")

    gemini_stream: Any = body_iterator
    if mode == "transport_tool" and transport_name:
        gemini_stream = stream_with_transport_tool(body_iterator, transport_name)

    chunks_gen = openai_stream(
        gemini_stream,
        model,
        suppress_reasoning=bool(_meta.get("suppress_reasoning")),
    )
    first_chunk: str | None = None
    pending_first: asyncio.Task[str] | None = None
    preflight_sec = _stream_preflight_seconds()

    async def _close_streams() -> None:
        if hasattr(chunks_gen, "aclose"):
            await chunks_gen.aclose()
        if hasattr(body_iterator, "aclose"):
            await body_iterator.aclose()

    if preflight_sec > 0:
        pending_first = asyncio.create_task(chunks_gen.__anext__())
        done, _ = await asyncio.wait({pending_first}, timeout=preflight_sec)
        if pending_first in done:
            try:
                candidate = pending_first.result()
                pending_first = None
            except StopAsyncIteration:
                await _close_streams()
                return _openai_error(502, "上游返回了空回复，请重试。", "empty_response")
            except Exception as exc:  # noqa: BLE001
                code, msg, err_type = _as_message(exc)
                logger.warning("OpenAI 流式预检异常: %s", msg)
                await _close_streams()
                return _openai_error(code, msg, err_type)

            err_info = _extract_sse_error(candidate)
            if err_info is not None:
                code, err_type, msg = err_info
                logger.warning("OpenAI 流式首包即报错，对齐 HTTP %d: %s", code, msg)
                await _close_streams()
                return _openai_error(code, msg, err_type)
            first_chunk = candidate

    async def event_stream():
        try:
            async with aclosing(chunks_gen):
                if first_chunk is not None:
                    yield first_chunk
                elif pending_first is not None:
                    try:
                        yield await pending_first
                    except StopAsyncIteration:
                        return
                async for chunk in chunks_gen:
                    yield chunk
        except Exception as exc:  # noqa: BLE001
            code, msg, err_type = _as_message(exc)
            logger.warning("OpenAI 流式异常: %s", msg)
            yield sse(
                {"error": {"message": msg, "type": err_type, "code": code}}
            )
        finally:
            if pending_first is not None and not pending_first.done():
                pending_first.cancel()
                await asyncio.gather(pending_first, return_exceptions=True)
            if hasattr(body_iterator, "aclose"):
                await body_iterator.aclose()

    resp = _RequestStreamingResponse(
        event_stream(),
        media_type="text/event-stream",
    )
    if is_segmented and segmented_injected:
        return await _wrap_segmented_response(resp, orig_model, True)
    return resp


@router.get("/v1/models")
async def list_models(
    request: Request,
    runtime_state=Depends(get_runtime_state),
):
    """列出模型（只暴露 3.6 / 3.8 / 4 系列）。

    ``/v1beta/models`` 已经为每个模型展开了可用变体
    （``抗截断-<model>`` / ``<model>``），
    这里只做字段映射 + 版本过滤，**不再二次加前缀**。

    过滤环境变量：``AISTUDIO_OPENAI_MODEL_VERSIONS``（默认 ``3.6,3.8,4``，设 ``all`` 放开）
    """
    from aistudio_api.api.routes_models import list_models as gemini_models
    from aistudio_api.application import model_filter

    items: list[dict[str, Any]] = []
    try:
        payload = await gemini_models(runtime_state)
        data = payload.model_dump(by_alias=True, exclude_none=True)
    except Exception:
        data = {}

    mf_cfg = model_filter.load()
    raw_models = list(data.get("models", []))
    if mf_cfg.get("apply_order_to_v1"):
        from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

        session = runtime_state.client.session if runtime_state.client else None
        discovered = await model_discovery.get_models(session=session)
        rel_map: dict[str, int] = {}
        for d_item in discovered:
            d_id = str(d_item.get("id") or d_item.get("name") or "").removeprefix("models/").lower()
            r_ts = d_item.get("releasedAt")
            if d_id and isinstance(r_ts, (int, float)) and not isinstance(r_ts, bool):
                rel_map[d_id] = int(r_ts)

        def _v1_order_key(item: dict[str, Any]) -> tuple[int, str]:
            mid = str(item.get("name") or "").removeprefix("models/")
            b = split_model_alias(mid)[0].lower()
            return (-rel_map.get(b, 0), b)

        raw_models.sort(key=_v1_order_key)

    for item in raw_models:
        model_id = item["name"].removeprefix("models/")
        base = split_model_alias(model_id)[0]
        if not model_filter.is_allowed(base):
            continue
        is_alias = model_id != base
        items.append(
            {
                "id": model_id,
                "object": "model",
                "created": 0,
                "owned_by": "google",
                "permission": [],
                "root": base,
                "parent": base if is_alias else None,
            }
        )
    seen = {item["id"] for item in items}
    native_wrapped_ids: set[str] = set()
    for up, moon_id in await moon_upstream.fetch_all_prefixed_models():
        owner = str(up.get("name") or up.get("id") or "upstream")
        is_native_wrap = moon_upstream.is_native_wrapped_model(moon_id, up)
        if is_native_wrap:
            native_wrapped_ids.add(moon_id)
        else:
            anti_id = f"抗截断-{moon_id}"
            if anti_id not in seen:
                seen.add(anti_id)
                items.append(
                    {
                        "id": anti_id,
                        "object": "model",
                        "created": 0,
                        "owned_by": owner,
                        "permission": [],
                        "root": moon_id,
                        "parent": moon_id,
                    }
                )
        if moon_id not in seen:
            seen.add(moon_id)
            items.append(
                {
                    "id": moon_id,
                    "object": "model",
                    "created": 0,
                    "owned_by": owner,
                    "permission": [],
                    "root": moon_id,
                    "parent": None,
                }
            )
    seg_extra: list[dict[str, Any]] = []
    for item in items:
        mid = str(item.get("id") or "")
        if (
            not mid
            or mid.startswith("抗截断-")
            or mid.startswith(reply_tool.SEGMENTED_PREFIX)
            or mid in native_wrapped_ids
        ):
            continue
        seg_id = f"{reply_tool.SEGMENTED_PREFIX}{mid}"
        if seg_id in seen:
            continue
        seen.add(seg_id)
        seg_extra.append(
            {
                "id": seg_id,
                "object": "model",
                "created": 0,
                "owned_by": item.get("owned_by") or "google",
                "permission": [],
                "root": mid,
                "parent": mid,
            }
        )
    items.extend(seg_extra)
    if request_log.detect_request_source(request.headers) == "本地直连":
        cache_extra: list[dict[str, Any]] = []
        for item in items:
            mid = str(item.get("id") or "")
            if (
                not mid
                or mid.startswith("抗截断-")
                or mid.startswith(reply_tool.SEGMENTED_PREFIX)
                or mid.endswith(response_cache.CACHE_SUFFIX)
                or mid in native_wrapped_ids
            ):
                continue
            cache_id = f"{mid}{response_cache.CACHE_SUFFIX}"
            if cache_id in seen:
                continue
            seen.add(cache_id)
            cache_extra.append(
                {
                    "id": cache_id,
                    "object": "model",
                    "created": 0,
                    "owned_by": item.get("owned_by") or "google",
                    "permission": [],
                    "root": mid,
                    "parent": mid,
                }
            )
        items.extend(cache_extra)
    return {"object": "list", "data": items}
