from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import patch

import httpx

from aistudio_api.application import moon_upstream


class TestMoonUpstream(unittest.IsolatedAsyncioTestCase):
    def test_prefix_and_model_list(self):
        fake_up = {
            "id": "moon",
            "name": "moon",
            "enabled": True,
            "base_url": "https://example.invalid",
            "api_key": "sk-test",
            "prefix": "moon-",
            "max_concurrency": 1,
        }
        with patch.object(moon_upstream, "load_upstreams", return_value=[fake_up]), patch.object(
            moon_upstream,
            "DEFAULT_MODELS",
            ("gemini-4-neon", "gemini-4-carbon"),
        ):
            self.assertTrue(moon_upstream.is_moon_model("moon-gemini-4-neon"))
            self.assertFalse(moon_upstream.is_moon_model("gemini-4-neon"))
            self.assertEqual(
                moon_upstream.strip_prefix("moon-gemini-4-carbon-search"),
                "gemini-4-carbon-search",
            )
            models = moon_upstream.list_prefixed_models()
            self.assertIn("moon-gemini-4-neon", models)
            self.assertIn("moon-gemini-4-carbon", models)
            self.assertTrue(all(m.startswith("moon-") for m in models))

    async def test_strict_one_concurrency_non_stream(self):
        active = 0
        max_active = 0
        seen_models: list[str] = []
        fake_up = {
            "id": "moon",
            "name": "moon",
            "enabled": True,
            "base_url": "https://example.invalid",
            "api_key": "sk-test",
            "prefix": "moon-",
            "max_concurrency": 1,
        }

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                seen_models.append(json["model"])
                await asyncio.sleep(0.05)
                active -= 1
                return httpx.Response(200, json={"id": "ok", "choices": []})

        body = {
            "model": "moon-gemini-4-neon",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        }
        with patch.object(
            moon_upstream, "load_upstreams", return_value=[fake_up]
        ), patch.object(moon_upstream.httpx, "AsyncClient", FakeClient):
            r1, r2 = await asyncio.gather(
                moon_upstream.forward_openai_chat(body, "moon-gemini-4-neon"),
                moon_upstream.forward_openai_chat(body, "moon-gemini-4-neon"),
            )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(max_active, 1)
        self.assertEqual(seen_models, ["gemini-4-neon", "gemini-4-neon"])

    async def test_strict_one_concurrency_stream(self):
        active = 0
        max_active = 0
        fake_up = {
            "id": "moon",
            "name": "moon",
            "enabled": True,
            "base_url": "https://example.invalid",
            "api_key": "sk-test",
            "prefix": "moon-",
            "max_concurrency": 1,
        }

        class FakeResp:
            status_code = 200
            headers = {"content-type": "text/event-stream"}

            async def aiter_raw(self):
                await asyncio.sleep(0.04)
                yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                yield b"data: [DONE]\n\n"

            async def aclose(self):
                nonlocal active
                active -= 1

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def build_request(self, method, url, headers=None, json=None):
                return httpx.Request(method, url)

            async def send(self, req, stream=False):
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                return FakeResp()

            async def aclose(self):
                pass

        async def consume(resp):
            chunks = []
            async for chunk in resp.body_iterator:
                chunks.append(chunk)
            return b"".join(chunks)

        body = {
            "model": "moon-gemini-4-carbon",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        }
        async def run_one():
            resp = await moon_upstream.forward_openai_chat(body, "moon-gemini-4-carbon")
            return await consume(resp)

        with patch.object(
            moon_upstream, "load_upstreams", return_value=[fake_up]
        ), patch.object(moon_upstream.httpx, "AsyncClient", FakeClient):
            out1, out2 = await asyncio.gather(run_one(), run_one())
        self.assertIn(b"[DONE]", out1)
        self.assertIn(b"[DONE]", out2)
        self.assertEqual(max_active, 1)

    async def test_wrap_segmented_response_stream_and_nonstream(self):
        import json
        from fastapi.responses import Response, StreamingResponse
        from aistudio_api.api.routes_openai import _wrap_segmented_response

        nonstream_payload = json.dumps(
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "model": "moon-gemini-4-neon",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "final",
                                        "arguments": '{"idx":0,"content":"hello segmented","more":false}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        ).encode("utf-8")
        wrapped_non = await _wrap_segmented_response(
            Response(content=nonstream_payload, status_code=200, media_type="application/json"),
            "流式扛截断-moon-gemini-4-neon",
            False,
        )
        non_obj = json.loads(wrapped_non.body.decode("utf-8"))
        self.assertEqual(non_obj["choices"][0]["message"]["content"], "hello segmented")
        self.assertEqual(non_obj["choices"][0]["finish_reason"], "stop")

        async def sse_src():
            yield b'data: {"id":"1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"final","arguments":"{\\"idx\\":0,\\"content\\":\\"hi stream\\",\\"more\\":false}"}}]}}]}\n\n'
            yield b'data: {"id":"1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
            yield b"data: [DONE]\n\n"

        wrapped_stream = await _wrap_segmented_response(
            StreamingResponse(sse_src(), status_code=200, media_type="text/event-stream"),
            "流式扛截断-moon-gemini-4-neon",
            True,
        )
        chunks = [c async for c in wrapped_stream.body_iterator]
        full = b"".join(chunks).decode("utf-8")
        self.assertIn("hi stream", full)
        self.assertIn("[DONE]", full)

    def test_normalize_base_url_and_fetch_error_hints(self):
        norm = moon_upstream._normalize_upstream_base_url
        self.assertEqual(
            norm("https://x.trycloudflare.com/portal-abc123"),
            "https://x.trycloudflare.com",
        )
        self.assertEqual(
            norm("https://x.trycloudflare.com/portal-abc123/v1"),
            "https://x.trycloudflare.com",
        )
        self.assertEqual(
            norm("https://x.trycloudflare.com/v1/models"),
            "https://x.trycloudflare.com",
        )
        self.assertEqual(
            norm("https://x.trycloudflare.com/base/v1"),
            "https://x.trycloudflare.com/base",
        )
        self.assertEqual(norm(""), "")

        req = httpx.Request("GET", "https://x.trycloudflare.com/v1/models")
        exc_530 = httpx.HTTPStatusError(
            "Server error '530'",
            request=req,
            response=httpx.Response(530, request=req),
        )
        msg_530 = moon_upstream._describe_upstream_fetch_error(exc_530, str(req.url))
        self.assertIn("530", msg_530)
        self.assertIn("临时隧道", msg_530)

        exc_404 = httpx.HTTPStatusError(
            "Not Found",
            request=req,
            response=httpx.Response(404, request=req),
        )
        msg_404 = moon_upstream._describe_upstream_fetch_error(exc_404, str(req.url))
        self.assertIn("404", msg_404)
        self.assertIn("/portal-", msg_404)

    async def test_fetch_models_uses_normalized_base_url_and_expose_flag(self):
        seen_urls: list[str] = []

        class FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "data": [
                        {"id": "gemini-4-carbon"},
                        {"id": "流式扛截断-gemini-4-carbon"},
                        {"id": "抗截断-gemini-4-carbon"},
                        {"id": "续写-gemini-4-carbon"},
                    ]
                }

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                seen_urls.append(url)
                return FakeResp()

        base_up = {
            "id": "tmp-verify-normalize",
            "name": "tmp",
            "enabled": True,
            "base_url": "https://x.trycloudflare.invalid/portal-abc123",
            "api_key": "sk-test",
            "prefix": "p-",
            "max_concurrency": 1,
            "expose_native_wrappers": False,
        }
        with patch.object(moon_upstream.httpx, "AsyncClient", FakeClient):
            models_off = await moon_upstream.fetch_upstream_models(base_up, force=True)
            models_on = await moon_upstream.fetch_upstream_models(
                dict(base_up, expose_native_wrappers=True), force=True
            )
        self.assertEqual(
            seen_urls,
            [
                "https://x.trycloudflare.invalid/v1/models",
                "https://x.trycloudflare.invalid/v1/models",
            ],
        )
        self.assertEqual(models_off, ["p-gemini-4-carbon"])
        self.assertEqual(
            models_on,
            [
                "p-gemini-4-carbon",
                "p-流式扛截断-gemini-4-carbon",
                "p-抗截断-gemini-4-carbon",
                "p-续写-gemini-4-carbon",
            ],
        )

    def test_upstream_model_prefix_helper(self):
        from aistudio_api.api.routes_openai import _upstream_model_prefix

        self.assertEqual(_upstream_model_prefix(True, None), "流式扛截断-")
        self.assertEqual(_upstream_model_prefix(True, "transport_tool"), "流式扛截断-")
        self.assertEqual(_upstream_model_prefix(False, "transport_tool"), "抗截断-")
        self.assertEqual(_upstream_model_prefix(False, None), "")

    async def test_segmented_model_on_independent_upstream_is_forwarded_native(self):
        import json
        from fastapi import FastAPI
        from fastapi.responses import StreamingResponse
        from aistudio_api.api import routes_openai
        from aistudio_api.api.dependencies import get_runtime_state

        fake_up = {
            "id": "moon",
            "name": "moon",
            "enabled": True,
            "base_url": "https://example.invalid",
            "api_key": "sk-test",
            "prefix": "moon-",
            "max_concurrency": 1,
            "expose_native_wrappers": True,
        }
        captured: dict[str, object] = {}

        async def fake_forward(body, real_model, *, upstream=None, proxy_url=None, upstream_prefix=""):
            captured["body"] = body
            captured["real_model"] = real_model
            captured["upstream_prefix"] = upstream_prefix
            captured["upstream_model"] = (
                f"{upstream_prefix}{moon_upstream.strip_prefix(real_model, upstream)}"
            )

            async def gen():
                yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                yield b"data: [DONE]\n\n"

            return StreamingResponse(gen(), media_type="text/event-stream")

        app = FastAPI()
        app.include_router(routes_openai.router)
        app.dependency_overrides[get_runtime_state] = lambda: None

        # 1) /v1/models 开启 expose_native_wrappers 后不应二次叠加前缀
        with patch.object(
            moon_upstream,
            "fetch_all_prefixed_models",
            return_value=[
                (fake_up, "moon-gemini-4-carbon"),
                (fake_up, "moon-流式扛截断-gemini-4-carbon"),
            ],
        ), patch("aistudio_api.api.routes_models.list_models", side_effect=RuntimeError("skip")):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                r_models = await client.get("/v1/models")
        ids = {m["id"] for m in r_models.json()["data"]}
        self.assertIn("moon-流式扛截断-gemini-4-carbon", ids)
        self.assertIn("流式扛截断-moon-gemini-4-carbon", ids)
        self.assertIn("抗截断-moon-gemini-4-carbon", ids)
        self.assertNotIn("流式扛截断-moon-流式扛截断-gemini-4-carbon", ids)
        self.assertNotIn("抗截断-moon-流式扛截断-gemini-4-carbon", ids)
        self.assertNotIn("moon-流式扛截断-gemini-4-carbon-缓存", ids)

        # 2) 客户端请求 流式扛截断-moon-gemini-4-carbon：不注入本地 final，直接带前缀透传
        req_payload = {
            "model": "流式扛截断-moon-gemini-4-carbon",
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        }
        with patch.object(moon_upstream, "load_upstreams", return_value=[fake_up]), patch.object(
            moon_upstream, "forward_openai_chat", side_effect=fake_forward
        ), patch.object(routes_openai, "_extract_request_token", return_value="sk-test"), patch(
            "aistudio_api.application.search_settings.is_web_search_allowed", return_value=True
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.post("/v1/chat/completions", json=req_payload)

        self.assertEqual(resp.status_code, 200)
        self.assertIn("[DONE]", resp.text)
        self.assertEqual(captured["upstream_prefix"], "流式扛截断-")
        self.assertEqual(captured["real_model"], "moon-gemini-4-carbon")
        self.assertEqual(captured["upstream_model"], "流式扛截断-gemini-4-carbon")
        body = captured["body"]
        self.assertEqual(body["model"], "moon-gemini-4-carbon")
        tools = body.get("tools") or []
        self.assertFalse(
            any(isinstance(t, dict) and (t.get("function") or {}).get("name") == "final" for t in tools)
        )
        self.assertEqual([m["role"] for m in body["messages"]], ["user"])

        # 3) 客户端直接调用展开的原生包装模型 moon-流式扛截断-gemini-4-carbon -> 上游收到 流式扛截断-gemini-4-carbon
        seen_post: list[dict[str, object]] = []

        class CaptureClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                seen_post.append(json)
                return httpx.Response(200, json={"id": "ok", "choices": []})

        with patch.object(moon_upstream, "load_upstreams", return_value=[fake_up]), patch.object(
            moon_upstream.httpx, "AsyncClient", CaptureClient
        ):
            direct_resp = await moon_upstream.forward_openai_chat(
                {"model": "moon-流式扛截断-gemini-4-carbon", "stream": False, "messages": []},
                "moon-流式扛截断-gemini-4-carbon",
                upstream=fake_up,
                upstream_prefix="",
            )
        self.assertEqual(direct_resp.status_code, 200)
        self.assertEqual(seen_post[0]["model"], "流式扛截断-gemini-4-carbon")


class TestUpstreamErrorLocalization(unittest.IsolatedAsyncioTestCase):
    def test_format_upstream_conn_error_variants(self):
        timeout_msg = moon_upstream._format_upstream_conn_error(
            "moon", httpx.ConnectTimeout("timed out")
        )
        self.assertIn("超时", timeout_msg)
        self.assertIn("解决方案", timeout_msg)
        self.assertIn("流式", timeout_msg)

        refused_msg = moon_upstream._format_upstream_conn_error(
            "moon", httpx.ConnectError("[WinError 10061] connection refused")
        )
        self.assertIn("连接被拒绝", refused_msg)
        self.assertIn("Base URL", refused_msg)
        self.assertIn("端口", refused_msg)

        proxy_msg = moon_upstream._format_upstream_conn_error(
            "moon", httpx.ConnectError("fake-ip 198.18.0.10 proxy failed")
        )
        self.assertIn("代理", proxy_msg)
        self.assertIn("分流", proxy_msg)

        tls_msg = moon_upstream._format_upstream_conn_error(
            "moon", httpx.ConnectError("CERTIFICATE_VERIFY_FAILED")
        )
        self.assertIn("TLS", tls_msg)
        self.assertIn("解决方案", tls_msg)

    def test_localize_html_502_and_english_error(self):
        html = (
            b"<!DOCTYPE html><html><head><title>502 Bad Gateway</title>"
            b"<style>body{color:red}</style></head>"
            b"<body><h1>502 Bad Gateway</h1><p>nginx</p></body></html>"
        )
        localized = moon_upstream._localize_upstream_http_error("moon", 502, html)
        self.assertIsNotNone(localized)
        err = json.loads(localized.decode("utf-8"))["error"]
        self.assertEqual(err["code"], 502)
        self.assertEqual(err["type"], "upstream_error")
        self.assertIn("502", err["message"])
        self.assertIn("解决方案", err["message"])
        self.assertIn("nginx", err["message"])
        self.assertNotIn("<!DOCTYPE", err["message"])
        self.assertNotIn("<h1>", err["message"])

        zh_payload = '{"error":{"message":"上游已有中文说明"}}'.encode("utf-8")
        self.assertIsNone(
            moon_upstream._localize_upstream_http_error("moon", 502, zh_payload)
        )

        en_localized = moon_upstream._localize_upstream_http_error(
            "moon", 503, b'{"error":{"message":"Bad Gateway"}}'
        )
        self.assertIsNotNone(en_localized)
        en_msg = json.loads(en_localized.decode("utf-8"))["error"]["message"]
        self.assertIn("解决方案", en_msg)
        self.assertIn("Bad Gateway", en_msg)

    async def test_forward_non_stream_timeout_returns_chinese_solution(self):
        fake_up = {
            "id": "moon",
            "name": "moon",
            "enabled": True,
            "base_url": "https://example.invalid",
            "api_key": "sk-test",
            "prefix": "moon-",
            "max_concurrency": 1,
        }

        class TimeoutClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                raise httpx.ConnectTimeout("timed out")

        body = {
            "model": "moon-gemini-4-neon",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        }
        with patch.object(moon_upstream.httpx, "AsyncClient", TimeoutClient):
            resp = await moon_upstream.forward_openai_chat(
                body, "moon-gemini-4-neon", upstream=fake_up
            )
        self.assertEqual(resp.status_code, 502)
        msg = json.loads(resp.body.decode("utf-8"))["error"]["message"]
        self.assertIn("超时", msg)
        self.assertIn("解决方案", msg)
        self.assertIn("流式", msg)

    async def test_forward_stream_connect_timeout_returns_chinese_solution(self):
        fake_up = {
            "id": "moon",
            "name": "moon",
            "enabled": True,
            "base_url": "https://example.invalid",
            "api_key": "sk-test",
            "prefix": "moon-",
            "max_concurrency": 1,
        }

        class TimeoutStreamClient:
            def __init__(self, *args, **kwargs):
                pass

            def build_request(self, method, url, headers=None, json=None):
                return httpx.Request(method, url)

            async def send(self, req, stream=False):
                raise httpx.ConnectTimeout("timed out")

            async def aclose(self):
                pass

        body = {
            "model": "moon-gemini-4-neon",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        }
        with patch.object(moon_upstream.httpx, "AsyncClient", TimeoutStreamClient):
            resp = await moon_upstream.forward_openai_chat(
                body, "moon-gemini-4-neon", upstream=fake_up
            )
        self.assertEqual(resp.status_code, 502)
        msg = json.loads(resp.body.decode("utf-8"))["error"]["message"]
        self.assertIn("超时", msg)
        self.assertIn("解决方案", msg)

    async def test_forward_non_stream_html_502_returns_chinese_json(self):
        fake_up = {
            "id": "moon",
            "name": "moon",
            "enabled": True,
            "base_url": "https://example.invalid",
            "api_key": "sk-test",
            "prefix": "moon-",
            "max_concurrency": 1,
        }
        html = (
            b"<!DOCTYPE html><html><body><h1>502 Bad Gateway</h1>"
            b"<p>nginx</p></body></html>"
        )

        class Html502Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                return httpx.Response(
                    502, content=html, headers={"content-type": "text/html"}
                )

        body = {
            "model": "moon-gemini-4-neon",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        }
        with patch.object(moon_upstream.httpx, "AsyncClient", Html502Client):
            resp = await moon_upstream.forward_openai_chat(
                body, "moon-gemini-4-neon", upstream=fake_up
            )
        self.assertEqual(resp.status_code, 502)
        self.assertIn("application/json", resp.headers.get("content-type", ""))
        err = json.loads(resp.body.decode("utf-8"))["error"]
        self.assertIn("解决方案", err["message"])
        self.assertIn("nginx", err["message"])
        self.assertNotIn("<html", err["message"])


class TestOpenAIErrorMessageLocalization(unittest.TestCase):
    def test_as_message_localizes_session_expired_and_transport(self):
        from aistudio_api.api.routes_openai import (
            _as_message,
            _localize_request_value_error,
        )
        from aistudio_api.domain.errors import (
            AuthError,
            RequestError,
            SessionExpiredError,
            TransportError,
            UsageLimitExceeded,
        )

        code, msg, err_type = _as_message(SessionExpiredError("expired"))
        self.assertEqual(code, 401)
        self.assertEqual(err_type, "authentication_error")
        self.assertIn("解决方案", msg)
        self.assertIn("Cookie", msg)
        self.assertIn("原始信息", msg)
        self.assertIn("All accounts have expired sessions", msg)

        code, msg, err_type = _as_message(
            TransportError("streaming request failed: Failed to fetch")
        )
        self.assertEqual(code, 502)
        self.assertEqual(err_type, "api_error")
        self.assertIn("解决方案", msg)
        self.assertIn("传输", msg)
        self.assertIn("原始信息", msg)

        for exc, expect_code in (
            (AuthError("auth forbidden"), 403),
            (UsageLimitExceeded("quota exceeded"), 429),
            (RequestError(503, "high demand"), 503),
        ):
            code, msg, _ = _as_message(exc)
            self.assertEqual(code, expect_code)
            self.assertIn("解决方案", msg)
            self.assertIn("原始信息", msg)

        raw = _localize_request_value_error("messages must not be empty")
        self.assertIn("解决方案", raw)
        self.assertIn("messages must not be empty", raw)

        zh = _localize_request_value_error("messages 不能为空")
        self.assertEqual(zh, "messages 不能为空")


if __name__ == "__main__":
    unittest.main()
