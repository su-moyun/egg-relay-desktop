"""内置隔离浏览器管理与后台保活单元测试。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from aistudio_api.api.app import app
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.config import settings
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.browser import embedded_browser as eb
from aistudio_api.infrastructure.browser.embedded_browser import (
    DEFAULT_KEEPALIVE_INTERVAL_MINUTES,
    MAX_KEEPALIVE_INTERVAL_MINUTES,
    MIN_KEEPALIVE_INTERVAL_MINUTES,
    EmbeddedBrowserManager,
    build_browser_command,
    has_core_login_cookies,
    is_aistudio_logged_in_url,
    is_login_redirect_url,
    normalize_proxy_for_browser,
)


def test_build_browser_command_and_proxy_normalization():
    """代理规范化与 gui/remote 两种模式的命令行参数必须正确。"""
    assert normalize_proxy_for_browser("socks5h://127.0.0.1:1080") == "socks5://127.0.0.1:1080"
    assert normalize_proxy_for_browser("direct") == ""
    assert normalize_proxy_for_browser("") == ""
    assert normalize_proxy_for_browser(None) == ""

    exe = "/opt/fake/chrome"
    profile_dir = Path("/tmp/aistudio-browser-profile")
    port = 9333
    start_url = "https://aistudio.google.com/prompts/new_chat"
    proxy_url = "socks5h://127.0.0.1:1080"

    gui_cmd = build_browser_command(
        exe,
        port=port,
        profile_dir=profile_dir,
        mode="gui",
        start_url=start_url,
        proxy_url=proxy_url,
    )
    assert gui_cmd[0] == exe
    assert f"--remote-debugging-port={port}" in gui_cmd
    assert f"--user-data-dir={profile_dir}" in gui_cmd
    assert "--proxy-server=socks5://127.0.0.1:1080" in gui_cmd
    assert "--headless=new" not in gui_cmd
    assert not any(arg.startswith("--user-agent=") for arg in gui_cmd)
    assert gui_cmd[-1] == start_url

    remote_cmd = build_browser_command(
        exe,
        port=port,
        profile_dir=profile_dir,
        mode="remote",
        start_url=start_url,
        proxy_url=proxy_url,
    )
    assert remote_cmd[0] == exe
    assert f"--remote-debugging-port={port}" in remote_cmd
    assert f"--user-data-dir={profile_dir}" in remote_cmd
    assert "--proxy-server=socks5://127.0.0.1:1080" in remote_cmd
    assert "--headless=new" in remote_cmd
    ua_args = [arg for arg in remote_cmd if arg.startswith("--user-agent=")]
    assert len(ua_args) == 1
    ua = ua_args[0].split("=", 1)[1]
    assert "HeadlessChrome" not in " ".join(remote_cmd)
    assert "HeadlessChrome" not in ua
    assert "Mozilla/5.0" in ua
    assert "Chrome/" in ua
    assert remote_cmd[-1] == start_url


def test_login_redirect_and_core_cookie_detection():
    """登录跳转 URL 判定与核心登录 Cookie 检测。"""
    assert is_login_redirect_url(
        "https://accounts.google.com/ServiceLogin?continue=https://aistudio.google.com/"
    ) is True
    assert is_login_redirect_url(
        "https://accounts.google.com/signin/v2/identifier?service=wallet"
    ) is True
    assert is_login_redirect_url("https://aistudio.google.com/welcome") is True
    assert is_login_redirect_url("https://aistudio.google.com/prompts/new_chat") is False
    assert is_login_redirect_url("") is False
    assert is_login_redirect_url(None) is False

    assert is_aistudio_logged_in_url("https://aistudio.google.com/prompts/new_chat") is True
    assert is_aistudio_logged_in_url("https://aistudio.google.com/welcome") is False
    assert is_aistudio_logged_in_url("https://accounts.google.com/ServiceLogin") is False
    assert is_aistudio_logged_in_url("") is False
    assert is_aistudio_logged_in_url(None) is False

    assert has_core_login_cookies([]) is False
    assert has_core_login_cookies([{"name": "SID", "value": "1"}]) is False
    assert has_core_login_cookies([{"name": "SAPISID", "value": "1"}]) is False
    assert has_core_login_cookies(
        [{"name": "SID", "value": "1"}, {"name": "SAPISID", "value": "1"}]
    ) is True
    assert has_core_login_cookies(
        [
            {"name": "__Secure-1PSID", "value": "1"},
            {"name": "__Secure-1PAPISID", "value": "1"},
        ]
    ) is True
    assert has_core_login_cookies(
        [
            {"name": "__Secure-3PSID", "value": "1"},
            {"name": "APISID", "value": "1"},
        ]
    ) is True


def test_keepalive_config_persistence_and_clamping(tmp_path, monkeypatch):
    """保活间隔边界限制与配置持久化（重启新实例仍可读取）。"""
    monkeypatch.setattr(eb, "resolve_data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        eb, "find_browser_executable", lambda: ("/fake/chrome", "Fake Chrome")
    )

    manager = EmbeddedBrowserManager()
    initial = manager.get_status()
    assert initial["keepalive_enabled"] is True
    assert initial["keepalive_interval_minutes"] == DEFAULT_KEEPALIVE_INTERVAL_MINUTES
    assert initial["keepalive_interval_minutes"] == 90

    status_low = manager.set_keepalive_config(interval_minutes=10)
    assert status_low["keepalive_interval_minutes"] == MIN_KEEPALIVE_INTERVAL_MINUTES
    assert status_low["keepalive_interval_minutes"] == 30

    config_path = tmp_path / "embedded_browser.json"
    assert config_path.is_file()
    saved_low = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved_low["keepalive_interval_minutes"] == 30

    status_high = manager.set_keepalive_config(interval_minutes=9999)
    assert status_high["keepalive_interval_minutes"] == MAX_KEEPALIVE_INTERVAL_MINUTES
    assert status_high["keepalive_interval_minutes"] == 720

    manager.set_keepalive_config(enabled=False, interval_minutes=240)
    restarted = EmbeddedBrowserManager()
    restarted_status = restarted.get_status()
    assert restarted_status["keepalive_enabled"] is False
    assert restarted_status["keepalive_interval_minutes"] == 240

    # 手工写入越界配置时，重新加载也必须被夹紧到允许区间。
    config_path.write_text(
        json.dumps({"keepalive_enabled": True, "keepalive_interval_minutes": 1}),
        encoding="utf-8",
    )
    clamped_on_load = EmbeddedBrowserManager().get_status()
    assert clamped_on_load["keepalive_enabled"] is True
    assert clamped_on_load["keepalive_interval_minutes"] == MIN_KEEPALIVE_INTERVAL_MINUTES


def _make_keepalive_fixture(
    tmp_path,
    monkeypatch,
    name: str,
    *,
    account_ids: tuple[str, ...] = (),
    last_sync_age: float | None = None,
):
    data_dir = tmp_path / name
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(eb, "resolve_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        eb, "find_browser_executable", lambda: ("/fake/chrome", "Fake Chrome")
    )
    profile_dir = data_dir / "browser_profile" / "default"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / ".profile_ready").write_text("ready", encoding="utf-8")

    store = AccountStore(accounts_dir=data_dir / "accounts")
    service = AccountService(store)
    for account_id in account_ids:
        service.save_account_from_cookies(
            name=f"Account {account_id}",
            email=f"{account_id}@example.test",
            storage_state={"cookies": [{"name": "SID", "value": "dummy"}]},
            account_id=account_id,
            cookie_id=f"cookie_{account_id}",
        )
    rotator = AccountRotator(store)
    manager = EmbeddedBrowserManager()
    last_sync_at = 0.0 if last_sync_age is None else time.time() - last_sync_age
    manager._save_state(
        {
            "keepalive_enabled": True,
            "keepalive_interval_minutes": 30,
            "last_sync_at": last_sync_at,
            "needs_manual_login": False,
        }
    )
    refresh = AsyncMock(
        return_value={
            "imported_count": 1,
            "accounts": [],
            "message": "ok",
        }
    )
    monkeypatch.setattr(manager, "_headless_refresh_and_import", refresh)
    return manager, service, rotator, refresh


def test_keepalive_skips_during_cooldown_and_triggers_when_due(tmp_path, monkeypatch):
    """冷却跳过、到期保活、空池/失效自愈以及需人工登录保护。"""
    monkeypatch.setattr(settings, "persist_rotator", False)

    async def _run():
        client = object()

        # 1) 有账号、无冷却、距上次同步未到期 -> 跳过
        manager, service, rotator, refresh = _make_keepalive_fixture(
            tmp_path,
            monkeypatch,
            "not_due",
            account_ids=("acc_not_due",),
            last_sync_age=60,
        )
        res = await manager.run_keepalive_tick(service, rotator, client)
        assert res == {"skipped": True, "reason": "up_to_date"}
        refresh.assert_not_awaited()

        # 2) 存在冷却剩余 > 0 且上次同步超时 -> 仍跳过，且绝不误清冷却
        manager, service, rotator, refresh = _make_keepalive_fixture(
            tmp_path,
            monkeypatch,
            "cooldown",
            account_ids=("acc_cooldown",),
            last_sync_age=7200,
        )
        stats = rotator.get_account_stats("acc_cooldown")
        assert stats is not None
        stats.restricted_until = time.time() + 3600
        stats.restricted_reason = "429"
        model_stats = stats.get_model_daily("gemini-2.5-pro")
        model_stats.cooldown_until = time.time() + 3600
        restricted_before = stats.restricted_until
        cooldown_before = model_stats.cooldown_until
        assert stats.get_cooldown_remaining() > 0

        res = await manager.run_keepalive_tick(service, rotator, client)
        assert res == {"skipped": True, "reason": "up_to_date"}
        refresh.assert_not_awaited()
        assert stats.restricted_until == restricted_before
        assert stats.restricted_until > time.time()
        assert model_stats.cooldown_until == cooldown_before
        assert model_stats.cooldown_until > time.time()
        assert stats.get_cooldown_remaining() > 0

        # 3) 无冷却且上次同步超时 -> 自动触发无头续期同步
        manager, service, rotator, refresh = _make_keepalive_fixture(
            tmp_path,
            monkeypatch,
            "due",
            account_ids=("acc_due",),
            last_sync_age=7200,
        )
        res = await manager.run_keepalive_tick(service, rotator, client)
        assert res["skipped"] is False
        assert res["imported_count"] == 1
        refresh.assert_awaited_once()
        call_kwargs = refresh.await_args.kwargs
        assert call_kwargs["trigger"] == "定时保活"
        assert call_kwargs["account_service"] is service
        assert call_kwargs["rotator"] is rotator
        assert call_kwargs["client"] is client

        # 4a) 号池为空 -> 触发空池自愈重拉
        manager, service, rotator, refresh = _make_keepalive_fixture(
            tmp_path,
            monkeypatch,
            "empty_pool",
            account_ids=(),
            last_sync_age=60,
        )
        res = await manager.run_keepalive_tick(service, rotator, client)
        assert res["skipped"] is False
        refresh.assert_awaited_once()
        assert refresh.await_args.kwargs["trigger"] == "空池自愈"

        # 4b) 存在 session_expired -> 触发失效重拉
        manager, service, rotator, refresh = _make_keepalive_fixture(
            tmp_path,
            monkeypatch,
            "session_expired",
            account_ids=("acc_expired",),
            last_sync_age=60,
        )
        rotator.record_session_expired("acc_expired")
        expired_stats = rotator.get_account_stats("acc_expired")
        assert expired_stats is not None and expired_stats.session_expired is True

        res = await manager.run_keepalive_tick(service, rotator, client)
        assert res["skipped"] is False
        refresh.assert_awaited_once()
        assert refresh.await_args.kwargs["trigger"] == "失效重拉"

        # 5) needs_manual_login=True -> 跳过自动重拉
        manager, service, rotator, refresh = _make_keepalive_fixture(
            tmp_path,
            monkeypatch,
            "needs_manual_login",
            account_ids=(),
            last_sync_age=7200,
        )
        manager._save_state({"needs_manual_login": True})
        res = await manager.run_keepalive_tick(service, rotator, client)
        assert res == {"skipped": True, "reason": "needs_manual_login"}
        refresh.assert_not_awaited()

    asyncio.run(_run())


def test_embedded_browser_http_routes(tmp_path, monkeypatch):
    """内置浏览器状态、保活配置与启动参数校验的 HTTP 路由行为。"""
    monkeypatch.setattr(eb, "resolve_data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        eb, "find_browser_executable", lambda: ("/fake/chrome", "Fake Chrome")
    )
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(settings, "persist_rotator", False)

    store = AccountStore(accounts_dir=tmp_path / "accounts")
    service = AccountService(store)
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", AccountRotator(store))
    monkeypatch.setattr(runtime_state, "client", None)

    client = TestClient(app)

    status_resp = client.get("/api/accounts/embedded-browser/status")
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    expected_fields = {
        "available",
        "browser_name",
        "browser_path",
        "has_gui",
        "install_hint",
        "profile_dir",
        "profile_exists",
        "running",
        "mode",
        "phase",
        "current_url",
        "cookie_count",
        "has_login_creds",
        "needs_manual_login",
        "last_error",
        "keepalive_enabled",
        "keepalive_interval_minutes",
        "last_sync_at",
        "last_sync_ok",
        "last_sync_message",
        "imported_accounts",
    }
    assert expected_fields <= set(status_data)
    assert status_data["available"] is True
    assert status_data["browser_name"] == "Fake Chrome"
    assert status_data["browser_path"] == "/fake/chrome"
    assert status_data["profile_dir"] == str(tmp_path / "browser_profile" / "default")
    assert status_data["profile_exists"] is False
    assert status_data["running"] is False
    assert status_data["keepalive_enabled"] is True
    assert status_data["keepalive_interval_minutes"] == DEFAULT_KEEPALIVE_INTERVAL_MINUTES
    assert status_data["imported_accounts"] == []

    keepalive_resp = client.post(
        "/api/accounts/embedded-browser/keepalive",
        json={"enabled": False, "interval_minutes": 120},
    )
    assert keepalive_resp.status_code == 200
    updated = keepalive_resp.json()
    assert updated["keepalive_enabled"] is False
    assert updated["keepalive_interval_minutes"] == 120

    config_file = tmp_path / "embedded_browser.json"
    assert config_file.is_file()
    persisted = json.loads(config_file.read_text(encoding="utf-8"))
    assert persisted["keepalive_enabled"] is False
    assert persisted["keepalive_interval_minutes"] == 120

    reloaded = EmbeddedBrowserManager().get_status()
    assert reloaded["keepalive_enabled"] is False
    assert reloaded["keepalive_interval_minutes"] == 120

    bad_start_resp = client.post(
        "/api/accounts/embedded-browser/start",
        json={"mode": "bad"},
    )
    assert bad_start_resp.status_code == 400
    bad_payload = bad_start_resp.json()
    error_detail = bad_payload.get("detail")
    if not isinstance(error_detail, str):
        error_detail = str((bad_payload.get("error") or {}).get("message") or "")
    assert "mode" in error_detail


def test_dbsc_detection_and_save_account_preserves_max_concurrency(tmp_path):
    """DBSC Cookie 识别与保活重导保留单账号 max_concurrency 覆写。"""
    from aistudio_api.infrastructure.account.cookie_parser import has_dbsc_cookies

    assert has_dbsc_cookies({"SID": "1", "SAPISID": "2"}) is False
    assert has_dbsc_cookies({"SID": "1", "__Secure-1PSIDRTS": "rts1"}) is True
    assert has_dbsc_cookies({"__Secure-3PSIDRTS": "rts3"}) is True

    store = AccountStore(accounts_dir=tmp_path / "accounts_keep_conc")
    service = AccountService(store)
    acc = service.save_account_from_cookies(
        name="KeepConc",
        email="keepconc@example.test",
        storage_state={
            "cookies": [
                {"name": "SID", "value": "sid1"},
                {"name": "SAPISID", "value": "sap1"},
            ]
        },
        auth_user="0",
        cookie_id="cid_old",
    )
    assert service.update_account_concurrency(acc.id, 3) is not None

    refreshed = service.save_account_from_cookies(
        name="KeepConc",
        email="keepconc@example.test",
        storage_state={
            "cookies": [
                {"name": "SID", "value": "sid1"},
                {"name": "SAPISID", "value": "sap1"},
                {"name": "__Secure-1PSIDTS", "value": "ts_new"},
            ]
        },
        auth_user="0",
        cookie_id="cid_new",
    )
    assert refreshed.id == acc.id
    assert refreshed.max_concurrency == 3
    assert service.get_account(acc.id).max_concurrency == 3


def test_can_auto_recover_and_defer_purge_on_session_expired(tmp_path, monkeypatch):
    """开启内置浏览器保活时遇到 401 暂不删号，而是标记失效并触发后台重拉。"""
    from types import SimpleNamespace

    import pytest
    from fastapi import HTTPException

    from aistudio_api.application import api_service_gemini as gemini
    from aistudio_api.domain.errors import SessionExpiredError
    from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext

    data_dir = tmp_path / "defer_purge"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(eb, "resolve_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        eb, "find_browser_executable", lambda: ("/fake/chrome", "Fake Chrome")
    )
    monkeypatch.setattr(settings, "persist_rotator", False)

    manager = EmbeddedBrowserManager()
    assert manager.can_auto_recover() is False

    profile_dir = data_dir / "browser_profile" / "default"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / ".profile_ready").write_text("ready", encoding="utf-8")
    assert manager.can_auto_recover() is True

    manager._save_state({"needs_manual_login": True})
    assert manager.can_auto_recover() is False
    manager._save_state({"needs_manual_login": False})
    assert manager.can_auto_recover() is True

    store = AccountStore(accounts_dir=data_dir / "accounts")
    service = AccountService(store)
    acc = service.save_account_from_cookies(
        name="Recoverable",
        email="rec@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid1"}]},
        cookie_id="c_rec",
    )
    external_acc = service.save_account_from_cookies(
        name="External",
        email="ext@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid2"}]},
        cookie_id="c_ext",
    )
    manager._save_state(
        {
            "imported_accounts": [
                {"id": acc.id, "email": acc.email, "name": acc.name}
            ]
        }
    )
    assert manager.can_auto_recover(acc) is True
    assert manager.can_auto_recover(external_acc) is False
    rotator = AccountRotator(store)
    session = GatewaySession()
    client = SimpleNamespace(session=session)
    ctx = SessionContext(
        auth_file=str(service.get_account_auth_path(acc.id)),
        auth_user="0",
        cookies={"SID": "sid1"},
        cookie_id="c_rec",
    )

    triggered: list[bool] = []
    import aistudio_api.infrastructure.browser as browser_pkg

    monkeypatch.setattr(browser_pkg, "embedded_browser_manager", manager)
    monkeypatch.setattr(eb, "embedded_browser_manager", manager)
    monkeypatch.setattr(
        manager,
        "trigger_background_recovery",
        lambda **kwargs: triggered.append(True) or True,
    )
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    monkeypatch.setattr(runtime_state, "client", client)
    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_aistudio_session",
        AsyncMock(return_value=(False, "signed_out")),
    )
    monkeypatch.setattr(gemini, "MAX_RETRIES", 1)

    async def _run():
        await service.activate_account(acc.id, session)
        with pytest.raises(HTTPException) as err:
            await gemini.handle_attempt_exception(
                SessionExpiredError("expired"),
                attempt=0,
                model_path="gemini-helium",
                normalized_model="models/gemini-helium",
                request_ctx=ctx,
            )
        assert err.value.status_code == 401
        assert service.get_account(acc.id) is not None
        assert rotator.get_account_stats(acc.id).session_expired is True
        assert triggered == [True]

    asyncio.run(_run())


def test_headless_refresh_runs_in_page_refresh_and_retries_stale_probe(
    tmp_path, monkeypatch
):
    """无头保活必须执行页内 RotateCookies 刷新，并在首次探测陈旧或瞬时跳转时重试。"""
    import types

    data_dir = tmp_path / "headless_retry"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(eb, "resolve_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        eb, "find_browser_executable", lambda: ("/fake/chrome", "Fake Chrome")
    )
    profile_dir = data_dir / "browser_profile" / "default"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / ".profile_ready").write_text("ready", encoding="utf-8")

    manager = EmbeddedBrowserManager()

    class _FakeProc:
        pid = 9999

        def poll(self):
            return None

    class _FakeWS:
        async def close(self):
            pass

    fake_websockets = types.SimpleNamespace(
        connect=AsyncMock(return_value=_FakeWS())
    )
    monkeypatch.setitem(__import__("sys").modules, "websockets", fake_websockets)
    monkeypatch.setattr(manager, "_spawn_browser", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr(
        manager,
        "_wait_cdp_targets",
        AsyncMock(return_value=[{"webSocketDebuggerUrl": "ws://127.0.0.1:9/p"}]),
    )
    monkeypatch.setattr(manager, "_terminate_proc", lambda proc: None)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))

    expressions: list[str] = []
    navigates: list[str] = []
    url_seq = iter(
        [
            "https://accounts.google.com/ServiceLogin?continue=https://aistudio.google.com/",
            "https://aistudio.google.com/prompts/new_chat",
            "https://aistudio.google.com/prompts/new_chat",
        ]
    )

    async def _fake_cdp_call(ws, method, params, seq):
        if method == "Page.navigate":
            navigates.append(str((params or {}).get("url") or ""))
            return {}
        if method == "Runtime.evaluate":
            expr = str((params or {}).get("expression") or "")
            expressions.append(expr)
            if "window.location.href" in expr:
                return {"result": {"value": next(url_seq, "https://aistudio.google.com/prompts/new_chat")}}
            if "document.readyState" in expr:
                return {"result": {"value": "complete"}}
            return {"result": {"value": True}}
        if method == "Storage.getCookies":
            return {
                "cookies": [
                    {"name": "__Secure-1PSID", "value": "psid", "domain": ".google.com", "path": "/", "httpOnly": True},
                    {"name": "SAPISID", "value": "sap", "domain": ".google.com", "path": "/", "httpOnly": False},
                ]
            }
        return {}

    monkeypatch.setattr(eb.cdp_client, "_call", _fake_cdp_call)

    import_attempts = {"n": 0}

    async def _fake_import(*args, **kwargs):
        import_attempts["n"] += 1
        if import_attempts["n"] == 1:
            raise RuntimeError("HTTP 400: 未探测到有效已登录 Google 账号")
        return {"imported_count": 1, "accounts": [], "message": "ok"}

    monkeypatch.setattr(manager, "_import_cookies_snapshot", _fake_import)

    res = asyncio.run(
        manager._headless_refresh_and_import(
            account_service=types.SimpleNamespace(),
            rotator=None,
            client=None,
            trigger="定时保活",
        )
    )
    assert res["imported_count"] == 1
    assert eb.AI_STUDIO_URL in navigates
    assert any("RotateCookiesPage" in u for u in navigates)
    assert import_attempts["n"] == 2
    assert manager.get_status()["needs_manual_login"] is False


def test_headless_refresh_sends_browser_close_before_terminate(tmp_path, monkeypatch):
    """无头保活退出前必须先发 CDP Browser.close 让 Cookie/DBSC 落盘，再兜底 terminate。"""
    import types

    data_dir = tmp_path / "headless_close"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(eb, "resolve_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        eb, "find_browser_executable", lambda: ("/fake/chrome", "Fake Chrome")
    )
    profile_dir = data_dir / "browser_profile" / "default"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / ".profile_ready").write_text("ready", encoding="utf-8")

    manager = EmbeddedBrowserManager()
    events: list[str] = []

    class _FakeProc:
        pid = 9998

        def poll(self):
            return None

        def wait(self, timeout=None):
            events.append(f"wait:{timeout}")
            return 0

    class _FakeWS:
        async def close(self):
            events.append("ws_close")

    fake_websockets = types.SimpleNamespace(
        connect=AsyncMock(return_value=_FakeWS())
    )
    monkeypatch.setitem(__import__("sys").modules, "websockets", fake_websockets)
    monkeypatch.setattr(manager, "_spawn_browser", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr(
        manager,
        "_wait_cdp_targets",
        AsyncMock(return_value=[{"webSocketDebuggerUrl": "ws://127.0.0.1:9/p"}]),
    )
    monkeypatch.setattr(manager, "_terminate_proc", lambda proc: events.append("terminate"))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))

    async def _fake_cdp_call(ws, method, params, seq):
        if method == "Browser.close":
            events.append("browser_close")
            return {}
        if method == "Runtime.evaluate":
            expr = str((params or {}).get("expression") or "")
            if "window.location.href" in expr:
                return {"result": {"value": "https://aistudio.google.com/prompts/new_chat"}}
            if "document.readyState" in expr:
                return {"result": {"value": "complete"}}
            return {"result": {"value": True}}
        if method == "Storage.getCookies":
            return {
                "cookies": [
                    {"name": "__Secure-1PSID", "value": "psid", "domain": ".google.com", "path": "/", "httpOnly": True},
                    {"name": "SAPISID", "value": "sap", "domain": ".google.com", "path": "/", "httpOnly": False},
                ]
            }
        return {}

    monkeypatch.setattr(eb.cdp_client, "_call", _fake_cdp_call)
    monkeypatch.setattr(
        manager,
        "_import_cookies_snapshot",
        AsyncMock(return_value={"imported_count": 1, "accounts": [], "message": "ok"}),
    )

    asyncio.run(
        manager._headless_refresh_and_import(
            account_service=types.SimpleNamespace(),
            rotator=None,
            client=None,
            trigger="定时保活",
        )
    )
    assert "browser_close" in events
    assert events.index("browser_close") < events.index("ws_close") < events.index("terminate")
    assert any(e.startswith("wait:") for e in events)


def test_desktop_external_keepalive_skips_dbsc_rotate_and_defers_purge(tmp_path, monkeypatch):
    """桌面端 WebView2 托管 (EGG_RELAY_DESKTOP=1) 下，401 不抢跑 DBSC RotateCookies 且暂不删号。"""
    from types import SimpleNamespace

    import pytest
    from fastapi import HTTPException

    from aistudio_api.application import api_service_gemini as gemini
    from aistudio_api.domain.errors import SessionExpiredError
    from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext

    data_dir = tmp_path / "desktop_defer"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(eb, "resolve_data_dir", lambda: data_dir)
    monkeypatch.setattr(settings, "persist_rotator", False)
    monkeypatch.setenv("EGG_RELAY_DESKTOP", "1")

    manager = EmbeddedBrowserManager()
    assert manager.can_auto_recover() is False
    assert manager.get_status()["desktop_managed"] is True

    store = AccountStore(accounts_dir=data_dir / "accounts")
    service = AccountService(store)
    acc = service.save_account_from_cookies(
        name="WebViewAcc",
        email="wv@example.test",
        storage_state={
            "cookies": [
                {"name": "SID", "value": "sid1"},
                {"name": "__Secure-1PSIDRTS", "value": "rts1"},
            ]
        },
        cookie_id="c_wv",
    )
    rotator = AccountRotator(store)
    session = GatewaySession()
    client = SimpleNamespace(session=session)
    ctx = SessionContext(
        auth_file=str(service.get_account_auth_path(acc.id)),
        auth_user="0",
        cookies={"SID": "sid1", "__Secure-1PSIDRTS": "rts1"},
        cookie_id="c_wv",
    )
    rotate_calls: list[str] = []

    async def _fake_rotate(acc_id, sess, **kw):
        rotate_calls.append(acc_id)
        return {"ok": True, "cookies": {"__Secure-1PSIDTS": "new"}}

    import aistudio_api.infrastructure.browser as browser_pkg

    monkeypatch.setattr(browser_pkg, "embedded_browser_manager", manager)
    monkeypatch.setattr(eb, "embedded_browser_manager", manager)
    monkeypatch.setattr(service, "rotate_account_cookies", _fake_rotate)
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    monkeypatch.setattr(runtime_state, "client", client)
    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_aistudio_session",
        AsyncMock(return_value=(True, "ok")),
    )
    monkeypatch.setattr(gemini, "MAX_RETRIES", 1)

    async def _run():
        await service.activate_account(acc.id, session)
        with pytest.raises(HTTPException) as err:
            await gemini.handle_attempt_exception(
                SessionExpiredError("expired"),
                attempt=0,
                model_path="gemini-helium",
                normalized_model="models/gemini-helium",
                request_ctx=ctx,
            )
        assert err.value.status_code == 401
        assert rotate_calls == []
        assert service.get_account(acc.id) is not None
        assert rotator.get_account_stats(acc.id).session_expired is True

    asyncio.run(_run())


def test_headless_retry_logout_not_suppressed_and_model_cooldown_preserved(
    tmp_path, monkeypatch
):
    """二次重试检测到登出必须抛出异常不被 suppress 吞掉，且单模型 429 冷却跳过定时保活。"""
    import types
    import pytest

    data_dir = tmp_path / "retry_logout"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(eb, "resolve_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        eb, "find_browser_executable", lambda: ("/fake/chrome", "Fake Chrome")
    )
    monkeypatch.setattr(settings, "persist_rotator", False)
    profile_dir = data_dir / "browser_profile" / "default"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / ".profile_ready").write_text("ready", encoding="utf-8")

    store = AccountStore(accounts_dir=data_dir / "accounts")
    service = AccountService(store)
    acc = service.save_account_from_cookies(
        name="ModelCooldown",
        email="mc@example.test",
        storage_state={"cookies": [{"name": "SID", "value": "sid1"}]},
        cookie_id="c_mc",
    )
    rotator = AccountRotator(store)
    st = rotator.get_account_stats(acc.id)
    assert st is not None
    st.restricted_until = 0.0
    st.get_model_daily("gemini-helium").cooldown_until = time.time() + 1800

    mgr_cd = EmbeddedBrowserManager()
    mgr_cd._save_state(
        {
            "keepalive_enabled": True,
            "keepalive_interval_minutes": 30,
            "last_sync_at": time.time() - 7200,
            "needs_manual_login": False,
        }
    )
    mock_refresh = AsyncMock(return_value={"imported_count": 1})
    monkeypatch.setattr(mgr_cd, "_headless_refresh_and_import", mock_refresh)
    cd_res = asyncio.run(mgr_cd.run_keepalive_tick(service, rotator, None))
    assert cd_res == {"skipped": True, "reason": "up_to_date"}
    mock_refresh.assert_not_awaited()

    mgr_lo = EmbeddedBrowserManager()

    class _FakeProc:
        pid = 8888

        def poll(self):
            return None

    class _FakeWS:
        async def close(self):
            pass

    monkeypatch.setitem(
        __import__("sys").modules,
        "websockets",
        types.SimpleNamespace(connect=AsyncMock(return_value=_FakeWS())),
    )
    monkeypatch.setattr(mgr_lo, "_spawn_browser", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr(
        mgr_lo,
        "_wait_cdp_targets",
        AsyncMock(return_value=[{"webSocketDebuggerUrl": "ws://127.0.0.1:9/p"}]),
    )
    monkeypatch.setattr(mgr_lo, "_terminate_proc", lambda proc: None)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))

    stage = {"after_first_import": False}

    async def _fake_cdp(ws, method, params, seq):
        if method == "Runtime.evaluate":
            expr = str((params or {}).get("expression") or "")
            if "window.location.href" in expr:
                if stage["after_first_import"]:
                    return {
                        "result": {
                            "value": "https://accounts.google.com/ServiceLogin?continue=https://aistudio.google.com/"
                        }
                    }
                return {"result": {"value": "https://aistudio.google.com/prompts/new_chat"}}
            if "document.readyState" in expr:
                return {"result": {"value": "complete"}}
            return {"result": {"value": True}}
        if method == "Storage.getCookies":
            return {
                "cookies": [
                    {"name": "__Secure-1PSID", "value": "psid", "domain": ".google.com", "path": "/"},
                    {"name": "SAPISID", "value": "sap", "domain": ".google.com", "path": "/"},
                ]
            }
        return {}

    monkeypatch.setattr(eb.cdp_client, "_call", _fake_cdp)

    async def _fail_once(*args, **kwargs):
        stage["after_first_import"] = True
        raise RuntimeError("HTTP 400: 未探测到有效已登录 Google 账号")

    monkeypatch.setattr(mgr_lo, "_import_cookies_snapshot", _fail_once)

    with pytest.raises(RuntimeError, match="登录态已退出"):
        asyncio.run(
            mgr_lo._headless_refresh_and_import(
                account_service=service,
                rotator=rotator,
                client=None,
                trigger="定时保活",
            )
        )
    assert mgr_lo.get_status()["needs_manual_login"] is True


def test_shutdown_cancels_recovery_task_and_windows_version_dir_probe(
    tmp_path, monkeypatch
):
    """shutdown() 必须取消后台 _recovery_task，且 Windows 版本探测通过同级目录读取不阻塞。"""
    app_dir = tmp_path / "Edge" / "Application"
    (app_dir / "138.0.3351.83").mkdir(parents=True)
    (app_dir / "142.0.3595.53").mkdir(parents=True)
    fake_exe = app_dir / "msedge.exe"
    fake_exe.write_bytes(b"MZ")

    monkeypatch.setattr(eb.os, "name", "nt")
    eb._BROWSER_MAJOR_CACHE.pop(str(fake_exe), None)
    assert eb._detect_browser_major_version(str(fake_exe)) == "142"

    manager = EmbeddedBrowserManager()

    async def _run():
        started = asyncio.Event()
        cancelled = {"flag": False}

        async def _slow_recovery():
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled["flag"] = True
                raise

        manager._recovery_task = asyncio.create_task(_slow_recovery())
        await started.wait()
        await manager.shutdown()
        assert cancelled["flag"] is True
        assert manager._shutting_down is True
        assert manager.trigger_background_recovery(account_service=object(), rotator=None, client=None) is False

    asyncio.run(_run())
