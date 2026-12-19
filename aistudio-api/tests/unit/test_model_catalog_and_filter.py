"""模型自发现、代际/出场排序、可逆标星与一站式模型接入测试。"""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from aistudio_api.api.app import app


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def _setup_isolated_env(tmp_path: Path, monkeypatch) -> Path:
    from aistudio_api.application import model_catalog, model_filter, moon_upstream
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.gateway.model_defaults import (
        invalidate_config_cache,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    repo_default_cfg = (
        Path(__file__).resolve().parents[2] / "defaults" / "config.yaml"
    )
    cfg_file = tmp_path / "config.yaml"
    shutil.copyfile(repo_default_cfg, cfg_file)
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(moon_upstream, "load_upstreams", lambda: [])
    monkeypatch.setattr(model_discovery, "_cached_models", [])
    monkeypatch.setattr(model_discovery, "_last_fetched_at", 0.0)
    model_catalog.invalidate_catalog_caches()
    model_filter.invalidate()
    invalidate_config_cache()
    return cfg_file


def test_classify_model_version_and_release_extraction():
    from aistudio_api.application.model_catalog import (
        classify_model_version,
        extract_released_at_from_raw,
    )

    c5 = classify_model_version("gemini-5.2-pro")
    assert c5["series_key"] == "5系"
    assert c5["version"] == "5.2"
    assert c5["major"] == "5"

    c45 = classify_model_version("gemini-4.5-flash")
    assert c45["series_key"] == "4系"
    assert c45["version"] == "4.5"

    c_date1 = classify_model_version("antigravity-preview-09-2026")
    assert c_date1["series_key"] == "其他"
    assert c_date1["version"] == "其他"

    c_date2 = classify_model_version("deep-research-max-preview-04-2026")
    assert c_date2["series_key"] == "其他"
    assert c_date2["version"] == "其他"

    c_ov = classify_model_version("gemini-helium", override_series="4系")
    assert c_ov["series_key"] == "4系"
    assert c_ov["major"] == "4"

    raw_item: list[object] = [None] * 39
    meta38: list[object] = [None] * 20
    meta38[19] = ["1797609600"]
    raw_item[38] = meta38
    assert extract_released_at_from_raw(raw_item, "gemini-helium") == 1797609600
    assert extract_released_at_from_raw([], "gemini-2.5-pro-preview-tts-2025-05-19") is not None
    assert extract_released_at_from_raw([], "antigravity-preview-09-2026") is not None


@pytest.mark.asyncio
async def test_series_wildcards_and_sort_order_to_v1_models(tmp_path, monkeypatch):
    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import model_catalog, model_filter
    from aistudio_api.infrastructure.gateway.model_defaults import (
        invalidate_config_cache,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    _setup_isolated_env(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime_state, "client", None)

    fake_discovered = [
        {"id": "gemini-3.6-flash", "releasedAt": 1790000000},
        {"id": "gemini-4-hydrogen", "releasedAt": 1795000000},
        {"id": "gemini-4.5-flash", "releasedAt": 1798000000},
        {"id": "gemini-5-pro", "releasedAt": 1800000000},
    ]

    async def _fake_get_models(*, session=None, force_refresh: bool = False):
        return [dict(m) for m in fake_discovered]

    monkeypatch.setattr(model_discovery, "get_models", _fake_get_models)
    try:
        model_filter.save(
            {
                "mode": "versions",
                "versions": ["5系", "4系"],
                "models": [],
                "sort_by": "released_desc",
                "apply_order_to_v1": True,
            }
        )
        assert model_filter.is_allowed("gemini-5.1-pro") is True
        assert model_filter.is_allowed("gemini-4.5-flash") is True
        assert model_filter.is_allowed("gemini-3.6-flash") is False

        async with _client() as client:
            r_filter = await client.get("/model-filter")
            assert r_filter.status_code == 200
            payload = r_filter.json()
            meta_ids = [m["id"] for m in payload["models_meta"]]
            assert meta_ids == [
                "gemini-5-pro",
                "gemini-4.5-flash",
                "gemini-4-hydrogen",
                "gemini-3.6-flash",
            ]
            assert payload["groups"][0]["version"] == "5"
            series_keys = [sg["series_key"] for sg in payload["series_groups"]]
            assert series_keys[:2] == ["5系", "4系"]

            r_v1 = await client.get("/v1/models")
            assert r_v1.status_code == 200
            v1_ids = [item["id"] for item in r_v1.json()["data"]]
            assert v1_ids.index("gemini-5-pro") < v1_ids.index("gemini-4.5-flash")
            assert v1_ids.index("gemini-4.5-flash") < v1_ids.index("gemini-4-hydrogen")
            assert "gemini-3.6-flash" not in v1_ids
    finally:
        model_catalog.invalidate_catalog_caches()
        model_filter.invalidate()
        invalidate_config_cache()


@pytest.mark.asyncio
async def test_bidirectional_starring_and_unstarring_built_in_and_custom(
    tmp_path, monkeypatch
):
    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import model_catalog, model_filter
    from aistudio_api.infrastructure.gateway.model_defaults import (
        invalidate_config_cache,
        resolve_tier_quota_limits,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    cfg_file = _setup_isolated_env(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime_state, "client", None)

    fake_discovered = [
        {"id": "gemini-4-hydrogen", "releasedAt": 1797000000},
        {"id": "gemini-4-neon", "releasedAt": 1797100000},
        {"id": "gemini-4-carbon", "releasedAt": 1797200000},
        {"id": "gemini-5-alpha", "releasedAt": 1800000000},
        {"id": "gemini-5-beta", "releasedAt": 1800100000},
    ]

    async def _fake_get_models(*, session=None, force_refresh: bool = False):
        return [
            dict(m)
            for m in model_catalog.merge_upstream_with_custom(fake_discovered)
        ]

    monkeypatch.setattr(model_discovery, "get_models", _fake_get_models)
    try:
        assert "gemini-4-hydrogen" in model_catalog.load_starred_models()

        async with _client() as client:
            # 1. 取消内置 4h 标星：完全可逆，且不改动 config.yaml 中的 4h 配额规则
            r_unstar = await client.post(
                "/models/star",
                json={"model_id": "gemini-4-hydrogen", "starred": False},
            )
            assert r_unstar.status_code == 200
            assert "gemini-4-hydrogen" not in r_unstar.json()["starred"]
            assert resolve_tier_quota_limits("Free", "gemini-4-hydrogen", config_path=cfg_file).daily_limit == 50
            assert resolve_tier_quota_limits("Pro", "gemini-4-hydrogen", config_path=cfg_file).daily_limit == 100

            # 2. 后加入的新模型 gemini-5-alpha 接入并标星 -> 成为 5 系新模型默认参考
            r_onboard = await client.post(
                "/models/onboard",
                json={
                    "model_id": "gemini-5-alpha",
                    "series_override": "5系",
                    "released_at": 1800000000,
                    "access_tiers": ["Free", "Plus", "Pro_Trial", "Pro", "Ultra", "Ultra_20X"],
                    "quotas": {
                        "Free": {"daily_limit": 77, "daily_token_limit": 12000000},
                        "Pro": {"daily_limit": 155, "daily_token_limit": 30000000},
                    },
                    "add_to_whitelist": True,
                    "starred": True,
                },
            )
            assert r_onboard.status_code == 200
            tpl_ids = {t["id"]: t for t in r_onboard.json()["catalog"]["templates"]}
            assert tpl_ids["gemini-5-alpha"]["is_starred"] is True
            assert "Pro试用:" in tpl_ids["gemini-5-alpha"]["summary"]
            assert "Ultra:" in tpl_ids["gemini-5-alpha"]["summary"]
            assert "5X" not in tpl_ids["gemini-5-alpha"]["summary"]
            assert "20X" not in tpl_ids["gemini-5-alpha"]["summary"]

            # 自建任意命名分组（含带数字非 N系 名称）与删除联动
            assert model_catalog.classify_model_version("gemini-3.8-flash", override_series="主力")["series_key"] == "主力"
            assert model_catalog.classify_model_version("gemini-3.8-flash", override_series="3D实验")["series_key"] == "3D实验"
            assert model_catalog.classify_model_version("gemini-9-pro")["series_key"] == "9系"
            assert model_catalog.classify_model_version("gemini-12-flash")["series_key"] == "12系"
            r_grp_add = await client.post("/models/groups", json={"name": "主力"})
            assert r_grp_add.status_code == 200
            assert "主力" in r_grp_add.json()["custom_groups"]
            r_grp_del = await client.delete("/models/groups/主力")
            assert r_grp_del.status_code == 200
            assert "主力" not in r_grp_del.json()["custom_groups"]

            r_cat_beta = await client.get("/models/catalog/gemini-5-beta")
            assert r_cat_beta.status_code == 200
            assert r_cat_beta.json()["suggested_reference"] == "gemini-5-alpha"

            # 3. 也可以随时取消后加入模型的标星，并且重新标回内置 4h
            r_unstar_5 = await client.post(
                "/models/star",
                json={"model_id": "gemini-5-alpha", "starred": False},
            )
            assert r_unstar_5.status_code == 200
            assert "gemini-5-alpha" not in r_unstar_5.json()["starred"]

            r_restar_4h = await client.post(
                "/models/star",
                json={"model_id": "gemini-4-hydrogen", "starred": True},
            )
            assert r_restar_4h.status_code == 200
            assert "gemini-4-hydrogen" in r_restar_4h.json()["starred"]
    finally:
        model_catalog.invalidate_catalog_caches()
        model_filter.invalidate()
        invalidate_config_cache()


@pytest.mark.asyncio
async def test_onboard_copy_merge_override_probe_and_delete(tmp_path, monkeypatch):
    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import (
        api_service_gemini,
        model_catalog,
        model_filter,
        thinking_settings,
    )
    from aistudio_api.infrastructure.gateway.model_defaults import (
        invalidate_config_cache,
        resolve_tier_quota_limits,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    cfg_file = _setup_isolated_env(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime_state, "client", None)

    base_upstream = [
        {"id": "gemini-4-hydrogen", "releasedAt": 1797000000},
        {"id": "gemini-upstream-ultra", "releasedAt": 1799000000, "accessModes": [1, 4]},
        {"id": "gemini-brand-new", "releasedAt": 1801000000},
    ]

    async def _fake_get_models(*, session=None, force_refresh: bool = False):
        items = [dict(m) for m in model_catalog.merge_upstream_with_custom(base_upstream)]
        model_discovery._cached_models = items
        model_discovery._last_fetched_at = 9999999999.0
        return items

    monkeypatch.setattr(model_discovery, "get_models", _fake_get_models)
    monkeypatch.setattr(model_discovery, "_cached_models", [dict(x) for x in base_upstream])
    monkeypatch.setattr(model_discovery, "_last_fetched_at", 9999999999.0)
    try:
        model_filter.save({"mode": "explicit", "versions": [], "models": ["gemini-4-hydrogen"]})

        async with _client() as client:
            # 1. 手动新增自定义模型（copy 模式）+ 覆盖所有 6 层配额与思考等级
            r_add = await client.post(
                "/models/onboard",
                json={
                    "model_id": "gemini-5-pro-custom",
                    "display_name": "Gemini 5 Pro Custom",
                    "series_override": "5系",
                    "released_at": 1802000000,
                    "is_custom": True,
                    "add_to_whitelist": True,
                    "access_tiers": ["Free", "Plus", "Pro_Trial", "Pro", "Ultra", "Ultra_20X"],
                    "mode": "copy",
                    "quotas": {
                        "Free": {"daily_limit": 88, "daily_token_limit": 12000000},
                        "Plus": {"daily_limit": 99, "daily_token_limit": 15000000},
                        "Pro_Trial": {"daily_limit": 120, "daily_token_limit": 20000000},
                        "Pro": {"daily_limit": 166, "daily_token_limit": 28000000},
                        "Ultra": {"daily_limit": 250, "daily_token_limit": 40000000},
                        "Ultra_20X": {"daily_limit": 300, "daily_token_limit": None},
                    },
                    "thinking_level": "high",
                    "starred": True,
                },
            )
            assert r_add.status_code == 200
            prof = r_add.json()["profile"]
            assert prof["is_custom_only"] is True
            assert prof["major_series"] == "5系"
            assert prof["quotas"]["Free"]["daily_limit"] == 88
            assert prof["quotas"]["Free"]["daily_token_limit"] == 12000000
            assert prof["quotas"]["Ultra_20X"]["daily_token_limit"] is None
            assert prof["thinking_level"] == "high"
            assert "Free" in prof["access_tiers"]
            assert model_discovery.is_paid_model("gemini-5-pro-custom") is False
            assert model_filter.is_allowed("gemini-5-pro-custom") is True
            assert thinking_settings.load()["models"].get("gemini-5-pro-custom") == "high"

            # 2. 对原本 upstream accessModes=[1,4] (仅 Ultra) 的模型显式放开 Free 层级
            r_ov = await client.post(
                "/models/onboard",
                json={
                    "model_id": "gemini-upstream-ultra",
                    "access_tiers": ["Free", "Plus", "Pro_Trial", "Pro", "Ultra", "Ultra_20X"],
                    "add_to_whitelist": True,
                },
            )
            assert r_ov.status_code == 200
            assert model_discovery.is_model_allowed_for_tier("gemini-upstream-ultra", "Free") is True
            assert model_discovery.is_paid_model("gemini-upstream-ultra") is False

            # 3. 并入同规则组 (merge_group)：新模型 gemini-brand-new 对标 4h
            h_free = resolve_tier_quota_limits("Free", "gemini-4-hydrogen", config_path=cfg_file)
            h_pro = resolve_tier_quota_limits("Pro", "gemini-4-hydrogen", config_path=cfg_file)
            r_merge = await client.post(
                "/models/onboard",
                json={
                    "model_id": "gemini-brand-new",
                    "mode": "merge_group",
                    "reference_model": "gemini-4-hydrogen",
                    "access_tiers": ["Free", "Plus", "Pro_Trial", "Pro", "Ultra", "Ultra_20X"],
                    "quotas": {
                        "Free": {"daily_limit": h_free.daily_limit, "daily_token_limit": h_free.daily_token_limit},
                        "Pro": {"daily_limit": h_pro.daily_limit, "daily_token_limit": h_pro.daily_token_limit},
                    },
                    "add_to_whitelist": True,
                },
            )
            assert r_merge.status_code == 200
            assert r_merge.json()["profile"]["quotas"]["Free"]["rule_key"] == "hydrogen_models"

            # 4. 确认新模型 + 删除自定义模型 + 连通性探活
            r_dismiss = await client.post("/models/dismiss-new", json={"model_ids": ["gemini-brand-new"]})
            assert r_dismiss.status_code == 200

            async def _fake_gen(model_path, req, client, *, stream=False):
                assert model_path == "models/gemini-5-pro-custom"
                assert stream is False
                return SimpleNamespace(
                    candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(text="OK")]))]
                )

            monkeypatch.setattr(runtime_state, "client", SimpleNamespace(session=None))
            monkeypatch.setattr(api_service_gemini, "handle_gemini_generate_content", _fake_gen)
            r_probe = await client.post("/models/probe", json={"model_id": "gemini-5-pro-custom"})
            assert r_probe.status_code == 200
            assert r_probe.json()["ok"] is True
            assert r_probe.json()["status"] == 200
            assert r_probe.json()["preview"] == "OK"

            r_del = await client.delete("/models/custom/gemini-5-pro-custom")
            assert r_del.status_code == 200
            r_del_404 = await client.delete("/models/custom/gemini-5-pro-custom")
            assert r_del_404.status_code == 404
    finally:
        model_catalog.invalidate_catalog_caches()
        model_filter.invalidate()
        invalidate_config_cache()
