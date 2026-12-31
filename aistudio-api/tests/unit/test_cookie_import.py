import pytest

from aistudio_api.infrastructure.account.cookie_parser import (
    build_makersuite_headers,
    filter_minimal_cookies,
    parse_cookie_string,
)


def test_parse_cookie_string_skips_host_only_cookies():
    state = parse_cookie_string("__Host-GAPS=abc; SID=sid123")
    cookies = state.get("cookies")
    assert isinstance(cookies, list)
    assert cookies == [{"name": "SID", "value": "sid123"}]


def test_filter_minimal_cookies_and_makersuite_headers():
    raw_cookies = {
        "__Host-GAPS": "abc",
        "LSID": "lsid123",
        "SID": "sid123",
        "SAPISID": "sapisid123",
        "OSID": "stale_osid",
    }
    minimal = filter_minimal_cookies(raw_cookies)
    assert minimal == {"SID": "sid123", "SAPISID": "sapisid123"}
    headers = build_makersuite_headers(minimal, auth_user="1", tier="Pro")
    assert headers["X-Goog-AuthUser"] == "1"
    assert headers["X-AIStudio-G1-Tier"] == "TIER1"
    assert "SAPISIDHASH " in headers["Authorization"]
    assert "SID=sid123" in headers["Cookie"]


def test_parse_raw_cookies_json_array_and_netscape():
    from aistudio_api.infrastructure.account.cookie_parser import parse_raw_cookies

    # 1. JSON Array 格式
    json_raw = '[{"name": "SAPISID", "value": "sapisid_val"}, {"name": "SID", "value": "sid_val"}]'
    parsed_json = parse_raw_cookies(json_raw)
    assert parsed_json["SAPISID"] == "sapisid_val"
    assert parsed_json["SID"] == "sid_val"

    # 2. Netscape 7 列 Tab 格式
    netscape_raw = ".google.com\tTRUE\t/\tTRUE\t1788678271\tSAPISID\tnetscape_sapisid\n.google.com\tTRUE\t/\tTRUE\t1788678271\tSID\tnetscape_sid"
    parsed_netscape = parse_raw_cookies(netscape_raw)
    assert parsed_netscape["SAPISID"] == "netscape_sapisid"
    assert parsed_netscape["SID"] == "netscape_sid"


@pytest.mark.asyncio
async def test_model_discovery_parse():
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    raw_mock = [
        [
            [
                "models/gemini-3.7-flash",
                None,
                "0.1",
                "Gemini 3.7 Flash",
                "Flagship flash model",
                1000000,
                8192,
                ["generateContent"],
            ],
            [
                "models/gemini-3.1-flash-image",
                None,
                "0.1",
                "Nano Banana 2",
                "Image model",
                32768,
                4096,
                ["generateContent"],
            ],
        ]
    ]
    parsed = model_discovery._parse_raw_models(raw_mock)
    assert len(parsed) == 2
    assert parsed[0]["id"] == "gemini-3.7-flash"
    assert parsed[0]["category"] == "flash"
    assert parsed[1]["id"] == "gemini-3.1-flash-image"
    assert parsed[1]["category"] == "image"


def test_parse_cookie_string_discards_transient_and_telemetry_cookies():
    raw = (
        "SID=sid_val; SAPISID=sapisid_val; __Secure-1PSID=psid_val; "
        "_ga=GA1.2.123; NID=511=nid_val; SIDCC=sidcc_val; LSID=lsid_val; "
        "__Host-1PLSID=host_lsid; __Host-GAPS=host_gaps; "
        "OSID=stale_osid; __Secure-OSID=stale_sec_osid"
    )
    state = parse_cookie_string(raw, discard_transient=True)
    raw_cookies = state.get("cookies")
    assert isinstance(raw_cookies, list)
    names = {c["name"] for c in raw_cookies if isinstance(c, dict)}
    # Core & rotation credentials must be kept
    assert "SID" in names
    assert "SAPISID" in names
    assert "__Secure-1PSID" in names
    assert "SIDCC" in names
    assert "LSID" in names
    assert "__Host-1PLSID" in names

    # Stale/transient/tracking cookies must be discarded
    assert "_ga" not in names
    assert "NID" not in names
    assert "__Host-GAPS" not in names
    assert "OSID" not in names
    assert "__Secure-OSID" not in names


@pytest.mark.asyncio
async def test_import_bundle_flow(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from aistudio_api.api import routes_accounts
    from aistudio_api.api.routes_accounts import ImportBundleRequest, import_bundle
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    monkeypatch.setattr(
        routes_accounts, "probe_account_benefit_tier", AsyncMock(return_value="Free")
    )
    monkeypatch.setattr(
        routes_accounts,
        "probe_account_email",
        AsyncMock(return_value="mock@example.com"),
    )
    store = AccountStore(accounts_dir=tmp_path / "accounts")
    svc = AccountService(store)

    bundle_content = """{
      "version": 1,
      "accounts": [
        {
          "name": "Work Profile",
          "email": "work@example.com",
          "cookies": "SID=work_sid; SAPISID=work_sapisid",
          "auth_user": "0"
        },
        {
          "name": "Personal Profile",
          "email": "personal@example.com",
          "cookies": "SID=pers_sid; SAPISID=pers_sapisid",
          "auth_user": "1"
        }
      ]
    }"""

    req = ImportBundleRequest(content=bundle_content)
    res = await import_bundle(req, account_service=svc)

    assert res.imported_count == 2
    assert len(res.accounts) == 2
    assert res.accounts[0].name == "Work Profile"
    assert res.accounts[0].email == "work@example.com"
    assert res.accounts[1].name == "Personal Profile"
    assert res.accounts[1].auth_user == "1"

    # 验证磁盘持久化有效
    persisted = svc.list_accounts()
    assert len(persisted) == 2
    assert svc.get_active_account() is not None


def test_mask_email():
    """测试邮箱地址脱敏处理。"""
    from aistudio_api.infrastructure.utils.common import mask_email

    assert mask_email("user123@gmail.com") == "u***3@gmail.com"
    assert mask_email("ab@gmail.com") == "a***@gmail.com"
    assert mask_email("a@gmail.com") == "a***@gmail.com"
    assert mask_email(None) == ""
    assert mask_email("not_an_email") == "not_an_email"


def test_update_account_email(tmp_path):
    """测试自动识别并更新账号邮箱。"""
    from aistudio_api.infrastructure.account.account_store import AccountStore

    store = AccountStore(accounts_dir=tmp_path / "accounts_test")
    acc = store.save_account(
        name="Test",
        email=None,
        storage_state={"cookies": []},
    )
    assert acc.email is None

    updated = store.update_account_email(acc.id, "real_user@gmail.com")
    assert updated is True

    reloaded = store.get_account(acc.id)
    assert reloaded is not None
    assert reloaded.email == "real_user@gmail.com"

    # 重复更新相同邮箱返回 False
    assert store.update_account_email(acc.id, "real_user@gmail.com") is False


def test_parse_benefit_tier_and_update_account_tier(tmp_path):
    """测试 GetAiStudioBenefitTier 响应解析、请求头映射及账号等级持久化。"""
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.account.cookie_parser import (
        get_tier_header_value,
        parse_benefit_tier_response,
    )

    assert parse_benefit_tier_response("[]") == "Free"
    assert parse_benefit_tier_response("[null]") == "Free"
    assert parse_benefit_tier_response("[0]") == "Free"
    assert parse_benefit_tier_response(")]}'\n[1]") == "Pro"
    assert parse_benefit_tier_response([2]) == "Ultra"
    assert parse_benefit_tier_response([3]) == "Plus"

    assert get_tier_header_value("Free") is None
    assert get_tier_header_value("Pro") == "TIER1"
    assert get_tier_header_value("Ultra") == "TIER2"
    assert get_tier_header_value("Plus") == "TIER0"
    assert get_tier_header_value("Ultra_20X") == "TIER2"
    assert get_tier_header_value("ultra_20x") == "TIER2"

    store = AccountStore(accounts_dir=tmp_path / "accounts_tier_test")
    acc = store.save_account(
        name="Tier Test",
        email="tier@gmail.com",
        storage_state={"cookies": []},
    )
    assert acc.tier == "Free"
    assert store.update_account_tier(acc.id, "Pro") is True
    reloaded = store.get_account(acc.id)
    assert reloaded is not None
    assert reloaded.tier == "Pro"
    assert store.update_account_tier(acc.id, "Pro") is False
    assert store.update_account_tier(acc.id, "Ultra_20X") is True
    reloaded_u20 = store.get_account(acc.id)
    assert reloaded_u20 is not None
    assert reloaded_u20.tier == "Ultra_20X"


def test_parse_emails_from_ogs_html_and_meta_reconciliation(tmp_path):
    """测试 Google OGS/AI Studio HTML 邮箱提取以及 meta.json 与 registry.json 自动对齐。"""
    import json

    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.account.cookie_parser import (
        parse_emails_from_ogs_html,
    )

    sample_html = (
        '{"oPEP7c":"user0@gmail.com"} '
        '<a data-au="1" data-email="user1@gmail.com"></a> '
        '<a data-email="user2@gmail.com" data-au="2"></a>'
    )
    emails = parse_emails_from_ogs_html(sample_html, "0")
    assert emails == {
        "0": "user0@gmail.com",
        "1": "user1@gmail.com",
        "2": "user2@gmail.com",
    }

    # 验证当 meta.json 被外部更新了 email 与 tier，而 registry.json 仍为旧值时，加载自动对齐
    acc_dir = tmp_path / "accounts_reconcile"
    store = AccountStore(accounts_dir=acc_dir)
    acc = store.save_account(
        name="Reconcile Test",
        email=None,
        storage_state={"cookies": []},
    )
    meta_path = acc_dir / acc.id / "meta.json"
    meta_data = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_data["email"] = "reconciled@gmail.com"
    meta_data["tier"] = "Pro"
    meta_path.write_text(json.dumps(meta_data), encoding="utf-8")

    # 模拟重新加载注册表
    store._registry = None
    reloaded = store.get_account(acc.id)
    assert reloaded is not None
    assert reloaded.email == "reconciled@gmail.com"
    assert reloaded.tier == "Pro"


@pytest.mark.asyncio
async def test_delete_cookie_group_migrates_active_account(tmp_path):
    """测试批量删除包含当前活跃账号的 Cookie 组时，正确切换活跃账号与网关会话。"""
    from unittest.mock import AsyncMock, MagicMock

    from aistudio_api.api.routes_accounts import delete_cookie_group
    from aistudio_api.api.state import RuntimeState
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    store = AccountStore(accounts_dir=tmp_path / "accounts_grp_test")
    svc = AccountService(store)

    # 创建属于 group1 的两个子账号 (u/0 和 u/1)
    acc1 = svc.save_account_from_cookies(
        name="Acc1",
        email="acc1@gmail.com",
        storage_state={"cookies": []},
        auth_user="0",
        cookie_id="group_test_123",
    )
    svc.save_account_from_cookies(
        name="Acc2",
        email="acc2@gmail.com",
        storage_state={"cookies": []},
        auth_user="1",
        cookie_id="group_test_123",
    )
    # 创建属于 group2 的备用账号
    acc3 = svc.save_account_from_cookies(
        name="Acc3",
        email="acc3@gmail.com",
        storage_state={"cookies": []},
        auth_user="0",
        cookie_id="group_test_456",
    )

    svc.set_active_account(acc1.id)
    active_before = svc.get_active_account()
    assert active_before is not None and active_before.id == acc1.id

    mock_session = MagicMock()
    mock_session.switch_auth = AsyncMock()
    mock_client = MagicMock()
    mock_client.session = mock_session

    state = RuntimeState(
        client=mock_client,
        account_service=svc,
    )

    # 删除 group_test_123 (包含当前 active 的 acc1)
    res = await delete_cookie_group(
        cookie_id="group_test_123",
        account_service=svc,
        runtime_state=state,
    )
    assert res == {"deleted": 2}

    # 活跃账号应当自动切换至剩余账号 acc3
    new_active = svc.get_active_account()
    assert new_active is not None
    assert new_active.id == acc3.id
    # 且触发了 gateway_session.switch_auth
    assert mock_session.switch_auth.called


@pytest.mark.asyncio
async def test_probe_import_activates_first_account_and_registers_in_rotator(
    monkeypatch,
):
    """Verify probe_and_import registers accounts in rotator and activates first account when registry was empty (PR #1 & Issue #7)."""
    from unittest.mock import AsyncMock, MagicMock

    from aistudio_api.api.routes_accounts import (
        ProbeAndImportRequest,
        probe_and_import,
    )
    from aistudio_api.infrastructure.account import cookie_parser
    from aistudio_api.infrastructure.account.account_store import AccountMeta

    imported = AccountMeta(
        id="acc_new",
        name="New u/0",
        email="new@gmail.com",
        created_at="2026-09-27T00:00:00+00:00",
        auth_user="0",
        cookie_id="cookie_new",
    )
    account_service = MagicMock()
    account_service.get_active_account.return_value = None
    account_service.batch_import_accounts.return_value = [imported]
    account_service.activate_account = AsyncMock(return_value=imported)

    gateway_session = MagicMock()
    rotator = MagicMock()
    runtime_state = MagicMock()
    runtime_state.client.session = gateway_session
    runtime_state.rotator = rotator

    monkeypatch.setattr(
        cookie_parser,
        "probe_google_accounts_infinite",
        AsyncMock(return_value=[{"auth_user": "0", "status_code": 200}]),
    )

    response = await probe_and_import(
        ProbeAndImportRequest(cookies="SAPISID=test-value"),
        account_service=account_service,
        runtime_state=runtime_state,
    )

    assert response.imported_count == 1
    rotator.add_account.assert_called_once_with("acc_new")
    rotator.clear_cooldown.assert_called_once_with("acc_new")
    account_service.activate_account.assert_awaited_once_with(
        "acc_new", gateway_session
    )


def test_apply_set_cookies_and_filter_host_only():
    from aistudio_api.infrastructure.account.cookie_parser import (
        apply_set_cookies,
        filter_minimal_cookies,
    )

    cookies = {
        "SID": "sid_1",
        "SAPISID": "sapisid_1",
        "LSID": "lsid_1",
        "__Host-1PLSID": "h_lsid_1",
        "__Secure-1PSIDTS": "old_ts",
    }
    # Default RPC filter excludes LSID & __Host-*
    rpc_cookies = filter_minimal_cookies(cookies, include_account_host=False)
    assert "LSID" not in rpc_cookies
    assert "__Host-1PLSID" not in rpc_cookies
    assert rpc_cookies["__Secure-1PSIDTS"] == "old_ts"

    # RotateCookies filter includes LSID & __Host-1PLSID
    rot_cookies = filter_minimal_cookies(cookies, include_account_host=True)
    assert rot_cookies["LSID"] == "lsid_1"
    assert rot_cookies["__Host-1PLSID"] == "h_lsid_1"

    set_cookie_headers = [
        "__Secure-1PSIDTS=new_ts_val; Path=/; Domain=.google.com; Secure; HttpOnly",
        "SIDCC=new_sidcc_val; Path=/; Domain=.google.com; Secure",
        "__Secure-3PSIDTS=deleted; Expires=Thu, 01-Jan-1970 00:00:01 GMT; Path=/",
        "NID=ignore_gstatic; Domain=.gstatic.com; Path=/",
        "_ga=ignore_non_whitelist; Path=/",
    ]
    updated = apply_set_cookies(cookies, set_cookie_headers)
    assert set(updated) == {"__Secure-1PSIDTS", "SIDCC"}
    assert cookies["__Secure-1PSIDTS"] == "new_ts_val"
    assert cookies["SIDCC"] == "new_sidcc_val"
    assert "_ga" not in cookies


@pytest.mark.asyncio
async def test_rotate_google_cookies_and_sibling_sync(tmp_path):
    import httpx

    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.account.cookie_parser import (
        load_cookies_from_auth_file,
        probe_aistudio_session,
        rotate_google_cookies,
    )
    from aistudio_api.infrastructure.gateway.session import (
        GatewaySession,
        SessionContext,
    )

    # 1. Missing rotation seed skips call cleanly
    res_skip = await rotate_google_cookies({"SID": "s1", "SAPISID": "sap1"})
    assert res_skip["ok"] is False
    assert res_skip.get("skipped") == "missing_seed"

    # 2. Mock RotateCookies endpoint & session probe
    def mock_handler(request: httpx.Request) -> httpx.Response:
        if "RotateCookies" in str(request.url):
            assert "LSID=lsid_shared" in request.headers.get("cookie", "")
            return httpx.Response(
                200,
                headers=[
                    (
                        "Set-Cookie",
                        "__Secure-1PSIDTS=rotated_ts_999; Path=/; Domain=.google.com; Secure; HttpOnly",
                    ),
                    (
                        "Set-Cookie",
                        "SIDCC=rotated_sidcc_888; Path=/; Domain=.google.com",
                    ),
                ],
                content=b'[null,"-1234567890"]',
            )
        if str(request.url) == "https://aistudio.google.com/":
            if "dead_sid" in request.headers.get("cookie", ""):
                return httpx.Response(
                    302,
                    headers={"Location": "https://aistudio.google.com/welcome"},
                )
            return httpx.Response(200, text="<html>AI Studio</html>")
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))
    try:
        # Test session liveness probe
        alive_ok, reason_ok = await probe_aistudio_session(
            {"SID": "live_sid", "SAPISID": "sap1"}, client=mock_client
        )
        assert alive_ok is True
        assert reason_ok == "ok"

        alive_dead, reason_dead = await probe_aistudio_session(
            {"SID": "dead_sid", "SAPISID": "sap1"}, client=mock_client
        )
        assert alive_dead is False
        assert reason_dead == "signed_out"

        # Test multi-account sibling synchronization on rotation
        store = AccountStore(accounts_dir=tmp_path / "accounts_rot_sync")
        svc = AccountService(store)

        # u/0 has LSID, u/1 shares the same SAPISID session anchor
        acc_u0 = svc.save_account_from_cookies(
            name="Account u/0",
            email="u0@gmail.com",
            storage_state={
                "cookies": [
                    {"name": "SID", "value": "shared_sid"},
                    {"name": "SAPISID", "value": "shared_sapisid"},
                    {"name": "LSID", "value": "lsid_shared"},
                    {"name": "__Secure-1PSIDTS", "value": "initial_ts"},
                ]
            },
            auth_user="0",
            cookie_id="cid_shared",
        )
        acc_u1 = svc.save_account_from_cookies(
            name="Account u/1",
            email="u1@gmail.com",
            storage_state={
                "cookies": [
                    {"name": "SID", "value": "shared_sid"},
                    {"name": "SAPISID", "value": "shared_sapisid"},
                ]
            },
            auth_user="1",
            cookie_id="cid_shared",
        )

        session = GatewaySession()
        u1_auth_path = store.get_auth_path(acc_u1.id)
        assert u1_auth_path is not None
        session.set_ready_context(
            SessionContext(
                auth_user="1",
                auth_file=str(u1_auth_path),
                cookies=load_cookies_from_auth_file(u1_auth_path),
            )
        )

        # Rotate via u/1 (which borrows LSID from sibling u/0 and updates both u/0 and u/1 + active session!)
        rot_result = await svc.rotate_account_cookies(
            acc_u1.id, session=session, client=mock_client
        )
        assert rot_result["ok"] is True
        updated_list = rot_result.get("updated")
        assert isinstance(updated_list, list) and "__Secure-1PSIDTS" in updated_list

        # Verify both u/0 and u/1 on disk received the rotated cookies
        u0_cookies = load_cookies_from_auth_file(store.get_auth_path(acc_u0.id))
        u1_cookies = load_cookies_from_auth_file(store.get_auth_path(acc_u1.id))
        assert u0_cookies["__Secure-1PSIDTS"] == "rotated_ts_999"
        assert u1_cookies["__Secure-1PSIDTS"] == "rotated_ts_999"
        assert u0_cookies["SIDCC"] == "rotated_sidcc_888"
        assert u1_cookies["SIDCC"] == "rotated_sidcc_888"

        # Verify active in-memory session context was updated immediately
        assert session.active_context is not None
        assert session.active_context.cookies["__Secure-1PSIDTS"] == "rotated_ts_999"
    finally:
        await mock_client.aclose()


def test_parse_benefit_tier_response_distinguishes_trial_tiers():
    from aistudio_api.infrastructure.account.cookie_parser import (
        get_tier_header_value,
        is_trial_tier,
        normalize_benefit_tier,
        parse_benefit_tier_response,
    )

    assert parse_benefit_tier_response("[1,null,0]") == "Pro_Trial"
    assert parse_benefit_tier_response([1, None, False]) == "Pro_Trial"
    assert parse_benefit_tier_response([1, None, 1]) == "Pro"
    assert parse_benefit_tier_response([1]) == "Pro"
    assert parse_benefit_tier_response([2, None, 0]) == "Ultra_Trial"
    assert parse_benefit_tier_response([2, None, 1]) == "Ultra"
    assert parse_benefit_tier_response([0, None, 0]) == "Free"

    assert normalize_benefit_tier("pro-t") == "Pro_Trial"
    assert normalize_benefit_tier("Pro Trial") == "Pro_Trial"
    assert is_trial_tier("Pro_Trial") is True
    assert is_trial_tier("Pro") is False
    assert get_tier_header_value("Pro_Trial") == "TIER1"


def test_model_discovery_parses_trial_blocked_and_gates_pro_trial(monkeypatch, tmp_path):
    from aistudio_api.infrastructure.gateway.model_defaults import invalidate_config_cache
    from aistudio_api.infrastructure.gateway.model_discovery import ModelDiscoveryService

    repo_cfg = (
        __import__("pathlib").Path(__file__).resolve().parents[2] / "config.yaml"
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(repo_cfg))
    invalidate_config_cache()

    svc = ModelDiscoveryService()
    neon_item = [None] * 96
    neon_item[0] = "models/gemini-4-neon"
    neon_item[3] = "Gemini Neon"
    neon_item[7] = ["generateContent"]
    neon_item[77] = 2
    neon_item[82] = [1, 3]
    neon_item[95] = 1

    pro31_item = [None] * 86
    pro31_item[0] = "models/gemini-3.1-pro-preview"
    pro31_item[3] = "Gemini 3.1 Pro Preview"
    pro31_item[7] = ["generateContent"]
    pro31_item[77] = 2
    pro31_item[82] = [1, 3]

    helium_item = [None] * 86
    helium_item[0] = "models/gemini-helium"
    helium_item[3] = "Gemini Helium"
    helium_item[7] = ["generateContent"]

    parsed = svc._parse_raw_models([[neon_item, pro31_item, helium_item]])
    svc._cached_models = parsed
    by_id = {m["id"]: m for m in parsed}
    assert by_id["gemini-4-neon"]["trialBlocked"] is True
    assert by_id["gemini-3.1-pro-preview"]["trialBlocked"] is False
    assert by_id["gemini-helium"]["trialBlocked"] is False

    assert svc.is_model_allowed_for_tier("gemini-4-neon", "Pro_Trial") is False
    assert svc.is_model_allowed_for_tier("gemini-4-neon", "Pro") is True
    assert svc.is_model_allowed_for_tier("gemini-3.1-pro-preview", "Pro_Trial") is True
    assert svc.is_model_allowed_for_tier("gemini-helium", "Free") is True
    assert svc.is_model_allowed_for_tier("gemini-helium", "Pro_Trial") is True


def test_parse_benefit_tier_sparse_jspb_and_string_preservation():
    """验证 JSPB 稀疏数组空洞修复兼容 Ultra/Pro_Trial，且不破坏字符串字面量内的连续逗号。"""
    import json

    from aistudio_api.infrastructure.account.cookie_parser import (
        _repair_jspb_sparse_arrays,
        has_minimal_login_cookies,
        parse_benefit_tier_response,
    )

    assert parse_benefit_tier_response("[2,,1]") == "Ultra"
    assert parse_benefit_tier_response(")]}'\n[2,,1]") == "Ultra"
    assert parse_benefit_tier_response("[1,,0]") == "Pro_Trial"
    assert parse_benefit_tier_response("[,null,0]") == "Free"
    assert parse_benefit_tier_response("[2,]") == "Ultra"
    assert parse_benefit_tier_response('[2,"a,,b",0]') == "Ultra_Trial"

    repaired = _repair_jspb_sparse_arrays('[2,"a,,b",,1]')
    assert json.loads(repaired) == [2, "a,,b", None, 1]
    repaired_escaped = _repair_jspb_sparse_arrays(r'[1,"x\",,y",0]')
    assert json.loads(repaired_escaped) == [1, 'x",,y', 0]

    ok_both, missing_both = has_minimal_login_cookies("SID=s1; SAPISID=sap1")
    assert ok_both is True
    assert missing_both == []

    ok_no_session, missing_session = has_minimal_login_cookies("SAPISID=sap1")
    assert ok_no_session is False
    assert missing_session == ["session"]

    ok_no_signing, missing_signing = has_minimal_login_cookies("__Secure-1PSID=p1")
    assert ok_no_signing is False
    assert missing_signing == ["signing"]


@pytest.mark.asyncio
async def test_import_cookies_rejects_missing_httponly_core_credentials(
    tmp_path, monkeypatch
):
    """import-cookies 缺少 HttpOnly 核心登录凭据时必须返回 400；探测失败时返回 tier_probed=False 与 warning。"""
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from aistudio_api.api import routes_accounts
    from aistudio_api.api.routes_accounts import ImportCookiesRequest, import_cookies
    from aistudio_api.api.state import RuntimeState
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    store = AccountStore(accounts_dir=tmp_path / "accounts_import_core")
    svc = AccountService(store)
    state = RuntimeState(account_service=svc)

    # 仅含非 HttpOnly 的普通 Cookie（缺 __Secure-1PSID/SID 会话凭据）-> 400
    with pytest.raises(HTTPException) as exc_missing_session:
        await import_cookies(
            ImportCookiesRequest(cookies="SAPISID=only_sapisid; PREF=f1"),
            account_service=svc,
            runtime_state=state,
        )
    assert exc_missing_session.value.status_code == 400
    assert "核心登录凭据" in str(exc_missing_session.value.detail)

    # 仅含会话凭据而缺 SAPISID 签名凭据 -> 400
    with pytest.raises(HTTPException) as exc_missing_signing:
        await import_cookies(
            ImportCookiesRequest(cookies="__Secure-1PSID=only_psid"),
            account_service=svc,
            runtime_state=state,
        )
    assert exc_missing_signing.value.status_code == 400

    # 完整核心凭据但上游等级探测返回 401 -> 允许导入但标记 tier_probed=False 且返回中文 warning
    monkeypatch.setattr(
        routes_accounts, "probe_account_email", AsyncMock(return_value="u@example.com")
    )
    monkeypatch.setattr(
        routes_accounts,
        "probe_account_benefit_tier_detail",
        AsyncMock(return_value=(None, "Google 鉴权失败 (HTTP 401)", 401)),
    )
    res = await import_cookies(
        ImportCookiesRequest(cookies="__Secure-1PSID=psid_ok; SAPISID=sap_ok"),
        account_service=svc,
        runtime_state=state,
    )
    assert res.tier == "Free"
    assert res.tier_probed is False
    assert res.warning is not None and "401" in res.warning


@pytest.mark.asyncio
async def test_detect_tier_errors_on_401_or_network_failure_and_upgrades_on_ultra(
    tmp_path, monkeypatch
):
    """detect-tier 在 401/网络失败时返回非 200 错误，在 [2,null,1] 时成功升级为 Ultra。"""
    import httpx
    from fastapi import HTTPException

    from aistudio_api.api.routes_accounts import detect_account_tier
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    store = AccountStore(accounts_dir=tmp_path / "accounts_detect_tier")
    svc = AccountService(store)

    # 1. 本地 Cookie 缺失核心凭据 -> 400
    acc_incomplete = svc.save_account_from_cookies(
        name="Incomplete Cookie Acc",
        email="inc@example.com",
        storage_state={"cookies": [{"name": "PREF", "value": "x"}]},
        tier="Free",
    )
    with pytest.raises(HTTPException) as exc_incomplete:
        await detect_account_tier(acc_incomplete.id, account_service=svc)
    assert exc_incomplete.value.status_code == 400
    assert "核心 Cookie" in str(exc_incomplete.value.detail)

    acc = svc.save_account_from_cookies(
        name="Real Acc",
        email="real@example.com",
        storage_state={
            "cookies": [
                {"name": "__Secure-1PSID", "value": "psid_val"},
                {"name": "SAPISID", "value": "sapisid_val"},
            ]
        },
        tier="Free",
    )

    real_async_client = httpx.AsyncClient

    def _patch_httpx_client(handler):
        class _FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                self._inner = real_async_client(transport=httpx.MockTransport(handler))

            async def __aenter__(self):
                return await self._inner.__aenter__()

            async def __aexit__(self, *args):
                return await self._inner.__aexit__(*args)

        monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    # 2. 上游返回 401 -> 抛出 HTTP 400（不再假返回 200 Free）
    _patch_httpx_client(lambda _req: httpx.Response(401, text="Unauthorized"))
    with pytest.raises(HTTPException) as exc_401:
        await detect_account_tier(acc.id, account_service=svc)
    assert exc_401.value.status_code == 400
    assert "401" in str(exc_401.value.detail)

    # 3. 上游网络失败 -> 抛出 HTTP 502（带代理排查提示）
    def _raise_network_error(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("proxy timeout", request=req)

    _patch_httpx_client(_raise_network_error)
    with pytest.raises(HTTPException) as exc_net:
        await detect_account_tier(acc.id, account_service=svc)
    assert exc_net.value.status_code == 502
    assert "代理" in str(exc_net.value.detail)

    # 4. 上游返回 [2,null,1] -> 成功升级为 Ultra 并持久化
    _patch_httpx_client(lambda _req: httpx.Response(200, text="[2,null,1]"))
    upgraded = await detect_account_tier(acc.id, account_service=svc)
    assert upgraded.tier == "Ultra"
    reloaded = svc.get_account(acc.id)
    assert reloaded is not None and reloaded.tier == "Ultra"


def test_parse_raw_cookies_prefers_google_root_domain():
    """子域同名 Cookie 不得覆盖 .google.com 根域核心凭据。"""
    from aistudio_api.infrastructure.account.cookie_parser import parse_raw_cookies

    items = [
        {"name": "SAPISID", "value": "root_sapisid", "domain": ".google.com"},
        {"name": "SAPISID", "value": "sub_sapisid", "domain": "accounts.google.com"},
        {"name": "SID", "value": "sub_sid", "domain": "ogs.google.com"},
        {"name": "SID", "value": "root_sid", "domain": ".google.com"},
        {"name": "__Secure-1PSID", "value": "root_psid", "domain": ".google.com"},
        {"name": "__Secure-1PSID", "value": "other_psid", "domain": ".googleusercontent.com"},
    ]
    parsed = parse_raw_cookies(items)
    assert parsed["SAPISID"] == "root_sapisid"
    assert parsed["SID"] == "root_sid"
    assert parsed["__Secure-1PSID"] == "root_psid"


def test_probe_google_accounts_uses_minimal_cookies_and_reports_diagnostics(monkeypatch):
    """探活仅发送最小核心鉴权 Cookie，且失败时通过 diagnostics 透出真实中文原因。"""
    import asyncio
    import httpx
    from aistudio_api.infrastructure.account.cookie_parser import (
        format_probe_failure_detail,
        probe_google_accounts_infinite,
    )

    real_async_client = httpx.AsyncClient
    captured_cookie_headers: list[str] = []

    def _patch(handler):
        class _FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                self._inner = real_async_client(transport=httpx.MockTransport(handler))

            async def __aenter__(self):
                return await self._inner.__aenter__()

            async def __aexit__(self, *args):
                return await self._inner.__aexit__(*args)

        monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    cookies = [
        {"name": "SID", "value": "sid_ok", "domain": ".google.com"},
        {"name": "SAPISID", "value": "sap_ok", "domain": ".google.com"},
        {"name": "LSID", "value": "acct_only_lsid", "domain": "accounts.google.com"},
        {"name": "GAPS", "value": "gaps_noise", "domain": "accounts.google.com"},
    ]

    # 1) 401 诊断 + 最小 Cookie 过滤
    def _handler_401(req: httpx.Request) -> httpx.Response:
        if "ListModels" in str(req.url):
            captured_cookie_headers.append(req.headers.get("cookie", ""))
            return httpx.Response(401, text="Unauthorized")
        return httpx.Response(200, text="")

    _patch(_handler_401)
    diag_401: dict[str, object] = {}
    res_401 = asyncio.run(probe_google_accounts_infinite(cookies, diagnostics=diag_401))
    assert res_401 == []
    assert captured_cookie_headers
    assert "SID=sid_ok" in captured_cookie_headers[0]
    assert "SAPISID=sap_ok" in captured_cookie_headers[0]
    assert "LSID=" not in captured_cookie_headers[0]
    assert "GAPS=" not in captured_cookie_headers[0]
    assert "HTTP 401" in format_probe_failure_detail(diag_401)

    # 2) 网络超时诊断
    def _handler_timeout(req: httpx.Request) -> httpx.Response:
        if "ListModels" in str(req.url):
            raise httpx.ConnectTimeout("timed out", request=req)
        return httpx.Response(200, text="")

    _patch(_handler_timeout)
    diag_net: dict[str, object] = {}
    res_net = asyncio.run(probe_google_accounts_infinite(cookies, diagnostics=diag_net))
    assert res_net == []
    detail_net = format_probe_failure_detail(diag_net)
    assert "ConnectTimeout" in detail_net
    assert "代理" in detail_net
