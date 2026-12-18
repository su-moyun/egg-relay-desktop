"""Tests for system and configuration routes."""

from __future__ import annotations

import httpx
import pytest

from aistudio_api.api.app import app


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


@pytest.mark.asyncio
async def test_health_endpoint():
    async with _client() as client:
        resp = await client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"


@pytest.mark.asyncio
async def test_auth_check_endpoint():
    async with _client() as client:
        resp = await client.get("/auth/check")
        assert resp.status_code == 200
        data = resp.json()
        assert "auth_enabled" in data


@pytest.mark.asyncio
async def test_spa_endpoints():
    import asyncio

    async with _client() as client:
        responses = await asyncio.gather(
            *[
                client.get(path, headers={"Accept": "text/html"})
                for path in ("/", "/login", "/accounts", "/settings")
            ]
        )
        for resp in responses:
            assert resp.status_code == 200
            assert "<!DOCTYPE html>" in resp.text
            assert "Accept" in resp.headers.get("Vary", "")
            assert "no-store" in resp.headers.get("Cache-Control", "")


@pytest.mark.asyncio
async def test_get_config_endpoint():
    async with _client() as client:
        resp = await client.get("/config")
        assert resp.status_code == 200
        data = resp.json()
        assert "port" in data
        assert data["signer_mode"] == "local_ipc"
        assert "signer_ready" in data
        assert "yaml_content" in data

        removed = await client.get("/config/signer-servers")
        assert removed.status_code == 404


@pytest.mark.asyncio
async def test_update_config_yaml_validation():
    async with _client() as client:
        resp = await client.put(
            "/config/yaml", json={"yaml_content": "invalid: [yaml: broken"}
        )
        assert resp.status_code == 400

        resp_non_dict = await client.put(
            "/config/yaml", json={"yaml_content": "- item1\n- item2"}
        )
        assert resp_non_dict.status_code == 400


@pytest.mark.asyncio
async def test_rotation_status_and_clear_cooldown():
    from unittest.mock import MagicMock

    from aistudio_api.api.state import runtime_state
    from aistudio_api.application.account_rotator import AccountRotator

    mock_rotator = MagicMock(spec=AccountRotator)
    mock_rotator.get_all_stats.return_value = {"acc_1": {"requests": 1}}

    runtime_state.rotator = mock_rotator
    async with _client() as client:
        resp = await client.get("/rotation")
        assert resp.status_code == 200
        data = resp.json()
        assert data["mode"] == "sticky"
        assert "accounts" in data

        resp_clear = await client.post(
            "/rotation/clear-cooldown", json={"account_id": "acc_1"}
        )
        assert resp_clear.status_code == 200
        mock_rotator.clear_cooldown.assert_called_once_with("acc_1", model=None)


@pytest.mark.asyncio
async def test_get_config_defaults_and_yaml_section_validation():
    async with _client() as client:
        resp = await client.get("/config/defaults")
        assert resp.status_code == 200
        data = resp.json()
        assert "tier_quotas" in data
        assert "paid_model_rules" in data
        assert "rotator" in data
        assert "model_defaults" in data
        assert data["tier_quotas"]["Free"]["hydrogen_models"]["daily_limit"] == 50
        assert (
            data["tier_quotas"]["Free"]["hydrogen_models"]["daily_token_limit"]
            == 10_000_000
        )

        bad_quota_resp = await client.put(
            "/config/yaml",
            json={
                "yaml_content": "tier_quotas:\n  Free:\n    flash_models:\n      daily_limit: -5\n"
            },
        )
        assert bad_quota_resp.status_code == 400


def test_rotator_scores_token_exhaustion_alongside_request_count(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from aistudio_api.application.account_rotator import AccountRotator, AccountStats
    from aistudio_api.infrastructure.account.account_store import (
        AccountMeta,
        AccountStore,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        invalidate_config_cache,
    )

    cfg = tmp_path / "quota_cfg.yaml"
    cfg.write_text(
        """
rotator:
  strategy: sticky
  stickiness_bonus: 400.0
  stickiness_threshold: 0.8
  drip_penalty: 500.0
  tier_weights:
    Free: 0.0
  cooldowns:
    rate_limited_short: 60
    rate_limited_drip: 300
    rate_limited_drip_extended: 600
tier_quotas:
  Free:
    hydrogen_models:
      match:
        contains: [hydrogen]
      daily_limit: 50
      daily_token_limit: 10000000
    default_limit: 20
"""
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg))
    invalidate_config_cache()

    store = MagicMock(spec=AccountStore)
    acc_busy_tok = AccountMeta(
        id="acc_1",
        name="BusyToken",
        email="busy@example.com",
        tier="Free",
        created_at="2026-01-01",
    )
    acc_fresh = AccountMeta(
        id="acc_2",
        name="Fresh",
        email="fresh@example.com",
        tier="Free",
        created_at="2026-01-01",
    )
    store.list_accounts.return_value = [acc_busy_tok, acc_fresh]

    rotator = AccountRotator(store)
    st1 = AccountStats(account_id="acc_1")
    # Only 5 requests, but 9M / 10M tokens (90% > stickiness_threshold 0.8)
    st1.record_success(
        model="gemini-4-hydrogen",
        usage={
            "prompt_tokens": 9_000_000,
            "completion_tokens": 0,
            "total_tokens": 9_000_000,
        },
    )
    st2 = AccountStats(account_id="acc_2")

    score1 = rotator._score_candidate(
        acc_busy_tok, st1, "gemini-4-hydrogen", current_account_id="acc_1"
    )
    score2 = rotator._score_candidate(
        acc_fresh, st2, "gemini-4-hydrogen", current_account_id="acc_1"
    )
    assert score2 < score1


@pytest.mark.asyncio
async def test_relay_info_endpoint(monkeypatch):
    monkeypatch.setenv("EGG_RELAY_URL", "https://relay.example.local/admin")
    monkeypatch.setenv("GATEWAY_PORT", "3001")
    async with _client() as client:
        resp = await client.get("/auth/relay-info")
        assert resp.status_code == 200
        data = resp.json()
        assert data["configured_url"] == "https://relay.example.local/admin"
        assert data["suggested_url"] == "https://relay.example.local/admin"
        assert data["default_port"] == 3001
        assert isinstance(data["local_online"], bool)


def test_error_code_counts_by_model_filters_cycle_and_ok(monkeypatch):
    import time

    from aistudio_api.application import request_log

    monkeypatch.setattr(request_log, "persist_enabled", lambda: False)
    with request_log._lock:
        saved_entries = list(request_log._entries)
        saved_seq = request_log._seq
        request_log._entries.clear()
        request_log._seq = 0
    try:
        current_cycle = request_log.cycle_key_for_ts()
        request_log.record(
            method="POST",
            path="/v1/chat/completions",
            model="gemini-4-neon",
            status=429,
            duration_ms=10.0,
            error="rate limit",
        )
        request_log.record(
            method="POST",
            path="/v1/chat/completions",
            model="抗截断-gemini-4-neon",
            status=502,
            duration_ms=12.0,
            error="bad gateway",
        )
        # 成功请求不应计入错误统计
        request_log.record(
            method="POST",
            path="/v1/chat/completions",
            model="gemini-4-neon",
            status=200,
            duration_ms=5.0,
            content_chars=42,
            has_output=True,
        )
        # 其他配额周期的记录不应计入当前周期
        eid_old = request_log.record(
            method="POST",
            path="/v1/chat/completions",
            model="gemini-4-neon",
            status=503,
            duration_ms=8.0,
            error="old cycle",
        )
        request_log.update(eid_old, ts=time.time() - 3 * 86400)

        counts = request_log.error_code_counts_by_model(current_cycle)
        assert counts == {
            "gemini-4-neon": {"429": 1},
            "抗截断-gemini-4-neon": {"502": 1},
        }
    finally:
        with request_log._lock:
            request_log._entries.clear()
            request_log._entries.extend(saved_entries)
            request_log._seq = saved_seq


@pytest.mark.asyncio
async def test_stats_quotas_aggregates_error_codes_across_prefixes(monkeypatch):
    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import model_filter, moon_upstream, request_log
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    monkeypatch.setattr(runtime_state, "account_service", None)
    monkeypatch.setattr(runtime_state, "rotator", None)
    monkeypatch.setattr(runtime_state, "client", None)
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(request_log, "persist_enabled", lambda: False)
    monkeypatch.setattr(model_filter, "is_allowed", lambda _m: True)
    monkeypatch.setattr(
        moon_upstream,
        "load_upstreams",
        lambda: [{"id": "u1", "prefix": "up-", "enabled": True}],
    )

    async def _fake_get_models(session=None):
        return [{"id": "gemini-4-neon"}]

    monkeypatch.setattr(model_discovery, "get_models", _fake_get_models)

    with request_log._lock:
        saved_entries = list(request_log._entries)
        saved_seq = request_log._seq
        request_log._entries.clear()
        request_log._seq = 0
    try:
        for raw_m, code in (
            ("抗截断-gemini-4-neon", 429),
            ("流式扛截断-gemini-4-neon-缓存", 429),
            ("up-gemini-4-neon", 502),
            ("up-抗截断-gemini-4-neon", 500),
        ):
            request_log.record(
                method="POST",
                path="/v1/chat/completions",
                model=raw_m,
                status=code,
                duration_ms=10.0,
                error=f"err {code}",
            )
        request_log.record(
            method="POST",
            path="/v1/chat/completions",
            model="gemini-4-neon",
            status=200,
            duration_ms=5.0,
            content_chars=16,
            has_output=True,
        )

        async with _client() as client:
            resp = await client.get("/stats/quotas")
        assert resp.status_code == 200
        rows = {row["model"]: row for row in resp.json()["models"]}
        assert "gemini-4-neon" in rows
        assert rows["gemini-4-neon"]["error_calls"] == 4
        assert rows["gemini-4-neon"]["error_codes"] == {"429": 2, "502": 1, "500": 1}
    finally:
        with request_log._lock:
            request_log._entries.clear()
            request_log._entries.extend(saved_entries)
            request_log._seq = saved_seq


@pytest.mark.asyncio
async def test_model_filter_versions_other_and_refresh_bypasses_cache(tmp_path, monkeypatch):
    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import model_filter
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(runtime_state, "client", None)
    model_filter.invalidate()
    try:
        assert "gemini-helium" in model_filter.DEFAULT_WHITELIST_MODELS
        model_filter.save({"mode": "versions", "versions": ["4", "其他"], "models": []})
        assert model_filter.is_allowed("gemini-helium") is True
        assert model_filter.is_allowed("gemini-4-hydrogen") is True
        assert model_filter.is_allowed("gemini-3.6-flash") is False

        seen_force_flags: list[bool] = []

        async def _fake_get_models(*, session=None, force_refresh: bool = False):
            seen_force_flags.append(force_refresh)
            return [{"id": "gemini-4-hydrogen"}, {"id": "gemini-helium"}]

        monkeypatch.setattr(model_discovery, "get_models", _fake_get_models)
        async with _client() as client:
            r_cached = await client.get("/model-filter")
            r_fresh = await client.get("/model-filter?refresh=1")
        assert r_cached.status_code == 200
        assert r_fresh.status_code == 200
        assert seen_force_flags == [False, True]
        groups = {g["version"]: g["models"] for g in r_fresh.json()["groups"]}
        assert "gemini-helium" in groups.get("其他", [])
    finally:
        model_filter.invalidate()


