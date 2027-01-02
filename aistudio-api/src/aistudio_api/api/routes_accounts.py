"""账号管理路由。"""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path as FastApiPath, Response
from pydantic import BaseModel, Field, field_validator

from aistudio_api.api.dependencies import (
    get_account_service,
    get_runtime_state,
)
from aistudio_api.infrastructure.account.account_store import AccountMeta
from aistudio_api.infrastructure.account.cookie_parser import (
    has_minimal_login_cookies,
    load_cookies_from_auth_file,
    parse_cookie_string,
    probe_account_benefit_tier,
    probe_account_benefit_tier_detail,
    probe_account_email,
)
from aistudio_api.infrastructure.utils.common import mask_email

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState
    from aistudio_api.application.account_service import AccountService
from aistudio_api.infrastructure.utils.logger import get_logger

log = get_logger("accounts")

_ORIG_PROBE_ACCOUNT_BENEFIT_TIER = probe_account_benefit_tier


async def _probe_benefit_tier_with_detail(
    cookie_dict: dict[str, str], auth_user: str = "0"
) -> tuple[str | None, str, int | None]:
    """探测订阅等级并返回 (tier_or_None, error_reason, http_status)，兼容测试 monkeypatch。"""
    if probe_account_benefit_tier is not _ORIG_PROBE_ACCOUNT_BENEFIT_TIER:
        try:
            try:
                probed = await probe_account_benefit_tier(
                    cookie_dict, auth_user=auth_user, default=None
                )
            except TypeError:
                probed = await probe_account_benefit_tier(
                    cookie_dict, auth_user=auth_user
                )
        except Exception as e:
            return None, f"探测订阅等级异常: {e}", None
        if probed is None:
            return None, "订阅等级探测失败，上游未返回有效等级", None
        return probed, "", 200
    return await probe_account_benefit_tier_detail(
        cookie_dict, auth_user=auth_user
    )

router = APIRouter(prefix="/accounts")


class AccountResponse(BaseModel):
    id: str
    name: str
    email: str | None
    created_at: str
    last_used: str | None
    auth_user: str = "0"
    cookie_id: str | None = None
    tier: str = "Free"
    enabled: bool = True
    group: str = "default"
    notes: str = ""
    max_concurrency: int | None = None
    effective_max_concurrency: int = 5
    concurrency_source: str = "default"
    route_scope: str = "both"
    model_route_scopes: dict[str, str] = Field(default_factory=dict)


def _resolve_eff_map(account_service: AccountService) -> dict[str, dict[str, Any]]:
    from aistudio_api.application.concurrency_limiter import (
        resolve_account_concurrency_limits,
    )

    return resolve_account_concurrency_limits(account_service.list_accounts())


def to_account_response(
    account: AccountMeta,
    *,
    eff_info: dict[str, Any] | None = None,
) -> AccountResponse:
    cid = getattr(account, "cookie_id", None) or (
        f"cookie_{account.created_at[:16]}"
        if getattr(account, "created_at", None)
        else f"cookie_{account.id}"
    )
    info = eff_info
    if info is None:
        from aistudio_api.application.concurrency_limiter import (
            get_configured_limits,
            resolve_account_concurrency_limits,
        )

        lim = get_configured_limits()
        resolved = resolve_account_concurrency_limits(limits=lim)
        info = resolved.get(account.id)
        if info is None:
            info = resolve_account_concurrency_limits([account], limits=lim).get(
                account.id
            )

    raw_mc = getattr(account, "max_concurrency", None)
    manual_mc: int | None = (
        max(0, int(raw_mc))
        if raw_mc is not None and not isinstance(raw_mc, bool)
        else None
    )
    effective_mc = (
        max(0, int(info["effective"]))
        if isinstance(info, dict) and "effective" in info
        else (manual_mc if manual_mc is not None else 5)
    )
    source = (
        str(info["source"])
        if isinstance(info, dict) and "source" in info
        else (
            "disabled"
            if not getattr(account, "enabled", True)
            else ("manual" if manual_mc is not None else "default")
        )
    )
    return AccountResponse(
        id=account.id,
        name=account.name,
        email=account.email,
        created_at=account.created_at or "",
        last_used=account.last_used,
        auth_user=getattr(account, "auth_user", "0") or "0",
        cookie_id=cid,
        tier=getattr(account, "tier", "Free") or "Free",
        enabled=getattr(account, "enabled", True),
        group=getattr(account, "group", "default") or "default",
        notes=getattr(account, "notes", "") or "",
        max_concurrency=manual_mc,
        effective_max_concurrency=effective_mc,
        concurrency_source=source,
        route_scope=getattr(account, "route_scope", "both") or "both",
        model_route_scopes=dict(getattr(account, "model_route_scopes", None) or {}),
    )


class UpdateAccountRequest(BaseModel):
    name: str


class UpdateGroupRequest(BaseModel):
    group: str


class UpdateNotesRequest(BaseModel):
    notes: str


class UpdateAccountConcurrencyRequest(BaseModel):
    max_concurrency: int | None = Field(default=None, ge=0)

    @field_validator("max_concurrency", mode="before")
    @classmethod
    def _reject_bool(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("max_concurrency 不能为布尔值")
        return v


class UpdateAccountRouteScopeRequest(BaseModel):
    route_scope: str = "both"


class UpdateAccountModelRouteScopeRequest(BaseModel):
    model: str
    route_scope: str | None = None


class ToggleAccountRequest(BaseModel):
    enabled: bool | None = None


class PresetResponse(BaseModel):
    id: str
    name: str
    description: str = ""
    action: str = "snapshot"
    account_ids: list[str] = []
    target_tiers: list[str] = []
    target_groups: list[str] = []
    is_system: bool = False
    created_at: str = ""
    updated_at: str = ""


class CreatePresetRequest(BaseModel):
    name: str
    description: str = ""
    action: str = "snapshot"
    account_ids: list[str] = []
    target_tiers: list[str] = []
    target_groups: list[str] = []


class SnapshotPresetRequest(BaseModel):
    name: str
    description: str = ""


class ApplyPresetResponse(BaseModel):
    ok: bool = True
    preset_id: str
    preset_name: str
    enabled_count: int
    disabled_count: int
    enabled_account_ids: list[str]
    disabled_account_ids: list[str]


class ImportCookiesRequest(BaseModel):
    cookies: str
    name: str | None = None
    email: str | None = None
    account_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_\-\.@]+$")
    auth_user: str = "0"
    tier: str | None = None


class ImportCookiesResponse(BaseModel):
    account_id: str
    name: str
    cookie_count: int
    auth_user: str = "0"
    tier: str = "Free"
    tier_probed: bool = True
    warning: str | None = None


class ProbeAndImportRequest(BaseModel):
    cookies: str
    name_prefix: str | None = None


class ProbeAndImportResponse(BaseModel):
    imported_count: int
    accounts: list[AccountResponse]


class BundleAccountItem(BaseModel):
    id: str | None = None
    name: str | None = None
    email: str | None = None
    cookies: str
    auth_user: str = "0"
    tier: str | None = None


class ImportBundleRequest(BaseModel):
    file_path: str | None = None
    content: str | None = None
    accounts: list[BundleAccountItem] | None = None


class ImportBundleResponse(BaseModel):
    imported_count: int
    accounts: list[AccountResponse]


@router.get("", response_model=list[AccountResponse])
@router.get("/", response_model=list[AccountResponse])
async def list_accounts(
    account_service: AccountService = Depends(get_account_service),
) -> list[AccountResponse]:
    """列出所有账号。"""
    from aistudio_api.application.concurrency_limiter import (
        resolve_account_concurrency_limits,
    )

    accounts = account_service.list_accounts()
    eff_map = resolve_account_concurrency_limits(accounts)
    return [to_account_response(a, eff_info=eff_map.get(a.id)) for a in accounts]


@router.get("/active", response_model=AccountResponse)
async def get_active_account(
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """获取当前活跃账号。"""
    account = account_service.get_active_account()
    if account is None:
        raise HTTPException(status_code=404, detail="没有活跃账号")
    eff_map = _resolve_eff_map(account_service)
    return to_account_response(account, eff_info=eff_map.get(account.id))


@router.post("/{account_id}/activate", response_model=AccountResponse)
async def activate_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> AccountResponse:
    """切换到指定账号。"""
    gateway_session = runtime_state.client.session if runtime_state.client else None

    if gateway_session is None:
        raise HTTPException(status_code=503, detail="服务未就绪")

    account = await account_service.activate_account(account_id, gateway_session)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在或切换失败")
    if runtime_state.rotator:
        runtime_state.rotator.add_account(account.id)
        runtime_state.rotator.clear_cooldown(account.id)
    log.info("激活账号: id=%s, name=%s", account.id, account.name)
    eff_map = _resolve_eff_map(account_service)
    return to_account_response(account, eff_info=eff_map.get(account.id))


@router.post("/{account_id}/detect-email", response_model=AccountResponse)
async def detect_account_email(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """自动获取并更新指定账号的真实邮箱与订阅等级。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")

    target_auth = account_service.get_account_auth_path(account_id)
    email: str | None = None
    detected_tier: str | None = None

    if target_auth:
        try:
            cookie_dict = load_cookies_from_auth_file(target_auth)
            if cookie_dict:
                email = await probe_account_email(
                    cookie_dict, auth_user=acc.auth_user or "0"
                )
                http_tier = await probe_account_benefit_tier(
                    cookie_dict, auth_user=acc.auth_user or "0", default=None
                )
                if http_tier:
                    detected_tier = (
                        "Ultra_20X"
                        if acc.tier == "Ultra_20X" and http_tier == "Ultra"
                        else http_tier
                    )
        except Exception as e:
            log.debug("探测账号 %s 邮箱/等级失败: %s", account_id, e)
    if email:
        account_service.update_account_email(account_id, email)
        log.info("更新账号邮箱: id=%s, email=%s", account_id, mask_email(email))

    if detected_tier:
        account_service.update_account_tier(account_id, detected_tier)
        log.info("更新账号订阅等级: id=%s, tier=%s", account_id, detected_tier)
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    return to_account_response(acc)


@router.post("/{account_id}/detect-tier", response_model=AccountResponse)
async def detect_account_tier(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """探测并更新指定账号的订阅权益等级 (Free / Plus / Pro_Trial / Pro / Ultra_Trial / Ultra)。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")

    target_auth = account_service.get_account_auth_path(account_id)
    cookie_dict = load_cookies_from_auth_file(target_auth) if target_auth else {}
    has_core_cookies, _missing_groups = has_minimal_login_cookies(cookie_dict)
    if not has_core_cookies:
        raise HTTPException(
            status_code=400,
            detail="当前账号缺少 __Secure-1PSID/SID/SAPISID 等核心 Cookie，无法探测订阅等级，请重新通过 Edge 扩展或含 HttpOnly 的 JSON 导入",
        )

    probed_tier, probe_error, probe_status = await _probe_benefit_tier_with_detail(
        cookie_dict, auth_user=acc.auth_user or "0"
    )
    if not probed_tier:
        log.warning(
            "探测账号 %s 订阅等级失败 (status=%s): %s",
            account_id,
            probe_status,
            probe_error,
        )
        if probe_status in (401, 403):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"订阅等级探测失败：{probe_error}"
                    if probe_error
                    else f"订阅等级探测失败：Google 返回 HTTP {probe_status}，Cookie 可能已失效或缺少 HttpOnly 核心凭据，请重新导入"
                ),
            )
        raise HTTPException(
            status_code=502,
            detail=(
                f"订阅等级探测失败：{probe_error}"
                if probe_error
                else "订阅等级探测失败：无法连接 Google 上游接口，请检查代理配置与网络连通性后重试"
            ),
        )

    detected_tier = (
        "Ultra_20X"
        if acc.tier == "Ultra_20X" and probed_tier == "Ultra"
        else probed_tier
    )
    account_service.update_account_tier(account_id, detected_tier)
    log.info("更新账号订阅等级: id=%s, tier=%s", account_id, detected_tier)
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    return to_account_response(acc)


@router.post("/{account_id}/rotate-cookies")
async def rotate_account_cookies(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """手动触发指定账号及其同源子账号的 Google Cookie 轮换续期。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    gateway_session = runtime_state.client.session if runtime_state.client else None
    res = await account_service.rotate_account_cookies(account_id, gateway_session)
    ok = bool(res.get("ok"))
    if ok and runtime_state.rotator:
        runtime_state.rotator.clear_cooldown(account_id)
    return {
        "ok": ok,
        "account_id": account_id,
        "status": res.get("status", 0),
        "updated": res.get("updated", []),
        "skipped": res.get("skipped"),
        "error": res.get("error"),
    }


@router.delete("/{account_id}")
async def delete_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, bool]:
    """删除账号。"""
    active_account = account_service.get_active_account()
    is_active = active_account is not None and active_account.id == account_id

    success = account_service.delete_account(account_id)
    if not success:
        raise HTTPException(status_code=404, detail="账号不存在")

    if runtime_state.rotator:
        runtime_state.rotator.remove_account(account_id)
    if is_active:
        remaining_accounts = account_service.list_accounts()
        new_active = remaining_accounts[0] if remaining_accounts else None
        gateway_session = runtime_state.client.session if runtime_state.client else None
        if new_active is not None:
            account_service.set_active_account(new_active.id)
            if gateway_session is not None:
                new_auth_path = account_service.get_account_auth_path(new_active.id)
                await gateway_session.switch_auth(
                    str(new_auth_path) if new_auth_path else None
                )
        else:
            if gateway_session is not None:
                await gateway_session.switch_auth(None)

    log.info("已删除账号: id=%s", account_id)
    return {"ok": True}


@router.delete("/group/{cookie_id}")
async def delete_cookie_group(
    cookie_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, int]:
    """按 Cookie 组批量删除该 Cookie 下的所有子账号。"""
    active_account = account_service.get_active_account()
    active_id = active_account.id if active_account is not None else None
    active_deleted = False

    accounts = account_service.list_accounts()
    deleted_count = 0
    rotator = runtime_state.rotator
    for a in accounts:
        acc_cid = getattr(a, "cookie_id", None) or f"cookie_{a.created_at[:16]}"
        if acc_cid == cookie_id:
            if a.id == active_id:
                active_deleted = True
            if account_service.delete_account(a.id):
                deleted_count += 1
                if rotator:
                    rotator.remove_account(a.id)
                log.info("已删除子账号: cookie_id=%s, id=%s", cookie_id, a.id)

    if active_deleted:
        remaining_accounts = account_service.list_accounts()
        new_active = remaining_accounts[0] if remaining_accounts else None
        gateway_session = runtime_state.client.session if runtime_state.client else None
        if new_active is not None:
            account_service.set_active_account(new_active.id)
            if gateway_session is not None:
                new_auth_path = account_service.get_account_auth_path(new_active.id)
                await gateway_session.switch_auth(
                    str(new_auth_path) if new_auth_path else None
                )
        else:
            if gateway_session is not None:
                await gateway_session.switch_auth(None)

    return {"deleted": deleted_count}


@router.put("/{account_id}", response_model=AccountResponse)
async def update_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateAccountRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新账号名称。"""
    account = account_service.update_account(account_id, req.name)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info("账号名称已更新: id=%s, name=%s", account.id, req.name)
    eff_map = _resolve_eff_map(account_service)
    return to_account_response(account, eff_info=eff_map.get(account.id))


@router.post("/{account_id}/toggle", response_model=AccountResponse)
async def toggle_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: ToggleAccountRequest = Body(default_factory=ToggleAccountRequest),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """切换单个账号的使能状态 (Enabled/Disabled)。"""
    active_before = account_service.get_active_account()
    was_active = active_before is not None and active_before.id == account_id
    account = account_service.toggle_account_enabled(account_id, req.enabled)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")

    # 如果刚好关闭了当前活跃账号，顺延切到下一个可用账号
    if was_active and not account.enabled:
        from aistudio_api.application.account_orchestrator import try_switch_account

        await try_switch_account(failed_account_id=account_id)
    log.info("账号状态已切换: id=%s, enabled=%s", account.id, account.enabled)
    eff_map = _resolve_eff_map(account_service)
    return to_account_response(account, eff_info=eff_map.get(account.id))


@router.put("/{account_id}/group", response_model=AccountResponse)
async def update_account_group(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateGroupRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新账号所属业务分组。"""
    account = account_service.update_account_group(account_id, req.group)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info("账号分组已更新: id=%s, group=%s", account.id, account.group)
    eff_map = _resolve_eff_map(account_service)
    return to_account_response(account, eff_info=eff_map.get(account.id))


@router.put("/{account_id}/notes", response_model=AccountResponse)
async def update_account_notes(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateNotesRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新账号备注。"""
    account = account_service.update_account_notes(account_id, req.notes)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    eff_map = _resolve_eff_map(account_service)
    return to_account_response(account, eff_info=eff_map.get(account.id))


@router.put("/{account_id}/concurrency", response_model=AccountResponse)
async def update_account_concurrency(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateAccountConcurrencyRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新单账号自定义并发上限（传 null 恢复自动分配或全局默认）。"""
    try:
        account = account_service.update_account_concurrency(
            account_id, req.max_concurrency
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info(
        "账号并发上限已更新: id=%s, max_concurrency=%s",
        account.id,
        account.max_concurrency,
    )
    eff_map = _resolve_eff_map(account_service)
    return to_account_response(account, eff_info=eff_map.get(account.id))


@router.put("/{account_id}/route-scope", response_model=AccountResponse)
async def update_account_route_scope(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateAccountRouteScopeRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新单账号调度用途范围（both=通用 / local=仅本地直连 / relay=仅中转站）。"""
    try:
        account = account_service.update_account_route_scope(
            account_id, req.route_scope
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info(
        "账号调度用途范围已更新: id=%s, route_scope=%s",
        account.id,
        account.route_scope,
    )
    eff_map = _resolve_eff_map(account_service)
    return to_account_response(account, eff_info=eff_map.get(account.id))


@router.put("/{account_id}/model-route-scope", response_model=AccountResponse)
async def update_account_model_route_scope(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateAccountModelRouteScopeRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新单个账号下指定模型的调度用途范围（null/inherit=跟随账号）。"""
    try:
        account = account_service.update_account_model_route_scope(
            account_id, req.model, req.route_scope
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info(
        "账号模型用途范围已更新: id=%s, model=%s, route_scope=%s",
        account.id,
        req.model,
        req.route_scope,
    )
    eff_map = _resolve_eff_map(account_service)
    return to_account_response(account, eff_info=eff_map.get(account.id))


@router.get("/groups/list", response_model=list[str])
async def list_groups(
    account_service: AccountService = Depends(get_account_service),
) -> list[str]:
    """列出当前存在的所有分组名称。"""
    return account_service.list_groups()


@router.post("/groups/{group_name}/toggle")
async def batch_toggle_group(
    group_name: str,
    enabled: bool = Body(..., embed=True),
    account_service: AccountService = Depends(get_account_service),
) -> dict[str, object]:
    """按分组批量启用或停用账号。"""
    active_before = account_service.get_active_account()
    updated = account_service.batch_toggle_group(group_name, enabled)
    if active_before and active_before.group == group_name and not enabled:
        from aistudio_api.application.account_orchestrator import try_switch_account

        await try_switch_account(failed_account_id=active_before.id)
    return {"ok": True, "count": len(updated), "group": group_name, "enabled": enabled}


# ─── 预设方案 (Presets) REST 路由 ───
@router.get("/presets/list", response_model=list[PresetResponse])
async def list_presets(
    account_service: AccountService = Depends(get_account_service),
) -> list[PresetResponse]:
    """获取所有可用预设方案列表。"""
    presets = account_service.list_presets()
    return [PresetResponse.model_validate(p.to_dict()) for p in presets]


@router.post("/presets", response_model=PresetResponse)
async def create_preset(
    req: CreatePresetRequest,
    account_service: AccountService = Depends(get_account_service),
) -> PresetResponse:
    """创建自定义预设方案。"""
    import secrets

    from aistudio_api.infrastructure.account.account_store import AccountPreset

    pid = f"preset_{secrets.token_hex(4)}"
    preset = AccountPreset(
        id=pid,
        name=req.name.strip() or "自定义方案",
        description=req.description.strip(),
        action=req.action,
        account_ids=req.account_ids,
        target_tiers=req.target_tiers,
        target_groups=req.target_groups,
        is_system=False,
    )
    saved = account_service.save_preset(preset)
    return PresetResponse.model_validate(saved.to_dict())


@router.post("/presets/snapshot", response_model=PresetResponse)
async def create_snapshot_preset(
    req: SnapshotPresetRequest,
    account_service: AccountService = Depends(get_account_service),
) -> PresetResponse:
    """将当前所有启用账号一键快照保存为新预设方案。"""
    saved = account_service.create_snapshot_preset(req.name, req.description)
    log.info("已创建预设快照: name=%s, id=%s", saved.name, saved.id)
    return PresetResponse.model_validate(saved.to_dict())


@router.delete("/presets/{preset_id}")
async def delete_preset(
    preset_id: str,
    account_service: AccountService = Depends(get_account_service),
) -> dict[str, bool]:
    """删除自定义预设方案。"""
    try:
        ok = account_service.delete_preset(preset_id)
        if not ok:
            raise HTTPException(status_code=404, detail="预设方案不存在")
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/presets/{preset_id}/apply", response_model=ApplyPresetResponse)
async def apply_preset(
    preset_id: str,
    account_service: AccountService = Depends(get_account_service),
) -> ApplyPresetResponse:
    """一键应用预设方案，原子切换账号使能状态。"""
    try:
        preset, en_ids, dis_ids = account_service.apply_preset(preset_id)
        # 检查当前活跃账号是否有效，若失效则顺延切换
        active_acc = account_service.get_active_account()
        from aistudio_api.application.account_orchestrator import try_switch_account

        if not active_acc or not active_acc.enabled or active_acc.id in dis_ids:
            await try_switch_account(
                failed_account_id=active_acc.id if active_acc else None
            )
        else:
            await try_switch_account()

        log.info(
            "已应用预设: name=%s, 启用=%d, 停用=%d",
            preset.name,
            len(en_ids),
            len(dis_ids),
        )
        return ApplyPresetResponse(
            ok=True,
            preset_id=preset.id,
            preset_name=preset.name,
            enabled_count=len(en_ids),
            disabled_count=len(dis_ids),
            enabled_account_ids=en_ids,
            disabled_account_ids=dis_ids,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@router.post("/import-cookies", response_model=ImportCookiesResponse)
async def import_cookies(
    req: ImportCookiesRequest,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ImportCookiesResponse:
    """从 Cookie 导入账号（支持 JSON 数组、Netscape、KV 或 JSON 对象）。"""
    raw_text = req.cookies.strip()
    if raw_text.startswith(("{", "[")):
        with contextlib.suppress(Exception):
            parsed_json = json.loads(raw_text)
            # Check if this is a multi-account bundle
            bundle_list: list[object] | None = None
            if (
                isinstance(parsed_json, dict)
                and "accounts" in parsed_json
                and isinstance(parsed_json["accounts"], list)
            ):
                bundle_list = parsed_json["accounts"]
            elif (
                isinstance(parsed_json, list)
                and len(parsed_json) > 0
                and isinstance(parsed_json[0], dict)
                and "cookies" in parsed_json[0]
            ):
                bundle_list = parsed_json

            if bundle_list:
                bundle_req = ImportBundleRequest(
                    accounts=[
                        BundleAccountItem(
                            name=str(a.get("name") or "Google Account"),
                            email=a.get("email")
                            if isinstance(a.get("email"), str)
                            else None,
                            cookies=str(a.get("cookies") or ""),
                            auth_user=str(
                                a.get("auth_user") or a.get("authUser") or "0"
                            ),
                            tier=str(a.get("tier") or a.get("g1Tier") or "Free"),
                        )
                        for a in bundle_list
                        if isinstance(a, dict) and a.get("cookies")
                    ]
                )
                bundle_res = await import_bundle(
                    bundle_req, account_service, runtime_state
                )
                first_id = (
                    bundle_res.accounts[0].id if bundle_res.accounts else "bundle"
                )
                return ImportCookiesResponse(
                    account_id=first_id,
                    name=f"已成功批量导入 {bundle_res.imported_count} 个账号",
                    cookie_count=bundle_res.imported_count,
                    auth_user="0",
                )

            # Single account JSON export
            if isinstance(parsed_json, dict):
                if "authUser" in parsed_json and req.auth_user == "0":
                    req.auth_user = str(parsed_json["authUser"])
                if "g1Tier" in parsed_json and not req.tier:
                    tm_tier = str(parsed_json["g1Tier"]).upper()
                    if tm_tier == "TIER1":
                        req.tier = "Pro"
                    elif tm_tier == "TIER2":
                        req.tier = "Ultra"
                    elif tm_tier == "TIER0":
                        req.tier = "Free"
                if "email" in parsed_json and not req.email:
                    req.email = str(parsed_json["email"])
    had_active_account = account_service.get_active_account() is not None
    storage_state = parse_cookie_string(req.cookies)
    raw_cookies = storage_state.get("cookies")
    cookie_list: list[dict[str, object]] = (
        raw_cookies if isinstance(raw_cookies, list) else []
    )
    cookie_count = len(cookie_list)

    if cookie_count == 0:
        raise HTTPException(status_code=400, detail="未解析到有效 cookie")

    cookie_dict = {
        str(c.get("name") or ""): str(c.get("value") or "")
        for c in cookie_list
        if isinstance(c, dict) and c.get("name")
    }
    has_core_cookies, _missing_groups = has_minimal_login_cookies(cookie_dict)
    if not has_core_cookies:
        raise HTTPException(
            status_code=400,
            detail="Cookie 缺少核心登录凭据（需包含 __Secure-1PSID/SID 与 SAPISID，请确认导出时包含 HttpOnly 与 .google.com 域 Cookie，或改用 Edge 扩展同步）",
        )

    name = req.name or (
        f"Google Account (u/{req.auth_user})" if req.auth_user != "0" else "导入的账号"
    )

    import secrets

    cid = f"cookie_{secrets.token_hex(4)}"
    detected_email = req.email
    detected_tier = req.tier
    tier_probed = True
    warning: str | None = None
    if not detected_email:
        with contextlib.suppress(Exception):
            detected_email = await probe_account_email(
                cookie_dict, auth_user=req.auth_user or "0"
            )
    if not detected_tier:
        probed_tier, probe_error, probe_status = await _probe_benefit_tier_with_detail(
            cookie_dict, auth_user=req.auth_user or "0"
        )
        if probed_tier:
            detected_tier = probed_tier
        else:
            tier_probed = False
            if probe_status in (401, 403):
                warning = (
                    f"账号已导入但订阅等级探测失败（{probe_error}），当前暂标记为 Free；"
                    "请检查 Cookie 是否有效且包含 HttpOnly 凭据，或点击等级标签重试探测"
                )
            else:
                reason_text = probe_error or "上游探测失败或代理/网络不可达"
                warning = (
                    f"账号已导入但订阅等级探测失败（{reason_text}），当前暂标记为 Free；"
                    "请检查代理与网络配置后点击等级标签重新探测"
                )
            log.warning(
                "导入账号 %s 订阅等级探测失败 (status=%s): %s",
                name,
                probe_status,
                probe_error,
            )
    detected_tier = detected_tier or "Free"
    account = account_service.save_account_from_cookies(
        name=name,
        email=detected_email,
        storage_state=storage_state,
        account_id=req.account_id,
        auth_user=req.auth_user or "0",
        cookie_id=cid,
        tier=detected_tier,
    )
    if runtime_state.rotator:
        runtime_state.rotator.add_account(account.id)
        runtime_state.rotator.clear_cooldown(account.id)
    gateway_session = runtime_state.client.session if runtime_state.client else None
    active_acc = account_service.get_active_account()
    if gateway_session is not None and (
        not had_active_account or (active_acc and active_acc.id == account.id)
    ):
        await account_service.activate_account(account.id, gateway_session)
    return ImportCookiesResponse(
        account_id=account.id,
        name=account.name,
        cookie_count=cookie_count,
        auth_user=account.auth_user,
        tier=account.tier,
        tier_probed=tier_probed,
        warning=warning,
    )


@router.get("/cdp-status")
async def cdp_status() -> dict[str, object]:
    """检查浏览器调试端口是否可用（自动抓 Cookie 的前提）。"""
    from aistudio_api.infrastructure.browser import cdp_client

    return cdp_client.status()


class CdpImportRequest(BaseModel):
    email: str | None = None
    auth_user: str = "0"
    name: str | None = None


@router.post("/cdp-import", response_model=ImportCookiesResponse)
async def cdp_import(
    req: CdpImportRequest | None = Body(default=None),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ImportCookiesResponse:
    """通过 CDP 从浏览器读 Cookie 并导入账号（全自动，不用手动导出）。

    前提：浏览器带 `--remote-debugging-port=9222` 启动（用 `tools/edge-debug.ps1`）。
    """
    from aistudio_api.infrastructure.browser import cdp_client

    ok, detail = cdp_client.is_available()
    if not ok:
        raise HTTPException(
            status_code=503,
            detail={
                "message": f"浏览器调试端口不可用：{detail}",
                "hint": cdp_client.status().get("hint"),
                "type": "cdp_unavailable",
            },
        )

    try:
        cookies = await cdp_client.read_cookies_async()
    except cdp_client.CDPError as exc:
        raise HTTPException(
            status_code=502,
            detail={"message": f"读取浏览器 Cookie 失败：{exc}", "type": "cdp_error"},
        ) from exc

    if not cookies:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "调试端口里没读到任何 Google Cookie，可能这个浏览器还没登录 aistudio.google.com",
                "type": "cdp_no_cookies",
            },
        )

    names = {str(c.get("name") or "") for c in cookies}
    if not ({"__Secure-1PSID", "SID", "__Secure-3PSID"} & names):
        raise HTTPException(
            status_code=400,
            detail={
                "message": "读到 Cookie 但缺少登录凭据（__Secure-1PSID / SID），请在这个浏览器里登录 AI Studio",
                "type": "cdp_not_logged_in",
            },
        )

    log.info("CDP 抓取到 %d 个 Google Cookie，开始导入", len(cookies))
    payload = ImportCookiesRequest(
        cookies=json.dumps(cookies, ensure_ascii=False),
        name=(req.name if req else None),
        email=(req.email if req else None),
        auth_user=(req.auth_user if req else "0") or "0",
    )
    return await import_cookies(payload, account_service, runtime_state)


@router.post("/probe-import", response_model=ProbeAndImportResponse)
async def probe_and_import(
    req: ProbeAndImportRequest,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ProbeAndImportResponse:
    """探测 Cookie 中的多个已登录账号并批量导入。"""
    from aistudio_api.infrastructure.account.cookie_parser import (
        format_probe_failure_detail,
        parse_cookie_string,
        probe_google_accounts_infinite,
    )

    had_active_account = account_service.get_active_account() is not None
    diag: dict[str, object] = {}
    try:
        probed = await probe_google_accounts_infinite(req.cookies, diagnostics=diag)
    except TypeError:
        probed = await probe_google_accounts_infinite(req.cookies)
    if not probed:
        raise HTTPException(status_code=400, detail=format_probe_failure_detail(diag))

    storage_state = parse_cookie_string(req.cookies)
    prefix = req.name_prefix.strip() if req.name_prefix else "Google Account"
    import secrets

    cid = f"cookie_{secrets.token_hex(4)}"
    metas = account_service.batch_import_accounts(
        probed_list=probed,
        storage_state=storage_state,
        prefix=prefix,
        cookie_id=cid,
    )
    rotator = getattr(runtime_state, "rotator", None)
    if rotator:
        for meta in metas:
            rotator.add_account(meta.id)
            rotator.clear_cooldown(meta.id)

    client_obj = getattr(runtime_state, "client", None)
    from aistudio_api.application.account_orchestrator import (
        purge_existing_unusable_accounts,
    )

    await purge_existing_unusable_accounts(
        probe_sessions=False,
        account_service=account_service,
        rotator=rotator,
        client=client_obj,
    )

    eff_map = _resolve_eff_map(account_service)
    imported_accounts = [
        to_account_response(account, eff_info=eff_map.get(account.id))
        for account in metas
    ]

    active_account = account_service.get_active_account()
    imported_ids = {meta.id for meta in metas}
    reload_id = (
        metas[0].id
        if not had_active_account and metas
        else active_account.id
        if active_account is not None and active_account.id in imported_ids
        else None
    )
    if reload_id is not None and client_obj is not None:
        gateway_session = client_obj.session
        if gateway_session is not None:
            await account_service.activate_account(reload_id, gateway_session)
    log.info("Cookie 探活完成: 导入账号数=%d", len(imported_accounts))
    return ProbeAndImportResponse(
        imported_count=len(imported_accounts),
        accounts=imported_accounts,
    )


@router.post("/import-bundle", response_model=ImportBundleResponse)
async def import_bundle(
    req: ImportBundleRequest,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ImportBundleResponse:
    """批量导入多个账号的凭据 Bundle（支持传入 JSON 文本、直接解析列表或服务器本地文件路径）。"""
    import json
    import secrets
    from pathlib import Path

    from aistudio_api.infrastructure.account.cookie_parser import parse_cookie_string

    items_to_import: list[dict[str, object]] = []

    if req.accounts:
        for a in req.accounts:
            items_to_import.append(
                {
                    "name": a.name or "Google Account",
                    "email": a.email,
                    "cookies": a.cookies,
                    "auth_user": a.auth_user or "0",
                    "tier": a.tier or "Free",
                }
            )
    elif req.content:
        try:
            raw_data = json.loads(req.content)
        except Exception as e:
            raise HTTPException(
                status_code=400, detail=f"JSON 内容解析失败: {e}"
            ) from e
        if isinstance(raw_data, list):
            raw_list = raw_data
        elif isinstance(raw_data, dict):
            raw_list = raw_data.get("accounts") or raw_data.get("profiles") or []
        else:
            raw_list = []
        for item in raw_list:
            if isinstance(item, dict) and item.get("cookies"):
                items_to_import.append(item)
    elif req.file_path:
        from aistudio_api.config import resolve_data_dir

        data_root = resolve_data_dir().resolve()
        fpath = Path(req.file_path).expanduser().resolve()
        # 无论是否开启管理密码，都只允许读取数据目录内部的本地文件，防止任意路径读取。
        if not fpath.is_relative_to(data_root):
            raise HTTPException(
                status_code=403,
                detail="仅允许读取数据目录内的 Bundle 文件，禁止访问数据目录外的路径",
            )
        if not fpath.is_file():
            raise HTTPException(status_code=404, detail=f"文件不存在: {fpath}")
        try:
            raw_text = fpath.read_text(encoding="utf-8")
            raw_data = json.loads(raw_text)
        except Exception as e:
            raise HTTPException(
                status_code=400, detail=f"读取或解析文件失败: {e}"
            ) from e
        if isinstance(raw_data, list):
            raw_list = raw_data
        elif isinstance(raw_data, dict):
            raw_list = raw_data.get("accounts") or raw_data.get("profiles") or []
        else:
            raw_list = []
        for item in raw_list:
            if isinstance(item, dict) and item.get("cookies"):
                items_to_import.append(item)
    else:
        raise HTTPException(
            status_code=400,
            detail="请提供 accounts 列表、content JSON 文本或 file_path 本地文件路径",
        )

    if not items_to_import:
        raise HTTPException(
            status_code=400, detail="未解析到任何包含有效 cookies 的账号条目"
        )

    had_active_account = account_service.get_active_account() is not None
    imported_accounts: list[AccountResponse] = []
    for idx, item in enumerate(items_to_import):
        raw_cookie_str = str(item.get("cookies") or "")
        if not raw_cookie_str:
            continue
        storage_state = parse_cookie_string(raw_cookie_str)
        if not storage_state.get("cookies"):
            continue

        acc_name = str(item.get("name") or f"Account {idx + 1}")
        acc_email = str(item["email"]) if item.get("email") else None
        acc_auth_user = str(item.get("auth_user") or "0")
        acc_tier = str(item.get("tier") or "")
        if not acc_email or not acc_tier:
            raw_cookies_list = storage_state.get("cookies")
            if isinstance(raw_cookies_list, list):
                cookie_dict = {
                    str(c.get("name") or ""): str(c.get("value") or "")
                    for c in raw_cookies_list
                    if isinstance(c, dict) and c.get("name")
                }
                if cookie_dict:
                    if not acc_email:
                        with contextlib.suppress(Exception):
                            acc_email = await probe_account_email(
                                cookie_dict, auth_user=acc_auth_user
                            )
                    if not acc_tier:
                        with contextlib.suppress(Exception):
                            probed = await probe_account_benefit_tier(
                                cookie_dict, auth_user=acc_auth_user
                            )
                            if probed and probed != "Free":
                                acc_tier = probed
        acc_tier = acc_tier or "Free"
        cid = f"cookie_{secrets.token_hex(4)}"

        account = account_service.save_account_from_cookies(
            name=acc_name,
            email=acc_email,
            storage_state=storage_state,
            auth_user=acc_auth_user,
            cookie_id=cid,
            tier=acc_tier,
        )
        rotator = getattr(runtime_state, "rotator", None)
        if rotator:
            rotator.add_account(account.id)
            rotator.clear_cooldown(account.id)
        imported_accounts.append(to_account_response(account))
    active_account = account_service.get_active_account()
    imported_ids = {account.id for account in imported_accounts}
    reload_id = (
        imported_accounts[0].id
        if not had_active_account and imported_accounts
        else active_account.id
        if active_account is not None and active_account.id in imported_ids
        else None
    )
    if reload_id is not None:
        account_service.set_active_account(reload_id)
        client_obj = getattr(runtime_state, "client", None)
        if client_obj is not None and client_obj.session is not None:
            await account_service.activate_account(reload_id, client_obj.session)
    log.info("批量导入完成: 导入账号数=%d", len(imported_accounts))
    return ImportBundleResponse(
        imported_count=len(imported_accounts),
        accounts=imported_accounts,
    )


# ------------------------------------------------------------------ 内置浏览器登录与保活


class EmbeddedBrowserStartRequest(BaseModel):
    mode: str = "auto"
    url: str | None = None
    auto_close_on_login: bool = False


class EmbeddedBrowserKeepaliveRequest(BaseModel):
    enabled: bool | None = None
    interval_minutes: int | None = None
    trigger_now: bool = False


@router.get("/embedded-browser/status")
async def embedded_browser_status() -> dict[str, Any]:
    """查询内置隔离浏览器的可用性、运行状态及后台保活配置。"""
    from aistudio_api.infrastructure.browser import embedded_browser_manager

    return embedded_browser_manager.get_status()


@router.post("/embedded-browser/start")
async def embedded_browser_start(
    req: EmbeddedBrowserStartRequest | None = Body(default=None),
) -> dict[str, Any]:
    """启动内置隔离浏览器（自动区分本机桌面弹窗或无头 VPS 远程交互画面）。"""
    from aistudio_api.infrastructure.browser import embedded_browser_manager

    payload = req or EmbeddedBrowserStartRequest()
    try:
        return await embedded_browser_manager.start(
            mode=payload.mode,
            url=payload.url,
            auto_close_on_login=payload.auto_close_on_login,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/embedded-browser/stop")
async def embedded_browser_stop() -> dict[str, Any]:
    """停止内置隔离浏览器进程（保留持久化登录 Profile）。"""
    from aistudio_api.infrastructure.browser import embedded_browser_manager

    return await embedded_browser_manager.stop()


@router.get("/embedded-browser/screenshot")
async def embedded_browser_screenshot() -> Response:
    """获取远程无头模式内置浏览器的实时 JPEG 画面帧。"""
    from aistudio_api.infrastructure.browser import embedded_browser_manager

    try:
        jpg = await embedded_browser_manager.capture_screenshot()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return Response(
        content=jpg,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/embedded-browser/input")
async def embedded_browser_input(
    action: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    """向远程无头模式内置浏览器派发鼠标、滚轮、键盘或文本/导航操作。"""
    from aistudio_api.infrastructure.browser import embedded_browser_manager

    try:
        return await embedded_browser_manager.dispatch_input(action)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/embedded-browser/sync")
async def embedded_browser_sync(
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, Any]:
    """立即从内置浏览器（或持久化 Profile 无头会话）采集并同步最新 Cookie。"""
    from aistudio_api.infrastructure.browser import embedded_browser_manager

    try:
        await embedded_browser_manager.sync_now(
            account_service=account_service,
            rotator=getattr(runtime_state, "rotator", None),
            client=getattr(runtime_state, "client", None),
        )
        return embedded_browser_manager.get_status()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/embedded-browser/keepalive")
async def embedded_browser_keepalive(
    req: EmbeddedBrowserKeepaliveRequest | None = Body(default=None),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, Any]:
    """更新内置浏览器后台自动保活配置，并支持立即执行一次重拉。"""
    from aistudio_api.infrastructure.browser import embedded_browser_manager

    payload = req or EmbeddedBrowserKeepaliveRequest()
    if payload.enabled is not None or payload.interval_minutes is not None:
        embedded_browser_manager.set_keepalive_config(
            enabled=payload.enabled,
            interval_minutes=payload.interval_minutes,
        )
    if payload.trigger_now:
        try:
            await embedded_browser_manager.sync_now(
                account_service=account_service,
                rotator=getattr(runtime_state, "rotator", None),
                client=getattr(runtime_state, "client", None),
                trigger="立即保活同步",
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return embedded_browser_manager.get_status()
