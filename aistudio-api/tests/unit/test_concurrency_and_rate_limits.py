"""反代端单号默认 5 并发/自定义并发、总并发上限与时间窗限流单元测试。"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import httpx
import pytest
import yaml

from aistudio_api.api.app import app


def _setup_two_accounts(
    tmp_path: Path,
    monkeypatch,
    *,
    rotator_overrides: dict[str, object] | None = None,
    subdir: str = "s1",
):
    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import concurrency_limiter, model_filter
    from aistudio_api.application.account_rotator import AccountRotator
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.gateway.model_defaults import invalidate_config_cache
    from aistudio_api.infrastructure.gateway.session import GatewaySession

    work_dir = tmp_path / subdir
    work_dir.mkdir(parents=True, exist_ok=True)
    repo_default_cfg = (
        Path(__file__).resolve().parents[2] / "defaults" / "config.yaml"
    )
    cfg_file = work_dir / "config.yaml"
    shutil.copyfile(repo_default_cfg, cfg_file)
    if rotator_overrides is not None:
        parsed = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
        parsed["rotator"].update(rotator_overrides)
        cfg_file.write_text(yaml.dump(parsed, allow_unicode=True), encoding="utf-8")

    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(work_dir))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(settings, "persist_rotator", False)
    invalidate_config_cache()
    model_filter.invalidate()
    concurrency_limiter.reset()

    accounts_dir = work_dir / "accounts"
    store = AccountStore(accounts_dir=accounts_dir)
    for aid, email in (("acc_1", "one@example.com"), ("acc_2", "two@example.com")):
        store.save_account(
            name=aid,
            email=email,
            storage_state={
                "cookies": [
                    {"name": "SAPISID", "value": f"sap-{aid}", "domain": ".google.com", "path": "/"}
                ]
            },
            account_id=aid,
            tier="Free",
            auth_user="0",
        )
    service = AccountService(store)
    service.set_active_account("acc_1")
    rotator = AccountRotator(account_store=store)
    session = GatewaySession()

    class _FakeClient:
        def __init__(self):
            self.session = session
            self.active_events: list[asyncio.Event] = []
            self.release_gate = asyncio.Event()
            self.stream_started = asyncio.Event()
            self.calls: list[str] = []

        async def generate_content(self, *, model: str, prepared):
            self.calls.append(str(prepared.ctx.auth_file))
            ev = asyncio.Event()
            ev.set()
            self.active_events.append(ev)
            await self.release_gate.wait()
            from types import SimpleNamespace

            return SimpleNamespace(
                text="OK",
                candidates=[
                    SimpleNamespace(
                        finish_reason=1,
                        thinking_signature="",
                        text_signature="",
                        standalone_signature="",
                    )
                ],
                function_calls=[],
                function_responses=[],
                thinking="",
                images=[],
                reasoning_images=[],
                usage={"prompt_tokens": 1, "completion_tokens": 1},
                response_id="resp-1",
            )

        async def stream_generate_content(self, *, model: str, prepared):
            self.calls.append(str(prepared.ctx.auth_file))
            self.stream_started.set()
            yield ("text", "hi ")
            await self.release_gate.wait()
            yield ("done", None)

    fake_client = _FakeClient()
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    monkeypatch.setattr(runtime_state, "client", fake_client)

    from aistudio_api.application import api_service_gemini
    from types import SimpleNamespace

    async def _fake_prepare(client, normalized, current_prepared=None, *, force_recreate_signer=False, ctx=None):
        return SimpleNamespace(ctx=ctx)

    monkeypatch.setattr(api_service_gemini, "_prepare_content_request", _fake_prepare)
    return cfg_file, service, rotator, fake_client


def test_rotator_concurrency_defaults_and_validation(tmp_path, monkeypatch):
    from aistudio_api.application import concurrency_limiter
    from aistudio_api.infrastructure.gateway.model_defaults import (
        invalidate_config_cache,
        validate_config_sections,
    )

    repo_default_cfg = (
        Path(__file__).resolve().parents[2] / "defaults" / "config.yaml"
    )
    cfg_file = tmp_path / "config.yaml"
    shutil.copyfile(repo_default_cfg, cfg_file)
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_file))
    invalidate_config_cache()
    try:
        lim = concurrency_limiter.get_configured_limits(cfg_file)
        assert lim.per_account_max_concurrency == 5
        assert lim.global_max_concurrency == 0
        assert lim.per_account_rate_limit_count == 0
        assert lim.global_rate_limit_count == 0

        parsed = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
        parsed["rotator"]["per_account_max_concurrency"] = 3
        parsed["rotator"]["global_max_concurrency"] = 10
        parsed["rotator"]["per_account_rate_limit_window"] = 30
        validate_config_sections(parsed)

        parsed["rotator"]["per_account_rate_limit_window"] = 0
        with pytest.raises(ValueError):
            validate_config_sections(parsed)
    finally:
        concurrency_limiter.reset()
        invalidate_config_cache()


@pytest.mark.asyncio
async def test_per_account_overflow_auto_routes_then_fast_429_and_global_limit(tmp_path, monkeypatch):
    from aistudio_api.application import concurrency_limiter

    _cfg, _store, _rotator, fake_client = _setup_two_accounts(
        tmp_path,
        monkeypatch,
        rotator_overrides={
            "strategy": "sticky",
            "per_account_max_concurrency": 1,
            "global_max_concurrency": 0,
        },
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            payload = {
                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            }
            # 第 1 个请求占满 acc_1 (per_account=1)
            t1 = asyncio.create_task(client.post("/v1beta/models/gemini-3.8-flash:generateContent", json=payload))
            for _ in range(50):
                if len(fake_client.calls) >= 1:
                    break
                await asyncio.sleep(0.01)
            assert len(fake_client.calls) == 1

            # 第 2 个请求发现 acc_1 满并发，自动分流给空闲的 acc_2
            t2 = asyncio.create_task(client.post("/v1beta/models/gemini-3.8-flash:generateContent", json=payload))
            for _ in range(50):
                if len(fake_client.calls) >= 2:
                    break
                await asyncio.sleep(0.01)
            assert len(fake_client.calls) == 2
            assert any("acc_1" in c for c in fake_client.calls)
            assert any("acc_2" in c for c in fake_client.calls)

            # 第 3 个请求两号均占满 -> 立刻快速返回 429
            r3 = await client.post("/v1beta/models/gemini-3.8-flash:generateContent", json=payload)
            assert r3.status_code == 429
            assert "Retry-After" in r3.headers

            # /rotation 快照实时反映当前在途并发
            r_rot = await client.get("/rotation")
            assert r_rot.status_code == 200
            snap = r_rot.json()["concurrency"]
            assert snap["global_inflight"] == 2
            assert snap["accounts"]["acc_1"]["inflight"] == 1
            assert snap["accounts"]["acc_2"]["inflight"] == 1

            fake_client.release_gate.set()
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert concurrency_limiter.get_concurrency_snapshot()["global_inflight"] == 0
    finally:
        concurrency_limiter.reset()


@pytest.mark.asyncio
async def test_global_concurrency_and_streaming_release_and_window_rate_limit(tmp_path, monkeypatch):
    from aistudio_api.application import concurrency_limiter

    # 1. 全局总并发 = 1（即使 per_account=5），且流式占槽结束后释放
    _setup_two_accounts(
        tmp_path,
        monkeypatch,
        rotator_overrides={
            "strategy": "sticky",
            "per_account_max_concurrency": 5,
            "global_max_concurrency": 1,
        },
    )
    from aistudio_api.api.state import runtime_state

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            payload = {"contents": [{"role": "user", "parts": [{"text": "stream"}]}]}

            t_stream = asyncio.create_task(
                client.post("/v1beta/models/gemini-3.8-flash:streamGenerateContent", json=payload)
            )
            await asyncio.wait_for(runtime_state.client.stream_started.wait(), timeout=2.0)
            # 此时第 2 个并发应被总并发=1 快速拦成 429
            r_block = await client.post("/v1beta/models/gemini-3.8-flash:generateContent", json=payload)
            assert r_block.status_code == 429
            assert "Retry-After" in r_block.headers
            runtime_state.client.release_gate.set()
            sresp = await t_stream
            assert sresp.status_code == 200
            # 流式退出后，槽位已自动释放，紧接着可正常 200
            r_after = await client.post("/v1beta/models/gemini-3.8-flash:generateContent", json=payload)
            assert r_after.status_code == 200

        # 2. 时间窗限流：单号 60s 内限 1 次 + 2 个号 -> 最多 2 次，第 3 次快返 429
        _setup_two_accounts(
            tmp_path,
            monkeypatch,
            subdir="s2",
            rotator_overrides={
                "strategy": "sticky",
                "per_account_max_concurrency": 5,
                "global_max_concurrency": 0,
                "per_account_rate_limit_count": 1,
                "per_account_rate_limit_window": 60,
                "global_rate_limit_count": 0,
            },
        )
        runtime_state.client.release_gate.set()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            payload = {"contents": [{"role": "user", "parts": [{"text": "rpm"}]}]}
            r_a = await client.post("/v1beta/models/gemini-3.8-flash:generateContent", json=payload)
            r_b = await client.post("/v1beta/models/gemini-3.8-flash:generateContent", json=payload)
            r_c = await client.post("/v1beta/models/gemini-3.8-flash:generateContent", json=payload)
            assert r_a.status_code == 200
            assert r_b.status_code == 200
            assert r_c.status_code == 429
            assert "Retry-After" in r_c.headers
    finally:
        concurrency_limiter.reset()
