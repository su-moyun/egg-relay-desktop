"""调用日志 Token 展示的单元测试（标准库 unittest）。

刻意做到「三不」：
    不启动 uvicorn（用 TestClient 在进程内跑）；
    不碰真实 cache/*.json（GATEWAY_CACHE_FILE / GATEWAY_QUOTA_FILE 指向临时目录）；
    不读 New API 的 sqlite（_token_index_cached 打桩成空表）。
所以可以放心在网关正跑着的时候执行。
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import sys
import time
import unittest
import uuid
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# 本沙箱不允许写「进程新建的子目录」，但允许在工作区根目录建/删文件，
# 所以临时文件直接放在网关目录下，用一次性前缀，退出时清理。
_RUN = uuid.uuid4().hex[:8]


def _tmp_path(name: str) -> Path:
    return HERE / ("_gwtmp_%s_%s" % (_RUN, name))


def _cleanup_tmp() -> None:
    for path in HERE.glob("_gwtmp_%s_*" % _RUN):
        try:
            path.unlink()
        except Exception:
            pass


atexit.register(_cleanup_tmp)
os.environ["GATEWAY_CACHE_FILE"] = str(_tmp_path("responses.json"))
os.environ["GATEWAY_QUOTA_FILE"] = str(_tmp_path("quotas.json"))
os.environ["GATEWAY_TOKENS_FILE"] = str(_tmp_path("tokens.json"))
os.environ["GATEWAY_SLUG_FILE"] = str(_tmp_path("slug.txt"))
os.environ["GATEWAY_LOG_FILE"] = str(_tmp_path("logs.json"))
os.environ["GATEWAY_NEWAPI_DB"] = str(_tmp_path("one-api.db"))
os.environ["GATEWAY_QUOTA"] = "0"  # 测试不关心配额

from fastapi.testclient import TestClient  # noqa: E402

import cache_store  # noqa: E402
import gateway  # noqa: E402
import log_store  # noqa: E402

ADMIN_HOST = "http://admin.example.com"
KEY = "Bearer sk-unit-test-key"
MODEL = "gemini-4-test"


# ------------------------------------------------------------------ 假上游


class _FakeResponse:
    def __init__(self, status_code: int, payload: bytes) -> None:
        self.status_code = status_code
        self.content = payload
        self.headers = {"content-type": "application/json"}


class _FakeStream:
    def __init__(self, chunks: list[bytes], status_code: int) -> None:
        self.status_code = status_code
        self._chunks = chunks

    async def aread(self) -> bytes:
        return b"".join(self._chunks)

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class _FakeStreamCtx:
    def __init__(self, chunks: list[bytes], status_code: int) -> None:
        self._stream = _FakeStream(chunks, status_code)

    async def __aenter__(self) -> _FakeStream:
        return self._stream

    async def __aexit__(self, *exc) -> bool:
        return False


class _FakeClient:
    """够用的 httpx.AsyncClient 替身：只实现 request / stream。"""

    def __init__(
        self,
        payload: dict | None = None,
        *,
        delay: float = 0.0,
        chunks: list[bytes] | None = None,
        stream_status: int = 200,
        status: int = 200,
    ) -> None:
        self.payload = payload or {}
        self.delay = delay
        self.chunks = chunks or []
        self.stream_status = stream_status
        self.status = status
        self.last_body: bytes = b""

    async def request(self, method, url, headers=None, content=None):
        if content:
            self.last_body = content
        if self.delay:
            await asyncio.sleep(self.delay)
        payload = json.dumps(self.payload, ensure_ascii=False).encode("utf-8")
        return _FakeResponse(self.status, payload)

    async def get(self, url, headers=None, timeout=None):
        return await self.request("GET", url, headers=headers)

    def stream(self, method, url, headers=None, content=None):
        if content:
            self.last_body = content
        return _FakeStreamCtx(self.chunks, self.stream_status)


def _completion(text: str, usage: dict | None) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": usage or {},
    }


# ------------------------------------------------------------------ cache_store


class TestNormalizeUsage(unittest.TestCase):
    def test_openai_fields(self):
        self.assertEqual(
            cache_store.normalize_usage(
                {"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46}
            ),
            {"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46},
        )

    def test_input_output_alias(self):
        self.assertEqual(
            cache_store.normalize_usage({"input_tokens": 5, "output_tokens": 6}),
            {"prompt_tokens": 5, "completion_tokens": 6, "total_tokens": 11},
        )

    def test_gemini_counts_thoughts_as_output(self):
        self.assertEqual(
            cache_store.normalize_usage(
                {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 5,
                    "thoughtsTokenCount": 3,
                    "totalTokenCount": 25,
                }
            ),
            {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 25},
        )

    def test_total_derived_when_missing(self):
        self.assertEqual(
            cache_store.normalize_usage({"prompt_tokens": 3, "completion_tokens": 4}),
            {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        )

    def test_no_valid_number_returns_none(self):
        for raw in (None, {}, "x", {"prompt_tokens": "12"}, {"prompt_tokens": True}, []):
            self.assertIsNone(cache_store.normalize_usage(raw), raw)


class TestExtractReply(unittest.TestCase):
    def test_nonstream_json(self):
        raw = json.dumps(_completion("你好", {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}))
        text, finish, usage = cache_store.extract_reply(raw)
        self.assertEqual(text, "你好")
        self.assertEqual(finish, "stop")
        self.assertEqual(usage, {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3})

    def test_tool_calls_without_content_still_yields_usage(self):
        raw = json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{"id": "call_1", "type": "function"}],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
            }
        )
        text, finish, usage = cache_store.extract_reply(raw)
        self.assertEqual(text, "")
        self.assertEqual(finish, "tool_calls")
        self.assertEqual(usage, {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13})

    def test_stream_tail_usage_chunk_with_empty_choices(self):
        frames = [
            'data: {"choices":[{"index":0,"delta":{"content":"你"}}]}',
            'data: {"choices":[{"index":0,"delta":{"content":"好"}}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":7,"total_tokens":18}}',
            "data: [DONE]",
        ]
        text, finish, usage = cache_store.extract_reply("\n\n".join(frames))
        self.assertEqual(text, "你好")
        self.assertIsNone(finish)
        self.assertEqual(usage, {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18})

    def test_extract_text_stays_compatible(self):
        raw = json.dumps(_completion("兼容", {"prompt_tokens": 1, "completion_tokens": 1}))
        self.assertEqual(cache_store.extract_text(raw), ("兼容", "stop"))


# ------------------------------------------------------------------ log_store


# ------------------------------------------------------------------ 留存与持久化


def _log_item(ts: float, model: str, status: int = 200, tokens: int = 0) -> dict:
    return {
        "ts": ts, "key_id": "kid-1", "key_name": "A", "model": model,
        "status": status, "duration_ms": 1.0, "is_cache": False, "is_stream": False,
        "error_type": "", "error_message": "", "quota_used": None, "quota_limit": None,
        "prompt_tokens": tokens, "completion_tokens": 0, "total_tokens": tokens,
    }


class TestLogRetention(unittest.TestCase):
    def setUp(self):
        log_store.reset_for_test()

    def tearDown(self):
        log_store.reset_for_test()

    def test_retention_cutoff_uses_16_boundary(self):
        before = datetime(2026, 5, 10, 10, 0, 0).timestamp()
        after = datetime(2026, 5, 10, 20, 0, 0).timestamp()
        self.assertAlmostEqual(
            log_store.retention_cutoff_ts(before),
            datetime(2026, 5, 3, 16, 0, 0).timestamp(),
        )
        self.assertAlmostEqual(
            log_store.retention_cutoff_ts(after),
            datetime(2026, 5, 4, 16, 0, 0).timestamp(),
        )

    def test_keeps_seven_cycles_and_drops_older(self):
        cutoff = log_store.retention_cutoff_ts()
        # deque 新→旧：cutoff+1 在保留期内，cutoff-1 属于第 8 个更早周期
        log_store._LOGS.appendleft(_log_item(cutoff - 1, "drop"))
        log_store._LOGS.appendleft(_log_item(cutoff + 1, "keep"))
        self.assertEqual([r["model"] for r in log_store.query()], ["keep"])
        self.assertEqual(log_store.stats()["total"], 1)

    def test_record_prunes_expired_on_write(self):
        cutoff = log_store.retention_cutoff_ts()
        log_store.record(key_id="kid-1", key_name="A", model="stale",
                         status=200, duration_ms=1.0)
        log_store._LOGS[0]["ts"] = cutoff - 10
        log_store.record(key_id="kid-1", key_name="A", model="fresh",
                         status=200, duration_ms=1.0)
        self.assertEqual([r["model"] for r in log_store.query()], ["fresh"])

    def test_save_and_load_roundtrip(self):
        log_store.record(
            key_id="kid-a", key_name="A", model="m1", status=200, duration_ms=1.0,
            usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        )
        log_store.save(force=True)
        self.assertTrue(log_store.LOG_FILE.is_file())
        data = json.loads(log_store.LOG_FILE.read_text(encoding="utf-8"))
        self.assertEqual(len(data["logs"]), 1)
        self.assertEqual(data["logs"][0]["key_id"], "kid-a")

        log_store.reset_for_test()
        self.assertEqual(log_store.query(), [])
        self.assertEqual(log_store.load(), 1)
        row = log_store.query()[0]
        self.assertEqual(row["model"], "m1")
        self.assertEqual(row["total_tokens"], 3)

    def test_load_drops_expired_entries(self):
        cutoff = log_store.retention_cutoff_ts()
        log_store.LOG_FILE.write_text(
            json.dumps({"logs": [
                {"ts": cutoff + 5, "key_id": "k", "model": "keep"},
                {"ts": cutoff - 5, "key_id": "k", "model": "drop"},
            ]}),
            encoding="utf-8",
        )
        log_store.reset_for_test()
        self.assertEqual(log_store.load(), 1)
        self.assertEqual(log_store.query()[0]["model"], "keep")


class TestLogStore(unittest.TestCase):
    def setUp(self):
        log_store.clear()

    def _record(self, usage=None, **kw):
        params = dict(
            key_id="kid-1",
            key_name="朋友A",
            model=MODEL,
            status=200,
            duration_ms=12.3,
            usage=usage,
        )
        params.update(kw)
        log_store.record(**params)

    def test_usage_fields_are_normalized_ints(self):
        self._record({"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46})
        row = log_store.query()[0]
        self.assertEqual(row["prompt_tokens"], 12)
        self.assertEqual(row["completion_tokens"], 34)
        self.assertEqual(row["total_tokens"], 46)

    def test_missing_usage_keeps_none(self):
        self._record(None)
        row = log_store.query()[0]
        self.assertIsNone(row["prompt_tokens"])
        self.assertIsNone(row["completion_tokens"])
        self.assertIsNone(row["total_tokens"])

    def test_stats_sums_and_ignores_none(self):
        self._record({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
        self._record({"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27})
        self._record(None)
        stats = log_store.stats()
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["prompt_tokens"], 30)
        self.assertEqual(stats["completion_tokens"], 12)
        self.assertEqual(stats["total_tokens"], 42)

    def test_stats_filtered_by_key(self):
        self._record({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
        self._record({"prompt_tokens": 99, "completion_tokens": 1, "total_tokens": 100}, key_id="kid-2")
        stats = log_store.stats("kid-2")
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["total_tokens"], 100)

    def _stamp(self, ts: float) -> None:
        """把刚写入的那条日志的时间改掉，构造确定的周期边界。"""
        log_store._LOGS[0]["ts"] = ts

    def test_range_filter_applies_to_query_stats_and_models(self):
        now = time.time()
        old, mid, new = now - 300, now - 200, now - 100
        self._record({"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}, model="m-old")
        self._stamp(old)
        self._record({"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}, model="m-mid")
        self._stamp(mid)
        self._record({"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6}, model="m-new")
        self._stamp(new)

        # 左闭右开：mid 在区间内，new 不在
        rows = log_store.query(start_ts=mid, end_ts=new)
        self.assertEqual([r["model"] for r in rows], ["m-mid"])
        self.assertEqual(len(log_store.query()), 3, "不传区间应保持原有行为")

        stats = log_store.stats(start_ts=mid, end_ts=new)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["total_tokens"], 4)
        self.assertEqual(log_store.models_of(start_ts=old, end_ts=mid), ["m-old"])
        self.assertEqual(log_store.models_of(), ["m-mid", "m-new", "m-old"])


# ------------------------------------------------------------------ gateway 工具


class TestEnsureStreamUsage(unittest.TestCase):
    def test_injects_when_absent(self):
        body = json.dumps({"model": MODEL, "stream": True}).encode("utf-8")
        obj = json.loads(gateway._ensure_stream_usage(body))
        self.assertEqual(obj["stream_options"], {"include_usage": True})
        self.assertTrue(obj["stream"])

    def test_keeps_other_stream_options(self):
        body = json.dumps(
            {"model": MODEL, "stream": True, "stream_options": {"foo": 1}}
        ).encode("utf-8")
        obj = json.loads(gateway._ensure_stream_usage(body))
        self.assertEqual(obj["stream_options"], {"foo": 1, "include_usage": True})

    def test_respects_explicit_false(self):
        raw = json.dumps(
            {"model": MODEL, "stream": True, "stream_options": {"include_usage": False}}
        ).encode("utf-8")
        self.assertEqual(gateway._ensure_stream_usage(raw), raw)

    def test_non_json_body_untouched(self):
        self.assertEqual(gateway._ensure_stream_usage(b"not-json"), b"not-json")


class TestOptTs(unittest.TestCase):
    def test_invalid_becomes_none(self):
        self.assertIsNone(gateway._opt_ts(None))
        self.assertIsNone(gateway._opt_ts("  "))
        self.assertIsNone(gateway._opt_ts("abc"))

    def test_float_passthrough(self):
        self.assertEqual(gateway._opt_ts("12.5"), 12.5)
        self.assertEqual(gateway._opt_ts(" 1700000000 "), 1700000000.0)


# ------------------------------------------------------------------ 错误解析


class TestExtractError(unittest.TestCase):
    def test_json_error(self):
        raw = json.dumps(
            {"error": {"message": "boom", "type": "overloaded_error", "code": 503}}
        )
        self.assertEqual(cache_store.extract_error(raw), (503, "overloaded_error", "boom"))

    def test_sse_error_frame(self):
        raw = (
            'data: {"choices":[{"index":0,"delta":{"content":"x"}}]}\n\n'
            'data: {"error":{"message":"quota exceeded","code":429}}\n\n'
            "data: [DONE]\n\n"
        )
        self.assertEqual(cache_store.extract_error(raw), (429, "upstream_error", "quota exceeded"))

    def test_defaults_to_502_and_upstream_error(self):
        self.assertEqual(
            cache_store.extract_error('{"error":{"message":"x"}}'),
            (502, "upstream_error", "x"),
        )
        # code 不是有效错误码时也落 502
        self.assertEqual(
            cache_store.extract_error('{"error":{"message":"y","code":200}}')[0], 502
        )

    def test_no_error_returns_none(self):
        self.assertIsNone(cache_store.extract_error(""))
        self.assertIsNone(cache_store.extract_error('{"choices":[]}'))
        self.assertIsNone(cache_store.extract_error('data: {"choices":[]}\n\n'))

    def test_has_tool_calls(self):
        sse = 'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1"}]}}]}\n\n'
        self.assertTrue(cache_store.has_tool_calls(sse))
        self.assertTrue(
            cache_store.has_tool_calls(
                '{"choices":[{"message":{"content":null,"function_call":{"name":"f"}}}]}'
            )
        )
        self.assertFalse(
            cache_store.has_tool_calls('data: {"choices":[{"delta":{"content":"x"}}]}\n\n')
        )
        self.assertFalse(cache_store.has_tool_calls(""))


class TestParseUpstreamError(unittest.TestCase):
    def test_real_http_status_wins(self):
        raw = b'{"error":{"message":"rate limit","code":503}}'
        code, err_type, msg = gateway._parse_upstream_error(raw, 429)
        self.assertEqual(code, 429)
        self.assertEqual(err_type, "rate_limit_error")
        self.assertIn("触发上游限流", msg)
        self.assertIn("原始信息：rate limit", msg)

    def test_body_code_used_when_status_is_200(self):
        raw = b'{"error":{"message":"quota exhausted","code":503}}'
        self.assertEqual(gateway._parse_upstream_error(raw, 200)[0], 503)

    def test_keeps_upstream_type_outside_429_401_403(self):
        raw = b'{"error":{"message":"overloaded","type":"overloaded_error"}}'
        code, err_type, _ = gateway._parse_upstream_error(raw, 500)
        self.assertEqual((code, err_type), (500, "overloaded_error"))

    def test_plain_text_body_falls_back(self):
        code, err_type, msg = gateway._parse_upstream_error(b"bad gateway", 502)
        self.assertEqual((code, err_type), (502, "upstream_error"))
        self.assertIn("bad gateway", msg)

    def test_localize_is_idempotent(self):
        raw = b'{"error":{"message":"rate limit exceeded"}}'
        once = gateway._localize_error(raw, 429)
        twice = gateway._localize_error(once, 429)
        self.assertEqual(
            json.loads(once)["error"]["message"],
            json.loads(twice)["error"]["message"],
        )

    def test_error_fields_keep_reason_when_body_already_localized(self):
        raw = b'{"error":{"message":"rate limit exceeded"}}'
        localized = gateway._localize_error(raw, 429)
        _, msg = gateway._error_fields(429, localized)
        self.assertIn("触发上游限流", msg)
        self.assertIn("rate limit exceeded", msg)


# ------------------------------------------------------------------ 接口与入账


class TestGatewayApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(gateway.app, base_url=ADMIN_HOST)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        log_store.clear()
        gateway._MODEL_CIRCUIT.clear()
        self._orig_client = gateway._client
        self._orig_grace = gateway.GRACE
        self._orig_index = gateway._token_index_cached
        self._orig_consume = gateway.quota_store.consume
        gateway._token_index_cached = lambda: {}  # 不读 New API 的 sqlite
        gateway.token_store.seed_for_test(KEY.removeprefix("Bearer "), name="test-friend")
        self.consumed: list[str] = []
        gateway.quota_store.consume = lambda key, model: self.consumed.append(model)
        gateway._ADMIN_SESSIONS["ut-session"] = time.time() + 3600
        # 直接塞一个会话 cookie，绕过密码登录
        self.client.cookies.set("gw_admin", "ut-session", domain="admin.example.com")

    def tearDown(self):
        gateway._client = self._orig_client
        gateway.GRACE = self._orig_grace
        gateway._token_index_cached = self._orig_index
        gateway.quota_store.consume = self._orig_consume
        gateway._ADMIN_SESSIONS.pop("ut-session", None)

    def _post_chat(self, stream: bool, **extra):
        payload = {"model": MODEL, "stream": stream, "messages": [{"role": "user", "content": "hi"}]}
        payload.update(extra)
        return self.client.post(
            "/v1/chat/completions", json=payload, headers={"Authorization": KEY}
        )

    def test_logs_page_has_token_columns(self):
        r = self.client.get("/logs")
        self.assertEqual(r.status_code, 200)
        html = r.text
        for needle in ("<th>输入</th>", "<th>输出</th>", "<th>总Token</th>", 'colspan="10"'):
            self.assertIn(needle, html)
        for needle in ("输入 Token", "输出 Token", "总 Token", "prompt_tokens", "toLocaleString"):
            self.assertIn(needle, html)

    def test_logs_api_exposes_token_fields(self):
        log_store.record(
            key_id="kid-1", key_name="朋友A", model=MODEL, status=200, duration_ms=5.0,
            usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        )
        body = self.client.get("/__gateway/logs?limit=10").json()
        self.assertTrue(body["success"])
        self.assertEqual(body["stats"]["total_tokens"], 7)
        row = body["logs"][0]
        self.assertEqual(row["prompt_tokens"], 3)
        self.assertEqual(row["completion_tokens"], 4)
        self.assertEqual(row["total_tokens"], 7)

    def test_logs_api_respects_period_params(self):
        now = time.time()
        mid = now - 200
        for ts, model, tokens in ((now - 300, "m-old", 10), (mid, "m-mid", 20)):
            log_store.record(
                key_id="kid-1", key_name="朋友A", model=model, status=200, duration_ms=1.0,
                usage={"prompt_tokens": tokens, "completion_tokens": 1, "total_tokens": tokens + 1},
            )
            log_store._LOGS[0]["ts"] = ts

        body = self.client.get(
            f"/__gateway/logs?start_ts={mid - 50}&end_ts={mid + 50}"
        ).json()
        self.assertEqual([r["model"] for r in body["logs"]], ["m-mid"])
        self.assertEqual(body["stats"]["total"], 1)
        self.assertEqual(body["stats"]["prompt_tokens"], 20)
        self.assertEqual(body["models"], ["m-mid"])

        # 非法值按未传处理，退化为「不限时间」
        loose = self.client.get("/__gateway/logs?start_ts=abc&end_ts=").json()
        self.assertEqual(len(loose["logs"]), 2)

    def test_logs_api_stats_follow_all_filters(self):
        now = time.time()
        rows = [
            ("kid-1", "m1", 200, 10),
            ("kid-1", "m2", 500, 20),
            ("kid-2", "m1", 200, 30),
        ]
        for i, (kid, model, status, tokens) in enumerate(rows):
            log_store.record(
                key_id=kid, key_name="A", model=model, status=status,
                duration_ms=1.0,
                usage={"prompt_tokens": tokens, "completion_tokens": 0,
                       "total_tokens": tokens},
            )
            log_store._LOGS[0]["ts"] = now - 100 + i

        body = self.client.get("/__gateway/logs?model=m1").json()
        self.assertEqual(body["stats"]["total"], 2)
        self.assertEqual(body["stats"]["ok"], 2)
        self.assertEqual(body["stats"]["total_tokens"], 40)
        self.assertEqual(len(body["logs"]), 2)

        body = self.client.get("/__gateway/logs?only_error=1").json()
        self.assertEqual(body["stats"]["total"], 1)
        self.assertEqual(body["stats"]["error"], 1)
        self.assertEqual(body["stats"]["total_tokens"], 20)

        body = self.client.get("/__gateway/logs?model=m1&key_id=kid-2").json()
        self.assertEqual(body["stats"]["total"], 1)
        self.assertEqual(body["stats"]["total_tokens"], 30)

    def test_deleted_key_name_is_restored_in_logs(self):
        import hashlib
        import sqlite3

        db = _tmp_path("one-api-deleted.db")
        conn = sqlite3.connect(db)
        try:
            conn.execute("create table tokens (name text, key text, deleted_at text)")
            conn.execute(
                "insert into tokens (name, key, deleted_at) values (?,?,?)",
                ("deleted-friend", "deletedkey123", "2026-01-01 00:00:00"),
            )
            conn.commit()
        finally:
            conn.close()

        kid = hashlib.sha256(b"sk-deletedkey123").hexdigest()[:16]
        old = os.environ.get("GATEWAY_NEWAPI_DB")
        os.environ["GATEWAY_NEWAPI_DB"] = str(db)
        try:
            log_store.record(key_id=kid, key_name="sk-****d123", model=MODEL,
                             status=200, duration_ms=1.0)
            body = self.client.get("/__gateway/logs?limit=10").json()
            self.assertEqual(body["logs"][0]["key_name"], "deleted-friend")

            # 配额页仍然不显示已删除密钥
            keys = self.client.get("/__gateway/quota/keys").json()["keys"]
            self.assertNotIn(kid, [k["key_id"] for k in keys])
        finally:
            if old is None:
                os.environ.pop("GATEWAY_NEWAPI_DB", None)
            else:
                os.environ["GATEWAY_NEWAPI_DB"] = old

    def test_logs_page_has_cycle_controls(self):
        html = self.client.get("/logs").text
        for needle in ("当前周期", "上一周期", "下一周期", "全部记录", "cycleLabel", "16:00"):
            self.assertIn(needle, html)
        self.assertIn("持久保留最近 7 个 16:00 周期", html)
        self.assertNotIn("网关重启后清空", html)
        self.assertIn("start_ts=", html)
        self.assertIn("end_ts=", html)

    def test_nonstream_request_records_usage(self):
        gateway._client = _FakeClient(
            _completion("快速回复", {"prompt_tokens": 21, "completion_tokens": 8, "total_tokens": 29})
        )
        r = self._post_chat(stream=False)
        self.assertEqual(r.status_code, 200)
        rows = log_store.query()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], 200)
        self.assertFalse(row["is_stream"])
        self.assertEqual(row["total_tokens"], 29)
        self.assertEqual(row["completion_tokens"], 8)

    def test_slow_nonstream_request_is_logged(self):
        gateway.GRACE = 0.005
        gateway._client = _FakeClient(
            _completion("慢回复", {"prompt_tokens": 40, "completion_tokens": 2, "total_tokens": 42}),
            delay=0.08,
        )
        r = self._post_chat(stream=False)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.text.lstrip().startswith("{"))
        rows = log_store.query()
        self.assertEqual(len(rows), 1, "换行保活路径必须补上日志")
        row = rows[0]
        self.assertEqual(row["status"], 200)
        self.assertFalse(row["is_stream"])
        self.assertEqual(row["prompt_tokens"], 40)
        self.assertEqual(row["total_tokens"], 42)

    def test_stream_request_records_tail_usage(self):
        chunks = [
            b'data: {"choices":[{"index":0,"delta":{"content":"\\u4f60"}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"\\u597d"}}]}\n\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":7,"total_tokens":18}}\n\n',
            b"data: [DONE]\n\n",
        ]
        fake = _FakeClient(chunks=chunks)
        gateway._client = fake
        r = self._post_chat(stream=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("data:", r.text)
        self.assertEqual(r.text.count("data: [DONE]"), 1, "押后发送的 [DONE] 不能丢也不能重复")
        # 透传给上游的请求体应已补上 include_usage
        sent = json.loads(fake.last_body)
        self.assertEqual(sent["stream_options"], {"include_usage": True})
        rows = log_store.query()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["is_stream"])
        self.assertEqual(row["status"], 200)
        self.assertEqual(row["prompt_tokens"], 11)
        self.assertEqual(row["completion_tokens"], 7)
        self.assertEqual(row["total_tokens"], 18)

    def test_stream_upstream_error_is_logged_not_raised(self):
        gateway._client = _FakeClient(chunks=[b'{"error":{"message":"boom"}}'], stream_status=500)
        r = self._post_chat(stream=True)
        self.assertEqual(r.status_code, 200)  # SSE 已开流，错误以 data 帧下发
        rows = log_store.query()
        self.assertEqual(len(rows), 1, "上游报错也必须留一条日志")
        self.assertEqual(rows[0]["status"], 500)  # 真实上游状态码，不再硬编码 502
        self.assertEqual(rows[0]["error_type"], "api_error")
        self.assertIn("boom", rows[0]["error_message"])
        self.assertEqual(self.consumed, [])

    def test_stream_http_503_keeps_real_code_and_type(self):
        gateway._client = _FakeClient(
            chunks=[b'{"error":{"message":"upstream overloaded","type":"overloaded_error","code":503}}'],
            stream_status=503,
        )
        r = self._post_chat(stream=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('"code": 503', r.text)
        self.assertIn("overloaded_error", r.text)
        self.assertIn("上游服务过载", r.text)  # 中文化说明已同步给下游
        self.assertIn("data: [DONE]", r.text)
        row = log_store.query()[0]
        self.assertEqual(row["status"], 503)
        self.assertEqual(row["error_type"], "overloaded_error")
        self.assertIn("上游服务过载", row["error_message"])
        self.assertEqual(self.consumed, [])

    def test_stream_http_429_keeps_real_code(self):
        gateway._client = _FakeClient(
            chunks=[b'{"error":{"message":"rate limit exceeded"}}'],
            stream_status=429,
        )
        r = self._post_chat(stream=True)
        self.assertIn('"code": 429', r.text)
        row = log_store.query()[0]
        self.assertEqual(row["status"], 429)
        self.assertEqual(row["error_type"], "rate_limit_error")
        self.assertEqual(self.consumed, [])

    def test_stream_inline_error_logs_real_code_without_quota(self):
        chunks = [
            b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n',
            b'data: {"error":{"message":"quota exhausted","code":503,"type":"upstream_error"}}\n\n',
            b'data: [DONE]\n\n',
        ]
        gateway._client = _FakeClient(chunks=chunks)
        r = self._post_chat(stream=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('"code":503', r.text)  # 原报错帧照常透传（上游紧凑格式）
        row = log_store.query()[0]
        self.assertEqual(row["status"], 503)
        self.assertEqual(row["error_type"], "upstream_error")
        self.assertIn("quota exhausted", row["error_message"])
        self.assertEqual(self.consumed, [], "上游报错不能扣朋友配额")

    def test_stream_empty_response_marks_502_and_notifies(self):
        chunks = [
            b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":0,"total_tokens":5}}\n\n',
            b"data: [DONE]\n\n",
        ]
        gateway._client = _FakeClient(chunks=chunks)
        r = self._post_chat(stream=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("empty_response", r.text)
        self.assertIn('"code": 502', r.text)
        self.assertIn("空回复", r.text)
        # 错误帧必须排在上游 [DONE] 之前，否则客户端会直接忽略
        self.assertLess(r.text.index("empty_response"), r.text.index("data: [DONE]"))
        row = log_store.query()[0]
        self.assertEqual(row["status"], 502)
        self.assertEqual(row["error_type"], "empty_response")
        self.assertIn("空回复", row["error_message"])
        self.assertEqual(self.consumed, [])

    def test_stream_tool_calls_only_counts_as_success(self):
        chunks = [
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1"}]}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        gateway._client = _FakeClient(chunks=chunks)
        r = self._post_chat(stream=True)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("empty_response", r.text)
        row = log_store.query()[0]
        self.assertEqual(row["status"], 200)
        self.assertEqual(self.consumed, [MODEL], "纯工具调用是正常成功，要计次")

    def test_stream_chunk_with_literal_done_is_not_dropped(self):
        chunks = [
            b'data: {"choices":[{"index":0,"delta":{"content":"[DONE]"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        gateway._client = _FakeClient(chunks=chunks)
        r = self._post_chat(stream=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('"[DONE]"', r.text, "正文里的 [DONE] 字面量不能被误判为结束行丢弃")
        self.assertEqual(r.text.count("data: [DONE]"), 1)
        self.assertLess(r.text.index('"[DONE]"'), r.text.index("data: [DONE]"))
        row = log_store.query()[0]
        self.assertEqual(row["status"], 200)
        self.assertEqual(self.consumed, [MODEL])

    def test_stream_same_chunk_content_and_done_splits_correctly(self):
        chunks = [
            b'data: {"choices":[{"index":0,"delta":{"content":"hello"}}]}\n\n'
            b"data: [DONE]\n\n",
        ]
        gateway._client = _FakeClient(chunks=chunks)
        r = self._post_chat(stream=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('"content":"hello"', r.text)
        self.assertEqual(r.text.count("data: [DONE]"), 1)

    def test_on_token_deleted_clears_key_window_hits(self):
        from collections import deque

        gateway._reset_key_limits_for_test()
        key = "sk-unit-window-deleted"
        kid = gateway.quota_store.key_id(key)
        gateway._KEY_WINDOW_HITS[kid] = deque([time.monotonic()])
        self.assertIn(kid, gateway._KEY_WINDOW_HITS)
        try:
            gateway._on_token_deleted(key)
            self.assertNotIn(kid, gateway._KEY_WINDOW_HITS)

            old_key = "sk-unit-window-rotate-old"
            new_key = "sk-unit-window-rotate-new"
            old_kid = gateway.quota_store.key_id(old_key)
            gateway._KEY_WINDOW_HITS[old_kid] = deque([time.monotonic()])
            gateway._on_token_rotated(old_key, new_key)
            self.assertNotIn(old_kid, gateway._KEY_WINDOW_HITS)
        finally:
            gateway._reset_key_limits_for_test()

    def test_nonstream_error_logs_real_status_and_reason(self):
        gateway._client = _FakeClient({"error": {"message": "invalid model"}}, status=400)
        r = self._post_chat(stream=False)
        self.assertEqual(r.status_code, 400)
        self.assertIn("（原始信息：invalid model）", r.text)
        row = log_store.query()[0]
        self.assertEqual(row["status"], 400)
        self.assertIn("（原始信息：invalid model）", row["error_message"])
        self.assertEqual(self.consumed, [])

    def test_slow_nonstream_error_is_localized(self):
        gateway.GRACE = 0.005
        gateway._client = _FakeClient(
            {"error": {"message": "rate limit exceeded"}}, delay=0.06, status=429
        )
        r = self._post_chat(stream=False)
        self.assertIn("触发上游限流", r.text)
        self.assertIn('"code": 429', r.text)
        row = log_store.query()[0]
        self.assertEqual(row["status"], 429)
        self.assertEqual(row["error_type"], "rate_limit_error")
        self.assertIn("rate limit exceeded", row["error_message"])
        self.assertEqual(self.consumed, [])

    def test_slow_nonstream_updates_model_circuit_and_respects_cooldown_toggle(self):
        async def _run(status: int, error_cooldown: bool) -> None:
            async def _response():
                return _FakeResponse(
                    status,
                    json.dumps(_completion("ok", None), ensure_ascii=False).encode("utf-8"),
                )

            task = asyncio.create_task(_response())
            gen = gateway._newline_keepalive(
                task, "sk-unit-test-key", MODEL, b"{}",
                kid="kid-slow-cd", kname="slow-cd", t0=time.time(),
                error_cooldown=error_cooldown,
            )
            async for _chunk in gen:
                pass

        slot = gateway._circuit_slot(MODEL)
        try:
            # 慢路径 503 且 error_cooldown=True：记一次模型错误
            gateway._MODEL_CIRCUIT.clear()
            asyncio.run(_run(503, True))
            self.assertEqual(len(gateway._MODEL_CIRCUIT.get(slot, {}).get("fails", [])), 1)

            # 慢路径 503 但 error_cooldown=False：不写全局熔断
            gateway._MODEL_CIRCUIT.clear()
            asyncio.run(_run(503, False))
            self.assertNotIn(slot, gateway._MODEL_CIRCUIT)

            # 慢路径成功：清掉此前累计的错误
            gateway._MODEL_CIRCUIT[slot] = {"fails": [time.time()], "cooldown_until": 0.0}
            asyncio.run(_run(200, True))
            self.assertNotIn(slot, gateway._MODEL_CIRCUIT)
        finally:
            gateway._MODEL_CIRCUIT.clear()

    def test_slow_nonstream_generator_exit_logs_499_not_502(self):
        async def _run() -> None:
            loop = asyncio.get_running_loop()
            pending = loop.create_future()
            gen = gateway._newline_keepalive(
                pending, "sk-unit-test-key", MODEL, b"{}",
                kid="kid-slow-ge", kname="slow-ge", t0=time.time(),
            )
            first = await gen.__anext__()
            self.assertEqual(first, b"\n")
            await gen.aclose()
            self.assertTrue(pending.cancelled(), "GeneratorExit 时必须取消未完成的上游任务")

        asyncio.run(_run())
        rows = log_store.query()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], 499)
        self.assertEqual(rows[0]["error_type"], "client_closed")
        self.assertNotEqual(rows[0]["status"], 502)

    def test_cache_replay_logs_no_new_tokens(self):
        cache_store.save(
            "sk-unit-test-key", MODEL, "缓存正文",
            finish_reason="stop",
            usage={"prompt_tokens": 50, "completion_tokens": 60, "total_tokens": 110},
        )
        gateway._client = _FakeClient(_completion("不该被调用", None))
        r = self._post_chat(stream=False, model=MODEL + "-缓存")
        self.assertEqual(r.status_code, 200)
        rows = log_store.query()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["is_cache"])
        self.assertIsNone(rows[0]["prompt_tokens"])
        self.assertIsNone(rows[0]["total_tokens"])


# ------------------------------------------------------------------ 临时域名（方案 B）


class TestQuickTunnel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = TestClient(gateway.app, base_url=ADMIN_HOST)
        cls.admin.__enter__()
        cls.quick = TestClient(gateway.app, base_url="http://new-abc.trycloudflare.com")
        cls.quick.__enter__()
        cls.old = TestClient(gateway.app, base_url="http://old-xyz.trycloudflare.com")
        cls.old.__enter__()

    @classmethod
    def tearDownClass(cls):
        for client in (cls.admin, cls.quick, cls.old):
            client.__exit__(None, None, None)

    def setUp(self):
        self._orig_url_file = gateway.QUICK_URL_FILE
        self._orig_client = gateway._client
        self._orig_index = gateway._token_index_cached
        gateway._token_index_cached = lambda: {}
        gateway.QUICK_URL_FILE = _tmp_path("current-url.txt")
        gateway.QUICK_URL_FILE.write_text(
            "https://new-abc.trycloudflare.com/\n", encoding="utf-8"
        )
        gateway._client = _FakeClient({"data": [{"id": "m-test"}]})
        gateway._ADMIN_SESSIONS["ut-session"] = time.time() + 3600
        self.admin.cookies.set("gw_admin", "ut-session", domain="admin.example.com")

    def tearDown(self):
        gateway.QUICK_URL_FILE = self._orig_url_file
        gateway._client = self._orig_client
        gateway._token_index_cached = self._orig_index
        gateway._ADMIN_SESSIONS.pop("ut-session", None)

    def test_read_quick_url_normalizes_and_limits(self):
        self.assertEqual(gateway._read_quick_url(), "https://new-abc.trycloudflare.com")
        self.assertEqual(gateway._quick_host(), "new-abc.trycloudflare.com")
        # 不是 *.trycloudflare.com 一律当没配置
        gateway.QUICK_URL_FILE.write_text("https://evil.example.com/", encoding="utf-8")
        self.assertEqual(gateway._read_quick_url(), "")
        self.assertEqual(gateway._quick_host(), "")

    def test_quick_host_allows_v1_models(self):
        gateway.token_store.seed_for_test(KEY.removeprefix("Bearer "), name="quick-friend")
        r = self.quick.get("/v1/models", headers={"Authorization": KEY})
        self.assertEqual(r.status_code, 200)

    def test_quick_host_rejects_non_v1_and_admin_paths(self):
        for path in ("/", "/console", "/console/log", "/login", "/logs",
                     "/quota", "/slug", "/__gateway/logs"):
            r = self.quick.get(path)
            self.assertEqual(r.status_code, 404, path)

    def test_obsolete_quick_host_is_rejected(self):
        r = self.old.get("/v1/models")
        self.assertEqual(r.status_code, 404)
        self.assertIn("已失效", r.text)
        r2 = self.old.post("/v1/chat/completions", json={"model": "m"})
        self.assertEqual(r2.status_code, 404)

    def test_quick_url_api_requires_login(self):
        self.admin.cookies.clear()
        r = self.admin.get("/__gateway/quick-url")
        self.assertEqual(r.status_code, 401)

    def test_quick_url_api_returns_api_url(self):
        body = self.admin.get("/__gateway/quick-url").json()
        self.assertTrue(body["success"])
        self.assertEqual(body["url"], "https://new-abc.trycloudflare.com")
        self.assertEqual(body["api_url"], "https://new-abc.trycloudflare.com/v1")

    def test_slug_page_points_to_quick_url(self):
        html = self.admin.get("/slug").text
        self.assertIn("/__gateway/quick-url", html)
        self.assertIn("/__gateway/quick-url/rotate", html)
        self.assertIn("换一个临时域名", html)
        self.assertIn("当前给朋友用的地址（临时域名·不含原域名）", html)
        self.assertIn("https://admin.example.com", html)
        # 朋友地址不再由固定域名拼出来
        self.assertNotIn("'.' + domain", html)
        self.assertNotIn("'https://' + s", html)


# ------------------------------------------------------------------ /admin 原生控制台


class TestNativeAdminUi(unittest.TestCase):
    """验证原生 /admin 控制台路由与鉴权，以及网关不再重复注入 reply_tool。"""

    def test_no_inject_js_or_reply_tool_in_gateway(self):
        self.assertFalse(hasattr(gateway, "INJECT_JS"))
        self.assertFalse(hasattr(gateway, "reply_tool"))

    def test_admin_requires_login_and_serves_html(self):
        client = TestClient(gateway.app)
        unauth = client.get(f"{ADMIN_HOST}/admin", follow_redirects=False)
        self.assertEqual(unauth.status_code, 302)
        gateway._ADMIN_SESSIONS["adm-native"] = time.time() + 3600
        try:
            domain = "admin.example.com" if "example.com" in ADMIN_HOST else "admin.example.com"
            client.cookies.set("gw_admin", "adm-native", domain=domain)
            ok = client.get(f"{ADMIN_HOST}/admin")
            self.assertEqual(ok.status_code, 200)
            self.assertIn("Egg Relay", ok.text)
        finally:
            gateway._ADMIN_SESSIONS.pop("adm-native", None)

class TestDeletedKeysFiltered(unittest.TestCase):
    """已被删除（软删除或硬删除）的密钥不应出现在 /__gateway/quota/keys。"""

    def test_filters_soft_and_hard_deleted_keys_when_db_present(self):
        import sqlite3

        db_path = Path(f"_gwtmp_{uuid.uuid4().hex[:8]}_oneapi.db")
        orig_db = os.environ.get("GATEWAY_NEWAPI_DB")
        try:
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "create table tokens (id integer primary key, name text, key text, deleted_at text)"
            )
            conn.execute(
                "insert into tokens (name, key, deleted_at) values (?, ?, null)",
                ("alive-key", "alive123456"),
            )
            conn.execute(
                "insert into tokens (name, key, deleted_at) values (?, ?, ?)",
                ("soft-deleted", "softdead999", "2026-12-12 10:00:00"),
            )
            conn.commit()
            conn.close()

            gateway.quota_store.consume("sk-alive123456", "gemini-4-argon")
            gateway.quota_store.consume("sk-softdead999", "gemini-4-argon")
            gateway.quota_store.consume("sk-harddead000", "gemini-4-argon")

            os.environ["GATEWAY_NEWAPI_DB"] = str(db_path)
            client = TestClient(gateway.app)
            token = "unit-test-token-" + uuid.uuid4().hex[:6]
            gateway._ADMIN_SESSIONS[token] = time.time() + 600
            client.cookies.set(gateway._ADMIN_COOKIE, token)

            r = client.get(
                "/__gateway/quota/keys",
                headers={"host": "admin.example.com"},
            )
            self.assertEqual(r.status_code, 200)
            names = [item["name"] for item in r.json()["keys"]]
            self.assertEqual(names, ["alive-key"])
        finally:
            if orig_db is None:
                os.environ.pop("GATEWAY_NEWAPI_DB", None)
            else:
                os.environ["GATEWAY_NEWAPI_DB"] = orig_db
            if db_path.exists():
                db_path.unlink()

    def test_localhost_is_admin_only_when_not_public(self):
        client = TestClient(gateway.app)
        self.assertEqual(
            client.get("/login", headers={"host": "127.0.0.1:3001"}).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                "/login",
                headers={"host": "127.0.0.1:3001", "cf-connecting-ip": "1.2.3.4"},
            ).status_code,
            404,
        )

    def test_ensure_admin_unlimited_quota_tops_up_only_admins(self):
        import sqlite3

        db_path = Path(f"_gwtmp_{uuid.uuid4().hex[:8]}_users.db")
        try:
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "create table users (id integer primary key, username text, role integer, quota integer)"
            )
            conn.execute("insert into users values (1, 'root', 100, 1000)")
            conn.execute("insert into users values (2, 'normal', 1, 1000)")
            conn.commit()
            conn.close()

            changed = gateway._ensure_admin_unlimited_quota(str(db_path))
            self.assertEqual(changed, 1)

            conn = sqlite3.connect(str(db_path))
            rows = dict(conn.execute("select username, quota from users").fetchall())
            conn.close()
            self.assertEqual(rows["root"], gateway._ADMIN_QUOTA_TARGET)
            self.assertEqual(rows["normal"], 1000)
        finally:
            if db_path.exists():
                db_path.unlink()

    def test_signed_cookie_survives_session_clear_and_parses_uid(self):
        resp = gateway.JSONResponse({"success": True})
        gateway._issue_admin_cookie(resp, uid=7)
        cookie_hdr = "; ".join(c.split(";", 1)[0] for c in resp.headers.getlist("set-cookie"))
        # 模拟重启清空内存会话表
        gateway._ADMIN_SESSIONS.clear()

        class _Req:
            headers = {"cookie": cookie_hdr}

        ok, uid = gateway._parse_admin_cookie(_Req())
        self.assertTrue(ok)
        self.assertEqual(uid, 7)

    def test_cache_list_single_char_name_and_delete_by_key_id(self):
        import sqlite3

        db_path = Path(f"_gwtmp_{uuid.uuid4().hex[:8]}_cache.db")
        orig_db = os.environ.get("GATEWAY_NEWAPI_DB")
        gateway.cache_store.clear()
        try:
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "create table tokens (id integer primary key, name text, key text, deleted_at text)"
            )
            conn.execute(
                "insert into tokens (name, key, deleted_at) values (?, ?, null)",
                ("A", "singlechar123"),
            )
            conn.commit()
            conn.close()

            os.environ["GATEWAY_NEWAPI_DB"] = str(db_path)
            gateway.cache_store.save("sk-singlechar123", "gemini-3.8-flash", "cached-body")

            client = TestClient(gateway.app)
            token = "unit-cache-" + uuid.uuid4().hex[:6]
            gateway._ADMIN_SESSIONS[token] = time.time() + 600
            client.cookies.set(gateway._ADMIN_COOKIE, token)

            r_list = client.get("/__gateway/cache", headers={"host": "admin.example.com"})
            self.assertEqual(r_list.status_code, 200)
            items = r_list.json()["items"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["key_name"], "A")
            self.assertFalse(items[0]["key_deleted"])

            kid = items[0]["key_id"]
            r_del = client.delete(
                f"/__gateway/cache?key_id={kid}&model=gemini-3.8-flash",
                headers={"host": "admin.example.com"},
            )
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(r_del.json()["removed"], 1)
            self.assertEqual(gateway.cache_store.stats()["entries"], 0)
        finally:
            gateway.cache_store.clear()
            if orig_db is None:
                os.environ.pop("GATEWAY_NEWAPI_DB", None)
            else:
                os.environ["GATEWAY_NEWAPI_DB"] = orig_db
            if db_path.exists():
                db_path.unlink()

    def test_admin_api_contracts_match_ui(self):
        client = TestClient(gateway.app)
        token = "unit-contract-" + uuid.uuid4().hex[:6]
        gateway._ADMIN_SESSIONS[token] = time.time() + 600
        client.cookies.set(gateway._ADMIN_COOKIE, token)
        h = client.get("/__gateway/health", headers={"host": "admin.example.com"}).json()
        self.assertIn("requests", h["stats"])
        l = client.get("/__gateway/logs?limit=5", headers={"host": "admin.example.com"}).json()
        self.assertIn("keys", l)
        self.assertIn("error", l["stats"])

    def test_standalone_token_crud_and_login(self):
        gateway.token_store.clear()
        client = TestClient(gateway.app)
        # 错误密码 401
        bad = client.post(
            "/__gateway/login",
            headers={"host": "admin.example.com"},
            json={"password": "wrong-password"},
        )
        self.assertEqual(bad.status_code, 401)
        # 正确密码 200 并写 cookie
        ok = client.post(
            "/__gateway/login",
            headers={"host": "admin.example.com"},
            json={"password": gateway._admin_password()},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json()["success"])
        csrf_hdr = {"host": "admin.example.com", "X-CSRF-Token": ok.cookies.get("gw_csrf") or ""}

        # 新建/列出/禁用/启用/删除密钥
        c_resp = client.post(
            "/api/token/",
            headers=csrf_hdr,
            json={"name": "朋友甲"},
        )
        self.assertEqual(c_resp.status_code, 200)
        tok = c_resp.json()["data"]
        full_key = "sk-" + tok["key"]
        self.assertIsNotNone(gateway.token_store.verify(full_key))

        # 禁用后校验失败
        t_resp = client.post(
            f"/api/token/{tok['id']}/toggle",
            headers=csrf_hdr,
        )
        self.assertEqual(t_resp.status_code, 200)
        self.assertEqual(t_resp.json()["data"]["status"], 2)
        self.assertIsNone(gateway.token_store.verify(full_key))

        # 删除
        d_resp = client.delete(
            f"/api/token/{tok['id']}",
            headers=csrf_hdr,
        )
        self.assertEqual(d_resp.status_code, 200)
        self.assertEqual(len(gateway.token_store.list_all()), 0)

    def test_model_consecutive_errors_trigger_cooldown(self):
        gateway._MODEL_CIRCUIT.clear()
        gateway.token_store.clear()
        gateway.token_store.seed_for_test(KEY.removeprefix("Bearer "), name="cd-friend")
        orig_client = gateway._client
        orig_consume = gateway.quota_store.consume
        gateway.quota_store.consume = lambda k, m: None
        try:
            gateway._client = _FakeClient(
                {"error": {"message": "upstream overloaded"}},
                status=503,
            )
            client = TestClient(gateway.app, base_url=ADMIN_HOST)
            for _ in range(gateway._MODEL_ERR_THRESHOLD):
                r = client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": KEY},
                    json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r.status_code, 503)

            blocked = client.post(
                "/v1/chat/completions",
                headers={"Authorization": KEY},
                json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("Retry-After", blocked.headers)
            self.assertIn("秒后重试", blocked.json()["error"]["message"])

            # 下游可通过 /my 和 /__gateway/my-quota 查询自己密钥的额度与冷却状态
            my_page = client.get("/my")
            self.assertEqual(my_page.status_code, 200)
            self.assertIn("我的 API 额度查询", my_page.text)
            my_bad = client.post("/__gateway/my-quota", json={"key": "sk-invalid"})
            self.assertEqual(my_bad.status_code, 401)
            my_ok = client.post("/__gateway/my-quota", json={"key": KEY.removeprefix("Bearer ")})
            self.assertEqual(my_ok.status_code, 200)
            my_json = my_ok.json()
            self.assertTrue(my_json["success"])
            self.assertEqual(my_json["name"], "cd-friend")

            # 客户端直接选择虚拟模型「查询额度」发消息也能返回自己的额度
            gateway._client = _FakeClient({"data": [{"id": "gemini-3.8-flash"}]})
            m_list = client.get("/v1/models", headers={"Authorization": KEY}).json()["data"]
            self.assertIn("查询额度", [m["id"] for m in m_list])
            q_ns = client.post(
                "/v1/chat/completions",
                headers={"Authorization": KEY},
                json={"model": "查询额度", "messages": [{"role": "user", "content": "1"}]},
            )
            self.assertEqual(q_ns.status_code, 200)
            self.assertIn("cd-friend", q_ns.json()["choices"][0]["message"]["content"])
            q_st = client.post(
                "/v1/chat/completions",
                headers={"Authorization": KEY},
                json={"model": "查询额度", "stream": True, "messages": [{"role": "user", "content": "1"}]},
            )
            self.assertEqual(q_st.status_code, 200)
            self.assertIn("cd-friend", q_st.text)
        finally:
            gateway._MODEL_CIRCUIT.clear()
            gateway._client = orig_client
            gateway.quota_store.consume = orig_consume

    def test_per_key_error_cooldown_toggle(self):
        gateway._MODEL_CIRCUIT.clear()
        gateway.token_store.clear()
        gateway._ADMIN_SESSIONS["ut-cd-toggle"] = time.time() + 3600
        adm = TestClient(gateway.app, base_url=ADMIN_HOST)
        adm.cookies.set("gw_admin", "ut-cd-toggle", domain="admin.example.com")
        orig_client = gateway._client
        orig_consume = gateway.quota_store.consume
        gateway.quota_store.consume = lambda k, m: None
        try:
            # 1. 新建默认开启 error_cooldown，并支持在设置中关闭/重新开启
            created = adm.post("/api/token/", json={"name": "cd-toggle-key"}).json()["data"]
            self.assertTrue(created["error_cooldown"])
            tid = created["id"]
            full_no_cd = "sk-" + created["key"]

            updated = adm.post(
                f"/api/token/{tid}/settings",
                json={"error_cooldown": False},
            ).json()["data"]
            self.assertFalse(updated["error_cooldown"])

            normal_item = adm.post("/api/token/", json={"name": "normal-cd-key"}).json()["data"]
            self.assertTrue(normal_item["error_cooldown"])
            full_normal = "sk-" + normal_item["key"]

            # 2. 关闭错误冷却的密钥连续遭遇非流式/流式 503 不写入全局 _MODEL_CIRCUIT，也不误伤普通密钥
            gateway._client = _FakeClient(
                {"error": {"message": "upstream overloaded"}},
                status=503,
            )
            client = TestClient(gateway.app, base_url=ADMIN_HOST)
            for _ in range(gateway._MODEL_ERR_THRESHOLD + 2):
                r_ns = client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {full_no_cd}"},
                    json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r_ns.status_code, 503)

            gateway._client = _FakeClient(
                {},
                chunks=[
                    b'data: {"error":{"message":"503 high demand","code":503,"type":"overloaded_error"}}\n\n',
                    b"data: [DONE]\n\n",
                ],
                stream_status=200,
            )
            for _ in range(gateway._MODEL_ERR_THRESHOLD + 1):
                r_st = client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {full_no_cd}"},
                    json={"model": "gemini-3.8-flash", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r_st.status_code, 200)
                self.assertIn("503 high demand", r_st.text)

            self.assertEqual(gateway._model_cooldown_remaining("gemini-3.8-flash"), 0)

            # 3. 普通密钥触发冷却后仅普通密钥被 429 拦截，已关闭开关的密钥依然可直接穿透重试
            gateway._client = _FakeClient(
                {"error": {"message": "upstream overloaded"}},
                status=503,
            )
            for _ in range(gateway._MODEL_ERR_THRESHOLD):
                r_norm = client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {full_normal}"},
                    json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r_norm.status_code, 503)
            self.assertGreater(gateway._model_cooldown_remaining("gemini-3.8-flash"), 0)

            r_norm_blocked = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {full_normal}"},
                json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(r_norm_blocked.status_code, 429)
            self.assertEqual(r_norm_blocked.json()["error"]["type"], "model_cooldown")

            r_bypass = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {full_no_cd}"},
                json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(r_bypass.status_code, 503)

            # 4. /__gateway/my-quota 与 查询额度 同步反映该密钥的关闭状态，/admin 含开关控件
            my_no_cd = client.post("/__gateway/my-quota", json={"key": full_no_cd}).json()
            self.assertFalse(my_no_cd["error_cooldown"])
            for row in my_no_cd.get("rows") or []:
                self.assertEqual(row.get("cooldown_remaining"), 0)

            q_model = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {full_no_cd}"},
                json={"model": "查询额度", "messages": [{"role": "user", "content": "1"}]},
            )
            self.assertEqual(q_model.status_code, 200)
            self.assertIn("关闭（不锁定模型）", q_model.json()["choices"][0]["message"]["content"])
            self.assertIn('id="set-tok-error-cooldown"', gateway.admin_ui.ADMIN_HTML)
            self.assertIn("错误过多冷却", gateway.admin_ui.ADMIN_HTML)
        finally:
            gateway._MODEL_CIRCUIT.clear()
            gateway._client = orig_client
            gateway.quota_store.consume = orig_consume


class TestOpenSourceOutOfBox(unittest.TestCase):
    """验证面向开源用户的 IP 直连管理、后缀规范化与缺失 cloudflared 容错。"""

    def test_literal_ip_admin_entry_requires_login_and_blocks_cf(self):
        client = TestClient(gateway.app)
        # 内网 / Tailscale / VPS IP 直连可打开登录页
        r_login = client.get("/login", headers={"host": "192.168.1.50:3001"})
        self.assertEqual(r_login.status_code, 200)
        # 未登录访问管理页面重定向登录，API 返回 401（绝不免密放行）
        r_adm = client.get(
            "/admin", headers={"host": "100.64.0.5:3001"}, follow_redirects=False
        )
        self.assertEqual(r_adm.status_code, 302)
        r_api = client.get("/__gateway/health", headers={"host": "100.64.0.5:3001"})
        self.assertEqual(r_api.status_code, 401)
        # 经过 Cloudflare 转发时不允许通过伪造 IP Host 进入后台
        r_cf = client.get(
            "/login",
            headers={"host": "192.168.1.50:3001", "cf-connecting-ip": "1.2.3.4"},
        )
        self.assertEqual(r_cf.status_code, 404)

    def test_domain_suffix_normalization(self):
        self.assertEqual(gateway._normalize_domain_suffix("my.dev"), ".my.dev")
        self.assertEqual(gateway._normalize_domain_suffix(".my.dev"), ".my.dev")
        self.assertEqual(gateway._normalize_domain_suffix("  "), ".example.com")

    def test_quick_tunnel_missing_binary_returns_503_json(self):
        orig_exe = gateway.CLOUDFLARED_EXE
        gateway.CLOUDFLARED_EXE = Path("/nonexistent-dir/cloudflared-missing")
        gateway._ADMIN_SESSIONS["ut-oss"] = time.time() + 3600
        try:
            client = TestClient(gateway.app, base_url=ADMIN_HOST)
            client.cookies.set("gw_admin", "ut-oss", domain="admin.example.com")
            r = client.post("/__gateway/quick-url/rotate")
            self.assertEqual(r.status_code, 503)
            body = r.json()
            self.assertFalse(body["success"])
            self.assertIn("cloudflared", body["message"])
        finally:
            gateway.CLOUDFLARED_EXE = orig_exe
            gateway._ADMIN_SESSIONS.pop("ut-oss", None)

    def test_admin_ui_has_quick_tunnel_controls_and_clean_text(self):
        gateway._ADMIN_SESSIONS["ut-oss2"] = time.time() + 3600
        try:
            client = TestClient(gateway.app, base_url=ADMIN_HOST)
            client.cookies.set("gw_admin", "ut-oss2", domain="admin.example.com")
            html = client.get("/admin").text
            self.assertIn("btn-quick-rotate", html)
            self.assertNotIn("New API 会话已过期", html)
        finally:
            gateway._ADMIN_SESSIONS.pop("ut-oss2", None)

    def test_upstream_headers_override_client_auth_headers(self):
        orig = gateway.UPSTREAM_API_KEY
        gateway.UPSTREAM_API_KEY = "sk-internal-test"
        try:
            hdrs = gateway._upstream_headers(
                {
                    "Authorization": "Bearer sk-friend",
                    "x-api-key": "sk-friend",
                    "x-goog-api-key": "sk-friend",
                    "content-type": "application/json",
                }
            )
            self.assertEqual(hdrs["Authorization"], "Bearer sk-internal-test")
            self.assertNotIn("x-api-key", hdrs)
            self.assertNotIn("x-goog-api-key", hdrs)
            self.assertEqual(hdrs["content-type"], "application/json")
        finally:
            gateway.UPSTREAM_API_KEY = orig

    def test_ipv6_host_parsing_and_quick_allow_admin_toggle(self):
        class _R:
            headers = {"host": "[::1]:3001"}
        self.assertEqual(gateway._host_of(_R()), "::1")

        orig_quick = gateway.QUICK_ALLOW_ADMIN
        orig_url_file = gateway.QUICK_URL_FILE
        gateway.QUICK_URL_FILE = _tmp_path("quick-admin-url.txt")
        gateway.QUICK_URL_FILE.write_text("https://adm-test.trycloudflare.com\n", encoding="utf-8")
        try:
            gateway.QUICK_ALLOW_ADMIN = True
            client = TestClient(gateway.app, base_url="https://adm-test.trycloudflare.com")
            self.assertEqual(client.get("/login").status_code, 200)
            self.assertEqual(client.get("/admin", follow_redirects=False).status_code, 302)
        finally:
            gateway.QUICK_ALLOW_ADMIN = orig_quick
            gateway.QUICK_URL_FILE = orig_url_file

    def test_upstream_console_proxy_security_and_html_rewrite(self):
        # 1. HTML rewrite adds __AISTUDIO_BASE__ and prefixes /assets/ & /static/
        raw = b'<html><head><script src="/assets/app.js"></script><link href="/static/a.css"></head></html>'
        rewritten = gateway._rewrite_upstream_html(raw).decode("utf-8")
        self.assertIn("window.__AISTUDIO_BASE__='/upstream'", rewritten)
        self.assertIn('src="/upstream/assets/app.js"', rewritten)
        self.assertIn('href="/upstream/static/a.css"', rewritten)

        # 2. Unauthenticated request even from 127.0.0.1 cannot access /upstream/
        local_client = TestClient(gateway.app, base_url="http://127.0.0.1:3001")
        r_unauth_html = local_client.get(
            "/upstream/",
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )
        self.assertEqual(r_unauth_html.status_code, 302)
        r_unauth_api = local_client.get("/upstream/stats")
        self.assertEqual(r_unauth_api.status_code, 401)

        # 3. Friend subdomain cannot access /upstream/
        friend_client = TestClient(gateway.app, base_url="https://friend.example.com")
        self.assertEqual(friend_client.get("/upstream/").status_code, 404)

        # 4. Authenticated admin gets rewritten HTML & unified admin UI elements
        orig_client = gateway._client
        gateway._ADMIN_SESSIONS["ut-up"] = time.time() + 3600

        class _HtmlClient:
            async def request(self, method, url, headers=None, content=None, timeout=None):
                class _Resp:
                    status_code = 200
                    headers = {"content-type": "text/html; charset=utf-8", "x-frame-options": "DENY"}
                    content = b'<!doctype html><html><head><script src="/assets/idx.js"></script></head><body>ok</body></html>'
                return _Resp()

            async def get(self, url, headers=None, timeout=None):
                return await self.request("GET", url, headers=headers, timeout=timeout)

        gateway._client = _HtmlClient()
        try:
            adm = TestClient(gateway.app, base_url=ADMIN_HOST)
            adm.cookies.set("gw_admin", "ut-up", domain="admin.example.com")
            resp = adm.get("/upstream/", headers={"Accept": "text/html"})
            self.assertEqual(resp.status_code, 200)
            self.assertIn("window.__AISTUDIO_BASE__='/upstream'", resp.text)
            self.assertIn("/upstream/assets/idx.js", resp.text)
            self.assertNotIn("x-frame-options", {k.lower() for k in resp.headers.keys()})

            ui_html = adm.get("/admin").text
            self.assertIn('data-tab="upstream"', ui_html)
            self.assertIn("admin-access-box", ui_html)
            self.assertIn("ov-upstream-box", ui_html)

            info = adm.get("/__gateway/access-info").json()
            self.assertTrue(info["success"])
            self.assertTrue(len(info["admin_urls"]) >= 1)
        finally:
            gateway._client = orig_client
            gateway._ADMIN_SESSIONS.pop("ut-up", None)

    def test_quick_tunnel_private_portal_access_and_upstream_cookie(self):
        orig_quick = gateway.QUICK_ALLOW_ADMIN
        orig_url_file = gateway.QUICK_URL_FILE
        orig_client = gateway._client
        orig_suffix = gateway.DOMAIN_SUFFIX
        orig_portal_env = os.environ.get("GATEWAY_ADMIN_PORTAL_TOKEN")
        gateway.QUICK_ALLOW_ADMIN = False
        gateway.DOMAIN_SUFFIX = ".example.com"
        gateway.QUICK_URL_FILE = _tmp_path("quick-portal-url.txt")
        gateway.QUICK_URL_FILE.write_text("https://new-abc.trycloudflare.com\n", encoding="utf-8")
        os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = "cafe0123deadbeef"

        class _HtmlClient:
            async def request(self, method, url, headers=None, content=None, timeout=None):
                class _Resp:
                    status_code = 200
                    headers = {"content-type": "text/html; charset=utf-8"}
                    content = b"<!doctype html><html><head></head><body>ok</body></html>"
                return _Resp()

            async def get(self, url, headers=None, timeout=None):
                return await self.request("GET", url, headers=headers, timeout=timeout)

        gateway._client = _HtmlClient()
        try:
            portal_token = gateway._admin_portal_token()
            self.assertEqual(portal_token, "cafe0123deadbeef")

            quick_client = TestClient(gateway.app, base_url="https://new-abc.trycloudflare.com")
            # 1. 未认证朋友访问普通登录/后台/反代管理或错误私密口令一律 404
            self.assertEqual(quick_client.get("/login").status_code, 404)
            self.assertEqual(quick_client.get("/admin", follow_redirects=False).status_code, 404)
            self.assertEqual(quick_client.get("/upstream/", follow_redirects=False).status_code, 404)
            self.assertEqual(quick_client.get("/portal-wrongtoken0000").status_code, 404)
            self.assertEqual(
                quick_client.post(
                    "/__gateway/login",
                    json={"password": gateway._admin_password(), "portal": "wrongtoken0000"},
                ).status_code,
                404,
            )

            # 2. 私密路径返回带 portal 校验字段的登录页
            r_portal = quick_client.get(f"/portal-{portal_token}")
            self.assertEqual(r_portal.status_code, 200)
            self.assertIn("/__gateway/login", r_portal.text)
            self.assertEqual(quick_client.get(f"/portal-{portal_token}/login").status_code, 200)

            # 3. 通过私密入口提交密码登录后签发 gw_admin cookie，即可无缝访问 /admin 与 /upstream/
            r_login = quick_client.post(
                "/__gateway/login",
                json={"password": gateway._admin_password(), "portal": portal_token},
            )
            self.assertEqual(r_login.status_code, 200)
            self.assertTrue(r_login.json()["success"])
            cookie_val = quick_client.cookies.get("gw_admin")
            self.assertTrue(cookie_val)

            self.assertEqual(quick_client.get("/admin").status_code, 200)
            self.assertEqual(
                quick_client.get("/upstream/", headers={"Accept": "text/html"}).status_code,
                200,
            )
            info = quick_client.get("/__gateway/access-info").json()
            self.assertEqual(info["portal_path"], f"/portal-{portal_token}")
            self.assertEqual(
                info["quick_portal_url"],
                f"https://new-abc.trycloudflare.com/portal-{portal_token}",
            )

            # 4. 即使携带有效管理员 cookie，旧的/未登记 trycloudflare 域名仍返回 404
            old_client = TestClient(gateway.app, base_url="https://old-expired.trycloudflare.com")
            old_client.cookies.set("gw_admin", cookie_val, domain="old-expired.trycloudflare.com")
            self.assertEqual(old_client.get("/admin").status_code, 404)
            self.assertEqual(old_client.get(f"/portal-{portal_token}").status_code, 404)
        finally:
            gateway.QUICK_ALLOW_ADMIN = orig_quick
            gateway.QUICK_URL_FILE = orig_url_file
            gateway._client = orig_client
            gateway.DOMAIN_SUFFIX = orig_suffix
            if orig_portal_env is None:
                os.environ.pop("GATEWAY_ADMIN_PORTAL_TOKEN", None)
            else:
                os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = orig_portal_env

    def test_instabox_preview_domain_allowed_when_no_custom_domain_but_cf_ip_still_blocked(self):
        orig_suffix = gateway.DOMAIN_SUFFIX
        try:
            gateway.DOMAIN_SUFFIX = ".example.com"
            preview = TestClient(gateway.app, base_url="https://3001-box.instabox.sh")
            self.assertEqual(preview.get("/login", headers={"cf-connecting-ip": "1.2.3.4"}).status_code, 200)
            self.assertEqual(
                preview.get("/admin", headers={"cf-connecting-ip": "1.2.3.4"}, follow_redirects=False).status_code,
                302,
            )

            # 字面 IP 携带 cf-connecting-ip 头部依然拦截，防代理欺骗
            self.assertEqual(
                TestClient(gateway.app, base_url="http://127.0.0.1:3001")
                .get("/login", headers={"cf-connecting-ip": "1.2.3.4"})
                .status_code,
                404,
            )
            self.assertEqual(
                TestClient(gateway.app, base_url="http://192.168.1.50:3001")
                .get("/login", headers={"cf-connecting-ip": "1.2.3.4"})
                .status_code,
                404,
            )

            # 若用户配置了自有域名（非 .example.com），未知外部域名回归 404
            gateway.DOMAIN_SUFFIX = ".custom.dev"
            self.assertEqual(preview.get("/login", headers={"cf-connecting-ip": "1.2.3.4"}).status_code, 404)
        finally:
            gateway.DOMAIN_SUFFIX = orig_suffix

    def test_rotate_quick_tunnel_from_quick_host_delays_old_stop_and_returns_portal_url(self):
        from types import SimpleNamespace
        from unittest import mock

        orig_url_file = gateway.QUICK_URL_FILE
        orig_proc = gateway._QUICK_PROC
        orig_log = gateway._ACTIVE_QUICK_LOG
        orig_portal_env = os.environ.get("GATEWAY_ADMIN_PORTAL_TOKEN")
        gateway.QUICK_URL_FILE = _tmp_path("rot-quick-url.txt")
        gateway.QUICK_URL_FILE.write_text("https://old-abc.trycloudflare.com\n", encoding="utf-8")
        os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = "1122334455667788"
        gateway._ADMIN_SESSIONS["ut-rot"] = time.time() + 3600
        try:
            # 1. HTTP 入口层：在旧临时域名内点击切换，会传入 delay_stop=5.0 并返回新 portal_url
            quick_adm = TestClient(gateway.app, base_url="https://old-abc.trycloudflare.com")
            quick_adm.cookies.set("gw_admin", "ut-rot", domain="old-abc.trycloudflare.com")
            with mock.patch.object(
                gateway,
                "_rotate_quick_tunnel",
                return_value=("https://new-xyz.trycloudflare.com", ""),
            ) as rot_mock:
                res = quick_adm.post("/__gateway/quick-url/rotate")
            self.assertEqual(res.status_code, 200)
            rot_mock.assert_called_once_with(5.0)
            body = res.json()
            self.assertTrue(body["success"])
            self.assertTrue(body["rotated_from_quick"])
            self.assertEqual(body["url"], "https://new-xyz.trycloudflare.com")
            self.assertEqual(body["api_url"], "https://new-xyz.trycloudflare.com/v1")
            self.assertEqual(
                body["portal_url"],
                "https://new-xyz.trycloudflare.com/portal-1122334455667788",
            )
            self.assertIn("d.portal_url", gateway.admin_ui.ADMIN_HTML)

            # 2. _rotate_quick_tunnel(delay_stop=5.0) 先启动新进程、延后杀旧进程；失败时保留旧进程
            old_proc = mock.MagicMock(pid=101)
            new_proc = mock.MagicMock(pid=202)
            gateway._QUICK_PROC = old_proc
            used_log = _tmp_path("rot.alt.log")

            def _fake_start(log_file=None):
                gateway._QUICK_PROC = new_proc
                return True, "", used_log

            started_timers = []

            class _FakeTimer:
                def __init__(self, interval, fn, args=()):
                    self.interval = interval
                    self.fn = fn
                    self.args = args
                    self.daemon = False

                def start(self):
                    started_timers.append(self)

            with (
                mock.patch.object(gateway, "_start_quick_tunnel", side_effect=_fake_start),
                mock.patch.object(gateway, "_wait_quick_url", return_value="https://new-xyz.trycloudflare.com"),
                mock.patch.object(gateway, "_terminate_proc") as term_mock,
                mock.patch.object(gateway, "_stop_quick_tunnels") as stop_mock,
                mock.patch.object(gateway.threading, "Timer", _FakeTimer),
            ):
                u, err = gateway._rotate_quick_tunnel(delay_stop=5.0)
            self.assertEqual(err, "")
            self.assertEqual(u, "https://new-xyz.trycloudflare.com")
            term_mock.assert_not_called()
            stop_mock.assert_not_called()
            self.assertEqual(len(started_timers), 1)
            self.assertEqual(started_timers[0].interval, 5.0)

            # 若新隧道启动超时，仅回收新进程、不杀原有 old_proc
            gateway._QUICK_PROC = old_proc
            with (
                mock.patch.object(gateway, "_start_quick_tunnel", side_effect=_fake_start),
                mock.patch.object(gateway, "_wait_quick_url", return_value=""),
                mock.patch.object(gateway, "_terminate_proc") as term_mock2,
            ):
                u2, err2 = gateway._rotate_quick_tunnel(delay_stop=5.0)
            self.assertEqual(u2, "")
            self.assertIn("20 秒内没拿到新临时地址", err2)
            term_mock2.assert_called_once_with(new_proc)
            self.assertIs(gateway._QUICK_PROC, old_proc)
        finally:
            gateway.QUICK_URL_FILE = orig_url_file
            gateway._QUICK_PROC = orig_proc
            gateway._ACTIVE_QUICK_LOG = orig_log
            gateway._ADMIN_SESSIONS.pop("ut-rot", None)
            if orig_portal_env is None:
                os.environ.pop("GATEWAY_ADMIN_PORTAL_TOKEN", None)
            else:
                os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = orig_portal_env

    def test_portal_login_and_cookie_work_on_preview_domain_even_with_custom_domain_suffix(self):
        orig_suffix = gateway.DOMAIN_SUFFIX
        orig_client = gateway._client
        orig_portal_env = os.environ.get("GATEWAY_ADMIN_PORTAL_TOKEN")
        gateway.DOMAIN_SUFFIX = ".custom.dev"
        os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = "feedface87654321"

        class _HtmlClient:
            async def request(self, method, url, headers=None, content=None, timeout=None):
                class _Resp:
                    status_code = 200
                    headers = {"content-type": "text/html; charset=utf-8"}
                    content = b"<!doctype html><html><head></head><body>ok</body></html>"
                return _Resp()

            async def get(self, url, headers=None, timeout=None):
                return await self.request("GET", url, headers=headers, timeout=timeout)

        gateway._client = _HtmlClient()
        try:
            # 1. 朋友子域名即使带私密口令或有效 cookie 仍一律 404
            friend = TestClient(gateway.app, base_url="https://friend.custom.dev")
            self.assertEqual(friend.get("/portal-feedface87654321").status_code, 404)
            gateway._ADMIN_SESSIONS["ut-friend"] = time.time() + 3600
            friend.cookies.set("gw_admin", "ut-friend", domain="friend.custom.dev")
            self.assertEqual(friend.get("/admin").status_code, 404)
            gateway._ADMIN_SESSIONS.pop("ut-friend", None)

            # 2. 自定义域名下，预览域名的普通 /login 保持关闭，但 /portal-<令牌>（无论是否带 cf 头）可正常登录并进 /admin
            preview = TestClient(gateway.app, base_url="https://3001-box.instabox.sh")
            self.assertEqual(preview.get("/login", headers={"cf-connecting-ip": "1.2.3.4"}).status_code, 404)
            self.assertEqual(preview.get("/portal-feedface87654321").status_code, 200)
            self.assertEqual(
                preview.get("/portal-feedface87654321", headers={"cf-connecting-ip": "1.2.3.4"}).status_code,
                200,
            )
            r_login = preview.post(
                "/__gateway/login",
                headers={"cf-connecting-ip": "1.2.3.4"},
                json={"password": gateway._admin_password(), "portal": "feedface87654321"},
            )
            self.assertEqual(r_login.status_code, 200)
            self.assertEqual(preview.get("/admin", headers={"cf-connecting-ip": "1.2.3.4"}).status_code, 200)
            self.assertEqual(
                preview.get(
                    "/upstream/",
                    headers={"cf-connecting-ip": "1.2.3.4", "Accept": "text/html"},
                ).status_code,
                200,
            )
        finally:
            gateway.DOMAIN_SUFFIX = orig_suffix
            gateway._client = orig_client
            if orig_portal_env is None:
                os.environ.pop("GATEWAY_ADMIN_PORTAL_TOKEN", None)
            else:
                os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = orig_portal_env

    def test_trusted_proxy_headers_and_portal_rate_limit_isolation(self):
        from types import SimpleNamespace

        req_local_proxy = SimpleNamespace(
            headers={"x-forwarded-for": "203.0.113.9, 10.0.0.1"},
            client=SimpleNamespace(host="127.0.0.1"),
        )
        self.assertEqual(gateway._client_ip(req_local_proxy), "203.0.113.9")

        req_public_cf_spoof = SimpleNamespace(
            headers={"cf-connecting-ip": "1.2.3.4", "x-forwarded-for": "203.0.113.9"},
            client=SimpleNamespace(host="8.8.8.8"),
        )
        self.assertEqual(gateway._client_ip(req_public_cf_spoof), "8.8.8.8")

        orig_fails = dict(gateway._LOGIN_FAILS)
        orig_portal_env = os.environ.get("GATEWAY_ADMIN_PORTAL_TOKEN")
        orig_suffix = gateway.DOMAIN_SUFFIX
        gateway.DOMAIN_SUFFIX = ".example.com"
        os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = "aabbccdd11223344"
        test_ip = "198.51.100.88"
        gateway._LOGIN_FAILS.pop(f"{test_ip}:login", None)
        gateway._LOGIN_FAILS.pop(f"{test_ip}:portal", None)
        try:
            c = TestClient(gateway.app, base_url=ADMIN_HOST, client=("127.0.0.1", 50000))
            for _ in range(gateway._LOGIN_MAX_FAILS):
                bad = c.post(
                    "/__gateway/login",
                    headers={"cf-connecting-ip": test_ip},
                    json={"password": "wrong-password"},
                )
                self.assertEqual(bad.status_code, 401)
            locked = c.post(
                "/__gateway/login",
                headers={"cf-connecting-ip": test_ip},
                json={"password": gateway._admin_password()},
            )
            self.assertEqual(locked.status_code, 429)
            self.assertIn(".admin_password", locked.text)

            # 同 IP 通过私密 /portal-<令牌> 不受 /login 错误次数连坐
            ok = c.post(
                "/__gateway/login",
                headers={"cf-connecting-ip": test_ip},
                json={"password": gateway._admin_password(), "portal": "aabbccdd11223344"},
            )
            self.assertEqual(ok.status_code, 200)
            self.assertTrue(ok.json()["success"])
        finally:
            gateway._LOGIN_FAILS.clear()
            gateway._LOGIN_FAILS.update(orig_fails)
            gateway.DOMAIN_SUFFIX = orig_suffix
            if orig_portal_env is None:
                os.environ.pop("GATEWAY_ADMIN_PORTAL_TOKEN", None)
            else:
                os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = orig_portal_env

    def test_security_h1_h2_m1_gateway_hardening(self):
        orig_client = gateway._client
        orig_suffix = gateway.DOMAIN_SUFFIX
        orig_up_admin = gateway.UPSTREAM_ADMIN_PASSWORD
        orig_up_key = gateway.UPSTREAM_API_KEY
        upstream_calls: list[tuple[str, str]] = []

        class _SpyClient:
            async def request(self, method, url, headers=None, content=None, timeout=None):
                upstream_calls.append((method, url))

                class _Resp:
                    status_code = 200
                    headers = {"content-type": "application/json"}
                    content = b"{}"

                return _Resp()

            async def get(self, url, headers=None, timeout=None):
                return await self.request("GET", url, headers=headers, timeout=timeout)

        gateway._client = _SpyClient()
        gateway.UPSTREAM_API_KEY = "sk-only-inference"
        gateway.UPSTREAM_ADMIN_PASSWORD = ""
        try:
            # 1. _upstream_admin_token 绝不回落复用 UPSTREAM_API_KEY
            orig_env_up_pw = os.environ.pop("GATEWAY_UPSTREAM_ADMIN_PASSWORD", None)
            orig_env_ai_pw = os.environ.pop("AISTUDIO_WEB_PASSWORD", None)
            try:
                self.assertEqual(gateway._upstream_admin_token(), "")
            finally:
                if orig_env_up_pw is not None:
                    os.environ["GATEWAY_UPSTREAM_ADMIN_PASSWORD"] = orig_env_up_pw
                if orig_env_ai_pw is not None:
                    os.environ["AISTUDIO_WEB_PASSWORD"] = orig_env_ai_pw

            # 2. H1: proxy() 对 /api/*、/config、/api-keys 等全部 fail-closed 返回 404，绝不透传上游
            for base in ("http://127.0.0.1:3001", "https://admin.example.com", "https://3001-box.instabox.sh"):
                c = TestClient(gateway.app, base_url=base)
                self.assertEqual(c.get("/api/accounts").status_code, 404)
                self.assertEqual(c.post("/api/accounts", json={}).status_code, 404)
                self.assertEqual(c.get("/config").status_code, 404)
                self.assertEqual(c.get("/api-keys").status_code, 404)

            gateway.DOMAIN_SUFFIX = ".custom.dev"
            ext = TestClient(gateway.app, base_url="https://unknown.other.org")
            self.assertEqual(ext.get("/config", headers={"cf-connecting-ip": "1.2.3.4"}).status_code, 404)
            self.assertEqual(ext.get("/api-keys", headers={"cf-connecting-ip": "1.2.3.4"}).status_code, 404)
            self.assertEqual(ext.get("/api/accounts", headers={"cf-connecting-ip": "1.2.3.4"}).status_code, 404)
            self.assertEqual(upstream_calls, [])

            # 3. H2: /api/token/ 与 /__gateway/access-info 等管理接口在 127.0.0.1 Host 下无 Cookie 返回 401
            local = TestClient(gateway.app, base_url="http://127.0.0.1:3001", client=("203.0.113.5", 50000))
            self.assertEqual(local.get("/api/token/").status_code, 401)
            self.assertEqual(local.post("/api/token/", json={"name": "hack"}).status_code, 401)
            self.assertEqual(local.get("/__gateway/access-info").status_code, 401)
            self.assertEqual(local.get("/__gateway/cache").status_code, 401)
            # 轻量探活 /healthz 允许放行且无敏感信息
            hz = local.get("/healthz")
            self.assertEqual(hz.status_code, 200)
            self.assertEqual(hz.json(), {"ok": True})

            # 4. M1: 直连公网 IP 伪造 CF-Connecting-IP 不能绕过登录限流
            gateway.DOMAIN_SUFFIX = ".example.com"
            orig_fails = dict(gateway._LOGIN_FAILS)
            gateway._LOGIN_FAILS.pop("198.51.100.77:login", None)
            try:
                pub = TestClient(gateway.app, base_url=ADMIN_HOST, client=("198.51.100.77", 50000))
                for idx in range(gateway._LOGIN_MAX_FAILS):
                    r_bad = pub.post(
                        "/__gateway/login",
                        headers={"cf-connecting-ip": f"10.0.0.{idx + 1}"},
                        json={"password": "bad"},
                    )
                    self.assertEqual(r_bad.status_code, 401)
                r_lock = pub.post(
                    "/__gateway/login",
                    headers={"cf-connecting-ip": "10.0.0.99"},
                    json={"password": gateway._admin_password()},
                )
                self.assertEqual(r_lock.status_code, 429)
            finally:
                gateway._LOGIN_FAILS.clear()
                gateway._LOGIN_FAILS.update(orig_fails)

            # 5. M1: HTTPS 下签发 Secure Cookie（gw_admin + gw_csrf）及跨子域 CSRF 拦截
            gateway.DOMAIN_SUFFIX = ".custom.dev"
            adm = TestClient(gateway.app, base_url="https://admin.custom.dev", client=("127.0.0.1", 50000))
            r_ok = adm.post("/__gateway/login", json={"password": gateway._admin_password()})
            self.assertEqual(r_ok.status_code, 200)
            set_cookies = r_ok.headers.get_list("set-cookie")
            self.assertTrue(any("gw_admin=" in c and "Secure" in c and "HttpOnly" in c for c in set_cookies))
            csrf_val = adm.cookies.get("gw_csrf")
            self.assertTrue(csrf_val)

            # 跨子域 / 跨站 POST 缺少 X-CSRF-Token 或带错 Origin / Sec-Fetch-Site 一律 403
            self.assertEqual(
                adm.post(
                    "/api/token/",
                    headers={"Origin": "https://friend.custom.dev", "Sec-Fetch-Site": "same-site"},
                    json={"name": "csrf"},
                ).status_code,
                403,
            )
            self.assertEqual(
                adm.post("/api/token/", json={"name": "missing-csrf"}).status_code,
                403,
            )
            ok_tok = adm.post(
                "/api/token/",
                headers={
                    "Origin": "https://admin.custom.dev",
                    "Sec-Fetch-Site": "same-origin",
                    "X-CSRF-Token": csrf_val,
                },
                json={"name": "legit"},
            )
            self.assertEqual(ok_tok.status_code, 200)
            tid = ok_tok.json()["data"]["id"]
            self.assertEqual(
                adm.delete(
                    f"/api/token/{tid}",
                    headers={
                        "Origin": "https://admin.custom.dev",
                        "Sec-Fetch-Site": "same-origin",
                        "X-CSRF-Token": csrf_val,
                    },
                ).status_code,
                200,
            )
        finally:
            gateway._client = orig_client
            gateway.DOMAIN_SUFFIX = orig_suffix
            gateway.UPSTREAM_ADMIN_PASSWORD = orig_up_admin
            gateway.UPSTREAM_API_KEY = orig_up_key


class TestQuotaFixesAndQuickTunnelProtocol(unittest.TestCase):
    """验证配额系统全套修复与 Quick Tunnel 协议配置/真实注册检测。"""

    def setUp(self):
        self._orig_quota_env = os.environ.get("GATEWAY_QUOTA")
        self._orig_quota_data = dict(gateway.quota_store._DATA)
        self._orig_quota_loaded = gateway.quota_store._LOADED
        self._orig_models_cache = dict(gateway._MODELS_CACHE)
        self._orig_client = gateway._client
        os.environ["GATEWAY_QUOTA"] = "1"
        gateway.quota_store._DATA.clear()
        gateway.quota_store._LOADED = True
        gateway._ADMIN_SESSIONS["ut-quota-qt"] = time.time() + 3600

    def tearDown(self):
        gateway._ADMIN_SESSIONS.pop("ut-quota-qt", None)
        gateway.quota_store._DATA.clear()
        gateway.quota_store._DATA.update(self._orig_quota_data)
        gateway.quota_store._LOADED = self._orig_quota_loaded
        gateway._MODELS_CACHE.clear()
        gateway._MODELS_CACHE.update(self._orig_models_cache)
        gateway._client = self._orig_client
        if self._orig_quota_env is None:
            os.environ.pop("GATEWAY_QUOTA", None)
        else:
            os.environ["GATEWAY_QUOTA"] = self._orig_quota_env

    def _admin_client(self) -> TestClient:
        c = TestClient(gateway.app, base_url=ADMIN_HOST)
        c.cookies.set("gw_admin", "ut-quota-qt", domain="admin.example.com")
        return c

    def test_quota_store_set_default_and_summary_consistency(self):
        qs = gateway.quota_store
        k = "sk-quota-consistency-1234"
        qs.set_fallback_default(50)
        qs.set_model_default("m-defaulted", 30)

        # 新建槽位默认 default=None，动态跟随 fallback_default
        s0 = qs.summary(k, ["m-plain", "m-defaulted"])
        self.assertEqual(s0["default"], 50)
        rows0 = {r["model"]: r for r in s0["rows"]}
        self.assertEqual(rows0["m-plain"]["quota"], 50)
        self.assertEqual(qs.effective_quota(k, "m-plain"), (50, "fallback"))
        self.assertEqual(rows0["m-defaulted"]["quota"], 30)
        self.assertEqual(qs.effective_quota(k, "m-defaulted"), (30, "model_default"))

        # 全局兜底改变后，未设专属默认的密钥自动跟随新兜底
        qs.set_fallback_default(80)
        self.assertEqual(qs.effective_quota(k, "m-plain"), (80, "fallback"))
        self.assertEqual(qs.get(k)["default"], 80)

        # 设置单密钥专属默认上限，effective_quota 与 summary 严格一致
        qs.set_default(k, 12)
        qs.set_model(k, "m-personal", 5)
        s1 = qs.summary(k, ["m-plain", "m-defaulted", "m-personal"])
        self.assertEqual(s1["default"], 12)
        rows1 = {r["model"]: r for r in s1["rows"]}
        self.assertEqual(rows1["m-plain"]["quota"], 12)
        self.assertEqual(qs.effective_quota(k, "m-plain"), (12, "fallback"))
        self.assertEqual(rows1["m-defaulted"]["quota"], 30)
        self.assertEqual(qs.effective_quota(k, "m-defaulted"), (30, "model_default"))
        self.assertEqual(rows1["m-personal"]["quota"], 5)
        self.assertTrue(rows1["m-personal"]["personal"])
        self.assertEqual(qs.effective_quota(k, "m-personal"), (5, "personal"))

        # set_default(k, None) 恢复跟随全局兜底
        qs.set_default(k, None)
        s2 = qs.summary(k, ["m-plain"])
        self.assertEqual(s2["default"], 80)
        rows2 = {r["model"]: r for r in s2["rows"]}
        self.assertEqual(rows2["m-plain"]["quota"], 80)
        self.assertEqual(qs.effective_quota(k, "m-plain"), (80, "fallback"))

    def test_quota_admin_endpoints_and_ui_alignment(self):
        adm = self._admin_client()
        gateway._MODELS_CACHE.clear()
        gateway._client = _FakeClient({"data": [{"id": "m-alpha"}, {"id": "m-beta"}]})
        k = "sk-quota-api-9999"

        # POST /__gateway/quota/model-defaults 支持批量 models 格式与整数校验
        bad = adm.post("/__gateway/quota/model-defaults", json={"models": {"m-alpha": "not-int"}})
        self.assertEqual(bad.status_code, 400)
        ok_md = adm.post(
            "/__gateway/quota/model-defaults",
            json={"fallback_default": 40, "models": {"m-alpha": 15, "m-beta": -1}},
        )
        self.assertEqual(ok_md.status_code, 200)
        md_rows = {r["model"]: r for r in ok_md.json()["rows"]}
        self.assertEqual(md_rows["m-alpha"]["effective"], 15)
        self.assertEqual(md_rows["m-beta"]["effective"], -1)

        # 清空单模型默认（null 回落兜底）
        clr = adm.post("/__gateway/quota/model-defaults", json={"models": {"m-beta": None}})
        self.assertEqual(clr.status_code, 200)
        md_rows2 = {r["model"]: r for r in clr.json()["rows"]}
        self.assertIsNone(md_rows2["m-beta"]["custom"])
        self.assertEqual(md_rows2["m-beta"]["effective"], 40)

        # POST /__gateway/quota/default 可正常调用（不再报错），且使用 _fetch_known_models 返回 rows
        gateway._MODELS_CACHE.clear()
        r_def = adm.post("/__gateway/quota/default", json={"key": k, "n": 0})
        self.assertEqual(r_def.status_code, 200)
        body = r_def.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["default"], 0)
        rows = {r["model"]: r for r in body["rows"]}
        self.assertEqual(rows["m-beta"]["quota"], 0)
        self.assertEqual(rows["m-alpha"]["quota"], 15)

        # 支持 -1（不限）
        r_unlim = adm.post("/__gateway/quota/default", json={"key": k, "n": -1})
        self.assertEqual(r_unlim.status_code, 200)
        rows_u = {r["model"]: r for r in r_unlim.json()["rows"]}
        self.assertEqual(rows_u["m-beta"]["quota"], -1)
        self.assertEqual(rows_u["m-beta"]["remaining"], -1)

        # admin_ui.py 配额前端字段对齐 s.rows / m.quota / m.personal / 不限
        self.assertIn("s.rows || []", gateway.admin_ui.ADMIN_HTML)
        self.assertIn("m.personal ? esc(m.quota) : ''", gateway.admin_ui.ADMIN_HTML)
        self.assertIn("m.remaining === -1 ? '不限'", gateway.admin_ui.ADMIN_HTML)

    def test_my_quota_api_and_virtual_query_model_output(self):
        k = "sk-my-quota-user-5678"
        gateway.token_store.seed_for_test(k, name="额度测试好友")
        gateway._MODELS_CACHE["ids"] = ["m-lim", "m-unlim"]
        gateway._MODELS_CACHE["at"] = time.time()
        gateway.quota_store.set_model(k, "m-lim", 10)
        gateway.quota_store.consume(k, "m-lim")
        gateway.quota_store.set_model(k, "m-unlim", -1)

        client = TestClient(gateway.app, base_url="http://127.0.0.1:3001")
        r = client.post("/__gateway/my-quota", json={"key": k})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["success"])
        rows = {m["model"]: m for m in data["rows"]}
        self.assertEqual(rows["m-lim"]["quota"], 10)
        self.assertEqual(rows["m-lim"]["used"], 1)
        self.assertEqual(rows["m-lim"]["remaining"], 9)
        self.assertIn("cooldown_remaining", rows["m-lim"])
        self.assertEqual(rows["m-unlim"]["quota"], -1)
        self.assertEqual(rows["m-unlim"]["remaining"], -1)

        # MY_QUOTA_HTML 使用 d.rows 与 m.quota
        self.assertIn("const rows = d.rows || [];", gateway.MY_QUOTA_HTML)
        self.assertIn("m.quota === -1 ? '不限'", gateway.MY_QUOTA_HTML)

        # 虚拟模型「查询额度」正确渲染表格与「不限」
        q_resp = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {k}"},
            json={"model": "查询额度", "messages": [{"role": "user", "content": "查额度"}]},
        )
        self.assertEqual(q_resp.status_code, 200)
        content = q_resp.json()["choices"][0]["message"]["content"]
        self.assertIn("| m-lim | 1 | 10 | 9 | 可用 |", content)
        self.assertIn("| m-unlim | 0 | 不限 | 不限 | 可用 |", content)

    def test_fetch_known_models_respects_ttl_expiry(self):
        gateway._MODELS_CACHE["ids"] = ["stale-model"]
        gateway._MODELS_CACHE["at"] = time.time() - (gateway._MODELS_TTL + 5.0)
        gateway._client = _FakeClient({"data": [{"id": "gemini-helium"}, {"id": "gemini-4-hydrogen"}]})
        refreshed = asyncio.run(gateway._fetch_known_models())
        self.assertEqual(set(refreshed), {"gemini-helium", "gemini-4-hydrogen"})
        self.assertEqual(gateway._MODELS_CACHE["ids"], ["gemini-helium", "gemini-4-hydrogen"])

    def test_cloudflared_protocol_env_and_start_args(self):
        from unittest import mock

        orig_gw_p = os.environ.get("GATEWAY_CLOUDFLARED_PROTOCOL")
        orig_cf_p = os.environ.get("CLOUDFLARED_PROTOCOL")
        orig_proc = gateway._QUICK_PROC
        orig_log = gateway._ACTIVE_QUICK_LOG
        orig_proto = gateway._ACTIVE_QUICK_PROTOCOL
        try:
            os.environ.pop("GATEWAY_CLOUDFLARED_PROTOCOL", None)
            os.environ.pop("CLOUDFLARED_PROTOCOL", None)
            self.assertEqual(gateway._cloudflared_protocol(), "auto")

            os.environ["CLOUDFLARED_PROTOCOL"] = "QUIC"
            self.assertEqual(gateway._cloudflared_protocol(), "quic")

            os.environ["GATEWAY_CLOUDFLARED_PROTOCOL"] = "HTTP2"
            self.assertEqual(gateway._cloudflared_protocol(), "http2")

            os.environ["GATEWAY_CLOUDFLARED_PROTOCOL"] = "invalid-proto"
            self.assertEqual(gateway._cloudflared_protocol(), "auto")

            # _start_quick_tunnel 透传 --protocol 参数
            fake_proc = mock.MagicMock(pid=4321)
            fake_proc.poll.return_value = None
            log_path = _tmp_path("start-proto.log")
            with (
                mock.patch.object(gateway, "_resolve_cloudflared_exe", return_value="/usr/bin/cloudflared"),
                mock.patch.object(gateway.subprocess, "Popen", return_value=fake_proc) as popen_mock,
            ):
                os.environ["GATEWAY_CLOUDFLARED_PROTOCOL"] = "quic"
                ok, err, _ = gateway._start_quick_tunnel(log_file=log_path)
                self.assertTrue(ok)
                self.assertEqual(err, "")
                cmd = popen_mock.call_args[0][0]
                self.assertIn("--protocol", cmd)
                self.assertEqual(cmd[cmd.index("--protocol") + 1], "quic")

                ok2, _, _ = gateway._start_quick_tunnel(log_file=log_path, protocol="http2")
                self.assertTrue(ok2)
                cmd2 = popen_mock.call_args[0][0]
                self.assertEqual(cmd2[cmd2.index("--protocol") + 1], "http2")
        finally:
            gateway._QUICK_PROC = orig_proc
            gateway._ACTIVE_QUICK_LOG = orig_log
            gateway._ACTIVE_QUICK_PROTOCOL = orig_proto
            if orig_gw_p is None:
                os.environ.pop("GATEWAY_CLOUDFLARED_PROTOCOL", None)
            else:
                os.environ["GATEWAY_CLOUDFLARED_PROTOCOL"] = orig_gw_p
            if orig_cf_p is None:
                os.environ.pop("CLOUDFLARED_PROTOCOL", None)
            else:
                os.environ["CLOUDFLARED_PROTOCOL"] = orig_cf_p

    def test_wait_quick_url_requires_registered_connection_and_status_api(self):
        from unittest import mock

        orig_url_file = gateway.QUICK_URL_FILE
        orig_log_file = gateway.QUICK_LOG_FILE
        orig_active_log = gateway._ACTIVE_QUICK_LOG
        orig_proc = gateway._QUICK_PROC
        orig_proto = gateway._ACTIVE_QUICK_PROTOCOL
        url_file = _tmp_path("reg-url.txt")
        log_file = _tmp_path("reg-tunnel.log")
        gateway.QUICK_URL_FILE = url_file
        gateway.QUICK_LOG_FILE = log_file
        gateway._ACTIVE_QUICK_LOG = log_file
        fake_proc = mock.MagicMock(pid=9876)
        fake_proc.poll.return_value = None
        gateway._QUICK_PROC = fake_proc
        try:
            if url_file.exists():
                url_file.unlink()
            # 1. 仅有 URL + TLS handshake with edge error: EOF，没有 Registered tunnel connection -> 不落盘且返回空
            log_file.write_text(
                "2026-12-18 INF | https://bad-only.trycloudflare.com |\n"
                "2026-12-18 ERR Failed to dial to edge error=\"TLS handshake with edge error: EOF\"\n",
                encoding="utf-8",
            )
            got = gateway._wait_quick_url(timeout=0.05, log_file=log_file)
            self.assertEqual(got, "")
            self.assertFalse(url_file.exists())

            adm = self._admin_client()
            st_fail = adm.get("/__gateway/quick-url").json()
            self.assertTrue(st_fail["success"])
            self.assertTrue(st_fail["running"])
            self.assertFalse(st_fail["registered"])
            self.assertEqual(st_fail["connections"], 0)
            self.assertIn("TLS handshake with edge error: EOF", st_fail["last_error"])
            self.assertIn(st_fail["configured_protocol"], ("auto", "quic", "http2"))

            # 2. 日志出现 Registered tunnel connection 后才原子落盘，GET /__gateway/quick-url 返回已注册状态
            log_file.write_text(
                "2026-12-18 INF | https://good-ok.trycloudflare.com |\n"
                "2026-12-18 INF Registered tunnel connection connIndex=0 protocol=quic\n"
                "2026-12-18 INF Registered tunnel connection connIndex=1 protocol=quic\n",
                encoding="utf-8",
            )
            got_ok = gateway._wait_quick_url(timeout=0.5, log_file=log_file)
            self.assertEqual(got_ok, "https://good-ok.trycloudflare.com")
            self.assertEqual(url_file.read_text(encoding="utf-8").strip(), "https://good-ok.trycloudflare.com")

            st_ok = adm.get("/__gateway/quick-url").json()
            self.assertTrue(st_ok["running"])
            self.assertTrue(st_ok["registered"])
            self.assertEqual(st_ok["connections"], 2)
            self.assertEqual(st_ok["protocol"], "quic")
            self.assertEqual(st_ok["url"], "https://good-ok.trycloudflare.com")
            self.assertIn('id="quick-proto"', gateway.admin_ui.ADMIN_HTML)
            self.assertIn('id="quick-reg-badge"', gateway.admin_ui.ADMIN_HTML)
            self.assertIn('id="btn-quick-stop"', gateway.admin_ui.ADMIN_HTML)

            # 3. POST /__gateway/quick-url/stop 清理运行态与日志文件，后续查询 registered 必须为 False
            def _fake_stop(*, keep_pids=None):
                gateway._QUICK_PROC = None

            with mock.patch.object(gateway, "_stop_quick_tunnels", side_effect=_fake_stop):
                st_stop_resp = adm.post("/__gateway/quick-url/stop")
            self.assertEqual(st_stop_resp.status_code, 200)
            self.assertTrue(st_stop_resp.json()["success"])
            st_after_stop = adm.get("/__gateway/quick-url").json()
            self.assertFalse(st_after_stop["running"])
            self.assertFalse(st_after_stop["registered"])
            self.assertEqual(st_after_stop["connections"], 0)
            self.assertEqual(st_after_stop["url"], "")
        finally:
            gateway.QUICK_URL_FILE = orig_url_file
            gateway.QUICK_LOG_FILE = orig_log_file
            gateway._ACTIVE_QUICK_LOG = orig_active_log
            gateway._QUICK_PROC = orig_proc
            gateway._ACTIVE_QUICK_PROTOCOL = orig_proto

    def test_cloudflared_proxy_env_and_requesting_stall_diagnostic(self):
        from unittest import mock

        orig_gw_px = os.environ.get("GATEWAY_CLOUDFLARED_PROXY")
        orig_cf_px = os.environ.get("CLOUDFLARED_PROXY")
        orig_http = os.environ.get("HTTP_PROXY")
        orig_https = os.environ.get("HTTPS_PROXY")
        orig_log_file = gateway.QUICK_LOG_FILE
        orig_active_log = gateway._ACTIVE_QUICK_LOG
        orig_proc = gateway._QUICK_PROC
        orig_proto = gateway._ACTIVE_QUICK_PROTOCOL
        log_path = _tmp_path("stall-quick.log")
        gateway.QUICK_LOG_FILE = log_path
        gateway._ACTIVE_QUICK_LOG = log_path
        try:
            os.environ["HTTP_PROXY"] = "http://127.0.0.1:17897"
            os.environ["HTTPS_PROXY"] = "http://127.0.0.1:17897"
            fake_proc = mock.MagicMock(pid=2468)
            fake_proc.poll.return_value = None

            with (
                mock.patch.object(gateway, "_resolve_cloudflared_exe", return_value="/usr/bin/cloudflared"),
                mock.patch.object(gateway.subprocess, "Popen", return_value=fake_proc) as popen_mock,
            ):
                os.environ.pop("GATEWAY_CLOUDFLARED_PROXY", None)
                os.environ.pop("CLOUDFLARED_PROXY", None)
                ok, _, _ = gateway._start_quick_tunnel(log_file=log_path)
                self.assertTrue(ok)
                env_direct = popen_mock.call_args.kwargs["env"]
                self.assertNotIn("HTTP_PROXY", env_direct)
                self.assertNotIn("HTTPS_PROXY", env_direct)
                self.assertEqual(env_direct.get("NO_PROXY"), "*")

                os.environ["GATEWAY_CLOUDFLARED_PROXY"] = "inherit"
                ok2, _, _ = gateway._start_quick_tunnel(log_file=log_path)
                self.assertTrue(ok2)
                env_inherit = popen_mock.call_args.kwargs["env"]
                self.assertEqual(env_inherit.get("HTTP_PROXY"), "http://127.0.0.1:17897")

                os.environ["GATEWAY_CLOUDFLARED_PROXY"] = "http://127.0.0.1:7897"
                ok3, _, _ = gateway._start_quick_tunnel(log_file=log_path)
                self.assertTrue(ok3)
                env_custom = popen_mock.call_args.kwargs["env"]
                self.assertEqual(env_custom.get("HTTPS_PROXY"), "http://127.0.0.1:7897")
                self.assertEqual(env_custom.get("NO_PROXY"), "127.0.0.1,localhost,::1")

            # 卡在 Requesting new quick Tunnel on trycloudflare.com... 20s 无更多错误日志
            log_path.write_text(
                "2026-12-18T13:00:00Z INF Thank you for trying Cloudflare Tunnel.\n"
                "2026-12-18T13:00:01Z INF Requesting new quick Tunnel on trycloudflare.com...\n",
                encoding="utf-8",
            )
            fake_proc2 = mock.MagicMock(pid=3579)
            fake_proc2.poll.return_value = None

            def _fake_start(log_file=None, protocol=None):
                gateway._QUICK_PROC = fake_proc2
                gateway._ACTIVE_QUICK_LOG = log_path
                return True, "", log_path

            with (
                mock.patch.object(gateway, "_stop_quick_tunnels"),
                mock.patch.object(gateway, "_start_quick_tunnel", side_effect=_fake_start),
                mock.patch.object(gateway, "_wait_quick_url", return_value=""),
                mock.patch.object(gateway, "_terminate_proc"),
            ):
                adm = self._admin_client()
                res = adm.post("/__gateway/quick-url/rotate")
                self.assertEqual(res.status_code, 504)
                body = res.json()
                self.assertFalse(body["success"])
                self.assertIn("20 秒内没拿到新临时地址", body["message"])
                self.assertIn("TUN", body["message"])
                self.assertIn("GATEWAY_CLOUDFLARED_PROXY", body["message"])
                self.assertEqual(body["log_path"], str(log_path))
        finally:
            gateway.QUICK_LOG_FILE = orig_log_file
            gateway._ACTIVE_QUICK_LOG = orig_active_log
            gateway._QUICK_PROC = orig_proc
            gateway._ACTIVE_QUICK_PROTOCOL = orig_proto
            for k, orig in (
                ("GATEWAY_CLOUDFLARED_PROXY", orig_gw_px),
                ("CLOUDFLARED_PROXY", orig_cf_px),
                ("HTTP_PROXY", orig_http),
                ("HTTPS_PROXY", orig_https),
            ):
                if orig is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = orig

    def test_diagnostic_path_extraction_redaction_and_export_endpoints(self):
        import tempfile

        # 1. 报错路径提取（含 JSON 转义双反斜杠与 POSIX 路径）
        win_msg = r'20 秒内没拿到新临时地址，请查看日志：C:\\Users\\Admin\\AppData\\Local\\EggRelay\\cloudflared\\quick-gw.log'
        self.assertEqual(
            gateway._extract_log_path_from_message(win_msg),
            r"C:\Users\Admin\AppData\Local\EggRelay\cloudflared\quick-gw.log",
        )
        posix_msg = "20 秒内没拿到新临时地址，请查看日志：/data/relay/cloudflared/quick-gw.log"
        self.assertEqual(
            gateway._extract_log_path_from_message(posix_msg),
            "/data/relay/cloudflared/quick-gw.log",
        )
        self.assertEqual(gateway._extract_log_path_from_message("普通报错无路径"), "")

        # 2. 路径穿越与敏感非日志后缀校验
        self.assertIsNone(gateway._resolve_safe_diagnostic_log_file("../../.env"))
        self.assertIsNone(gateway._resolve_safe_diagnostic_log_file(str(HERE / "gateway.py")))
        with tempfile.NamedTemporaryFile(suffix=".log", delete=False) as tf:
            outside_path = Path(tf.name)
            tf.write(b"outside secret line\n")
        try:
            self.assertIsNone(gateway._resolve_safe_diagnostic_log_file(str(outside_path)))
        finally:
            outside_path.unlink(missing_ok=True)

        # 3. 脱敏规则与导出/下载接口
        orig_log_file = gateway.QUICK_LOG_FILE
        orig_active_log = gateway._ACTIVE_QUICK_LOG
        orig_gw_pw = os.environ.get("GATEWAY_ADMIN_PASSWORD")
        orig_portal = os.environ.get("GATEWAY_ADMIN_PORTAL_TOKEN")
        diag_log = _tmp_path("diag-quick.log")
        gateway.QUICK_LOG_FILE = diag_log
        gateway._ACTIVE_QUICK_LOG = diag_log
        os.environ["GATEWAY_ADMIN_PASSWORD"] = "SuperSecretAdmin99"
        os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = "deadbeefcafebabe"
        try:
            diag_log.write_text(
                "\n".join(
                    [
                        "2026-12-18 INF Requesting new quick Tunnel on trycloudflare.com...",
                        "Authorization: Bearer tok_super_secret_123456",
                        "Cookie: gw_admin=adm_cookie_xyz; __Secure-1PSID=psid_secret_abc; __Secure-1PSIDTS=ts_secret_xyz",
                        "key=sk-MyFriendSecretKey987654 portal=/portal-deadbeefcafebabe pwd=SuperSecretAdmin99",
                        "account=alice.wonderland@gmail.com proxy=http://u1:pass999@127.0.0.1:7897",
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual(gateway._resolve_safe_diagnostic_log_file(str(diag_log)), diag_log.resolve())

            # 未登录拒绝
            anon = TestClient(gateway.app)
            self.assertEqual(anon.post(f"{ADMIN_HOST}/__gateway/diagnostics/export", json={"mode": "text"}).status_code, 401)
            self.assertEqual(anon.get(f"{ADMIN_HOST}/__gateway/diagnostics/download").status_code, 401)

            adm = self._admin_client()
            res = adm.post(
                "/__gateway/diagnostics/export",
                json={
                    "mode": "text",
                    "error_message": f"超时，请查看日志：{diag_log}",
                    "log_path": "../../.env",  # 尝试路径穿越必须被忽略
                },
            )
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["success"])
            self.assertRegex(data["filename"], r"^egg-relay-diagnostic-\d{8}-\d{6}\.txt$")
            report = data["content"]
            self.assertIn("Requesting new quick Tunnel on trycloudflare.com", report)
            self.assertIn("al***@gmail.com", report)
            for leaked in (
                "tok_super_secret_123456",
                "adm_cookie_xyz",
                "psid_secret_abc",
                "ts_secret_xyz",
                "sk-MyFriendSecretKey987654",
                "deadbeefcafebabe",
                "SuperSecretAdmin99",
                "alice.wonderland@gmail.com",
                "u1:pass999",
            ):
                self.assertNotIn(leaked, report)

            dl = adm.post("/__gateway/diagnostics/export", json={"mode": "download"})
            self.assertEqual(dl.status_code, 200)
            self.assertIn("attachment; filename=\"egg-relay-diagnostic-", dl.headers.get("content-disposition", ""))
            self.assertIn("Egg Relay 诊断报告", dl.text)

            dl_get = adm.get("/__gateway/diagnostics/download")
            self.assertEqual(dl_get.status_code, 200)
            self.assertIn("attachment; filename=\"egg-relay-diagnostic-", dl_get.headers.get("content-disposition", ""))
            self.assertNotIn("SuperSecretAdmin99", dl_get.text)

            # /admin 页面交互与排障按钮检查
            html = gateway.admin_ui.ADMIN_HTML
            for marker in (
                "extractLogPathFromMessage",
                "resolveErrorLogPath",
                "exportDiagnostics",
                "导出脱敏诊断报告 (.txt)",
                "复制脱敏日志",
                "点击此报错直接复制日志路径",
                "/__gateway/diagnostics/export",
            ):
                self.assertIn(marker, html)
            self.assertNotIn("alert(err", html)
        finally:
            gateway.QUICK_LOG_FILE = orig_log_file
            gateway._ACTIVE_QUICK_LOG = orig_active_log
            if orig_gw_pw is None:
                os.environ.pop("GATEWAY_ADMIN_PASSWORD", None)
            else:
                os.environ["GATEWAY_ADMIN_PASSWORD"] = orig_gw_pw
            if orig_portal is None:
                os.environ.pop("GATEWAY_ADMIN_PORTAL_TOKEN", None)
            else:
                os.environ["GATEWAY_ADMIN_PORTAL_TOKEN"] = orig_portal


class TestTokenCopyOptionsAndExpiration(unittest.TestCase):
    """验证密钥复制选项弹窗与有效期（直接删除 / 自动换新密钥 / 自动刷新周期配额）。"""

    def setUp(self):
        self._orig_quota_env = os.environ.get("GATEWAY_QUOTA")
        self._orig_quota_data = dict(gateway.quota_store._DATA)
        self._orig_quota_loaded = gateway.quota_store._LOADED
        self._orig_tokens = list(gateway.token_store._TOKENS)
        self._orig_next_id = gateway.token_store._NEXT_ID
        self._orig_tokens_loaded = gateway.token_store._LOADED
        self._orig_models_cache = dict(gateway._MODELS_CACHE)
        os.environ["GATEWAY_QUOTA"] = "1"
        gateway.quota_store._DATA.clear()
        gateway.quota_store._LOADED = True
        gateway.token_store.clear()
        gateway._ADMIN_SESSIONS["ut-tok-exp"] = time.time() + 3600
        gateway._MODELS_CACHE["ids"] = ["gemini-4-hydrogen"]
        gateway._MODELS_CACHE["at"] = time.time()

    def tearDown(self):
        gateway._ADMIN_SESSIONS.pop("ut-tok-exp", None)
        gateway.quota_store._DATA.clear()
        gateway.quota_store._DATA.update(self._orig_quota_data)
        gateway.quota_store._LOADED = self._orig_quota_loaded
        with gateway.token_store._LOCK:
            gateway.token_store._TOKENS[:] = self._orig_tokens
            gateway.token_store._NEXT_ID = self._orig_next_id
            gateway.token_store._LOADED = self._orig_tokens_loaded
        gateway._MODELS_CACHE.clear()
        gateway._MODELS_CACHE.update(self._orig_models_cache)
        if self._orig_quota_env is None:
            os.environ.pop("GATEWAY_QUOTA", None)
        else:
            os.environ["GATEWAY_QUOTA"] = self._orig_quota_env

    def _admin_client(self) -> TestClient:
        c = TestClient(gateway.app, base_url=ADMIN_HOST)
        c.cookies.set("gw_admin", "ut-tok-exp", domain="admin.example.com")
        return c

    def test_create_update_and_three_expiration_policies(self):
        adm = self._admin_client()
        now = int(time.time())

        # 1. 创建：到期直接删除
        r_del = adm.post(
            "/api/token/",
            json={"name": "del-friend", "ttl_seconds": 300, "expire_action": "delete"},
        )
        self.assertEqual(r_del.status_code, 200)
        t_del = r_del.json()["data"]
        self.assertEqual(t_del["ttl_seconds"], 300)
        self.assertEqual(t_del["expire_action"], "delete")
        full_del = "sk-" + t_del["key"]
        gateway.quota_store.set_model(full_del, "gemini-4-hydrogen", 12)
        self.assertIsNotNone(gateway.token_store.verify(full_del, now=now + 100))
        # 到期后自动删除，verify 返回 None 且不再出现在列表
        self.assertIsNone(gateway.token_store.verify(full_del, now=t_del["expires_at"] + 1))
        self.assertFalse(any(x["id"] == t_del["id"] for x in gateway.token_store.list_all()))

        # 2. 创建：到期自动更换新密钥（旧密钥失效，配额迁移清零）
        r_rot = adm.post(
            "/api/token/",
            json={"name": "rot-friend", "ttl_seconds": 600, "expire_action": "rotate_key"},
        )
        self.assertEqual(r_rot.status_code, 200)
        t_rot = r_rot.json()["data"]
        old_rot_key = "sk-" + t_rot["key"]
        gateway.quota_store.set_model(old_rot_key, "gemini-4-hydrogen", 25)
        gateway.quota_store.consume(old_rot_key, "gemini-4-hydrogen")
        self.assertEqual(gateway.quota_store.check(old_rot_key, "gemini-4-hydrogen"), (True, 1, 25))

        # 到期后旧密钥验证失败，同时列表内已换成新密钥、新截止时间，个性化配额 25 已迁移且已用清零
        self.assertIsNone(gateway.token_store.verify(old_rot_key, now=t_rot["expires_at"] + 5))
        refreshed = [x for x in gateway.token_store.list_all() if x["id"] == t_rot["id"]][0]
        new_rot_key = "sk-" + refreshed["key"]
        self.assertNotEqual(new_rot_key, old_rot_key)
        self.assertGreater(refreshed["expires_at"], t_rot["expires_at"])
        self.assertIsNotNone(refreshed["last_refreshed_at"])
        self.assertEqual(gateway.quota_store.check(new_rot_key, "gemini-4-hydrogen"), (True, 0, 25))
        self.assertIsNotNone(gateway.token_store.verify(new_rot_key, now=t_rot["expires_at"] + 10))

        # 3. 创建：到期自动刷新周期配额（原 sk- 保持不变，顺延下一周期并清零已用配额）
        r_ren = adm.post(
            "/api/token/",
            json={"name": "cycle-friend", "ttl_seconds": 120, "expire_action": "renew_quota"},
        )
        self.assertEqual(r_ren.status_code, 200)
        t_ren = r_ren.json()["data"]
        ren_key = "sk-" + t_ren["key"]
        gateway.quota_store.set_model(ren_key, "gemini-4-hydrogen", 1)
        gateway.quota_store.consume(ren_key, "gemini-4-hydrogen")
        self.assertEqual(gateway.quota_store.check(ren_key, "gemini-4-hydrogen"), (False, 1, 1))

        # 到期后再 verify：原 key 依旧有效、有效期顺延、已用清零恢复放行
        verified_after = gateway.token_store.verify(ren_key, now=t_ren["expires_at"] + 2)
        self.assertIsNotNone(verified_after)
        self.assertEqual("sk-" + verified_after["key"], ren_key)
        self.assertGreater(verified_after["expires_at"], t_ren["expires_at"])
        self.assertEqual(gateway.quota_store.check(ren_key, "gemini-4-hydrogen"), (True, 0, 1))

        # 4. 后期通过设置接口修改备注、有效期、到期策略及手动换新密钥
        r_edit = adm.post(
            f"/api/token/{t_ren['id']}/settings",
            json={
                "name": "cycle-friend-v2",
                "ttl_seconds": 3600,
                "expire_action": "rotate_key",
                "allow_web_search": False,
                "reset_timer": True,
            },
        )
        self.assertEqual(r_edit.status_code, 200)
        edited = r_edit.json()["data"]
        self.assertEqual(edited["name"], "cycle-friend-v2")
        self.assertEqual(edited["ttl_seconds"], 3600)
        self.assertEqual(edited["expire_action"], "rotate_key")
        self.assertFalse(edited["allow_web_search"])

        # /my-quota 返回有效期与策略字段
        pub = TestClient(gateway.app, base_url="http://127.0.0.1:3001")
        r_my = pub.post("/__gateway/my-quota", json={"key": ren_key})
        self.assertEqual(r_my.status_code, 200)
        my_data = r_my.json()
        self.assertEqual(my_data["expire_action"], "rotate_key")
        self.assertEqual(my_data["ttl_seconds"], 3600)
        self.assertIsNotNone(my_data["expires_at"])

        # 手动换新密钥 + 修改回永久有效
        r_man = adm.post(f"/api/token/{t_ren['id']}/rotate", json={"reset_quota": True})
        self.assertEqual(r_man.status_code, 200)
        rotated_manual = "sk-" + r_man.json()["data"]["key"]
        self.assertNotEqual(rotated_manual, ren_key)
        self.assertIsNone(gateway.token_store.verify(ren_key))
        self.assertIsNotNone(gateway.token_store.verify(rotated_manual))

        r_perm = adm.put(f"/api/token/{t_ren['id']}", json={"ttl_seconds": None})
        self.assertEqual(r_perm.status_code, 200)
        self.assertIsNone(r_perm.json()["data"]["expires_at"])
        self.assertIsNone(r_perm.json()["data"]["ttl_seconds"])

    def test_admin_ui_copy_modal_and_token_expiry_controls(self):
        html = gateway.admin_ui.ADMIN_HTML
        for marker in (
            'id="copy-modal"',
            'id="chk-copy-key" checked',
            'id="chk-copy-url" checked',
            'id="chk-copy-quota" checked',
            'id="chk-copy-meta" checked',
            'id="chk-copy-my" checked',
            'id="tok-ttl"',
            'id="tok-expire-action"',
            'id="tok-settings-modal"',
            'id="set-tok-ttl"',
            'id="set-tok-expire-action"',
            'id="quota-modal"',
            'id="quota-defaults-modal"',
            'id="q-refresh-mode"',
            'id="qd-refresh-mode"',
            'id="btn-open-quota-defaults"',
            "到期直接删除",
            "自动换新密钥",
            "每天固定时间重置已用配额",
            "openCopyModal",
            "openTokenSettingsModal",
            "复制所选内容",
        ):
            self.assertIn(marker, html)
        self.assertNotIn('id="quota-editor"', html)
        self.assertNotIn('id="quota-defaults"', html)
        # 确认额度刷新设置位于配额悬浮窗最顶部（在 q-def 默认上限之前）
        qm_idx = html.index('id="quota-modal"')
        qr_idx = html.index('id="q-refresh-mode"')
        qd_idx = html.index('id="q-def"')
        self.assertLess(qm_idx, qr_idx)
        self.assertLess(qr_idx, qd_idx)


class TestQuickTunnelJsonAndStderrFix(unittest.TestCase):
    """验证 cloudflared --logfile JSON 错误识别、auto 提前切 http2 及 stderr 捕获。"""

    def test_inspect_quick_log_parses_json_error_precheck_and_fallback_protocol(self):
        log_file = _tmp_path("json-quick.log")
        stderr_file = gateway._quick_stderr_log_path(log_file)
        if stderr_file.exists():
            stderr_file.unlink()
        log_file.write_text(
            '{"level":"info","message":"Requesting new quick Tunnel on trycloudflare.com..."}\n'
            '{"level":"info","message":"|  https://json-quic.trycloudflare.com  |"}\n'
            '{"level":"error","event":0,"ip":"198.18.0.59","connIndex":0,"error":"failed to dial to edge with quic: timeout: no recent network activity","message":"Failed to dial a quic connection"}\n'
            '{"level":"info","component":"UDP Connectivity","status":"fail","details":"QUIC connection failed","message":"precheck"}\n'
            '{"level":"info","component":"TCP Connectivity","status":"pass","details":"HTTP/2 connection successful","message":"precheck"}\n'
            '{"level":"info","hard_fail":false,"suggested_protocol":"http2","message":"precheck complete"}\n',
            encoding="utf-8",
        )
        orig_log = gateway.QUICK_LOG_FILE
        orig_active_log = gateway._ACTIVE_QUICK_LOG
        gateway.QUICK_LOG_FILE = log_file
        gateway._ACTIVE_QUICK_LOG = log_file
        try:
            info = gateway._inspect_quick_log(log_file)
            self.assertEqual(info["url"], "https://json-quic.trycloudflare.com")
            self.assertFalse(info["registered"])
            self.assertEqual(info["suggested_protocol"], "http2")
            self.assertTrue(info["udp_fail_tcp_pass"])
            self.assertEqual(info["quic_error_count"], 1)
            self.assertIn("failed to dial to edge with quic", info["last_error"])
            self.assertIn("no recent network activity", info["last_error"])
            diag = gateway.build_diagnostic_report()
            self.assertNotIn("Quick Tunnel 最近错误: 无", diag)
            self.assertIn("failed to dial to edge with quic", diag)
        finally:
            gateway.QUICK_LOG_FILE = orig_log
            gateway._ACTIVE_QUICK_LOG = orig_active_log

        self.assertEqual(
            gateway._auto_fallback_protocol("precheck (UDP Connectivity): QUIC connection failed"),
            "http2",
        )

        self.assertEqual(
            gateway._auto_fallback_protocol(
                '{"level":"error","error":"failed to dial to edge with quic: timeout: no recent network activity","message":"Failed to dial a quic connection"}'
            ),
            "http2",
        )
        self.assertEqual(
            gateway._auto_fallback_protocol(
                '{"level":"info","hard_fail":false,"suggested_protocol":"http2","message":"precheck complete"}'
            ),
            "http2",
        )
        self.assertEqual(gateway._auto_fallback_protocol(info["last_error"]), "http2")
        self.assertEqual(gateway._auto_fallback_protocol("TLS handshake with edge error: EOF"), "quic")

        # JSON Registered tunnel connection 也能提取出真实协议
        log_file.write_text(
            '{"level":"info","message":"|  https://json-http2.trycloudflare.com  |"}\n'
            '{"level":"info","connIndex":0,"protocol":"http2","message":"Registered tunnel connection"}\n',
            encoding="utf-8",
        )
        info2 = gateway._inspect_quick_log(log_file)
        self.assertTrue(info2["registered"])
        self.assertEqual(info2["protocol"], "http2")

    def test_wait_quick_url_early_exit_and_auto_rotate_switches_to_http2(self):
        from unittest import mock

        orig_url_file = gateway.QUICK_URL_FILE
        orig_log_file = gateway.QUICK_LOG_FILE
        orig_active_log = gateway._ACTIVE_QUICK_LOG
        orig_proc = gateway._QUICK_PROC
        orig_proto = gateway._ACTIVE_QUICK_PROTOCOL
        orig_gw_p = os.environ.get("GATEWAY_CLOUDFLARED_PROTOCOL")
        orig_cf_p = os.environ.get("CLOUDFLARED_PROTOCOL")
        url_file = _tmp_path("auto-switch-url.txt")
        log_file = _tmp_path("auto-switch.log")
        gateway.QUICK_URL_FILE = url_file
        gateway.QUICK_LOG_FILE = log_file
        gateway._ACTIVE_QUICK_LOG = log_file
        os.environ.pop("GATEWAY_CLOUDFLARED_PROTOCOL", None)
        os.environ.pop("CLOUDFLARED_PROTOCOL", None)

        try:
            fake_proc = mock.MagicMock(pid=1111)
            fake_proc.poll.return_value = None
            gateway._QUICK_PROC = fake_proc
            gateway._ACTIVE_QUICK_PROTOCOL = "auto"

            # 情况 1：出现 suggested_protocol=http2 时，_wait_quick_url 提前返回而不是卡死 14s
            log_file.write_text(
                '{"level":"info","message":"|  https://early-exit.trycloudflare.com  |"}\n'
                '{"level":"info","hard_fail":false,"suggested_protocol":"http2","message":"precheck complete"}\n',
                encoding="utf-8",
            )
            t0 = time.monotonic()
            got = gateway._wait_quick_url(timeout=10.0, log_file=log_file)
            self.assertEqual(got, "")
            self.assertLess(time.monotonic() - t0, 1.0)

            # 情况 2：UDP Connectivity fail + TCP Connectivity pass 也可触发提前结束首轮等待
            log_file.write_text(
                '{"level":"info","message":"|  https://udp-tcp-precheck.trycloudflare.com  |"}\n'
                '{"level":"info","component":"UDP Connectivity","status":"fail","details":"QUIC connection failed","message":"precheck"}\n'
                '{"level":"info","component":"TCP Connectivity","status":"pass","details":"HTTP/2 connection successful","message":"precheck"}\n',
                encoding="utf-8",
            )
            t_pre = time.monotonic()
            got_pre = gateway._wait_quick_url(timeout=10.0, log_file=log_file)
            self.assertEqual(got_pre, "")
            self.assertLess(time.monotonic() - t_pre, 1.0)

            # 情况 3：连续两次 Failed to dial a quic connection 也提前结束首轮等待
            log_file.write_text(
                '{"level":"info","message":"|  https://two-quic.trycloudflare.com  |"}\n'
                '{"level":"error","error":"failed to dial to edge with quic: timeout","message":"Failed to dial a quic connection"}\n'
                '{"level":"error","error":"failed to dial to edge with quic: timeout","message":"Failed to dial a quic connection"}\n',
                encoding="utf-8",
            )
            t1 = time.monotonic()
            got2 = gateway._wait_quick_url(timeout=10.0, log_file=log_file)
            self.assertEqual(got2, "")
            self.assertLess(time.monotonic() - t1, 1.0)

            # 情况 3：_rotate_quick_tunnel 首轮 auto QUIC 超时后自动切 --protocol http2 成功
            started_protos: list[str] = []

            def _fake_start(target_log=None, protocol=None):
                p = protocol or "auto"
                started_protos.append(p)
                gateway._ACTIVE_QUICK_LOG = log_file
                gateway._ACTIVE_QUICK_PROTOCOL = p
                proc = mock.MagicMock(pid=2000 + len(started_protos))
                proc.poll.return_value = None
                gateway._QUICK_PROC = proc
                if p == "auto":
                    log_file.write_text(
                        '{"level":"info","message":"|  https://first-quic.trycloudflare.com  |"}\n'
                        '{"level":"error","error":"failed to dial to edge with quic: timeout: no recent network activity","message":"Failed to dial a quic connection"}\n'
                        '{"level":"info","hard_fail":false,"suggested_protocol":"http2","message":"precheck complete"}\n',
                        encoding="utf-8",
                    )
                else:
                    log_file.write_text(
                        '{"level":"info","message":"|  https://fallback-http2.trycloudflare.com  |"}\n'
                        '{"level":"info","connIndex":0,"protocol":"http2","message":"Registered tunnel connection"}\n',
                        encoding="utf-8",
                    )
                return True, "", log_file

            with (
                mock.patch.object(gateway, "_stop_quick_tunnels"),
                mock.patch.object(gateway, "_start_quick_tunnel", side_effect=_fake_start),
                mock.patch.object(gateway, "_terminate_proc"),
            ):
                got_url, got_err = gateway._rotate_quick_tunnel(delay_stop=0.0)
            self.assertEqual(got_url, "https://fallback-http2.trycloudflare.com")
            self.assertEqual(got_err, "")
            self.assertEqual(started_protos, ["auto", "http2"])
        finally:
            gateway.QUICK_URL_FILE = orig_url_file
            gateway.QUICK_LOG_FILE = orig_log_file
            gateway._ACTIVE_QUICK_LOG = orig_active_log
            gateway._QUICK_PROC = orig_proc
            gateway._ACTIVE_QUICK_PROTOCOL = orig_proto
            if orig_gw_p is None:
                os.environ.pop("GATEWAY_CLOUDFLARED_PROTOCOL", None)
            else:
                os.environ["GATEWAY_CLOUDFLARED_PROTOCOL"] = orig_gw_p
            if orig_cf_p is None:
                os.environ.pop("CLOUDFLARED_PROTOCOL", None)
            else:
                os.environ["CLOUDFLARED_PROTOCOL"] = orig_cf_p

    def test_start_quick_tunnel_captures_real_stderr_into_used_log_and_error(self):
        from unittest import mock

        orig_url_file = gateway.QUICK_URL_FILE
        orig_log_file = gateway.QUICK_LOG_FILE
        orig_active_log = gateway._ACTIVE_QUICK_LOG
        orig_proc = gateway._QUICK_PROC
        orig_proto = gateway._ACTIVE_QUICK_PROTOCOL
        log_file = _tmp_path("stderr-capture.log")
        gateway.QUICK_URL_FILE = _tmp_path("stderr-url.txt")
        gateway.QUICK_LOG_FILE = log_file
        gateway._ACTIVE_QUICK_LOG = log_file
        real_popen = gateway.subprocess.Popen

        child_code = (
            "import sys, pathlib; "
            "lf = pathlib.Path(sys.argv[sys.argv.index('--logfile') + 1]); "
            "lf.write_text('{\"level\":\"info\",\"message\":\"Requesting new quick Tunnel on trycloudflare.com...\"}\\n', encoding='utf-8'); "
            "sys.stderr.write('2026-12-18T19:00:15Z ERR failed to request quick Tunnel: Post \"https://api.trycloudflare.com/tunnel\": context deadline exceeded\\n'); "
            "sys.stderr.flush(); "
            "sys.exit(1)"
        )

        def _fake_popen(cmd, **kwargs):
            self.assertNotEqual(kwargs.get("stderr"), gateway.subprocess.DEVNULL)
            return real_popen([sys.executable, "-c", child_code, *cmd[1:]], **kwargs)

        try:
            with (
                mock.patch.object(gateway, "_resolve_cloudflared_exe", return_value="fake-cloudflared"),
                mock.patch.object(gateway, "_stop_quick_tunnels"),
                mock.patch.object(gateway.subprocess, "Popen", side_effect=_fake_popen),
            ):
                url, err = gateway._rotate_quick_tunnel(delay_stop=0.0, protocol="http2")
            self.assertEqual(url, "")
            self.assertIn("failed to request quick Tunnel", err)
            self.assertIn("context deadline exceeded", err)
            self.assertIn("trycloudflare.com", err)
            self.assertIn("PROCESS-NAME,cloudflared.exe,DIRECT", err)
            self.assertIn("最长约 35~40 秒", gateway.admin_ui.ADMIN_HTML)
            self.assertIn("PROCESS-NAME,cloudflared.exe,DIRECT", gateway.admin_ui.ADMIN_HTML)
            merged_log = log_file.read_text(encoding="utf-8")
            self.assertIn("--- captured cloudflared stderr ---", merged_log)
            self.assertIn("failed to request quick Tunnel", merged_log)
            self.assertIn("context deadline exceeded", merged_log)
            info = gateway._inspect_quick_log(log_file)
            self.assertIn("context deadline exceeded", info["last_error"])
        finally:
            gateway.QUICK_URL_FILE = orig_url_file
            gateway.QUICK_LOG_FILE = orig_log_file
            gateway._ACTIVE_QUICK_LOG = orig_active_log
            gateway._QUICK_PROC = orig_proc
            gateway._ACTIVE_QUICK_PROTOCOL = orig_proto

    def test_quick_tunnel_429_skips_protocol_fallback_and_explains(self):
        from unittest import mock

        orig_url_file = gateway.QUICK_URL_FILE
        orig_log_file = gateway.QUICK_LOG_FILE
        orig_active_log = gateway._ACTIVE_QUICK_LOG
        orig_proc = gateway._QUICK_PROC
        orig_proto = gateway._ACTIVE_QUICK_PROTOCOL
        orig_cfg_proto = os.environ.get("GATEWAY_CLOUDFLARED_PROTOCOL")
        log_file = _tmp_path("cf429.log")
        gateway.QUICK_URL_FILE = _tmp_path("cf429-url.txt")
        gateway.QUICK_LOG_FILE = log_file
        gateway._ACTIVE_QUICK_LOG = log_file
        os.environ["GATEWAY_CLOUDFLARED_PROTOCOL"] = "auto"

        starts: list[str] = []

        class _Proc:
            pid = 99999

            def poll(self):
                return 1

        def _fake_start(target_log, protocol=None):
            starts.append(protocol or "auto")
            target_log.write_text(
                '{"level":"error","error":"failed to unmarshal quick Tunnel: quick tunnel provisioning failed with status 429 (errorCode 1015)","message":"failed to request quick Tunnel"}\n',
                encoding="utf-8",
            )
            gateway._QUICK_PROC = _Proc()
            gateway._ACTIVE_QUICK_PROTOCOL = protocol or "quic"
            return True, "", target_log

        try:
            with (
                mock.patch.object(gateway, "_stop_quick_tunnels"),
                mock.patch.object(gateway, "_start_quick_tunnel", side_effect=_fake_start),
                mock.patch.object(gateway, "_wait_quick_url", return_value=""),
                mock.patch.object(gateway, "_terminate_proc"),
            ):
                url, err = gateway._rotate_quick_tunnel(delay_stop=0.0)
            self.assertEqual(url, "")
            self.assertEqual(len(starts), 1)
            self.assertIn("429", err)
            self.assertIn("切勿连点", err)
        finally:
            gateway.QUICK_URL_FILE = orig_url_file
            gateway.QUICK_LOG_FILE = orig_log_file
            gateway._ACTIVE_QUICK_LOG = orig_active_log
            gateway._QUICK_PROC = orig_proc
            gateway._ACTIVE_QUICK_PROTOCOL = orig_proto
            if orig_cfg_proto is None:
                os.environ.pop("GATEWAY_CLOUDFLARED_PROTOCOL", None)
            else:
                os.environ["GATEWAY_CLOUDFLARED_PROTOCOL"] = orig_cfg_proto


class TestKeyConcurrencyAndRateLimit(unittest.TestCase):
    """验证单 Key 最大并发、时间窗限流、全局默认流控、流式持槽释放与 UI 控件。"""

    def setUp(self):
        self._orig_tok_file = gateway.token_store.storage_path
        self._orig_quota_file = gateway.quota_store.storage_path
        self._orig_client = gateway._client
        self._tok_file = _tmp_path("rl-tokens.json")
        self._quota_file = _tmp_path("rl-quotas.json")
        for f in (self._tok_file, self._quota_file):
            if f.exists():
                f.unlink()
        os.environ["GATEWAY_TOKENS_FILE"] = str(self._tok_file)
        os.environ["GATEWAY_QUOTA_FILE"] = str(self._quota_file)
        gateway.token_store.clear()
        gateway.quota_store.load()
        with gateway.quota_store._LOCK:
            gateway.quota_store._DATA.clear()
            gateway.quota_store._LOADED = True
        gateway._reset_key_limits_for_test()
        gateway._ADMIN_SESSIONS.clear()

    def tearDown(self):
        gateway.token_store.clear()
        gateway._reset_key_limits_for_test()
        gateway._client = self._orig_client
        os.environ.pop("GATEWAY_TOKENS_FILE", None)
        os.environ.pop("GATEWAY_QUOTA_FILE", None)

    def _admin_client(self) -> TestClient:
        cli = TestClient(gateway.app, base_url=ADMIN_HOST)
        gateway._ADMIN_SESSIONS["ut-rl-admin"] = time.time() + 3600
        cli.cookies.set(gateway._ADMIN_COOKIE, "ut-rl-admin", domain="admin.example.com")
        return cli

    def test_global_defaults_and_per_key_override_precedence(self):
        adm = self._admin_client()
        # 1. 设置全局默认：最大并发 2，60 秒内最多 5 次
        r_def = adm.post(
            "/__gateway/token-rate-defaults",
            json={"max_concurrency": 2, "rate_limit_count": 5, "rate_limit_window": 60},
        )
        self.assertEqual(r_def.status_code, 200)
        self.assertEqual(r_def.json()["max_concurrency"], 2)

        # 2. 创建未单独指定限流的 key（继承全局），与明确 -1 不限的 VIP key，以及单独改小为 1 的 key
        r_k1 = adm.post("/api/token/", json={"name": "inherit-key"})
        r_k2 = adm.post(
            "/api/token/",
            json={"name": "vip-unlimited", "max_concurrency": -1, "rate_limit_count": -1},
        )
        r_k3 = adm.post(
            "/api/token/",
            json={"name": "strict-key", "max_concurrency": 1, "rate_limit_count": 2, "rate_limit_window": 30},
        )
        self.assertEqual(r_k1.status_code, 200)
        self.assertEqual(r_k2.status_code, 200)
        self.assertEqual(r_k3.status_code, 200)

        items = {x["name"]: x for x in adm.get("/api/token/").json()["data"]["items"]}
        self.assertEqual(items["inherit-key"]["effective_limits"]["max_concurrency"], 2)
        self.assertEqual(items["inherit-key"]["effective_limits"]["rate_limit_count"], 5)
        self.assertEqual(items["vip-unlimited"]["effective_limits"]["max_concurrency"], 0)
        self.assertEqual(items["vip-unlimited"]["effective_limits"]["rate_limit_count"], 0)
        self.assertEqual(items["strict-key"]["effective_limits"]["max_concurrency"], 1)
        self.assertEqual(items["strict-key"]["effective_limits"]["rate_limit_count"], 2)
        self.assertEqual(items["strict-key"]["effective_limits"]["rate_limit_window"], 30)

        # 后期设置接口也能改动并发与时间窗限制
        strict_id = items["strict-key"]["id"]
        r_upd = adm.post(
            f"/api/token/{strict_id}/settings",
            json={"max_concurrency": 4, "rate_limit_count": 10, "rate_limit_window": 45},
        )
        self.assertEqual(r_upd.status_code, 200)
        self.assertEqual(r_upd.json()["data"]["max_concurrency"], 4)
        self.assertEqual(r_upd.json()["data"]["rate_limit_count"], 10)
        self.assertEqual(r_upd.json()["data"]["rate_limit_window"], 45)

    def test_key_concurrency_and_window_rate_limit_fast_429_and_stream_release(self):
        tok_conc = gateway.token_store.create(
            "conc-1", max_concurrency=1, rate_limit_count=100, rate_limit_window=60
        )
        k_conc = "sk-" + tok_conc["key"]
        tok_rpm = gateway.token_store.create(
            "rpm-2", max_concurrency=-1, rate_limit_count=2, rate_limit_window=60
        )
        k_rpm = "sk-" + tok_rpm["key"]

        # 1. 原语级并发与流式占槽验证（模拟第 1 路在途时第 2 路立刻快速返回 429，结束后立即恢复放行）
        ok1, msg1, _ = gateway._try_acquire_key_limit(k_conc, tok_conc, now=100.0)
        self.assertTrue(ok1, msg1)
        ok2, msg2, ra2 = gateway._try_acquire_key_limit(k_conc, tok_conc, now=100.1)
        self.assertFalse(ok2)
        self.assertEqual(ra2, 1)
        self.assertIn("并发已达上限（1/1）", msg2)
        gateway._release_key_concurrency(k_conc)
        ok3, _, _ = gateway._try_acquire_key_limit(k_conc, tok_conc, now=100.2)
        self.assertTrue(ok3)
        gateway._release_key_concurrency(k_conc)

        # 2. HTTP /v1/chat/completions 在第 1 个请求未释放并发时第 2 个并发直接返回 429
        class _HoldingClient:
            def __init__(self):
                self.entered = asyncio.Event()
                self.allow_finish = asyncio.Event()

            async def request(self, method, url, headers=None, content=None, timeout=None):
                self.entered.set()
                await self.allow_finish.wait()
                return gateway.httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
                )

            async def get(self, *args, **kwargs):
                return gateway.httpx.Response(200, json={"data": [{"id": "gemini-4-hydrogen"}]})

        hc = _HoldingClient()
        gateway._client = hc
        gateway._MODELS_CACHE["ids"] = ["gemini-4-hydrogen"]
        gateway._MODELS_CACHE["at"] = time.time()

        async def _run_concurrent_http():
            async with gateway.httpx.AsyncClient(
                transport=gateway.httpx.ASGITransport(app=gateway.app),
                base_url="http://127.0.0.1:3001",
            ) as client:
                t1 = asyncio.create_task(
                    client.post(
                        "/v1/chat/completions",
                        headers={"Authorization": f"Bearer {k_conc}"},
                        json={"model": "gemini-4-hydrogen", "messages": [{"role": "user", "content": "hi"}]},
                    )
                )
                await asyncio.wait_for(hc.entered.wait(), timeout=3.0)
                r2 = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {k_conc}"},
                    json={"model": "gemini-4-hydrogen", "messages": [{"role": "user", "content": "hi"}]},
                )
                # /my-quota 和「查询额度」不占并发、仍可查
                r_my = await client.post("/__gateway/my-quota", json={"key": k_conc})
                hc.allow_finish.set()
                r1 = await t1
                return r1, r2, r_my

        r1, r2, r_my = asyncio.run(_run_concurrent_http())
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 429)
        self.assertIn("并发已达上限", r2.json()["error"]["message"])
        self.assertEqual(r_my.status_code, 200)
        self.assertEqual(r_my.json()["rate_limits"]["max_concurrency"], 1)

        # 3. 时间窗限流：60 秒内第 1/2 次放行，第 3 次立刻 429，且查询额度不占时间窗次数
        class _FastClient:
            async def request(self, method, url, headers=None, content=None, timeout=None):
                return gateway.httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
                )

            async def get(self, *args, **kwargs):
                return gateway.httpx.Response(200, json={"data": [{"id": "gemini-4-hydrogen"}]})

        gateway._client = _FastClient()
        cli = TestClient(gateway.app, base_url="http://127.0.0.1:3001")
        for _ in range(2):
            ok_resp = cli.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {k_rpm}"},
                json={"model": "gemini-4-hydrogen", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(ok_resp.status_code, 200)
        block_resp = cli.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {k_rpm}"},
            json={"model": "gemini-4-hydrogen", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(block_resp.status_code, 429)
        self.assertIn("请求过于频繁", block_resp.json()["error"]["message"])
        self.assertIn("Retry-After", block_resp.headers)

        q_resp = cli.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {k_rpm}"},
            json={"model": "查询额度", "messages": [{"role": "user", "content": "1"}]},
        )
        self.assertEqual(q_resp.status_code, 200)
        self.assertIn("并发与频率限制", q_resp.json()["choices"][0]["message"]["content"])

        for marker in (
            'id="tok-max-conc"',
            'id="tok-rate-cnt"',
            'id="tok-rate-win"',
            'id="set-tok-max-conc"',
            'id="set-tok-rate-cnt"',
            'id="set-tok-rate-win"',
            'id="def-key-max-conc"',
            'id="def-key-rate-cnt"',
            'id="def-key-rate-win"',
            'id="btn-def-key-rates"',
            'id="btn-theme-toggle"',
            'id="theme-modal"',
            'id="tradeoff-modal"',
            'id="masked-hint"',
            'id="instabox-box"',
            '/__gateway/guide/cf-worker',
            '执意开启自动重启保活',
            '执意建立临时隧道',
        ):
            self.assertIn(marker, gateway.admin_ui.ADMIN_HTML)
        self.assertIn('id="btn-my-theme"', gateway.MY_QUOTA_HTML)

        # 未登录禁止访问内置教程页（公网回退 /login，且带管理 Cookie 后返回完整 Worker+KV & 免费域名指南）
        adm = self._admin_client()
        anon = TestClient(gateway.app, base_url=ADMIN_HOST)
        r_anon = anon.get("/__gateway/guide/cf-worker", follow_redirects=False)
        self.assertEqual(r_anon.status_code, 302)
        r_guide = adm.get("/__gateway/guide/cf-worker")
        self.assertEqual(r_guide.status_code, 200)
        self.assertIn("RELAY_KV", r_guide.text)
        self.assertIn("免费域名绑定 Cloudflare", r_guide.text)

        # KV 自动同步逻辑测试（stub httpx.Client）
        from unittest import mock

        kv_calls: list[tuple[str, dict, bytes]] = []

        class _MockKVClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def put(self, url, headers=None, content=b""):
                kv_calls.append((url, dict(headers or {}), content))
                return gateway.httpx.Response(200, json={"success": True})

        with mock.patch.dict(
            os.environ,
            {
                "CF_KV_ACCOUNT_ID": "acc123",
                "CF_KV_NAMESPACE_ID": "ns456",
                "CF_KV_API_TOKEN": "tok789",
                "CF_KV_KEY_NAME": "ORIGIN_URL",
                "CF_WORKER_PUBLIC_URL": "https://egg.demo.workers.dev",
            },
            clear=False,
        ), mock.patch.object(gateway.httpx, "Client", _MockKVClient):
            ok_kv, msg_kv = gateway._sync_cf_worker_kv("https://abc-xyz.trycloudflare.com/")
            self.assertTrue(ok_kv)
            self.assertIn("ORIGIN_URL", msg_kv)
            self.assertEqual(
                kv_calls[0][0],
                "https://api.cloudflare.com/client/v4/accounts/acc123/storage/kv/namespaces/ns456/values/ORIGIN_URL",
            )
            self.assertEqual(kv_calls[0][1]["Authorization"], "Bearer tok789")
            self.assertEqual(kv_calls[0][2], b"https://abc-xyz.trycloudflare.com")

        # 默认关闭的 InstaBox 自动重启保活项目（开启后默认每 6 小时 00:00,06:00,12:00,18:00 四次）
        r_ib0 = adm.get("/__gateway/instabox-scheduler")
        self.assertEqual(r_ib0.status_code, 200)
        self.assertFalse(r_ib0.json()["enabled"])
        self.assertEqual(r_ib0.json()["restart_times"], "00:00,06:00,12:00,18:00")
        r_ib_bad = adm.post("/__gateway/instabox-scheduler", json={"restart_times": "99:00"})
        self.assertEqual(r_ib_bad.status_code, 400)
        r_ib_on = adm.post(
            "/__gateway/instabox-scheduler",
            json={"enabled": True, "mode": "times", "restart_times": "0:00,6:00,12:00,18:00"},
        )
        self.assertEqual(r_ib_on.status_code, 200)
        self.assertTrue(r_ib_on.json()["enabled"])
        self.assertEqual(r_ib_on.json()["restart_times"], "00:00,06:00,12:00,18:00")
        r_ib_off = adm.post("/__gateway/instabox-scheduler", json={"enabled": False})
        self.assertEqual(r_ib_off.status_code, 200)
        self.assertFalse(r_ib_off.json()["enabled"])

    def test_instabox_keepalive_mode_and_run_once(self):
        """覆盖 InstaBox 保活模式默认值、参数校验、持久化、手动触发与前端控件。"""
        from unittest import mock

        env_clean = {
            "INSTABOX_SCHEDULER_ENABLED": "0",
            "INSTABOX_KEEPALIVE_MODE": "",
            "KEEPALIVE_PING_INTERVAL": "",
            "RELAY_PING_URL": "",
            "RELAY_PROXY_URL": "",
            "INSTABOX_API_KEY": "",
            "INSTABOX_MACHINE_ID": "",
            "INSTABOX_RESTART_TIMES": "",
            "INSTABOX_RESTART_INTERVAL": "",
        }
        orig_cfg = gateway.quota_store.get_instabox_scheduler_raw()
        try:
            with mock.patch.dict(os.environ, env_clean, clear=False):
                adm = self._admin_client()

                # 1. 默认 GET：ping_interval=600、ping_url 为空
                r_ib0 = adm.get("/__gateway/instabox-scheduler")
                self.assertEqual(r_ib0.status_code, 200)
                self.assertEqual(r_ib0.json()["ping_interval"], 600)
                self.assertEqual(r_ib0.json()["ping_url"], "")

                # 2. 参数校验（400）：非法 ping_interval / ping_url
                for bad_interval in (10, 2000, True, "abc"):
                    r_bad_i = adm.post(
                        "/__gateway/instabox-scheduler",
                        json={"ping_interval": bad_interval},
                    )
                    self.assertEqual(
                        r_bad_i.status_code,
                        400,
                        f"ping_interval={bad_interval!r} 应返回 400",
                    )
                r_bad_url = adm.post(
                    "/__gateway/instabox-scheduler",
                    json={"ping_url": "ftp://bad.example.com"},
                )
                self.assertEqual(r_bad_url.status_code, 400)

                # 3. 切到 keepalive 并保存心跳间隔与地址（无 api_key/machine_id，不会启动子进程）
                r_set = adm.post(
                    "/__gateway/instabox-scheduler",
                    json={
                        "mode": "keepalive",
                        "ping_interval": 300,
                        "ping_url": "https://example.com/__gateway/health",
                    },
                )
                self.assertEqual(r_set.status_code, 200)
                self.assertEqual(r_set.json()["mode"], "keepalive")
                self.assertEqual(r_set.json()["ping_interval"], 300)
                self.assertEqual(
                    r_set.json()["ping_url"],
                    "https://example.com/__gateway/health",
                )
                r_get = adm.get("/__gateway/instabox-scheduler")
                self.assertEqual(r_get.status_code, 200)
                self.assertEqual(r_get.json()["mode"], "keepalive")
                self.assertEqual(r_get.json()["ping_interval"], 300)
                self.assertEqual(
                    r_get.json()["ping_url"],
                    "https://example.com/__gateway/health",
                )

                # 4. keepalive 模式下用临时 mock api_key/machine_id 调 run-once
                r_cfg = adm.post(
                    "/__gateway/instabox-scheduler",
                    json={
                        "enabled": False,
                        "mode": "keepalive",
                        "api_key": "ibk_test_key_123",
                        "machine_id": "m_test_machine_456",
                        "ping_interval": 300,
                        "ping_url": "https://example.com/__gateway/health",
                    },
                )
                self.assertEqual(r_cfg.status_code, 200)
                self.assertTrue(r_cfg.json()["has_api_key"])

                root_dir = str(HERE.parent)
                if root_dir not in sys.path:
                    sys.path.insert(0, root_dir)
                from keeper import instabox_keepalive as ib_ka

                calls: list[tuple[object, dict]] = []

                def _fake_run_keepalive_once(client, **kwargs):
                    calls.append((client, kwargs))
                    return {"state": "running", "action": "ping"}

                with mock.patch.object(
                    ib_ka, "run_keepalive_once", side_effect=_fake_run_keepalive_once
                ):
                    r_once = adm.post(
                        "/__gateway/instabox-scheduler/run-once", json={}
                    )
                self.assertEqual(r_once.status_code, 200)
                body = r_once.json()
                self.assertIn("action", body)
                self.assertIn("state", body)
                self.assertEqual(body["action"], "ping")
                self.assertEqual(body["state"], "running")
                self.assertEqual(body["machine_id"], "m_test_machine_456")
                self.assertEqual(len(calls), 1)
                _client, kwargs = calls[0]
                self.assertEqual(kwargs.get("api_key"), "ibk_test_key_123")
                self.assertEqual(kwargs.get("machine_id"), "m_test_machine_456")
                self.assertEqual(
                    kwargs.get("ping_url"),
                    "https://example.com/__gateway/health",
                )
                self.assertIsNone(kwargs.get("proxy_url"))

                # 5. /admin HTML 中包含保活模式选项与控件
                for marker in (
                    'value="keepalive"',
                    'id="ib-ping-interval"',
                    'id="ib-ping-url"',
                    '<details id="ib-keepalive-note"',
                ):
                    self.assertIn(marker, gateway.admin_ui.ADMIN_HTML)
                self.assertNotIn('<details id="ib-keepalive-note" open', gateway.admin_ui.ADMIN_HTML)
        finally:
            # 清理并还原 quota_store 中的 InstaBox 调度配置
            gateway.quota_store.set_instabox_scheduler(orig_cfg)

    def test_token_model_whitelist_switch_hides_variants_and_ignores_zero_quota(self):
        orig_client = gateway._client
        orig_suffix = gateway.DOMAIN_SUFFIX
        try:
            gateway.DOMAIN_SUFFIX = ".example.com"
            gateway.token_store.clear()
            gateway._MODELS_CACHE["at"] = 0.0
            gateway._MODELS_CACHE["ids"] = []

            class _ModelsAndChatClient:
                async def request(self, method, url, headers=None, content=None, timeout=None):
                    if url.endswith("/v1/models"):
                        return gateway.httpx.Response(
                            200,
                            json={
                                "object": "list",
                                "data": [
                                    {"id": "gemini-4-carbon", "object": "model"},
                                    {"id": "抗截断-gemini-4-carbon", "object": "model"},
                                    {"id": "流式扛截断-gemini-4-carbon", "object": "model"},
                                    {"id": "gemini-4-neon", "object": "model"},
                                    {"id": "抗截断-gemini-4-neon", "object": "model"},
                                    {"id": "流式扛截断-gemini-4-neon", "object": "model"},
                                    {"id": "gemini-4-hydrogen", "object": "model"},
                                ],
                            },
                        )
                    return gateway.httpx.Response(
                        200,
                        json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
                    )

                async def get(self, url, *args, **kwargs):
                    return await self.request("GET", url)

            gateway._client = _ModelsAndChatClient()
            adm = self._admin_client()
            cli = TestClient(gateway.app, base_url="http://127.0.0.1:3001")

            # 1. 新建 Key 默认「全放开」；即使把某个模型配额设为 0（不联动配额 0），也不会隐藏它
            r_new = adm.post("/api/token/", json={"name": "friend-model-switch"})
            self.assertEqual(r_new.status_code, 200)
            tok = r_new.json()["data"]
            self.assertEqual(tok["model_mode"], "all")
            self.assertEqual(tok["allowed_models"], [])
            full_key = "sk-" + tok["key"]
            gateway.quota_store.set_model(full_key, "gemini-4-neon", 0)
            gateway.quota_store.set_model(full_key, "gemini-4-carbon", 0)

            r_list_all = cli.get("/v1/models", headers={"Authorization": f"Bearer {full_key}"})
            self.assertEqual(r_list_all.status_code, 200)
            ids_all = [m["id"] for m in r_list_all.json()["data"]]
            self.assertIn("gemini-4-neon", ids_all)
            self.assertIn("gemini-4-neon-缓存", ids_all)
            self.assertIn("gemini-4-carbon", ids_all)
            self.assertIn("查询额度", ids_all)

            # 2. 切为「仅限指定模型」并仅勾选 gemini-4-carbon：
            #    未勾选的 neon/hydrogen 连带 -缓存 / 抗截断- / 流式扛截断- 全部隐藏，
            #    已勾选的 carbon 即使配额为 0 仍可见，且始终保留「查询额度」
            r_sw = adm.post(
                f"/api/token/{tok['id']}/models",
                json={"model_mode": "whitelist", "allowed_models": ["gemini-4-carbon"]},
            )
            self.assertEqual(r_sw.status_code, 200)
            self.assertEqual(r_sw.json()["data"]["model_mode"], "whitelist")
            self.assertEqual(r_sw.json()["data"]["allowed_models"], ["gemini-4-carbon"])

            r_list_wl = cli.get("/v1/models", headers={"Authorization": f"Bearer {full_key}"})
            self.assertEqual(r_list_wl.status_code, 200)
            ids_wl = set(m["id"] for m in r_list_wl.json()["data"])
            self.assertEqual(
                ids_wl,
                {
                    "gemini-4-carbon",
                    "抗截断-gemini-4-carbon",
                    "流式扛截断-gemini-4-carbon",
                    "gemini-4-carbon-缓存",
                    "查询额度",
                },
            )

            # 3. 后台 /__gateway/known-models 仍保留全量上游模型供配置弹窗使用
            r_known = adm.get("/__gateway/known-models")
            self.assertEqual(r_known.status_code, 200)
            self.assertIn("gemini-4-neon", r_known.json()["models"])

            # 4. 未勾选模型连带变体及 v1beta 原生路径均返回 403；查询额度与已放行模型仍按正常路径执行
            for bad_model in ("gemini-4-neon", "抗截断-gemini-4-neon", "流式扛截断-gemini-4-neon", "gemini-4-neon-缓存"):
                r_deny = cli.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {full_key}"},
                    json={"model": bad_model, "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(r_deny.status_code, 403, msg=bad_model)
                self.assertIn("未开通模型", r_deny.json()["error"]["message"])

            r_deny_resp = cli.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {full_key}"},
                json={"model": "gemini-4-neon", "input": "hi"},
            )
            self.assertEqual(r_deny_resp.status_code, 403)
            self.assertIn("未开通模型", r_deny_resp.json()["error"]["message"])

            r_q = cli.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {full_key}"},
                json={"model": "查询额度", "messages": [{"role": "user", "content": "1"}]},
            )
            self.assertEqual(r_q.status_code, 200)
            q_text = r_q.json()["choices"][0]["message"]["content"]
            self.assertIn("仅限勾选（1 个基础模型）", q_text)
            self.assertIn("gemini-4-carbon", q_text)
            self.assertNotIn("gemini-4-neon", q_text)

            r_my = cli.post("/__gateway/my-quota", json={"key": full_key})
            self.assertEqual(r_my.status_code, 200)
            self.assertEqual(r_my.json()["model_mode"], "whitelist")
            self.assertEqual([r["model"] for r in r_my.json()["rows"]], ["gemini-4-carbon"])

            # 允许调用已放行的模型（恢复 carbon 配额后验证 200）
            gateway.quota_store.set_model(full_key, "gemini-4-carbon", 5)
            r_ok = cli.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {full_key}"},
                json={"model": "流式扛截断-gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(r_ok.status_code, 200)

            # 5. 管理台模板包含模型开关控件
            for marker in ('id="tok-model-mode"', 'id="tok-models-modal"', 'id="btn-tm-save"', 'js-models'):
                self.assertIn(marker, gateway.admin_ui.ADMIN_HTML)
        finally:
            gateway._client = orig_client
            gateway.DOMAIN_SUFFIX = orig_suffix

    def test_non_api_routes_and_favicon_do_not_inflate_total_requests(self):
        orig_client = gateway._client
        orig_stats = dict(gateway._stats)
        try:
            gateway._stats["requests"] = 0
            gateway._stats["passthrough"] = 0
            gateway.token_store.clear()

            class _OkClient:
                async def request(self, method, url, headers=None, content=None, timeout=None):
                    if url.endswith("/v1/models"):
                        return gateway.httpx.Response(
                            200,
                            json={"object": "list", "data": [{"id": "gemini-4-hydrogen", "object": "model"}]},
                        )
                    return gateway.httpx.Response(
                        200,
                        json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
                    )

            gateway._client = _OkClient()
            adm = self._admin_client()
            tok = adm.post("/api/token/", json={"name": "req-counter"}).json()["data"]
            full_key = "sk-" + tok["key"]

            # 1. 访问 /、/favicon.ico、未知 404 路径、未鉴权 /v1/*、OPTIONS、以及拉取 /v1/models 均不得计入总请求
            r_root = adm.get("/", follow_redirects=False)
            self.assertEqual(r_root.status_code, 302)
            r_fav = adm.get("/favicon.ico")
            self.assertEqual(r_fav.status_code, 204)
            r_404 = adm.get("/robots.txt")
            self.assertEqual(r_404.status_code, 404)

            anon = TestClient(gateway.app, base_url="http://127.0.0.1:3001")
            self.assertEqual(anon.get("/favicon.ico").status_code, 204)
            self.assertEqual(anon.get("/random-nonexistent-path").status_code, 404)
            self.assertEqual(anon.post("/v1/chat/completions", json={"model": "gemini-4-hydrogen"}).status_code, 401)
            self.assertEqual(anon.options("/v1/chat/completions").status_code, 200)
            self.assertEqual(anon.get("/v1/models", headers={"Authorization": f"Bearer {full_key}"}).status_code, 200)

            h0 = adm.get("/__gateway/health").json()
            self.assertEqual(h0["stats"]["requests"], 0)

            # 2. 只有真实通过鉴权的 /v1/* 调用才计入总请求
            r_chat = anon.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {full_key}"},
                json={"model": "gemini-4-hydrogen", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(r_chat.status_code, 200)
            h1 = adm.get("/__gateway/health").json()
            self.assertEqual(h1["stats"]["requests"], 1)

            # 3. 验证跨帧防死循环与防重复绑定关键守卫
            self.assertIn("applyAppearance(false, true)", gateway.admin_ui.ADMIN_HTML)
            self.assertIn("if (_appearanceInitialized) return;", gateway.admin_ui.ADMIN_HTML)
            self.assertNotIn("if (tab === 'overview') initAppearanceControls();", gateway.admin_ui.ADMIN_HTML)
            self.assertIn("egg_admin_appearance_v1", gateway.admin_ui.ADMIN_HTML.split("</head>")[0])
        finally:
            gateway._client = orig_client
            gateway._stats.update(orig_stats)


class TestQuotaAutoRefreshAndModal(unittest.TestCase):
    """验证默认每日 16:00 配额自动刷新重置、自定义刷新周期与接口配置。"""

    def setUp(self):
        self._orig_quota_data = dict(gateway.quota_store._DATA)
        self._orig_quota_loaded = gateway.quota_store._LOADED
        self._orig_tokens = list(gateway.token_store._TOKENS)
        self._orig_tokens_loaded = gateway.token_store._LOADED
        self._orig_quota_env = os.environ.get("GATEWAY_QUOTA")
        self._orig_qfile = os.environ.get("GATEWAY_QUOTA_FILE")
        self._orig_tfile = os.environ.get("GATEWAY_TOKENS_FILE")
        os.environ["GATEWAY_QUOTA"] = "1"
        os.environ["GATEWAY_QUOTA_FILE"] = str(_tmp_path("ut-refresh-quotas.json"))
        os.environ["GATEWAY_TOKENS_FILE"] = str(_tmp_path("ut-refresh-tokens.json"))
        gateway.quota_store._DATA.clear()
        gateway.quota_store._LOADED = True
        gateway.token_store._TOKENS.clear()
        gateway.token_store._LOADED = True

    def tearDown(self):
        gateway.quota_store._DATA.clear()
        gateway.quota_store._DATA.update(self._orig_quota_data)
        gateway.quota_store._LOADED = self._orig_quota_loaded
        gateway.token_store._TOKENS.clear()
        gateway.token_store._TOKENS.extend(self._orig_tokens)
        gateway.token_store._LOADED = self._orig_tokens_loaded
        if self._orig_quota_env is not None:
            os.environ["GATEWAY_QUOTA"] = self._orig_quota_env
        else:
            os.environ.pop("GATEWAY_QUOTA", None)
        if self._orig_qfile is not None:
            os.environ["GATEWAY_QUOTA_FILE"] = self._orig_qfile
        else:
            os.environ.pop("GATEWAY_QUOTA_FILE", None)
        if self._orig_tfile is not None:
            os.environ["GATEWAY_TOKENS_FILE"] = self._orig_tfile
        else:
            os.environ.pop("GATEWAY_TOKENS_FILE", None)

    def _admin_client(self) -> TestClient:
        cli = TestClient(gateway.app, base_url=ADMIN_HOST)
        gateway._ADMIN_SESSIONS["ut-rf-admin"] = time.time() + 3600
        cli.cookies.set(gateway._ADMIN_COOKIE, "ut-rf-admin", domain="admin.example.com")
        return cli

    def test_daily_1600_default_refresh_and_per_key_overrides(self):
        from datetime import datetime

        qs = gateway.quota_store
        cfg = qs.describe_refresh_state(None)
        self.assertEqual(cfg["effective_mode"], "daily")
        self.assertEqual(cfg["effective_daily_time"], "16:00")

        t_before_16 = datetime(2026, 12, 19, 15, 30, 0).timestamp()
        t_same_day_1550 = datetime(2026, 12, 19, 15, 50, 0).timestamp()
        t_after_1605 = datetime(2026, 12, 19, 16, 5, 0).timestamp()
        t_after_1610 = datetime(2026, 12, 19, 16, 10, 0).timestamp()

        k_default = "sk-refresh-default-001"
        k_never = "sk-refresh-never-002"
        qs.set_model(k_default, "gemini-4-hydrogen", 5, now=t_before_16)
        qs.set_model(k_never, "gemini-4-hydrogen", 5, now=t_before_16)
        qs.set_key_refresh_config(k_never, {"mode": "never"}, now=t_before_16)

        qs.consume(k_default, "gemini-4-hydrogen", now=t_before_16)
        qs.consume(k_default, "gemini-4-hydrogen", now=t_before_16)
        qs.consume(k_never, "gemini-4-hydrogen", now=t_before_16)

        # 16:00 之前未重置
        self.assertEqual(qs.check(k_default, "gemini-4-hydrogen", now=t_same_day_1550), (True, 2, 5))

        # 跨过当天 16:00 后默认每日刷新清零；never 密钥保持累计不重置
        self.assertEqual(qs.check(k_default, "gemini-4-hydrogen", now=t_after_1605), (True, 0, 5))
        self.assertEqual(qs.check(k_never, "gemini-4-hydrogen", now=t_after_1605), (True, 1, 5))

        # 16:05 再次消费 1 次后，同周期内 16:10 不会重复清零
        qs.consume(k_default, "gemini-4-hydrogen", now=t_after_1605)
        self.assertEqual(qs.check(k_default, "gemini-4-hydrogen", now=t_after_1610), (True, 1, 5))

        # 按固定间隔刷新测试
        t0 = datetime(2026, 12, 20, 10, 0, 0).timestamp()
        k_iv = "sk-refresh-iv-003"
        qs.set_model(k_iv, "gemini-4-hydrogen", 10)
        qs.set_key_refresh_config(k_iv, {"mode": "interval", "interval_seconds": 3600}, now=t0)
        qs.consume(k_iv, "gemini-4-hydrogen", now=t0 + 60)
        self.assertEqual(qs.check(k_iv, "gemini-4-hydrogen", now=t0 + 1800), (True, 1, 10))
        self.assertEqual(qs.check(k_iv, "gemini-4-hydrogen", now=t0 + 3605), (True, 0, 10))

    def test_refresh_config_api_routes(self):
        adm = self._admin_client()
        tok = adm.post("/api/token/", json={"name": "rf-api"}).json()["data"]
        full_key = "sk-" + tok["key"]

        r_def = adm.get("/__gateway/quota/model-defaults")
        self.assertEqual(r_def.status_code, 200)
        self.assertEqual(r_def.json()["quota_refresh"]["effective_mode"], "daily")
        self.assertEqual(r_def.json()["quota_refresh"]["effective_daily_time"], "16:00")

        r_set_g = adm.post("/__gateway/quota/refresh-config", json={"mode": "daily", "daily_time": "08:30"})
        self.assertEqual(r_set_g.status_code, 200)
        self.assertEqual(r_set_g.json()["quota_refresh"]["effective_daily_time"], "08:30")

        r_set_k = adm.post("/__gateway/quota/refresh-config", json={"key": full_key, "mode": "interval", "interval_seconds": 7200})
        self.assertEqual(r_set_k.status_code, 200)
        self.assertEqual(r_set_k.json()["refresh"]["mode"], "interval")
        self.assertEqual(r_set_k.json()["refresh"]["effective_interval_seconds"], 7200)

        r_inh = adm.post("/__gateway/quota/refresh-config", json={"key": full_key, "mode": "inherit"})
        self.assertEqual(r_inh.status_code, 200)
        self.assertTrue(r_inh.json()["refresh"]["inherited"])
        self.assertEqual(r_inh.json()["refresh"]["effective_daily_time"], "08:30")

    def test_token_purpose_crud_and_my_quota_display(self):
        adm = self._admin_client()
        pub = TestClient(gateway.app, base_url="http://127.0.0.1:3001")

        # 1. 不传 purpose 时默认空字符串（向后兼容）
        r_plain = adm.post("/api/token/", json={"name": "friend"})
        self.assertEqual(r_plain.status_code, 200)
        t_plain = r_plain.json()["data"]
        self.assertEqual(t_plain["name"], "friend")
        self.assertEqual(t_plain["purpose"], "")

        # 2. 创建带 purpose 的同名密钥，并通过 GET / PUT / POST 读取修改
        r_with = adm.post("/api/token/", json={"name": "friend", "purpose": "酒馆 SillyTavern 专用"})
        self.assertEqual(r_with.status_code, 200)
        t_with = r_with.json()["data"]
        self.assertEqual(t_with["purpose"], "酒馆 SillyTavern 专用")

        r_list = adm.get("/api/token/")
        self.assertEqual(r_list.status_code, 200)
        items = {it["id"]: it for it in r_list.json()["data"]["items"]}
        self.assertEqual(items[t_plain["id"]]["purpose"], "")
        self.assertEqual(items[t_with["id"]]["purpose"], "酒馆 SillyTavern 专用")

        r_put = adm.put(f"/api/token/{t_with['id']}", json={"purpose": "Cherry Studio 测试"})
        self.assertEqual(r_put.status_code, 200)
        self.assertEqual(r_put.json()["data"]["purpose"], "Cherry Studio 测试")

        r_post = adm.post(f"/api/token/{t_with['id']}", json={"purpose": "手机端酒馆"})
        self.assertEqual(r_post.status_code, 200)
        self.assertEqual(r_post.json()["data"]["purpose"], "手机端酒馆")

        # 3. /my-quota 与「查询额度」虚拟模型同步返回 purpose
        full_k = "sk-" + t_with["key"]
        r_my = pub.post("/__gateway/my-quota", json={"key": full_k})
        self.assertEqual(r_my.status_code, 200)
        self.assertEqual(r_my.json()["purpose"], "手机端酒馆")

        r_q = pub.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {full_k}"},
            json={"model": "查询额度", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(r_q.status_code, 200)
        self.assertIn("用途说明：手机端酒馆", r_q.json()["choices"][0]["message"]["content"])

        # 4. 清空 purpose 及 UI 控件检查
        r_clr = adm.post(f"/api/token/{t_with['id']}/settings", json={"purpose": ""})
        self.assertEqual(r_clr.status_code, 200)
        self.assertEqual(r_clr.json()["data"]["purpose"], "")

        html = gateway.admin_ui.ADMIN_HTML
        for marker in ('id="tok-purpose"', 'id="set-tok-purpose"', "用途说明:", "自助查额度与用法:"):
            self.assertIn(marker, html)
        self.assertIn("d.purpose", gateway.MY_QUOTA_HTML)


class TestFixedDomainConnectorAndProbe(unittest.TestCase):
    """验证自有固定域名连接口、SSRF/fake-ip 校验、Tunnel 托管参数脱敏与连通性探测。"""

    def setUp(self):
        self._orig_quota_data = dict(gateway.quota_store._DATA)
        self._orig_quota_loaded = gateway.quota_store._LOADED
        self._orig_qfile = os.environ.get("GATEWAY_QUOTA_FILE")
        self._orig_named_log = gateway.NAMED_LOG_FILE
        os.environ["GATEWAY_QUOTA_FILE"] = str(_tmp_path("ut-fixed-domain-quotas.json"))
        gateway.quota_store._DATA.clear()
        gateway.quota_store._LOADED = True
        gateway.NAMED_LOG_FILE = _tmp_path("ut-named-gw.log")

    def tearDown(self):
        gateway.quota_store._DATA.clear()
        gateway.quota_store._DATA.update(self._orig_quota_data)
        gateway.quota_store._LOADED = self._orig_quota_loaded
        gateway.NAMED_LOG_FILE = self._orig_named_log
        if self._orig_qfile is not None:
            os.environ["GATEWAY_QUOTA_FILE"] = self._orig_qfile
        else:
            os.environ.pop("GATEWAY_QUOTA_FILE", None)

    def _admin_client(self) -> TestClient:
        cli = TestClient(gateway.app, base_url=ADMIN_HOST)
        gateway._ADMIN_SESSIONS["ut-fd-admin"] = time.time() + 3600
        cli.cookies.set(gateway._ADMIN_COOKIE, "ut-fd-admin", domain="admin.example.com")
        return cli

    def test_fixed_domain_url_validation_and_fake_ip(self):
        import socket

        self.assertEqual(
            gateway._validate_fixed_domain_url("api.example.invalid/v1/"),
            "https://api.example.invalid",
        )
        self.assertEqual(
            gateway._validate_fixed_domain_url("https://api.example.invalid/portal-abc/v1/models"),
            "https://api.example.invalid",
        )
        for bad in (
            "http://127.0.0.1:3001",
            "http://localhost:3001",
            "http://169.254.169.254/latest",
            "http://198.18.0.71",
        ):
            with self.assertRaises(ValueError):
                gateway._validate_fixed_domain_url(bad)

        orig_getaddr = socket.getaddrinfo
        try:
            socket.getaddrinfo = lambda h, p, *a, **k: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.71", p))
            ]
            self.assertEqual(
                gateway._validate_fixed_domain_url("https://my-api.customdomain.org/v1"),
                "https://my-api.customdomain.org",
            )
        finally:
            socket.getaddrinfo = orig_getaddr

    def test_fixed_domain_connect_auto_test_and_disconnect(self):
        adm = self._admin_client()

        r_ping = adm.get("/__gateway/ping")
        self.assertEqual(r_ping.status_code, 200)
        self.assertEqual(r_ping.json()["service"], "egg-relay-gateway")
        self.assertEqual(r_ping.json()["probe_id"], gateway._PROBE_NONCE)

        orig_async_client = gateway.httpx.AsyncClient

        class _ProbeClient:
            def __init__(self, *args, **kwargs):
                self._inner = orig_async_client(
                    transport=gateway.httpx.ASGITransport(app=gateway.app),
                    base_url="https://api.example.invalid",
                )

            async def __aenter__(self):
                await self._inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self._inner.__aexit__(*args)

            async def get(self, url, headers=None, **kwargs):
                path = url.split("://", 1)[1].split("/", 1)[1]
                return await self._inner.get("/" + path, headers=headers)

        gateway.httpx.AsyncClient = _ProbeClient
        try:
            r_conn = adm.post(
                "/__gateway/fixed-domain/connect",
                json={"url": "api.example.invalid/v1", "mode": "external", "auto_test": True},
            )
            self.assertEqual(r_conn.status_code, 200)
            data = r_conn.json()
            self.assertEqual(data["url"], "https://api.example.invalid")
            self.assertEqual(data["api_url"], "https://api.example.invalid/v1")
            self.assertTrue(data["last_check"]["ok"])
            self.assertTrue(data["last_check"]["matched_self"])
            self.assertEqual(data["last_check"]["via"], "ping")

            # slug 接口一并返回 fixed_domain_url 供复制弹窗读取
            r_slug = adm.get("/__gateway/slug")
            self.assertEqual(r_slug.status_code, 200)
            self.assertEqual(r_slug.json()["fixed_domain_url"], "https://api.example.invalid/v1")

            # 测试 cf_tunnel token 脱敏存储
            orig_start = gateway._start_named_tunnel
            orig_wait = gateway._wait_named_tunnel
            gateway._start_named_tunnel = lambda tok, proto="auto": (True, "")
            gateway._wait_named_tunnel = lambda timeout=12.0: {"registered": True, "connections": 4, "protocol": "quic", "last_error": ""}
            try:
                r_cf = adm.post(
                    "/__gateway/fixed-domain/connect",
                    json={
                        "url": "https://cf.example.invalid",
                        "mode": "cf_tunnel",
                        "tunnel_token": "eyJhSecretTunnelToken123456",
                        "auto_test": True,
                    },
                )
                self.assertEqual(r_cf.status_code, 200)
                cf_data = r_cf.json()
                self.assertTrue(cf_data["has_tunnel_token"])
                self.assertNotIn("eyJhSecretTunnelToken123456", json.dumps(cf_data))
                self.assertNotIn("eyJhSecretTunnelToken123456", gateway.build_diagnostic_report())
            finally:
                gateway._start_named_tunnel = orig_start
                gateway._wait_named_tunnel = orig_wait

            r_test = adm.post("/__gateway/fixed-domain/test", json={})
            self.assertEqual(r_test.status_code, 200)
            self.assertTrue(r_test.json()["check"]["ok"])

            r_disc = adm.post("/__gateway/fixed-domain/disconnect")
            self.assertEqual(r_disc.status_code, 200)
            self.assertEqual(r_disc.json()["url"], "")
            self.assertFalse(r_disc.json()["has_tunnel_token"])
        finally:
            gateway.httpx.AsyncClient = orig_async_client

        html = gateway.admin_ui.ADMIN_HTML
        for marker in (
            'id="fixed-domain-box"',
            'id="btn-fd-connect"',
            'id="btn-fd-test"',
            'id="fd-mode"',
            'id="fd-token"',
            "连接并测试连通性",
        ):
            self.assertIn(marker, html)


class TestDirectConnectAndUpstreamLinkages(unittest.TestCase):
    """验证 direct_api_urls、upstream_direct、/__gateway/upstream/keys 及扩展上游状态联动。"""

    def _admin_client(self) -> TestClient:
        cli = TestClient(gateway.app, base_url=ADMIN_HOST)
        gateway._ADMIN_SESSIONS["ut-dc-admin"] = time.time() + 3600
        cli.cookies.set(gateway._ADMIN_COOKIE, "ut-dc-admin", domain="admin.example.com")
        return cli

    def test_access_info_direct_urls_and_upstream_direct(self):
        orig_collect = gateway._collect_local_ips
        orig_host = os.environ.get("GATEWAY_HOST")
        try:
            gateway._collect_local_ips = lambda: (["100.64.0.9"], ["192.168.1.55"])
            os.environ["GATEWAY_HOST"] = "0.0.0.0"
            adm = self._admin_client()
            info = adm.get("/__gateway/access-info").json()
            self.assertTrue(info["success"])
            direct = info.get("direct_api_urls") or []
            urls = [item["url"] for item in direct]
            self.assertIn(f"http://127.0.0.1:{gateway.GATEWAY_PORT}/v1", urls)
            self.assertIn(f"http://100.64.0.9:{gateway.GATEWAY_PORT}/v1", urls)
            self.assertIn(f"http://192.168.1.55:{gateway.GATEWAY_PORT}/v1", urls)
            self.assertTrue(all(item.get("my_url", "").endswith("/my") for item in direct))
            self.assertTrue(all(item.get("available") is True for item in direct))

            up_dir = info.get("upstream_direct") or {}
            up_base = gateway.UPSTREAM.rstrip("/")
            self.assertEqual(up_dir.get("base_url"), up_base)
            self.assertEqual(up_dir.get("v1_url"), f"{up_base}/v1")
            self.assertEqual(up_dir.get("v1beta_url"), f"{up_base}/v1beta")

            # 仅绑定 127.0.0.1 时仍返回内网地址但标注 available=False 与提示
            os.environ["GATEWAY_HOST"] = "127.0.0.1"
            info_local = adm.get("/__gateway/access-info").json()
            by_url = {item["url"]: item for item in info_local["direct_api_urls"]}
            self.assertTrue(by_url[f"http://127.0.0.1:{gateway.GATEWAY_PORT}/v1"]["available"])
            self.assertFalse(by_url[f"http://192.168.1.55:{gateway.GATEWAY_PORT}/v1"]["available"])
            self.assertIn("0.0.0.0", by_url[f"http://192.168.1.55:{gateway.GATEWAY_PORT}/v1"]["label"])
        finally:
            gateway._collect_local_ips = orig_collect
            if orig_host is not None:
                os.environ["GATEWAY_HOST"] = orig_host
            else:
                os.environ.pop("GATEWAY_HOST", None)

    def test_upstream_keys_and_extended_status(self):
        class _MockJsonResp:
            def __init__(self, payload: Any, status: int = 200):
                self._payload = payload
                self.status_code = status

            def json(self) -> Any:
                return self._payload

        class _RouteMockClient:
            def __init__(self, responses: dict[str, tuple[int, Any]]):
                self.responses = responses

            async def get(self, url: str, headers: dict[str, str] | None = None, timeout: float = 3.0):
                for suffix, (code, payload) in self.responses.items():
                    if url.endswith(suffix):
                        if isinstance(payload, Exception):
                            raise payload
                        return _MockJsonResp(payload, status=code)
                return _MockJsonResp({"detail": "not found"}, status=404)

        orig_client = gateway._client
        try:
            # 未鉴权访问受保护端点应返回 401
            unauth = TestClient(gateway.app, base_url=ADMIN_HOST)
            self.assertEqual(unauth.get("/__gateway/upstream/keys").status_code, 401)

            adm = self._admin_client()
            # 1. 上游返回完整数据时，/keys 与 /status 正确提取扩展字段
            gateway._client = _RouteMockClient(
                {
                    "/api-keys": (200, [{"name": "default", "key": "sk-up-123", "allow_web_search": True}]),
                    "/health": (200, {"status": "ok"}),
                    "/auth/check": (200, {"auth_enabled": True}),
                    "/rotation": (
                        200,
                        {
                            "accounts": {
                                "a1": {"enabled": True, "cooldown_remaining": 0, "session_expired": False},
                                "a2": {"enabled": True, "cooldown_remaining": 120, "session_expired": False},
                            },
                            "quota_reset_in_seconds": 5400,
                            "quota_next_reset_at": "2026-12-20 16:00:00",
                        },
                    ),
                    "/stats": (200, {"totals": {"requests": 42}}),
                    "/search-config": (200, {"allow_web_search": False}),
                    "/model-filter": (
                        200,
                        {
                            "models_meta": [
                                {"id": "gemini-4-carbon", "in_whitelist": True},
                                {"id": "gemini-4-neon", "in_whitelist": True},
                                {"id": "gemini-old", "in_whitelist": False},
                            ]
                        },
                    ),
                }
            )
            rk = adm.get("/__gateway/upstream/keys").json()
            self.assertTrue(rk["success"])
            self.assertEqual(len(rk["keys"]), 1)
            self.assertEqual(rk["keys"][0]["key"], "sk-up-123")

            rs = adm.get("/__gateway/upstream/status").json()
            self.assertTrue(rs["reachable"])
            self.assertEqual(rs["accounts_total"], 2)
            self.assertEqual(rs["accounts_active"], 1)
            self.assertEqual(rs["accounts_cooling"], 1)
            self.assertEqual(rs["total_requests"], 42)
            self.assertIs(rs["web_search_enabled"], False)
            self.assertEqual(rs["whitelist_enabled_count"], 2)
            self.assertEqual(rs["quota_reset_in_seconds"], 5400)
            self.assertIn("1 小时 30 分钟", rs["quota_reset_hint"])

            # 2. 上游不支持扩展接口或异常时，/keys 优雅失败、/status 保持 None 且不影响原有字段
            gateway._client = _RouteMockClient(
                {
                    "/api-keys": (500, {"error": "boom"}),
                    "/api/keys": (500, {"error": "boom"}),
                    "/health": (200, {"status": "ok"}),
                    "/auth/check": (200, {"auth_enabled": False}),
                    "/rotation": (200, {"accounts": {"a1": {"enabled": True}}}),
                    "/stats": (200, {"totals": {"requests": 7}}),
                    "/search-config": (404, {"detail": "not found"}),
                    "/model-filter": (500, RuntimeError("filter down")),
                }
            )
            rk_fail = adm.get("/__gateway/upstream/keys").json()
            self.assertFalse(rk_fail["success"])
            self.assertEqual(rk_fail["keys"], [])
            self.assertTrue(rk_fail.get("message"))

            rs_fallback = adm.get("/__gateway/upstream/status").json()
            self.assertTrue(rs_fallback["reachable"])
            self.assertEqual(rs_fallback["accounts_active"], 1)
            self.assertEqual(rs_fallback["total_requests"], 7)
            self.assertIsNone(rs_fallback["web_search_enabled"])
            self.assertIsNone(rs_fallback["whitelist_enabled_count"])
            self.assertIsNone(rs_fallback["quota_reset_in_seconds"])

            # 3. 校验管理界面新增直连/联动控件标记及内嵌 JS 语法
            html = gateway.admin_ui.ADMIN_HTML
            for marker in (
                'id="ov-direct-box"',
                'id="direct-connect-box"',
                'id="tok-entry-bar"',
                'id="tok-upstream-bar"',
                'id="btn-log-go-upstream"',
                'id="btn-tm-go-upstream"',
                'id="set-tok-error-cooldown"',
                "renderDirectConnectBox",
            ):
                self.assertIn(marker, html)

            import re
            import shutil
            import subprocess

            node_bin = shutil.which("node")
            if node_bin:
                for label, doc in (("ADMIN_HTML", html), ("MY_QUOTA_HTML", gateway.MY_QUOTA_HTML)):
                    scripts = re.findall(r"<script[^>]*>(.*?)</script>", doc, re.S)
                    js_file = _tmp_path(f"ut-js-check-{label}.js")
                    js_file.write_text("\n".join(scripts), encoding="utf-8")
                    proc = subprocess.run(
                        [node_bin, "--check", str(js_file)],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"{label} embedded JS syntax check failed: {proc.stderr}",
                    )
        finally:
            gateway._client = orig_client


class RepoUpdaterAndApiTests(unittest.TestCase):
    """仓库版本检查、安全快照更新与后台 /__gateway/update/* 接口单测。"""

    def _admin_client(self) -> TestClient:
        cli = TestClient(gateway.app, base_url=ADMIN_HOST)
        token = "ut-update-admin-token"
        csrf = "ut-update-csrf-token"
        gateway._ADMIN_SESSIONS[token] = time.time() + 3600
        cli.cookies.set(gateway._ADMIN_COOKIE, token, domain="admin.example.com")
        cli.cookies.set(gateway._ADMIN_CSRF_COOKIE, csrf, domain="admin.example.com")
        cli.headers.update({"X-CSRF-Token": csrf})
        return cli

    def test_repo_branch_and_url_validation(self):
        import repo_updater

        self.assertEqual(repo_updater.validate_repo_slug("sumo-yunran/egg-relay"), "sumo-yunran/egg-relay")
        self.assertEqual(repo_updater.validate_repo_slug("org_1.2/repo-name_3"), "org_1.2/repo-name_3")
        for bad_repo in (
            "",
            "no-slash",
            "a/b/c",
            "../evil",
            "owner/..",
            "owner/repo;rm -rf /",
            "https://github.com/a/b",
        ):
            with self.assertRaises(ValueError):
                repo_updater.validate_repo_slug(bad_repo)

        self.assertEqual(repo_updater.validate_branch_name("main"), "main")
        self.assertEqual(repo_updater.validate_branch_name("release/v1.2"), "release/v1.2")
        for bad_branch in ("", "-bad", "main..dev", "a//b", "branch@{1}", "bad branch"):
            with self.assertRaises(ValueError):
                repo_updater.validate_branch_name(bad_branch)

        self.assertEqual(
            repo_updater.validate_update_url("https://api.github.com/repos/sumo-yunran/egg-relay/commits/main"),
            "https://api.github.com/repos/sumo-yunran/egg-relay/commits/main",
        )
        self.assertEqual(
            repo_updater.validate_update_url("https://codeload.github.com/sumo-yunran/egg-relay/zip/refs/heads/main"),
            "https://codeload.github.com/sumo-yunran/egg-relay/zip/refs/heads/main",
        )
        for bad_url in (
            "http://github.com/sumo-yunran/egg-relay",
            "https://evil.example.com/archive.zip",
            "https://github.com.evil.com/archive.zip",
            "https://user:pass@github.com/a/b",
        ):
            with self.assertRaises(ValueError):
                repo_updater.validate_update_url(bad_url)

    def test_zip_slip_rejection_and_snapshot_preserves_runtime_files(self):
        import tempfile
        import zipfile
        import repo_updater

        # 1. 路径校验函数拒绝穿越与绝对路径
        for bad_entry in (
            "../evil.txt",
            "egg-relay-main/../../escape.py",
            "/etc/passwd",
            "\\windows\\system32\\evil.dll",
            "C:\\evil.py",
            "foo/bar/../../baz/../../out.txt",
        ):
            ok, _ = repo_updater.is_safe_archive_relpath(bad_entry)
            self.assertFalse(ok, f"Expected Zip Slip path to be rejected: {bad_entry}")

        with tempfile.TemporaryDirectory(prefix="ut_upd_snap_") as td:
            root = Path(td) / "repo"
            root.mkdir()

            # 预置敏感与运行期保留文件
            (root / ".env").write_text("SECRET=keep-me\n", encoding="utf-8")
            (root / ".env.local").write_text("LOCAL=keep-me\n", encoding="utf-8")
            (root / ".env.example").write_text("OLD_EXAMPLE=1\n", encoding="utf-8")
            (root / "gateway" / "cache").mkdir(parents=True)
            (root / "gateway" / "cache" / "tokens.json").write_text('{"keep":true}', encoding="utf-8")
            (root / "aistudio-api" / "data").mkdir(parents=True)
            (root / "aistudio-api" / "data" / "accounts.json").write_text('{"acc":1}', encoding="utf-8")
            (root / "cloudflared").mkdir(parents=True)
            (root / "cloudflared" / "current-url.txt").write_text("https://keep.trycloudflare.com", encoding="utf-8")
            (root / "tailscale-state").mkdir(parents=True)
            (root / "tailscale-state" / "state.json").write_text("ts-keep", encoding="utf-8")
            (root / "gateway" / "gateway.py").write_text("# old code\n", encoding="utf-8")

            # 2. 恶意 Zip Slip 压缩包：必须整体拒绝且不修改任何已有文件
            evil_zip = Path(td) / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("egg-relay-main/gateway/gateway.py", "# should not write\n")
                zf.writestr("egg-relay-main/../../pwned.txt", "pwned")
            with self.assertRaises(ValueError):
                repo_updater.extract_snapshot_zip(evil_zip, root)
            self.assertEqual((root / "gateway" / "gateway.py").read_text(encoding="utf-8"), "# old code\n")
            self.assertFalse((Path(td) / "pwned.txt").exists())

            # 3. 合法快照包：覆盖源码与 .env.example，严格保留所有运行期/敏感路径
            good_zip = Path(td) / "good.zip"
            with zipfile.ZipFile(good_zip, "w") as zf:
                zf.comment = b"deadbeef1234567890"
                zf.writestr("egg-relay-main/gateway/gateway.py", "# new code\n")
                zf.writestr("egg-relay-main/.env", "SECRET=OVERWRITTEN\n")
                zf.writestr("egg-relay-main/.env.local", "LOCAL=OVERWRITTEN\n")
                zf.writestr("egg-relay-main/.env.example", "NEW_EXAMPLE=2\n")
                zf.writestr("egg-relay-main/gateway/cache/tokens.json", '{"wiped":true}')
                zf.writestr("egg-relay-main/aistudio-api/data/accounts.json", '{"wiped":true}')
                zf.writestr("egg-relay-main/cloudflared/current-url.txt", "overwritten")
                zf.writestr("egg-relay-main/tailscale-state/state.json", "overwritten")
                zf.writestr("egg-relay-main/.venv/bin/python", "fake")

            res = repo_updater.extract_snapshot_zip(good_zip, root)
            self.assertEqual(res["files_updated"], 2)
            self.assertGreaterEqual(res["files_skipped"], 7)
            self.assertEqual(res["archive_sha"], "deadbeef1234567890")

            # 源码与 .env.example 已更新
            self.assertEqual((root / "gateway" / "gateway.py").read_text(encoding="utf-8"), "# new code\n")
            self.assertEqual((root / ".env.example").read_text(encoding="utf-8"), "NEW_EXAMPLE=2\n")
            # 保留区全部完好无损
            self.assertEqual((root / ".env").read_text(encoding="utf-8"), "SECRET=keep-me\n")
            self.assertEqual((root / ".env.local").read_text(encoding="utf-8"), "LOCAL=keep-me\n")
            self.assertEqual((root / "gateway" / "cache" / "tokens.json").read_text(encoding="utf-8"), '{"keep":true}')
            self.assertEqual((root / "aistudio-api" / "data" / "accounts.json").read_text(encoding="utf-8"), '{"acc":1}')
            self.assertEqual(
                (root / "cloudflared" / "current-url.txt").read_text(encoding="utf-8"),
                "https://keep.trycloudflare.com",
            )
            self.assertEqual((root / "tailscale-state" / "state.json").read_text(encoding="utf-8"), "ts-keep")
            self.assertFalse((root / ".venv" / "bin" / "python").exists())

    def test_desktop_managed_and_docker_guards(self):
        from unittest import mock
        import repo_updater

        with mock.patch.dict(os.environ, {"EGG_RELAY_DESKTOP": "1"}, clear=False):
            self.assertEqual(repo_updater.detect_deploy_mode(), "desktop_managed")
            chk = repo_updater.check_repo_update()
            self.assertEqual(chk["mode"], "desktop_managed")
            self.assertFalse(chk["has_update"])
            self.assertIn("快捷助手", chk["message"])

            app_res = repo_updater.apply_repo_update()
            self.assertFalse(app_res["success"])
            self.assertEqual(app_res["mode"], "desktop_managed")

            ok_rst, msg_rst = repo_updater.schedule_gateway_restart(Path(gateway.__file__))
            self.assertFalse(ok_rst)
            self.assertIn("桌面端", msg_rst)

        with mock.patch.dict(
            os.environ,
            {"EGG_RELAY_DESKTOP": "", "EGG_RELAY_MANAGED_BY_DESKTOP": "", "GATEWAY_IN_DOCKER": "1"},
            clear=False,
        ):
            self.assertEqual(repo_updater.detect_deploy_mode(), "docker")
            dock_res = repo_updater.apply_repo_update()
            self.assertFalse(dock_res["success"])
            self.assertEqual(dock_res["manual_command"], "git pull && docker compose up -d --build")

    def test_update_api_admin_auth_and_mocked_endpoints(self):
        from unittest import mock

        # 1. 未登录与非管理域名必须被拦截
        anon_admin = TestClient(gateway.app, base_url=ADMIN_HOST)
        self.assertEqual(anon_admin.get("/__gateway/update/status").status_code, 401)
        self.assertEqual(anon_admin.post("/__gateway/update/check").status_code, 401)
        self.assertEqual(anon_admin.post("/__gateway/update/apply", json={}).status_code, 401)
        self.assertEqual(anon_admin.post("/__gateway/update/restart").status_code, 401)

        pub = TestClient(gateway.app, base_url="http://friend.example.com")
        self.assertEqual(pub.get("/__gateway/update/status").status_code, 404)
        self.assertEqual(pub.post("/__gateway/update/check").status_code, 404)

        # 2. 管理员已登录 + mock repo_updater
        adm = self._admin_client()
        fake_status = {
            "mode": "git",
            "mode_label": "Git 源码",
            "repo": "sumo-yunran/egg-relay",
            "branch": "main",
            "sha": "11111112222222",
            "short_sha": "1111111",
            "summary": "init commit",
            "date": "2026-12-20T00:00:00Z",
            "version_known": True,
            "dirty_files": [],
            "has_dirty_files": False,
            "can_apply": True,
            "can_restart": True,
            "manual_command": "git pull --ff-only origin main",
        }
        fake_check = {
            **fake_status,
            "checked": True,
            "has_update": True,
            "behind_count": 2,
            "latest_sha": "aaaaaaa3333333",
            "latest_short_sha": "aaaaaaa",
            "latest_summary": "feat: updater",
            "latest_date": "2026-12-21T10:00:00Z",
            "commits": [{"sha": "aaaaaaa", "summary": "feat: updater", "line": "aaaaaaa feat: updater"}],
            "source": "git",
            "error": "",
            "message": "发现 2 个新提交可拉取",
        }
        fake_apply = {
            "success": True,
            "updated": True,
            "mode": "git",
            "old_sha": "11111112222222",
            "new_sha": "aaaaaaa3333333",
            "deps_updated": False,
            "needs_restart": True,
            "can_restart": True,
            "message": "已更新至 aaaaaaa",
        }

        with (
            mock.patch.object(gateway.repo_updater, "get_local_version_info", return_value=fake_status),
            mock.patch.object(gateway.repo_updater, "check_repo_update", return_value=fake_check),
            mock.patch.object(gateway.repo_updater, "apply_repo_update", return_value=fake_apply) as m_apply,
            mock.patch.object(
                gateway.repo_updater,
                "schedule_gateway_restart",
                return_value=(True, "正在重启网关，请稍候 3~5 秒自动刷新..."),
            ) as m_restart,
        ):
            rs = adm.get("/__gateway/update/status")
            self.assertEqual(rs.status_code, 200)
            self.assertTrue(rs.json()["success"])
            self.assertEqual(rs.json()["short_sha"], "1111111")

            rc = adm.post("/__gateway/update/check")
            self.assertEqual(rc.status_code, 200)
            self.assertTrue(rc.json()["has_update"])
            self.assertEqual(rc.json()["behind_count"], 2)

            ra = adm.post("/__gateway/update/apply", json={"allow_autostash": True})
            self.assertEqual(ra.status_code, 200)
            self.assertTrue(ra.json()["success"])
            self.assertTrue(ra.json()["needs_restart"])
            m_apply.assert_called_once_with(allow_autostash=True)

            rr = adm.post("/__gateway/update/restart")
            self.assertEqual(rr.status_code, 200)
            self.assertTrue(rr.json()["success"])
            self.assertIn("正在重启网关", rr.json()["message"])
            m_restart.assert_called_once()

        # 3. 检查管理后台 HTML 包含版本标签与更新卡片
        html = gateway.admin_ui.ADMIN_HTML
        for marker in (
            'id="nav-version-badge"',
            'id="ov-update-box"',
            "btn-ov-update-check",
            "btn-ov-update-apply",
            "btn-ov-update-restart",
            "ov-update-autostash",
            "/__gateway/update/restart",
        ):
            self.assertIn(marker, html)


class TestUnifiedChineseErrorMessages(unittest.TestCase):
    """验证网关异常翻译、HTML 错误页清洗、非流式异常 502 JSON 与 /v1/models 中文报错。"""

    def test_describe_gateway_exception_covers_common_httpx_errors(self):
        msg_conn = gateway._describe_gateway_exception(
            gateway.httpx.ConnectError("All connection attempts failed")
        )
        self.assertIn("无法连接本地反代或独立上游", msg_conn)
        self.assertIn("解决方案：", msg_conn)
        self.assertIn("（原始信息：", msg_conn)

        msg_to = gateway._describe_gateway_exception(
            gateway.httpx.ReadTimeout("timed out reading upstream")
        )
        self.assertIn("请求等待上游超时", msg_to)
        self.assertIn("解决方案：", msg_to)
        self.assertIn("流式扛截断-", msg_to)
        self.assertIn("（原始信息：", msg_to)

        msg_proxy = gateway._describe_gateway_exception(
            gateway.httpx.ProxyError("Tunnel connection failed: 502")
        )
        self.assertIn("网络代理连接异常", msg_proxy)
        self.assertIn("解决方案：", msg_proxy)
        self.assertIn("（原始信息：", msg_proxy)

    def test_html_502_bad_gateway_is_cleaned_and_localized(self):
        html_502 = (
            b"<!DOCTYPE html><html><head><title>502 Bad gateway</title></head>"
            b"<body><h1>Bad gateway</h1><p>Cloudflare edge error</p></body></html>"
        )
        localized = gateway._localize_error(html_502, 502)
        self.assertIsNotNone(localized)
        obj = json.loads(localized.decode("utf-8"))
        msg = obj["error"]["message"]
        self.assertIn("502 Bad Gateway", msg)
        self.assertIn("解决方案：", msg)
        self.assertIn("（原始信息：502 Bad gateway）", msg)
        self.assertNotIn("<!DOCTYPE html>", msg)
        self.assertNotIn("<body>", msg)

        code, err_type, parsed_msg = gateway._parse_upstream_error(html_502, 502)
        self.assertEqual(code, 502)
        self.assertEqual(err_type, "upstream_error")
        self.assertIn("解决方案：", parsed_msg)
        self.assertNotIn("<html>", parsed_msg)

    def test_nonstream_proxy_exception_returns_chinese_502_json_and_logs(self):
        class _BoomClient:
            async def request(self, method, url, headers=None, content=None, timeout=None):
                raise gateway.httpx.ConnectError("Connection refused (10061)")

        orig_index = gateway._token_index_cached
        gateway._MODEL_CIRCUIT.clear()
        gateway._token_index_cached = lambda: {}
        try:
            with TestClient(gateway.app, base_url=ADMIN_HOST) as cli:
                orig_client = gateway._client
                log_store.clear()
                gateway.token_store.seed_for_test(KEY.removeprefix("Bearer "), name="err-friend")
                gateway._client = _BoomClient()
                try:
                    r = cli.post(
                        "/v1/chat/completions",
                        json={"model": MODEL, "stream": False, "messages": [{"role": "user", "content": "hi"}]},
                        headers={"Authorization": KEY},
                    )
                finally:
                    gateway._client = orig_client
            self.assertEqual(r.status_code, 502)
            body = r.json()
            msg = body["error"]["message"]
            self.assertEqual(body["error"]["type"], "api_error")
            self.assertEqual(body["error"]["code"], 502)
            self.assertIn("无法连接本地反代或独立上游", msg)
            self.assertIn("解决方案：", msg)
            self.assertIn("（原始信息：", msg)
            rows = log_store.query()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], 502)
            self.assertIn("解决方案：", rows[0]["error_message"])
        finally:
            gateway._token_index_cached = orig_index

    def test_list_models_upstream_exception_and_html_error_return_chinese(self):
        class _FailModelsClient:
            def __init__(self, mode: str):
                self.mode = mode

            async def request(self, method, url, headers=None, content=None, timeout=None):
                if self.mode == "exc":
                    raise gateway.httpx.ReadTimeout("upstream models timeout")
                return gateway.httpx.Response(
                    502,
                    content=b"<!DOCTYPE html><html><head><title>502 Bad gateway</title></head><body>err</body></html>",
                    headers={"content-type": "text/html; charset=utf-8"},
                )

        orig_index = gateway._token_index_cached
        gateway._token_index_cached = lambda: {}
        try:
            with TestClient(gateway.app, base_url=ADMIN_HOST) as cli:
                orig_client = gateway._client
                gateway.token_store.seed_for_test(KEY.removeprefix("Bearer "), name="models-friend")
                try:
                    gateway._client = _FailModelsClient("exc")
                    r_exc = cli.get("/v1/models", headers={"Authorization": KEY})
                    gateway._client = _FailModelsClient("html")
                    r_html = cli.get("/v1/models", headers={"Authorization": KEY})
                finally:
                    gateway._client = orig_client

            self.assertEqual(r_exc.status_code, 502)
            msg_exc = r_exc.json()["error"]["message"]
            self.assertIn("请求等待上游超时", msg_exc)
            self.assertIn("解决方案：", msg_exc)
            self.assertIn("（原始信息：", msg_exc)

            self.assertEqual(r_html.status_code, 502)
            msg_html = r_html.json()["error"]["message"]
            self.assertIn("502 Bad Gateway", msg_html)
            self.assertIn("解决方案：", msg_html)
            self.assertNotIn("<html>", msg_html)
        finally:
            gateway._token_index_cached = orig_index

    def test_admin_ui_humanizes_browser_fetch_errors(self):
        import re as _re
        import shutil as _shutil
        import subprocess as _subprocess

        html_ui = gateway.admin_ui.ADMIN_HTML
        for marker in (
            "function humanizeClientError",
            "failed to fetch",
            "无法连接网关服务",
            "解决方案：",
        ):
            self.assertIn(marker, html_ui)

        node = _shutil.which("node")
        if node:
            for label, page_html in (
                ("admin_ui", gateway.admin_ui.ADMIN_HTML),
                ("login_html", gateway.LOGIN_HTML),
                ("my_quota_html", gateway.MY_QUOTA_HTML),
                ("logs_html", gateway.LOGS_HTML),
            ):
                scripts = _re.findall(r"<script[^>]*>([\s\S]*?)</script>", page_html, _re.IGNORECASE)
                for idx, script in enumerate(scripts):
                    js_file = _tmp_path(f"{label}_{idx}.js")
                    js_file.write_text(script, encoding="utf-8")
                    proc = _subprocess.run(
                        [node, "--check", str(js_file)],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"node --check failed for {label}[{idx}]: {proc.stderr or proc.stdout}",
                    )


class TestCircuitBoundAndQuotaFlush(unittest.TestCase):
    """验证 _MODEL_CIRCUIT 过期清理与容量上限、quota_store 防抖落盘与 flush()，以及日志页切后台停轮询。"""

    def test_model_circuit_prunes_expired_and_enforces_max_capacity(self):
        orig_circuit = dict(gateway._MODEL_CIRCUIT)
        orig_max = gateway._MODEL_CIRCUIT_MAX
        try:
            self.assertEqual(orig_max, 256)
            gateway._MODEL_CIRCUIT.clear()
            now = time.time()
            gateway._MODEL_CIRCUIT["expired-cooldown"] = {
                "fails": [],
                "cooldown_until": now - 5.0,
            }
            gateway._MODEL_CIRCUIT["expired-fails"] = {
                "fails": [now - gateway._MODEL_ERR_WINDOW - 10.0],
                "cooldown_until": 0.0,
            }
            gateway._MODEL_CIRCUIT["active-cooldown"] = {
                "fails": [],
                "cooldown_until": now + 120.0,
            }
            gateway._MODEL_CIRCUIT["active-fail"] = {
                "fails": [now],
                "cooldown_until": 0.0,
            }

            gateway._record_model_error("fresh-model", 502)
            self.assertNotIn("expired-cooldown", gateway._MODEL_CIRCUIT)
            self.assertNotIn("expired-fails", gateway._MODEL_CIRCUIT)
            self.assertIn("active-cooldown", gateway._MODEL_CIRCUIT)
            self.assertIn("active-fail", gateway._MODEL_CIRCUIT)
            self.assertIn("fresh-model", gateway._MODEL_CIRCUIT)

            # 容量上限淘汰最旧槽位
            gateway._MODEL_CIRCUIT.clear()
            gateway._MODEL_CIRCUIT_MAX = 4
            for i in range(7):
                gateway._record_model_error(f"cap-model-{i}", 502)
            self.assertEqual(len(gateway._MODEL_CIRCUIT), 4)
            self.assertEqual(
                list(gateway._MODEL_CIRCUIT.keys()),
                ["cap-model-3", "cap-model-4", "cap-model-5", "cap-model-6"],
            )
        finally:
            gateway._MODEL_CIRCUIT_MAX = orig_max
            gateway._MODEL_CIRCUIT.clear()
            gateway._MODEL_CIRCUIT.update(orig_circuit)

    def test_quota_store_consume_debounced_and_flush_persists(self):
        qs = gateway.quota_store
        orig_env_quota = os.environ.get("GATEWAY_QUOTA")
        orig_env_file = os.environ.get("GATEWAY_QUOTA_FILE")
        orig_delay = qs.SAVE_DELAY
        with qs._LOCK:
            orig_data = json.loads(json.dumps(qs._DATA))
            orig_loaded = qs._LOADED
            orig_dirty = qs._DIRTY
            qs._cancel_timer_locked()

        qfile = _tmp_path("quota_debounce_flush.json")
        if qfile.exists():
            qfile.unlink()
        try:
            os.environ["GATEWAY_QUOTA"] = "1"
            os.environ["GATEWAY_QUOTA_FILE"] = str(qfile)
            qs.SAVE_DELAY = 60.0
            with qs._LOCK:
                qs._DATA.clear()
                qs._LOADED = True
                qs._DIRTY = False

            test_key = "sk-flush-persist-test-9999"
            qs.consume(test_key, "gemini-4-argon")
            qs.consume(test_key, "gemini-4-argon")

            # 防抖期间尚未写盘，但内存计数已生效且挂起 timer
            self.assertEqual(qs.check(test_key, "gemini-4-argon")[1], 2)
            self.assertIsNotNone(qs._SAVE_TIMER)
            self.assertFalse(qfile.exists())

            # flush() 立即取消 timer 并锁外快照写盘
            qs.flush()
            self.assertIsNone(qs._SAVE_TIMER)
            self.assertTrue(qfile.is_file())
            disk = json.loads(qfile.read_text(encoding="utf-8"))
            self.assertEqual(disk[qs.key_id(test_key)]["used"]["gemini-4-argon"], 2)

            # 模拟重启重新加载
            with qs._LOCK:
                qs._DATA.clear()
                qs._LOADED = False
                qs._DIRTY = False
            self.assertGreaterEqual(qs.load(), 1)
            self.assertEqual(qs.check(test_key, "gemini-4-argon")[1], 2)
        finally:
            qs.SAVE_DELAY = orig_delay
            with qs._LOCK:
                qs._cancel_timer_locked()
                qs._DATA.clear()
                qs._DATA.update(orig_data)
                qs._LOADED = orig_loaded
                qs._DIRTY = orig_dirty
            if orig_env_quota is None:
                os.environ.pop("GATEWAY_QUOTA", None)
            else:
                os.environ["GATEWAY_QUOTA"] = orig_env_quota
            if orig_env_file is None:
                os.environ.pop("GATEWAY_QUOTA_FILE", None)
            else:
                os.environ["GATEWAY_QUOTA_FILE"] = orig_env_file
            if qfile.exists():
                qfile.unlink()

    def test_logs_html_pauses_polling_when_hidden(self):
        self.assertIn("if (document.hidden) return;", gateway.LOGS_HTML)
        self.assertIn("visibilitychange", gateway.LOGS_HTML)


class TestMaxInputTokensAndModelAliases(unittest.TestCase):
    """验证最大单次输入 token 限制与自定义模型显示名（别名）全链路。"""

    def setUp(self):
        self._orig_client = gateway._client
        self._orig_models_cache = dict(gateway._MODELS_CACHE)
        self._orig_circuit = dict(gateway._MODEL_CIRCUIT)
        self._orig_env_quota = os.environ.get("GATEWAY_QUOTA")
        self._tok_file = _tmp_path("alias-intok-tokens.json")
        self._quota_file = _tmp_path("alias-intok-quotas.json")
        for f in (self._tok_file, self._quota_file):
            if f.exists():
                f.unlink()
        os.environ["GATEWAY_TOKENS_FILE"] = str(self._tok_file)
        os.environ["GATEWAY_QUOTA_FILE"] = str(self._quota_file)
        os.environ["GATEWAY_QUOTA"] = "1"
        gateway.token_store.clear()
        with gateway.quota_store._LOCK:
            gateway.quota_store._DATA.clear()
            gateway.quota_store._LOADED = True
        gateway._reset_key_limits_for_test()
        gateway._ADMIN_SESSIONS.clear()
        gateway._MODEL_CIRCUIT.clear()

    def tearDown(self):
        gateway.token_store.clear()
        gateway._reset_key_limits_for_test()
        gateway._client = self._orig_client
        gateway._MODELS_CACHE.clear()
        gateway._MODELS_CACHE.update(self._orig_models_cache)
        gateway._MODEL_CIRCUIT.clear()
        gateway._MODEL_CIRCUIT.update(self._orig_circuit)
        os.environ.pop("GATEWAY_TOKENS_FILE", None)
        os.environ.pop("GATEWAY_QUOTA_FILE", None)
        if self._orig_env_quota is None:
            os.environ.pop("GATEWAY_QUOTA", None)
        else:
            os.environ["GATEWAY_QUOTA"] = self._orig_env_quota
        for f in (self._tok_file, self._quota_file):
            if f.exists():
                f.unlink()

    def _admin_client(self) -> TestClient:
        cli = TestClient(gateway.app, base_url=ADMIN_HOST)
        gateway._ADMIN_SESSIONS["ut-alias-admin"] = time.time() + 3600
        cli.cookies.set(gateway._ADMIN_COOKIE, "ut-alias-admin", domain="admin.example.com")
        return cli

    def test_max_input_tokens_global_override_and_fast_400(self):
        adm = self._admin_client()
        # 1. 设置全局默认最大单次输入 50 tokens
        r_def = adm.post(
            "/__gateway/token-rate-defaults",
            json={"max_concurrency": 0, "rate_limit_count": 0, "rate_limit_window": 60, "max_input_tokens": 50},
        )
        self.assertEqual(r_def.status_code, 200)
        self.assertEqual(r_def.json()["max_input_tokens"], 50)

        # 2. 创建 3 个 key：继承全局 / -1 明确不限 / 单独限制为 20
        r_inh = adm.post("/api/token/", json={"name": "inh-tok"})
        r_vip = adm.post("/api/token/", json={"name": "vip-tok", "max_input_tokens": -1})
        r_cap = adm.post("/api/token/", json={"name": "cap-tok", "max_input_tokens": 20})
        self.assertEqual(r_inh.status_code, 200)
        self.assertEqual(r_vip.status_code, 200)
        self.assertEqual(r_cap.status_code, 200)

        items = {x["name"]: x for x in adm.get("/api/token/").json()["data"]["items"]}
        self.assertEqual(items["inh-tok"]["effective_limits"]["max_input_tokens"], 50)
        self.assertEqual(items["vip-tok"]["effective_limits"]["max_input_tokens"], 0)
        self.assertEqual(items["cap-tok"]["effective_limits"]["max_input_tokens"], 20)

        k_cap = "sk-" + items["cap-tok"]["key"]
        k_vip = "sk-" + items["vip-tok"]["key"]
        gateway.quota_store.set_model(k_cap, "gemini-4-neon", 10)
        gateway.quota_store.set_model(k_vip, "gemini-4-neon", 10)

        upstream_calls = []

        class _FakeClient:
            def build_request(self, method, url, **kwargs):
                return gateway.httpx.Request(method, url, **kwargs)

            async def get(self, url, **kwargs):
                return gateway.httpx.Response(200, json={"data": [{"id": "gemini-4-neon"}]})

            async def request(self, method, url, **kwargs):
                content = kwargs.get("content") or b"{}"
                body = json.loads(content.decode("utf-8"))
                upstream_calls.append(body.get("model"))
                payload = {
                    "id": "chatcmpl-intok",
                    "object": "chat.completion",
                    "model": body.get("model"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                }
                return gateway.httpx.Response(200, json=payload)

            async def send(self, req, stream=False):
                return await self.request(req.method, str(req.url), content=req.content)

        gateway._client = _FakeClient()
        pub = TestClient(gateway.app, base_url="http://api.example.com")

        # 3. cap-tok 超限请求：快速返回 400，不调用上游、不扣配额、不触发熔断
        big_text = "这是一段很长的测试上下文内容用于触发单次输入限制。" * 10
        r_over = pub.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {k_cap}"},
            json={"model": "gemini-4-neon", "messages": [{"role": "user", "content": big_text}]},
        )
        self.assertEqual(r_over.status_code, 400)
        err = r_over.json()["error"]
        self.assertEqual(err["type"], "input_token_limit_exceeded")
        self.assertIn("20", err["message"])
        self.assertEqual(upstream_calls, [])
        self.assertEqual(gateway.quota_store.check(k_cap, "gemini-4-neon")[1], 0)
        self.assertEqual(len(gateway._MODEL_CIRCUIT), 0)

        # 4. vip-tok (-1 不限) 同样大请求可正常通过
        r_vip_ok = pub.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {k_vip}"},
            json={"model": "gemini-4-neon", "messages": [{"role": "user", "content": big_text}]},
        )
        self.assertEqual(r_vip_ok.status_code, 200)
        self.assertEqual(upstream_calls, ["gemini-4-neon"])

        # 5. 自助查额度与虚拟模型「查询额度」均展示单次输入上限
        r_my = pub.post("/__gateway/my-quota", json={"key": k_cap})
        self.assertEqual(r_my.status_code, 200)
        self.assertEqual(r_my.json()["rate_limits"]["max_input_tokens"], 20)

        r_q = pub.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {k_cap}"},
            json={"model": "查询额度", "messages": [{"role": "user", "content": "查一下"}]},
        )
        self.assertEqual(r_q.status_code, 200)
        self.assertIn("单次输入上限 20 tokens", r_q.json()["choices"][0]["message"]["content"])

    def test_model_aliases_crud_models_proxy_and_stream(self):
        adm = self._admin_client()
        pub = TestClient(gateway.app, base_url="http://api.example.com")

        # 1. 校验非法别名（冲突、保留名、含修饰词缀）均返回 400
        self.assertEqual(
            adm.put("/api/model-aliases", json={"model_aliases": {"gemini-4-neon": "查询额度"}}).status_code,
            400,
        )
        self.assertEqual(
            adm.put("/api/model-aliases", json={"model_aliases": {"gemini-4-neon": "抗截断-test"}}).status_code,
            400,
        )
        self.assertEqual(
            adm.put(
                "/api/model-aliases",
                json={"model_aliases": {"gemini-4-neon": "same-name", "gemini-4-argon": "same-name"}},
            ).status_code,
            400,
        )

        # 2. 正常保存别名 + merge 更新
        r_set = adm.put(
            "/api/model-aliases",
            json={
                "model_aliases": {
                    "gemini-4-neon": "[满血]doubao-seed2.1-pro",
                    "gemini-4-argon": "[满血]doubao-seed2.1-lite",
                }
            },
        )
        self.assertEqual(r_set.status_code, 200)
        self.assertEqual(r_set.json()["model_aliases"]["gemini-4-neon"], "[满血]doubao-seed2.1-pro")

        # 3. 准备仅放行 gemini-4-neon 的白名单 Key
        tok = gateway.token_store.create(
            "alias-key",
            model_mode="whitelist",
            allowed_models=["gemini-4-neon"],
        )
        key = "sk-" + tok["key"]
        gateway.quota_store.set_model(key, "gemini-4-neon", 5)

        upstream_models = []

        class _FakeAliasClient:
            async def get(self, url, **kwargs):
                return gateway.httpx.Response(
                    200,
                    json={
                        "object": "list",
                        "data": [
                            {"id": "gemini-4-neon", "object": "model"},
                            {"id": "gemini-4-argon", "object": "model"},
                            {"id": "抗截断-gemini-4-neon", "object": "model"},
                            {"id": "流式扛截断-gemini-4-neon", "object": "model"},
                        ],
                    },
                )

            def build_request(self, method, url, **kwargs):
                return gateway.httpx.Request(method, url, **kwargs)

            async def request(self, method, url, **kwargs):
                if str(url).endswith("/v1/models") or "/v1/models" in str(url):
                    return await self.get(url, **kwargs)
                content = kwargs.get("content") or b"{}"
                body = json.loads(content.decode("utf-8"))
                upstream_models.append(body.get("model"))
                return gateway.httpx.Response(
                    200,
                    json={
                        "id": "chatcmpl-alias",
                        "object": "chat.completion",
                        "model": body.get("model"),
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                    },
                )

            def stream(self, method, url, headers=None, content=None, **kwargs):
                body = json.loads((content or b"{}").decode("utf-8"))
                upstream_models.append(body.get("model"))
                chunks = [
                    f'data: {json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": body.get("model"), "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]})}\n\n',
                    "data: [DONE]\n\n",
                ]

                class _FakeStreamResp:
                    status_code = 200
                    headers = {"content-type": "text/event-stream"}

                    async def aiter_bytes(self):
                        for c in chunks:
                            yield c.encode("utf-8")

                    async def aread(self):
                        return b"".join(c.encode("utf-8") for c in chunks)

                class _CM:
                    async def __aenter__(self):
                        return _FakeStreamResp()

                    async def __aexit__(self, exc_type, exc, tb):
                        return False

                return _CM()

            async def send(self, req, stream=False):
                return await self.request(req.method, str(req.url), content=req.content)

        async def _noop_async():
            return None

        gateway._client = _FakeAliasClient()
        gateway._MODELS_CACHE["at"] = 0.0

        # 4. /v1/models 返回重命名后的基础模型 + 缓存 + 抗截断 + 流式扛截断，且白名单仍生效（过滤 argon）
        r_models = pub.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
        self.assertEqual(r_models.status_code, 200)
        ids = [m["id"] for m in r_models.json()["data"]]
        self.assertIn("[满血]doubao-seed2.1-pro", ids)
        self.assertIn("[满血]doubao-seed2.1-pro-缓存", ids)
        self.assertIn("抗截断-[满血]doubao-seed2.1-pro", ids)
        self.assertIn("流式扛截断-[满血]doubao-seed2.1-pro", ids)
        self.assertNotIn("[满血]doubao-seed2.1-lite", ids)

        # 5. 非流式请求使用别名：上游收到真实模型，配额扣在真实模型，响应 model 回写为别名
        r_chat = pub.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "[满血]doubao-seed2.1-pro", "messages": [{"role": "user", "content": "hello"}]},
        )
        self.assertEqual(r_chat.status_code, 200)
        self.assertEqual(upstream_models[-1], "gemini-4-neon")
        self.assertEqual(r_chat.json()["model"], "[满血]doubao-seed2.1-pro")
        self.assertEqual(gateway.quota_store.check(key, "gemini-4-neon")[1], 1)

        # 6. 流式请求使用带前缀的别名：上游收到真实带前缀模型，SSE chunk model 回写为别名
        r_stream = pub.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "流式扛截断-[满血]doubao-seed2.1-pro", "stream": True, "messages": [{"role": "user", "content": "hello"}]},
        )
        self.assertEqual(r_stream.status_code, 200)
        self.assertEqual(upstream_models[-1], "流式扛截断-gemini-4-neon")
        self.assertIn('"model": "流式扛截断-[满血]doubao-seed2.1-pro"', r_stream.text)

        # 7. 白名单拦截未放行的别名模型
        r_deny = pub.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "[满血]doubao-seed2.1-lite", "messages": [{"role": "user", "content": "hello"}]},
        )
        self.assertEqual(r_deny.status_code, 403)

        # 8. 自助查额度与 UI 控件检查
        r_my = pub.post("/__gateway/my-quota", json={"key": key})
        self.assertEqual(r_my.status_code, 200)
        my_models = {x["model"]: x for x in r_my.json()["rows"]}
        self.assertEqual(my_models["gemini-4-neon"]["display_model"], "[满血]doubao-seed2.1-pro")
        admin_html = adm.get("/admin").text
        self.assertIn("set-tok-max-in-tok", admin_html)
        self.assertIn("def-key-max-in-tok", admin_html)
        self.assertIn("js-qd-alias", admin_html)
        self.assertIn("js-qm-alias", admin_html)

        # 9. 单密钥自定义模型别名覆写：Key A 独立覆写，Key B 仍走全局别名，互不干扰
        tok_b = gateway.token_store.create("alias-key-b")
        key_b = "sk-" + tok_b["key"]
        gateway.quota_store.set_model(key_b, "gemini-4-neon", 5)

        r_ka_set = adm.post(
            "/__gateway/quota/model-aliases",
            json={"key": key, "model_aliases": {"gemini-4-neon": "[小塔专属]doubao-pro"}, "merge": True},
        )
        self.assertEqual(r_ka_set.status_code, 200)
        self.assertEqual(r_ka_set.json()["effective_model_aliases"]["gemini-4-neon"], "[小塔专属]doubao-pro")

        # Key A 的 /v1/models 看到专属别名，Key B 仍看到全局别名
        ids_a = [m["id"] for m in pub.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]]
        ids_b = [m["id"] for m in pub.get("/v1/models", headers={"Authorization": f"Bearer {key_b}"}).json()["data"]]
        self.assertIn("[小塔专属]doubao-pro", ids_a)
        self.assertIn("流式扛截断-[小塔专属]doubao-pro", ids_a)
        self.assertNotIn("[满血]doubao-seed2.1-pro", ids_a)
        self.assertIn("[满血]doubao-seed2.1-pro", ids_b)
        self.assertNotIn("[小塔专属]doubao-pro", ids_b)

        # Key A 用专属别名发起请求，上游收到真实模型，响应回写专属别名
        r_ka_chat = pub.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "[小塔专属]doubao-pro", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(r_ka_chat.status_code, 200)
        self.assertEqual(upstream_models[-1], "gemini-4-neon")
        self.assertEqual(r_ka_chat.json()["model"], "[小塔专属]doubao-pro")

        # 管理台单密钥配额详情返回 alias / global_alias / effective_alias
        q_detail = adm.get(f"/__gateway/quota?key={key}").json()
        q_rows = {x["model"]: x for x in q_detail["rows"]}
        self.assertEqual(q_rows["gemini-4-neon"]["alias"], "[小塔专属]doubao-pro")
        self.assertEqual(q_rows["gemini-4-neon"]["global_alias"], "[满血]doubao-seed2.1-pro")

        # 清空单密钥别名后自动回退到全局别名
        r_ka_clr = adm.post(
            "/__gateway/quota/model-aliases",
            json={"key": key, "model_aliases": {"gemini-4-neon": ""}, "merge": True},
        )
        self.assertEqual(r_ka_clr.status_code, 200)
        self.assertEqual(r_ka_clr.json()["effective_model_aliases"]["gemini-4-neon"], "[满血]doubao-seed2.1-pro")


if __name__ == "__main__":
    unittest.main(verbosity=2)
