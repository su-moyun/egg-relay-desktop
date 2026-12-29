"""多账号并发自动均分、单账号手动覆写与运行时并发拦截单元测试。"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from aistudio_api.api.app import app


def _setup_pool(
    tmp_path: Path,
    monkeypatch,
    *,
    account_specs: list[tuple[str, bool]],
    rotator_overrides: dict[str, object] | None = None,
    subdir: str = "pool",
):
    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import api_service_gemini, concurrency_limiter, model_filter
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
        cfg_file.write_text(
            yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(work_dir))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(settings, "persist_rotator", False)
    invalidate_config_cache()
    model_filter.invalidate()
    concurrency_limiter.reset()

    accounts_dir = work_dir / "accounts"
    store = AccountStore(accounts_dir=accounts_dir)
    for aid, enabled in account_specs:
        store.save_account(
            name=aid,
            email=f"{aid}@example.com",
            storage_state={
                "cookies": [
                    {
                        "name": "SAPISID",
                        "value": f"sap-{aid}",
                        "domain": ".google.com",
                        "path": "/",
                    }
                ]
            },
            account_id=aid,
            tier="Free",
            auth_user="0",
        )
        if not enabled:
            store.toggle_account_enabled(aid, False)

    service = AccountService(store)
    first_enabled = next((aid for aid, en in account_specs if en), None)
    if first_enabled is not None:
        service.set_active_account(first_enabled)
    rotator = AccountRotator(account_store=store)
    session = GatewaySession()

    class _FakeClient:
        def __init__(self) -> None:
            self.session = session
            self.release_gate = asyncio.Event()
            self.calls: list[str] = []

        async def generate_content(self, *, model: str, prepared):
            self.calls.append(str(prepared.ctx.auth_file))
            await self.release_gate.wait()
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

    fake_client = _FakeClient()
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    monkeypatch.setattr(runtime_state, "client", fake_client)

    async def _fake_prepare(
        client,
        normalized,
        current_prepared=None,
        *,
        force_recreate_signer=False,
        ctx=None,
    ):
        return SimpleNamespace(ctx=ctx)

    monkeypatch.setattr(api_service_gemini, "_prepare_content_request", _fake_prepare)
    return cfg_file, store, service, rotator, fake_client


def test_account_meta_and_config_validation(tmp_path, monkeypatch):
    from aistudio_api.infrastructure.account.account_store import AccountMeta
    from aistudio_api.infrastructure.gateway.model_defaults import (
        invalidate_config_cache,
        update_configured_rotator_settings,
        validate_config_sections,
    )

    assert AccountMeta.from_dict({"id": "a1", "name": "n", "max_concurrency": 4}).max_concurrency == 4
    assert AccountMeta.from_dict({"id": "a1", "name": "n", "max_concurrency": 0}).max_concurrency == 0
    assert AccountMeta.from_dict({"id": "a1", "name": "n", "max_concurrency": "7"}).max_concurrency == 7
    assert AccountMeta.from_dict({"id": "a1", "name": "n", "max_concurrency": -1}).max_concurrency is None
    assert AccountMeta.from_dict({"id": "a1", "name": "n", "max_concurrency": True}).max_concurrency is None
    assert AccountMeta.from_dict({"id": "a1", "name": "n", "max_concurrency": "bad"}).max_concurrency is None
    assert AccountMeta.from_dict({"id": "a1", "name": "n"}).max_concurrency is None

    cfg_file = tmp_path / "new_config.yaml"
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_file))
    invalidate_config_cache()
    try:
        updated = update_configured_rotator_settings(
            global_max_concurrency=10,
            per_account_max_concurrency=4,
            auto_distribute_concurrency=True,
            config_path=cfg_file,
        )
        assert updated["global_max_concurrency"] == 10
        assert updated["per_account_max_concurrency"] == 4
        assert updated["auto_distribute_concurrency"] is True
        assert cfg_file.exists()

        parsed = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
        parsed["rotator"]["auto_distribute_concurrency"] = "yes"
        with pytest.raises(ValueError, match="布尔值"):
            validate_config_sections(parsed)
    finally:
        invalidate_config_cache()


def test_auto_distribution_manual_override_and_reset_via_api(tmp_path, monkeypatch):
    from aistudio_api.application import concurrency_limiter

    _cfg, store, _service, _rotator, _client = _setup_pool(
        tmp_path,
        monkeypatch,
        account_specs=[
            ("acc_1", True),
            ("acc_2", True),
            ("acc_3", True),
            ("acc_4", True),
            ("acc_5", False),
        ],
        rotator_overrides={
            "global_max_concurrency": 10,
            "per_account_max_concurrency": 5,
            "auto_distribute_concurrency": True,
        },
        subdir="dist_api",
    )

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # 1. global_max_concurrency=10 均分给 4 个启用账号（1 个停用不占额度）-> [3, 3, 2, 2]
            r_list = await client.get("/api/accounts")
            assert r_list.status_code == 200
            by_id = {item["id"]: item for item in r_list.json()}
            assert [
                by_id[aid]["effective_max_concurrency"]
                for aid in ("acc_1", "acc_2", "acc_3", "acc_4")
            ] == [3, 3, 2, 2]
            for aid in ("acc_1", "acc_2", "acc_3", "acc_4"):
                assert by_id[aid]["max_concurrency"] is None
                assert by_id[aid]["concurrency_source"] == "auto"
            assert by_id["acc_5"]["effective_max_concurrency"] == 0
            assert by_id["acc_5"]["concurrency_source"] == "disabled"

            r_cfg = await client.get("/config/rotator-concurrency")
            assert r_cfg.status_code == 200
            cfg_data = r_cfg.json()
            assert cfg_data["global_max_concurrency"] == 10
            assert cfg_data["auto_distribute_concurrency"] is True
            assert cfg_data["enabled_account_count"] == 4
            assert cfg_data["auto_account_count"] == 4
            assert cfg_data["manual_account_count"] == 0
            assert cfg_data["snapshot"]["auto_distribute_concurrency"] is True
            assert cfg_data["snapshot"]["account_limits"]["acc_1"]["effective"] == 3
            assert cfg_data["snapshot"]["account_limits"]["acc_5"]["source"] == "disabled"

            # 2. 给 acc_1 单独设 6 -> 其余 3 个启用账号自动重分为 [2, 1, 1]
            r_set = await client.put(
                "/api/accounts/acc_1/concurrency",
                json={"max_concurrency": 6},
            )
            assert r_set.status_code == 200
            acc1_resp = r_set.json()
            assert acc1_resp["max_concurrency"] == 6
            assert acc1_resp["effective_max_concurrency"] == 6
            assert acc1_resp["concurrency_source"] == "manual"

            # 验证 meta.json 同步持久化
            meta_file = tmp_path / "dist_api" / "accounts" / "acc_1" / "meta.json"
            assert json.loads(meta_file.read_text(encoding="utf-8"))["max_concurrency"] == 6

            r_list2 = await client.get("/api/accounts")
            assert r_list2.status_code == 200
            by_id2 = {item["id"]: item for item in r_list2.json()}
            assert by_id2["acc_1"]["effective_max_concurrency"] == 6
            assert by_id2["acc_1"]["concurrency_source"] == "manual"
            assert [
                by_id2[aid]["effective_max_concurrency"]
                for aid in ("acc_2", "acc_3", "acc_4")
            ] == [2, 1, 1]
            for aid in ("acc_2", "acc_3", "acc_4"):
                assert by_id2[aid]["concurrency_source"] == "auto"

            r_rot_conc = await client.get("/rotator/concurrency")
            assert r_rot_conc.status_code == 200
            rc_data = r_rot_conc.json()
            assert rc_data["enabled_account_count"] == 4
            assert rc_data["manual_account_count"] == 1
            assert rc_data["auto_account_count"] == 3

            # 3. 再传 null 取消单独设置 -> 恢复 [3, 3, 2, 2]
            r_clear = await client.put(
                "/api/accounts/acc_1/concurrency",
                json={"max_concurrency": None},
            )
            assert r_clear.status_code == 200
            assert r_clear.json()["max_concurrency"] is None
            assert r_clear.json()["effective_max_concurrency"] == 3
            assert r_clear.json()["concurrency_source"] == "auto"

            r_list3 = await client.get("/api/accounts")
            by_id3 = {item["id"]: item for item in r_list3.json()}
            assert [
                by_id3[aid]["effective_max_concurrency"]
                for aid in ("acc_1", "acc_2", "acc_3", "acc_4")
            ] == [3, 3, 2, 2]

            # 4. 不存在账号返回 404
            r_missing = await client.put(
                "/api/accounts/acc_missing/concurrency",
                json={"max_concurrency": 2},
            )
            assert r_missing.status_code == 404

            # store 直接校验拒绝 bool / 负数
            with pytest.raises(ValueError):
                store.update_account_concurrency("acc_1", True)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                store.update_account_concurrency("acc_1", -1)

    try:
        asyncio.run(_run())
    finally:
        concurrency_limiter.reset()


def test_update_rotator_concurrency_config_and_runtime_enforcement(tmp_path, monkeypatch):
    from aistudio_api.application import concurrency_limiter

    cfg_file, _store, _service, _rotator, fake_client = _setup_pool(
        tmp_path,
        monkeypatch,
        account_specs=[("acc_1", True), ("acc_2", True)],
        rotator_overrides={
            "strategy": "sticky",
            "global_max_concurrency": 0,
            "per_account_max_concurrency": 5,
            "auto_distribute_concurrency": True,
        },
        subdir="runtime_enforce",
    )

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # 校验参数非法（bool / 负数 / 非布尔开关）返回 400
            r_bad_neg = await client.put(
                "/config/rotator-concurrency",
                json={"global_max_concurrency": -1},
            )
            assert r_bad_neg.status_code == 400

            r_bad_bool = await client.put(
                "/config/rotator-concurrency",
                json={"per_account_max_concurrency": True},
            )
            assert r_bad_bool.status_code == 400

            r_bad_auto = await client.put(
                "/config/rotator-concurrency",
                json={"auto_distribute_concurrency": "true"},
            )
            assert r_bad_auto.status_code == 400

            # 合法更新：总并发=3，开启自动均分
            r_upd = await client.put(
                "/config/rotator-concurrency",
                json={
                    "global_max_concurrency": 3,
                    "per_account_max_concurrency": 4,
                    "auto_distribute_concurrency": True,
                },
            )
            assert r_upd.status_code == 200
            upd_data = r_upd.json()
            assert upd_data["global_max_concurrency"] == 3
            assert upd_data["per_account_max_concurrency"] == 4
            assert upd_data["auto_distribute_concurrency"] is True
            assert upd_data["snapshot"]["account_limits"]["acc_1"]["effective"] == 2
            assert upd_data["snapshot"]["account_limits"]["acc_2"]["effective"] == 1

            # 校验已持久化到 config.yaml
            persisted = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
            assert persisted["rotator"]["global_max_concurrency"] == 3
            assert persisted["rotator"]["per_account_max_concurrency"] == 4
            assert persisted["rotator"]["auto_distribute_concurrency"] is True

            # 手动把 acc_1 覆盖为 1 -> acc_2 自动分得剩余 2
            r_ov = await client.put(
                "/api/accounts/acc_1/concurrency",
                json={"max_concurrency": 1},
            )
            assert r_ov.status_code == 200
            assert r_ov.json()["effective_max_concurrency"] == 1
            assert r_ov.json()["concurrency_source"] == "manual"

            snap_before = concurrency_limiter.get_concurrency_snapshot()
            assert snap_before["account_limits"]["acc_1"]["effective"] == 1
            assert snap_before["account_limits"]["acc_2"]["effective"] == 2

            payload = {
                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            }

            # 第 1 个请求进入 acc_1 (1/1)
            t1 = asyncio.create_task(
                client.post(
                    "/v1beta/models/gemini-3.8-flash:generateContent", json=payload
                )
            )
            for _ in range(50):
                if len(fake_client.calls) >= 1:
                    break
                await asyncio.sleep(0.01)
            assert len(fake_client.calls) == 1
            assert "acc_1" in fake_client.calls[0]

            # 第 2 个请求因 acc_1 单号上限=1 已满，自动分流给 acc_2 (1/2)
            t2 = asyncio.create_task(
                client.post(
                    "/v1beta/models/gemini-3.8-flash:generateContent", json=payload
                )
            )
            for _ in range(50):
                if len(fake_client.calls) >= 2:
                    break
                await asyncio.sleep(0.01)
            assert len(fake_client.calls) == 2
            assert "acc_2" in fake_client.calls[1]

            # 第 3 个请求继续路由到 acc_2 (2/2)
            t3 = asyncio.create_task(
                client.post(
                    "/v1beta/models/gemini-3.8-flash:generateContent", json=payload
                )
            )
            for _ in range(50):
                if len(fake_client.calls) >= 3:
                    break
                await asyncio.sleep(0.01)
            assert len(fake_client.calls) == 3
            assert "acc_2" in fake_client.calls[2]

            # 第 4 个请求满池（总在途 3/3 且两号均满）-> 立即返回 429
            r4 = await client.post(
                "/v1beta/models/gemini-3.8-flash:generateContent", json=payload
            )
            assert r4.status_code == 429
            assert "Retry-After" in r4.headers

            # 实时快照验证
            r_status = await client.get("/rotator/concurrency")
            assert r_status.status_code == 200
            snap_live = r_status.json()["snapshot"]
            assert snap_live["global_inflight"] == 3
            assert snap_live["accounts"]["acc_1"]["inflight"] == 1
            assert snap_live["accounts"]["acc_2"]["inflight"] == 2

            fake_client.release_gate.set()
            r1, r2, r3 = await asyncio.gather(t1, t2, t3)
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r3.status_code == 200
            assert concurrency_limiter.get_concurrency_snapshot()["global_inflight"] == 0

            # 关闭 auto_distribute_concurrency 后：手动覆写保留，未覆写回落 per_account_max_concurrency
            r_off = await client.put(
                "/config/rotator-concurrency",
                json={"auto_distribute_concurrency": False},
            )
            assert r_off.status_code == 200
            off_data = r_off.json()
            assert off_data["auto_distribute_concurrency"] is False
            assert off_data["snapshot"]["account_limits"]["acc_1"] == {
                "effective": 1,
                "manual": 1,
                "source": "manual",
            }
            assert off_data["snapshot"]["account_limits"]["acc_2"] == {
                "effective": 4,
                "manual": None,
                "source": "default",
            }

    try:
        asyncio.run(_run())
    finally:
        concurrency_limiter.reset()


def test_disabled_account_capacity_and_rlock_reentrancy(tmp_path, monkeypatch):
    """停用账号不可被误判为不限并发，且 _LOCK 为可重入 RLock。"""
    import threading
    from types import SimpleNamespace

    from aistudio_api.api.state import runtime_state
    from aistudio_api.application import concurrency_limiter

    assert isinstance(concurrency_limiter._LOCK, type(threading.RLock()))

    disabled_acc = SimpleNamespace(id="acc_disabled", enabled=False, max_concurrency=None)
    enabled_acc = SimpleNamespace(id="acc_enabled", enabled=True, max_concurrency=None)
    limits = concurrency_limiter.RotatorRateLimits(
        per_account_max_concurrency=5,
        global_max_concurrency=10,
        auto_distribute_concurrency=True,
    )
    resolved = concurrency_limiter.resolve_account_concurrency_limits(
        [disabled_acc, enabled_acc], limits=limits
    )
    assert resolved["acc_disabled"]["source"] == "disabled"
    monkeypatch.setattr(
        runtime_state,
        "account_service",
        SimpleNamespace(list_accounts=lambda: [disabled_acc, enabled_acc]),
    )
    monkeypatch.setattr(concurrency_limiter, "get_configured_limits", lambda *a, **kw: limits)
    assert concurrency_limiter.get_effective_account_max_concurrency("acc_disabled", limits=limits) < 0
    assert concurrency_limiter.is_account_capacity_available("acc_disabled") is False
    assert concurrency_limiter.is_account_capacity_available("acc_enabled") is True
