"""System and metadata routes."""

from __future__ import annotations

import contextlib
import os
import re
import socket
import time
from typing import TYPE_CHECKING, Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from aistudio_api.api.dependencies import get_runtime_state
from aistudio_api.api.response_models import (
    HealthResponse,
    ModelStatsResponse,
    StatsResponse,
    StatsTotalsResponse,
)
from aistudio_api.infrastructure.gateway.model_defaults import (
    _resolve_config_path,
    invalidate_config_cache,
)
from aistudio_api.infrastructure.utils.common import atomic_write_text
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.system")

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState

public_router = APIRouter()
protected_router = APIRouter()


def health_response() -> HealthResponse:
    return HealthResponse(status="ok")


def stats_response() -> StatsResponse:
    from aistudio_api.api.response_models import AccountBreakdownItem
    from aistudio_api.api.state import runtime_state
    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_tier_quota_limits,
    )

    stats = dict(runtime_state.model_stats)
    rotator = runtime_state.rotator
    account_svc = runtime_state.account_service
    accounts_list = account_svc.list_accounts() if account_svc else []

    totals = StatsTotalsResponse(
        requests=sum(s.requests for s in stats.values()),
        success=sum(s.success for s in stats.values()),
        rate_limited=sum(s.rate_limited for s in stats.values()),
        errors=sum(s.errors for s in stats.values()),
        prompt_tokens=sum(s.prompt_tokens for s in stats.values()),
        completion_tokens=sum(s.completion_tokens for s in stats.values()),
        reasoning_tokens=sum(s.reasoning_tokens for s in stats.values()),
        cached_tokens=sum(s.cached_tokens for s in stats.values()),
        total_tokens=sum(s.total_tokens for s in stats.values()),
    )

    models = {}
    for name, s in stats.items():
        clean_m = name.removeprefix("models/").lower()
        breakdown: list[AccountBreakdownItem] = []

        if rotator:
            from aistudio_api.application.account_rotator import get_pacific_date_key

            current_la = get_pacific_date_key()
            for acc in accounts_list:
                st = rotator.get_account_stats(acc.id)
                if st:
                    st._check_date_reset(current_la)
                    if clean_m in st.daily_models:
                        m_daily = st.daily_models[clean_m]
                        limits = resolve_tier_quota_limits(acc.tier, clean_m)
                        quota = limits.daily_limit
                        token_quota = limits.daily_token_limit
                        req_pct = round((m_daily.requests / max(1, quota)) * 100, 1)
                        tok_pct = (
                            round((m_daily.total_tokens / token_quota) * 100, 1)
                            if token_quota and token_quota > 0
                            else 0.0
                        )
                        used_pct = max(req_pct, tok_pct)
                        cd_rem = (
                            max(0, int(m_daily.cooldown_until - time.time()))
                            if m_daily.cooldown_until > time.time()
                            else 0
                        )
                        breakdown.append(
                            AccountBreakdownItem(
                                account_id=acc.id,
                                name=acc.name,
                                auth_user=acc.auth_user,
                                email=acc.email,
                                tier=acc.tier,
                                group=acc.group,
                                enabled=acc.enabled,
                                today_requests=m_daily.requests,
                                today_success=m_daily.success,
                                today_rate_limited=m_daily.rate_limited,
                                today_tokens=m_daily.total_tokens,
                                today_reasoning_tokens=m_daily.reasoning_tokens,
                                configured_quota=quota,
                                configured_token_quota=token_quota,
                                quota_used_percent=used_pct,
                                token_quota_used_percent=tok_pct,
                                is_available=acc.enabled
                                and cd_rem == 0
                                and not st.session_expired,
                                cooldown_remaining=cd_rem,
                            )
                        )

        models[name] = ModelStatsResponse(
            requests=s.requests,
            success=s.success,
            rate_limited=s.rate_limited,
            errors=s.errors,
            prompt_tokens=s.prompt_tokens,
            completion_tokens=s.completion_tokens,
            reasoning_tokens=s.reasoning_tokens,
            cached_tokens=s.cached_tokens,
            total_tokens=s.total_tokens,
            finish_reasons=dict(s.finish_reasons),
            last_used=s.last_used,
            account_breakdown=breakdown,
        )
    return StatsResponse(models=models, totals=totals)


@public_router.get("/health", response_model=HealthResponse)
async def health():
    return health_response()


@public_router.get("/auth/relay-info")
async def relay_info(request: Request) -> dict[str, object]:
    """返回关联 Egg Relay 中转控制台的连接信息，供界面双向一键切换。"""
    configured_url = (os.getenv("EGG_RELAY_URL") or "").strip().rstrip("/")
    port = int(os.getenv("GATEWAY_PORT", "3001"))

    local_online = False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.15)
            local_online = s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        local_online = False

    suggested_url = configured_url
    if not suggested_url:
        host = (request.headers.get("host") or "").strip()
        hostname = host
        if host.startswith("[") and "]" in host:
            hostname = host[: host.index("]") + 1]
        elif ":" in host:
            hostname = host.split(":", 1)[0]
        if hostname:
            scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
            suggested_url = f"{scheme}://{hostname}:{port}/admin"

    return {
        "configured_url": configured_url,
        "suggested_url": suggested_url,
        "default_port": port,
        "local_online": local_online,
    }


@protected_router.get("/stats", response_model=StatsResponse)
async def stats():
    return stats_response()


@protected_router.get("/stats/quotas")
async def stats_quotas(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """汇总当前所有启用账号下，每个模型的每日总额度与剩余额度（次数与 Token）。"""
    from aistudio_api.application.account_rotator import (
        get_pacific_date_key,
        next_quota_reset_at,
    )
    from aistudio_api.application import model_filter
    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_tier_quota_limits,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    account_svc = runtime_state.account_service
    accounts_list = account_svc.list_accounts() if account_svc else []
    enabled_accounts = [acc for acc in accounts_list if acc.enabled]
    rotator = runtime_state.rotator
    current_la = get_pacific_date_key()
    now_ts = time.time()

    tier_counts: dict[str, int] = {}
    for acc in enabled_accounts:
        t = str(acc.tier or "Free")
        tier_counts[t] = tier_counts.get(t, 0) + 1

    session = runtime_state.client.session if runtime_state.client else None
    discovered = await model_discovery.get_models(session=session)
    model_ids: list[str] = []
    seen: set[str] = set()
    for item in discovered:
        raw = str(item.get("id") or item.get("name") or "").removeprefix("models/").strip()
        low = raw.lower()
        if not raw or low in seen or not model_filter.is_allowed(raw):
            continue
        seen.add(low)
        model_ids.append(raw)

    # 补充默认重点模型（仅当在白名单内且上游暂未返回时）
    for fallback_m in (
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-helium",
        "gemini-3.1-pro-preview",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3-flash-preview",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ):
        if fallback_m not in seen and model_filter.is_allowed(fallback_m):
            seen.add(fallback_m)
            model_ids.append(fallback_m)

    # 当前配额周期内，按模型汇总失败请求的错误码数量（来自请求记录环形缓冲）
    from aistudio_api.application import moon_upstream, request_log, response_cache

    upstream_prefixes = sorted(
        {
            str(u.get("prefix") or "").strip().lower()
            for u in moon_upstream.load_upstreams()
            if str(u.get("prefix") or "").strip()
        },
        key=len,
        reverse=True,
    )

    def _error_model_key(raw_model: str) -> str:
        def _norm(val: str) -> str:
            try:
                normalized = response_cache.normalize_model(val)
            except Exception:  # noqa: BLE001
                normalized = val
            return str(normalized or "").strip().removeprefix("models/").lower()

        base = _norm(raw_model)
        for prefix in upstream_prefixes:
            if base.startswith(prefix):
                return _norm(base[len(prefix) :])
        return base

    error_code_counts: dict[str, dict[str, int]] = {}
    for raw_model, codes in request_log.error_code_counts_by_model(
        current_la
    ).items():
        key = _error_model_key(raw_model)
        if not key:
            continue
        bucket = error_code_counts.setdefault(key, {})
        for code, cnt in codes.items():
            bucket[code] = bucket.get(code, 0) + cnt

    rows: list[dict[str, object]] = []
    for mid in model_ids:
        clean_m = mid.removeprefix("models/").lower()
        total_calls = 0
        used_calls = 0
        remaining_calls = 0
        total_tokens = 0
        used_tokens = 0
        remaining_tokens = 0
        has_token_limit = False
        eligible_accounts = 0
        available_accounts = 0

        for acc in enabled_accounts:
            if not model_discovery.is_model_allowed_for_tier(clean_m, acc.tier):
                continue
            eligible_accounts += 1
            limits = resolve_tier_quota_limits(acc.tier, clean_m)
            st = rotator.get_account_stats(acc.id) if rotator else None
            if st is not None:
                st._check_date_reset(current_la)
            m_daily = st.daily_models.get(clean_m) if st else None
            u_req = int(m_daily.requests) if m_daily else 0
            u_tok = int(m_daily.total_tokens) if m_daily else 0
            in_cd = bool(m_daily and m_daily.cooldown_until > now_ts)
            sess_bad = bool(st and st.session_expired)
            tok_limit = limits.daily_token_limit
            exhausted = (
                in_cd
                or sess_bad
                or u_req >= limits.daily_limit
                or (tok_limit is not None and tok_limit > 0 and u_tok >= tok_limit)
            )
            total_calls += limits.daily_limit
            used_calls += u_req
            if not exhausted:
                available_accounts += 1
                remaining_calls += max(0, limits.daily_limit - u_req)
            if tok_limit is not None and tok_limit > 0:
                has_token_limit = True
                total_tokens += tok_limit
                used_tokens += u_tok
                if not exhausted:
                    remaining_tokens += max(0, tok_limit - u_tok)

        rows.append(
            {
                "model": mid,
                "eligible_accounts": eligible_accounts,
                "available_accounts": available_accounts,
                "total_calls": total_calls,
                "used_calls": used_calls,
                "remaining_calls": remaining_calls,
                "error_calls": sum(error_code_counts.get(clean_m, {}).values()),
                "error_codes": dict(error_code_counts.get(clean_m, {})),
                "has_token_limit": has_token_limit,
                "total_tokens": total_tokens if has_token_limit else None,
                "used_tokens": used_tokens,
                "remaining_tokens": remaining_tokens if has_token_limit else None,
            }
        )

    next_reset_ts = next_quota_reset_at().timestamp()
    return {
        "enabled_accounts": len(enabled_accounts),
        "total_accounts": len(accounts_list),
        "tier_counts": tier_counts,
        "quota_reset_in_seconds": max(0, int(next_reset_ts - now_ts)),
        "quota_next_reset_at": time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(next_reset_ts)
        ),
        "models": rows,
    }


# ========== 调度与配额管理 API ==========


class ClearCooldownRequest(BaseModel):
    account_id: str | None = None
    model: str | None = None


@protected_router.get("/rotation")
async def get_rotation_status(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """获取账号黏性调度与配额状态。"""
    rotator = runtime_state.rotator
    if rotator is None:
        return {
            "enabled": False,
            "mode": "sticky",
            "message": "调度器未初始化",
            "accounts": {},
        }

    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_rotator_settings,
    )

    from aistudio_api.application.account_rotator import (
        get_seconds_until_pacific_midnight,
        next_quota_reset_at,
        quota_reset_hour,
    )

    from aistudio_api.application.concurrency_limiter import get_concurrency_snapshot

    return {
        "enabled": True,
        "mode": str(get_configured_rotator_settings().get("strategy") or "sticky"),
        "accounts": rotator.get_all_stats(),
        "concurrency": get_concurrency_snapshot(),
        # 每个模型各自的号池指针（下次该用哪个号）
        "model_cursors": rotator.get_all_model_cursors(),
        "pool": [a.id for a in sorted(
            runtime_state.account_service.list_accounts()
            if runtime_state.account_service
            else [],
            key=lambda x: x.id,
        )],
        # 配额重置：默认每天本地 16:00
        "quota_reset_hour": quota_reset_hour(),
        "quota_reset_in_seconds": int(round(get_seconds_until_pacific_midnight())),
        "quota_next_reset_at": next_quota_reset_at().strftime("%Y-%m-%d %H:%M:%S"),
        # HTTP/2 PING 心跳状态（应对上游 ~125 秒空闲超时）
        "h2_heartbeat": _h2_heartbeat_stats(),
    }


def _h2_heartbeat_stats() -> dict[str, object]:
    try:
        from aistudio_api.infrastructure.gateway import h2_heartbeat

        return h2_heartbeat.stats()
    except Exception:  # noqa: BLE001
        return {"installed": False, "enabled": False, "interval": 0, "pings_sent": 0}


@protected_router.post("/rotation/clear-cooldown")
async def clear_cooldown(
    req: ClearCooldownRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """清除指定账号或全局的 429 锁定状态。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    if req.account_id:
        rotator.clear_cooldown(req.account_id, model=req.model)
    else:
        rotator.clear_all_cooldowns()
    logger.info(
        "已清除冷却状态: 账号=%s, 模型=%s",
        req.account_id or "全部",
        req.model or "全部",
    )

    return {"ok": True, "accounts": rotator.get_all_stats()}


@protected_router.post("/rotation/cleanup-ghosts")
async def cleanup_ghosts(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """主动对齐并彻底清除已删除账号在调度器中残留的幽灵状态。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    cleaned_ids = rotator.cleanup_ghost_accounts()
    return {
        "ok": True,
        "cleaned_count": len(cleaned_ids),
        "cleaned_ids": cleaned_ids,
        "accounts": rotator.get_all_stats(),
    }


@protected_router.get("/rotation/accounts")
async def get_rotation_accounts(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, dict[str, object]]:
    """获取所有账号的调度与配额统计。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    return rotator.get_all_stats()


@protected_router.post("/rotation/next")
async def force_next_account(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """强制切换到下一个可用账号。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")

    next_account = await rotator.get_next_account()
    if next_account is None:
        raise HTTPException(404, detail="没有可用的账号")

    account_service = runtime_state.account_service
    client = runtime_state.client

    if account_service is None or client is None or client.session is None:
        raise HTTPException(503, detail="服务未就绪")

    result = await account_service.activate_account(
        next_account.id,
        client.session,
    )

    if result is None:
        raise HTTPException(500, detail="切换失败")

    logger.info("手动切换至下一账号: id=%s, name=%s", result.id, result.name)
    return {
        "ok": True,
        "account": {
            "id": result.id,
            "name": result.name,
            "email": result.email,
        },
    }


# ========== 系统与模型配置 API ==========


class ConfigYamlUpdateRequest(BaseModel):
    yaml_content: str


async def _grouped_discovered_models(
    runtime_state: RuntimeState,
    *,
    force_refresh: bool = False,
) -> tuple[list[dict[str, object]], int]:
    """发现并按代际/版本号倒序分组基础模型列表，供设置页多个接口复用。"""
    from aistudio_api.application import model_catalog
    from aistudio_api.application.model_alias import split_model_alias
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    session = runtime_state.client.session if runtime_state.client else None
    discovered = await model_discovery.get_models(
        session=session, force_refresh=force_refresh
    )
    customs = model_catalog.load_custom_models()
    bases: dict[str, dict[str, object]] = {}
    for item in discovered:
        raw = str(item.get("id") or item.get("name") or "")
        base = split_model_alias(raw)[0].removeprefix("models/")
        if base and base not in bases:
            bases[base] = item

    groups: dict[str, list[str]] = {}
    sort_keys: dict[str, tuple[int, tuple[int, ...]]] = {}
    for b in sorted(bases):
        ov_series = str((customs.get(b) or {}).get("series_override") or bases[b].get("seriesOverride") or "")
        info = model_catalog.classify_model_version(b, override_series=ov_series or None)
        ver = str(info["version"])
        sort_keys[ver] = info["version_sort_key"]
        groups.setdefault(ver, []).append(b)
    ordered = sorted(groups.items(), key=lambda kv: sort_keys.get(kv[0], (0, (0,))), reverse=True)
    return [{"version": v, "models": ms} for v, ms in ordered], len(bases)


async def _build_model_filter_catalog_payload(
    runtime_state: RuntimeState,
    *,
    force_refresh: bool = False,
) -> dict[str, object]:
    from aistudio_api.application import model_catalog, model_filter
    from aistudio_api.application.model_alias import split_model_alias
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    session = runtime_state.client.session if runtime_state.client else None
    discovered = await model_discovery.get_models(
        session=session, force_refresh=force_refresh
    )
    customs = model_catalog.load_custom_models()
    custom_groups = model_catalog.load_custom_groups()
    custom_groups_low = {g.lower() for g in custom_groups}
    starred_low = {m.lower() for m in model_catalog.load_starred_models()}
    new_low = {m.lower() for m in model_catalog.inspect_new_models(discovered)}

    by_base: dict[str, dict[str, object]] = {}
    for item in discovered:
        raw = str(item.get("id") or item.get("name") or "")
        base = split_model_alias(raw)[0].removeprefix("models/")
        if base and base not in by_base:
            by_base[base] = item

    ver_groups: dict[str, list[str]] = {}
    ver_sort_keys: dict[str, tuple[int, tuple[int, ...]]] = {}
    series_groups_map: dict[str, dict[str, object]] = {}
    models_meta: list[dict[str, object]] = []

    for b in sorted(by_base):
        item = by_base[b]
        c_entry = customs.get(b)
        ov_series = str((c_entry or {}).get("series_override") or item.get("seriesOverride") or "")
        sinfo = model_catalog.classify_model_version(b, override_series=ov_series or None)
        ver = str(sinfo["version"])
        ver_sort_keys[ver] = sinfo["version_sort_key"]
        ver_groups.setdefault(ver, []).append(b)

        skey = str(sinfo["series_key"])
        sg = series_groups_map.setdefault(
            skey,
            {
                "series_key": skey,
                "label": str(sinfo["series_label"]),
                "wildcard": skey,
                "sort_key": sinfo["series_sort_key"],
                "versions": set(),
                "models": [],
            },
        )
        sg["versions"].add(ver)  # type: ignore[union-attr]
        sg["models"].append(b)  # type: ignore[union-attr]

        rel_raw = (c_entry or {}).get("released_at") or item.get("releasedAt")
        rel_at = int(rel_raw) if isinstance(rel_raw, (int, float)) and not isinstance(rel_raw, bool) else None
        access_tiers = [
            tier for tier in model_catalog.ALL_TIERS if model_discovery.is_model_allowed_for_tier(b, tier)
        ]
        models_meta.append(
            {
                "id": b,
                "displayName": str((c_entry or {}).get("displayName") or item.get("displayName") or b),
                "released_at": rel_at,
                "version": ver,
                "major_series": skey,
                "series_label": str(sinfo["series_label"]),
                "series_override": ov_series,
                "is_starred": b.lower() in starred_low,
                "is_new": b.lower() in new_low,
                "is_custom": c_entry is not None,
                "is_custom_only": bool(c_entry and c_entry.get("is_custom_only", True)),
                "is_configured": model_catalog.is_model_explicitly_configured(b),
                "trial_blocked": bool(item.get("trialBlocked")),
                "access_tiers": access_tiers,
                "in_whitelist": model_filter.is_allowed(b),
            }
        )

    models_meta.sort(key=lambda m: (-(int(m["released_at"] or 0)), str(m["id"])))
    ordered_versions = sorted(ver_groups.items(), key=lambda kv: ver_sort_keys.get(kv[0], (0, (0,))), reverse=True)
    groups = [{"version": v, "models": ms} for v, ms in ordered_versions]

    # 确保新建但暂未归入模型的自建分组也展示在列表中
    for cg in custom_groups:
        series_groups_map.setdefault(
            cg,
            {
                "series_key": cg,
                "label": cg,
                "wildcard": cg,
                "sort_key": (2, cg.lower()),
                "versions": set(),
                "models": [],
            },
        )

    series_groups = []
    for sg in sorted(series_groups_map.values(), key=lambda x: x["sort_key"], reverse=True):  # type: ignore[arg-type,return-value]
        series_groups.append(
            {
                "series_key": sg["series_key"],
                "label": sg["label"],
                "wildcard": sg["wildcard"],
                "is_custom_group": str(sg["series_key"]).lower() in custom_groups_low,
                "versions": sorted(sg["versions"], key=lambda v: ver_sort_keys.get(v, (0, (0,))), reverse=True),  # type: ignore[arg-type]
                "models": sorted(
                    sg["models"],  # type: ignore[arg-type]
                    key=lambda mid: (
                        -next((int(mm["released_at"] or 0) for mm in models_meta if mm["id"] == mid), 0),
                        mid,
                    ),
                ),
            }
        )

    new_models = [m for m in models_meta if m["is_new"]]
    templates = model_catalog.list_reference_candidates(discovered)

    return {
        "config": model_filter.load(),
        "groups": groups,
        "series_groups": series_groups,
        "custom_groups": custom_groups,
        "models_meta": models_meta,
        "new_models": new_models,
        "templates": templates,
        "total_models": len(by_base),
    }


@protected_router.get("/thinking-config")
async def get_thinking_config(
    refresh: bool = False,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """读取按模型区分的思考强度配置 + 可选模型列表。"""
    from aistudio_api.application import thinking_settings

    cfg = thinking_settings.load()
    model_groups, _ = await _grouped_discovered_models(
        runtime_state, force_refresh=refresh
    )
    return {
        "default": cfg["default"],
        "models": cfg["models"],
        "relay": cfg["relay"],
        "levels": cfg["levels"],
        "model_groups": model_groups,
    }


class ThinkingProfilePayload(BaseModel):
    default: str = "low"
    models: dict[str, str] = {}


class ThinkingConfigPayload(BaseModel):
    default: str = "low"
    models: dict[str, str] = {}
    relay: ThinkingProfilePayload | None = None


@protected_router.put("/thinking-config")
async def put_thinking_config(payload: ThinkingConfigPayload) -> dict[str, object]:
    """保存按模型的思考强度配置（支持本地直连与中转站分别设置）。"""
    from aistudio_api.application import thinking_settings

    data: dict[str, object] = {"default": payload.default, "models": payload.models}
    if payload.relay is not None:
        data["relay"] = {
            "default": payload.relay.default,
            "models": payload.relay.models,
        }
    saved = thinking_settings.save(data)
    return {"ok": True, **saved}


class SearchConfigPayload(BaseModel):
    allow_web_search: bool = True


@protected_router.get("/search-config")
async def get_search_config() -> dict[str, object]:
    """读取是否允许下游使用联网搜索（默认开启）。"""
    from aistudio_api.application import search_settings

    return search_settings.load()


@protected_router.put("/search-config")
async def put_search_config(payload: SearchConfigPayload) -> dict[str, object]:
    """保存是否允许下游使用联网搜索的全局开关。"""
    from aistudio_api.application import search_settings

    saved = search_settings.save({"allow_web_search": payload.allow_web_search})
    return {"ok": True, **saved}


@protected_router.get("/account-acl")
async def get_account_acl(
    refresh: bool = False,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """账号 × 模型访问控制：返回全部账号、可选模型、以及当前限制。"""
    from aistudio_api.application import account_acl

    model_groups, total_models = await _grouped_discovered_models(
        runtime_state, force_refresh=refresh
    )

    accounts: list[dict[str, object]] = []
    svc = runtime_state.account_service
    for acc in svc.list_accounts() if svc else []:
        accounts.append(
            {
                "id": acc.id,
                "email": acc.email,
                "tier": getattr(acc, "tier", "Free"),
                "enabled": getattr(acc, "enabled", True),
            }
        )

    return {
        "accounts": accounts,
        "model_groups": model_groups,
        "acl": account_acl.load(),
        "total_models": total_models,
    }


class AccountAclPayload(BaseModel):
    acl: dict[str, dict[str, object]] = {}


@protected_router.put("/account-acl")
async def put_account_acl(payload: AccountAclPayload) -> dict[str, object]:
    """保存账号 × 模型访问控制。"""
    from aistudio_api.application import account_acl

    saved = account_acl.save(payload.acl)  # type: ignore[arg-type]
    return {"ok": True, "acl": saved}


class RestrictedClearRequest(BaseModel):
    account_id: str


@protected_router.post("/rotation/clear-restricted")
async def clear_restricted(
    req: RestrictedClearRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """手动解除某个账号的「服务受限」冷却。"""
    rotator = runtime_state.rotator
    if rotator is None:
        raise HTTPException(503, detail="调度器未初始化")
    stats = rotator.get_account_stats(req.account_id)
    if stats is None:
        raise HTTPException(404, detail="账号不存在")
    rotator.clear_restricted(req.account_id)
    logger.info("已手动解除服务受限冷却: account=%s", req.account_id)
    return {"ok": True}


@protected_router.get("/model-filter")
async def get_model_filter(
    refresh: bool = False,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """返回 OpenAI 模型白名单配置 + 全量模型分组、出场时间元数据、新模型与参考模板。"""
    return await _build_model_filter_catalog_payload(
        runtime_state, force_refresh=refresh
    )


class ModelFilterConfig(BaseModel):
    mode: str = "versions"
    versions: list[str] = []
    models: list[str] = []
    sort_by: str = "released_desc"
    apply_order_to_v1: bool = False


@protected_router.put("/model-filter")
async def put_model_filter(cfg: ModelFilterConfig) -> dict[str, object]:
    """保存 OpenAI 模型白名单配置。"""
    from aistudio_api.application import model_filter

    saved = model_filter.save(
        {
            "mode": cfg.mode,
            "versions": cfg.versions,
            "models": cfg.models,
            "sort_by": cfg.sort_by,
            "apply_order_to_v1": cfg.apply_order_to_v1,
        }
    )
    return {"ok": True, "config": saved}


class ModelOnboardPayload(BaseModel):
    model_id: str
    display_name: str | None = None
    description: str | None = None
    series_override: str | None = None
    released_at: int | None = None
    is_custom: bool = False
    add_to_whitelist: bool | None = True
    access_tiers: list[str] = []
    mode: str = "copy"
    reference_model: str | None = None
    quotas: dict[str, dict[str, object]] = {}
    thinking_level: str | None = None
    starred: bool | None = None


class ModelStarPayload(BaseModel):
    model_id: str
    starred: bool


class ModelGroupPayload(BaseModel):
    name: str


class ModelDismissNewPayload(BaseModel):
    model_ids: list[str] = []


class ModelProbePayload(BaseModel):
    model_id: str


@protected_router.get("/models/catalog/{model_id:path}")
async def get_model_catalog_profile(
    model_id: str,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """获取单个模型的实时画像与推荐参考模板（支持默认智能推荐 + 全量参考下拉）。"""
    from aistudio_api.application import model_catalog
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    session = runtime_state.client.session if runtime_state.client else None
    discovered = await model_discovery.get_models(session=session)
    clean_id = model_id.strip().removeprefix("models/")
    disc_item = next(
        (
            dict(x)
            for x in discovered
            if str(x.get("id") or x.get("name") or "").removeprefix("models/").lower()
            == clean_id.lower()
        ),
        None,
    )
    profile = model_catalog.build_model_profile(clean_id, discovered_item=disc_item)
    templates = model_catalog.list_reference_candidates(discovered, exclude_id=clean_id)
    suggested_ref = model_catalog.suggest_default_reference(clean_id, discovered)
    return {
        "profile": profile,
        "templates": templates,
        "suggested_reference": suggested_ref,
        "custom_groups": model_catalog.load_custom_groups(),
    }


@protected_router.post("/models/onboard")
async def post_model_onboard(
    req: ModelOnboardPayload,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """一键新增或编辑模型：同步保存自定义模型、权限、6层级配额、白名单、分类与标星模板。"""
    from aistudio_api.application import model_catalog

    try:
        profile = model_catalog.apply_model_onboarding(req.model_dump())
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    catalog = await _build_model_filter_catalog_payload(runtime_state, force_refresh=False)
    return {"ok": True, "profile": profile, "catalog": catalog}


@protected_router.post("/models/star")
async def post_model_star(
    req: ModelStarPayload,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """标星或取消标星参考模型（对内置默认模型与后加入模型一律可逆且不改动已有规则）。"""
    from aistudio_api.application import model_catalog
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    try:
        starred_list = model_catalog.set_starred(req.model_id, req.starred)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    session = runtime_state.client.session if runtime_state.client else None
    discovered = await model_discovery.get_models(session=session)
    return {
        "ok": True,
        "starred": starred_list,
        "templates": model_catalog.list_reference_candidates(discovered),
    }


@protected_router.post("/models/groups")
async def post_model_group(
    req: ModelGroupPayload,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """新建自建模型分组（如 生图、主力、TTS、10系）。"""
    from aistudio_api.application import model_catalog

    try:
        groups = model_catalog.add_custom_group(req.name)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    catalog = await _build_model_filter_catalog_payload(runtime_state, force_refresh=False)
    return {"ok": True, "custom_groups": groups, "catalog": catalog}


@protected_router.delete("/models/groups/{group_name:path}")
async def delete_model_group(
    group_name: str,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """删除自建模型分组，并将归属该分组的模型恢复为自动识别代际。"""
    from aistudio_api.application import model_catalog

    try:
        groups = model_catalog.remove_custom_group(group_name)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    catalog = await _build_model_filter_catalog_payload(runtime_state, force_refresh=False)
    return {"ok": True, "custom_groups": groups, "catalog": catalog}


@protected_router.post("/models/dismiss-new")
async def post_model_dismiss_new(
    req: ModelDismissNewPayload,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """确认新发现模型，清除顶部提示横幅。"""
    from aistudio_api.application import model_catalog

    known = model_catalog.acknowledge_models(req.model_ids)
    return {"ok": True, "known_count": len(known)}


@protected_router.delete("/models/custom/{model_id:path}")
async def delete_custom_model_route(model_id: str) -> dict[str, object]:
    """移除用户手动登记的自定义模型或元数据覆盖条目。"""
    from aistudio_api.application import model_catalog

    deleted = model_catalog.delete_custom_model(model_id)
    if not deleted:
        raise HTTPException(404, detail="未找到对应的自定义模型条目")
    return {"ok": True}


@protected_router.post("/models/probe")
async def post_model_probe(
    req: ModelProbePayload,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """使用当前可用账号向指定模型试发一条极简探活请求，检验是否真正通畅（200/403/404）。"""
    from aistudio_api.api.schemas import (
        GeminiContent,
        GeminiGenerateContentRequest,
        GeminiGenerationConfig,
        GeminiPart,
    )
    from aistudio_api.application.api_service_gemini import handle_gemini_generate_content

    client = runtime_state.client
    if client is None:
        raise HTTPException(503, detail="上游网关客户端尚未就绪")
    clean_id = req.model_id.strip().removeprefix("models/")
    if not clean_id:
        raise HTTPException(400, detail="模型 ID 不能为空")
    probe_req = GeminiGenerateContentRequest(
        contents=[
            GeminiContent(
                role="user",
                parts=[GeminiPart(text="Reply OK only.")],
            )
        ],
        generationConfig=GeminiGenerationConfig(maxOutputTokens=24, temperature=0.0),
    )
    t0 = time.monotonic()
    try:
        resp = await handle_gemini_generate_content(
            f"models/{clean_id}",
            probe_req,
            client,
            stream=False,
        )
        preview = ""
        candidates = getattr(resp, "candidates", None)
        if isinstance(resp, dict):
            candidates = resp.get("candidates")
        if candidates:
            first = candidates[0]
            content = getattr(first, "content", None) if not isinstance(first, dict) else first.get("content")
            parts = (getattr(content, "parts", None) if not isinstance(content, dict) else content.get("parts")) or []
            texts = []
            for p in parts:
                txt = getattr(p, "text", None) if not isinstance(p, dict) else p.get("text")
                if txt:
                    texts.append(str(txt))
            preview = "".join(texts).strip()[:120]
        elif hasattr(resp, "body_iterator"):
            chunks: list[bytes] = []
            async for ch in resp.body_iterator:  # type: ignore[union-attr]
                chunks.append(ch if isinstance(ch, bytes) else str(ch).encode("utf-8"))
            raw_json = b"".join(chunks).decode("utf-8", errors="ignore").strip()
            if raw_json:
                import json

                try:
                    parsed = json.loads(raw_json)
                    cands = parsed.get("candidates") if isinstance(parsed, dict) else None
                    if isinstance(cands, list) and cands:
                        parts = ((cands[0] or {}).get("content") or {}).get("parts") or []
                        preview = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()[:120]
                except Exception:
                    preview = raw_json[:120]
        return {
            "ok": True,
            "status": 200,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "preview": preview or "(响应成功)",
        }
    except HTTPException as he:
        detail = he.detail
        msg = detail.get("message") if isinstance(detail, dict) else str(detail)
        return {
            "ok": False,
            "status": he.status_code,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": str(msg),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": 500,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": str(exc)[:200],
        }


@protected_router.get("/config")
async def get_system_config() -> dict[str, object]:
    """获取系统运行配置与 config.yaml 内容。"""
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.utils.logger import (
        get_dump_dir,
        get_log_level,
        is_debug_env_active,
        is_dump_requests_enabled,
        is_dump_to_file_enabled,
    )

    config_yaml_path = _resolve_config_path(None)
    yaml_content = ""
    if config_yaml_path.exists():
        with contextlib.suppress(Exception):
            yaml_content = config_yaml_path.read_text(encoding="utf-8")
    from aistudio_api.infrastructure.waa.daemon import (
        get_signer_process,
        is_signer_binary_ready,
    )

    signer_proc = get_signer_process()
    return {
        "port": settings.port,
        "signer_mode": "local_ipc",
        "signer_ready": is_signer_binary_ready(),
        "signer_running": signer_proc.is_running,
        "proxy_configured": bool(settings.proxy_url),
        "auth_enabled": settings.auth_enabled,
        "yaml_content": yaml_content,
        "log_level": get_log_level(),
        "dump_requests": is_dump_requests_enabled(),
        "debug_env_active": is_debug_env_active(),
        "dump_to_file": is_dump_to_file_enabled(),
        "dump_dir": str(get_dump_dir()),
    }


@protected_router.get("/config/defaults")
async def get_system_config_defaults() -> dict[str, object]:
    """获取系统内置推荐默认配置（订阅额度、付费准入规则、调度策略、模型规则）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_default_config_sections,
    )

    return get_default_config_sections()


@protected_router.put("/config/yaml")
async def update_config_yaml(req: ConfigYamlUpdateRequest) -> dict[str, object]:
    """更新 config.yaml 文件内容并热重载默认配置。"""

    try:
        parsed = yaml.safe_load(req.yaml_content)
        if parsed is not None and not isinstance(parsed, dict):
            raise HTTPException(400, detail="YAML 顶层必须为字典结构")
    except yaml.YAMLError as e:
        raise HTTPException(400, detail=f"YAML 语法格式错误: {e}") from e
    if isinstance(parsed, dict):
        from aistudio_api.infrastructure.gateway.model_defaults import (
            validate_config_sections,
        )

        try:
            validate_config_sections(parsed)
        except ValueError as e:
            raise HTTPException(400, detail=f"配置校验失败: {e}") from e
    config_yaml_path = _resolve_config_path(None)
    try:
        atomic_write_text(config_yaml_path, req.yaml_content, mode=0o600)
        invalidate_config_cache()

        if isinstance(parsed, dict):
            from aistudio_api.infrastructure.gateway.model_defaults import (
                get_configured_logging_settings,
            )
            from aistudio_api.infrastructure.utils.logger import (
                set_dump_dir,
                set_dump_requests,
                set_dump_to_file,
                set_log_level,
            )

            log_cfg = get_configured_logging_settings()
            raw_logging = (
                parsed["logging"] if isinstance(parsed.get("logging"), dict) else {}
            )
            set_log_level(str(log_cfg.get("level", "INFO")))
            set_dump_requests(
                bool(raw_logging["dump_requests"])
                if "dump_requests" in raw_logging
                else None
            )
            set_dump_to_file(
                bool(raw_logging["dump_to_file"])
                if "dump_to_file" in raw_logging
                else None
            )
            set_dump_dir(
                str(raw_logging["dump_dir"]) if "dump_dir" in raw_logging else None
            )
        logger.info("已更新并重载 config.yaml")
        return {"ok": True, "message": "配置已保存并重载"}
    except Exception as e:
        raise HTTPException(500, detail=f"写入配置文件失败: {e}") from e


class LoggingConfigRequest(BaseModel):
    level: str | None = None
    dump_requests: bool | None = None
    dump_to_file: bool | None = None
    dump_dir: str | None = None


@protected_router.put("/config/logging")
async def update_logging_config(req: LoggingConfigRequest) -> dict[str, object]:
    """更新系统日志级别与请求转储配置，并持久化到 config.yaml。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        update_configured_logging_settings,
    )
    from aistudio_api.infrastructure.utils.logger import (
        get_dump_dir,
        get_log_level,
        is_debug_env_active,
        is_dump_requests_enabled,
        is_dump_to_file_enabled,
        set_dump_dir,
        set_dump_requests,
        set_dump_to_file,
        set_log_level,
    )

    if req.level is not None:
        set_log_level(req.level)
    if req.dump_requests is not None:
        set_dump_requests(req.dump_requests)
    if req.dump_to_file is not None:
        set_dump_to_file(req.dump_to_file)
    if req.dump_dir is not None:
        set_dump_dir(req.dump_dir)

    update_configured_logging_settings(
        level=req.level,
        dump_requests=req.dump_requests,
        dump_to_file=req.dump_to_file,
        dump_dir=req.dump_dir,
    )
    logger.info(
        "日志配置已更新: 级别=%s, 请求转储=%s, 文件转储=%s, 目录=%s",
        get_log_level(),
        is_dump_requests_enabled(),
        is_dump_to_file_enabled(),
        get_dump_dir(),
    )
    return {
        "ok": True,
        "log_level": get_log_level(),
        "dump_requests": is_dump_requests_enabled(),
        "debug_env_active": is_debug_env_active(),
        "dump_to_file": is_dump_to_file_enabled(),
        "dump_dir": str(get_dump_dir()),
    }


def _build_rotator_concurrency_response(
    runtime_state: RuntimeState,
) -> dict[str, object]:
    """汇总并发配置、启用/自动/手动账号数及实时并发快照。"""
    from aistudio_api.application.concurrency_limiter import (
        get_concurrency_snapshot,
        get_configured_limits,
        resolve_account_concurrency_limits,
    )

    lim = get_configured_limits()
    accounts = (
        runtime_state.account_service.list_accounts()
        if runtime_state.account_service is not None
        else []
    )
    resolved = resolve_account_concurrency_limits(accounts, limits=lim)
    enabled_accounts = [a for a in accounts if getattr(a, "enabled", True)]
    manual_count = sum(
        1
        for a in enabled_accounts
        if resolved.get(a.id, {}).get("source") == "manual"
    )
    auto_count = sum(
        1
        for a in enabled_accounts
        if resolved.get(a.id, {}).get("source") == "auto"
    )
    return {
        "global_max_concurrency": lim.global_max_concurrency,
        "per_account_max_concurrency": lim.per_account_max_concurrency,
        "auto_distribute_concurrency": lim.auto_distribute_concurrency,
        "enabled_account_count": len(enabled_accounts),
        "auto_account_count": auto_count,
        "manual_account_count": manual_count,
        "snapshot": get_concurrency_snapshot(),
    }


class RotatorConcurrencyConfigRequest(BaseModel):
    global_max_concurrency: Any = None
    per_account_max_concurrency: Any = None
    auto_distribute_concurrency: Any = None


@protected_router.get("/config/rotator-concurrency")
async def get_rotator_concurrency_config(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """获取当前并发配置、分配概览与实时快照。"""
    return _build_rotator_concurrency_response(runtime_state)


@protected_router.put("/config/rotator-concurrency")
async def update_rotator_concurrency_config(
    req: RotatorConcurrencyConfigRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """更新并发上限与自动均分开关，并持久化到 config.yaml。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        update_configured_rotator_settings,
    )

    gmc = req.global_max_concurrency
    if gmc is not None:
        if isinstance(gmc, bool) or not isinstance(gmc, int) or gmc < 0:
            raise HTTPException(
                status_code=400,
                detail="global_max_concurrency 必须是 >= 0 的整数",
            )

    pmc = req.per_account_max_concurrency
    if pmc is not None:
        if isinstance(pmc, bool) or not isinstance(pmc, int) or pmc < 0:
            raise HTTPException(
                status_code=400,
                detail="per_account_max_concurrency 必须是 >= 0 的整数",
            )

    adc = req.auto_distribute_concurrency
    if adc is not None and not isinstance(adc, bool):
        raise HTTPException(
            status_code=400,
            detail="auto_distribute_concurrency 必须是布尔值",
        )

    try:
        update_configured_rotator_settings(
            global_max_concurrency=gmc,
            per_account_max_concurrency=pmc,
            auto_distribute_concurrency=adc,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    logger.info(
        "并发配置已更新: global_max_concurrency=%s, per_account_max_concurrency=%s, auto_distribute_concurrency=%s",
        gmc,
        pmc,
        adc,
    )
    return _build_rotator_concurrency_response(runtime_state)


@protected_router.get("/rotator/concurrency")
async def get_rotator_concurrency_status(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """获取调度器当前并发分配状态与实时快照。"""
    return _build_rotator_concurrency_response(runtime_state)


# ========== API Key 备注与密钥管理 ==========


class ApiKeyItemModel(BaseModel):
    name: str = "API Key"
    key: str = ""
    created_at: str | None = None
    allow_web_search: bool = True


class CreateApiKeyRequest(BaseModel):
    name: str = "API Key"
    key: str | None = None


class UpdateApiKeyRequest(BaseModel):
    name: str


class DeleteApiKeyBodyRequest(BaseModel):
    key: str


class RenameApiKeyBodyRequest(BaseModel):
    key: str
    name: str


@protected_router.get("/api-keys", response_model=list[ApiKeyItemModel])
async def list_api_keys() -> list[ApiKeyItemModel]:
    """获取 config.yaml 中配置的 API Keys 列表。"""
    from aistudio_api.application import search_settings
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_api_key_items,
    )

    items = get_configured_api_key_items()
    return [
        ApiKeyItemModel(
            name=item.get("name") or "API Key",
            key=item.get("key") or "",
            created_at=item.get("created_at") or None,
            allow_web_search=search_settings.get_key_web_search(item.get("key") or ""),
        )
        for item in items
    ]


@protected_router.post("/api-keys", response_model=ApiKeyItemModel)
async def create_api_key(req: CreateApiKeyRequest) -> ApiKeyItemModel:
    """在 config.yaml 中添加新的 API Key。"""
    import secrets
    from datetime import UTC, datetime

    new_key = (
        req.key.strip()
        if req.key and req.key.strip()
        else f"sk-aistudio-{secrets.token_hex(16)}"
    )
    created_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    name = req.name.strip() if req.name.strip() else "API Key"

    config_path = _resolve_config_path(None)
    content = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed = yaml.safe_load(content) or {}
    if not isinstance(parsed, dict):
        parsed = {}

    raw_keys = parsed.get("api_keys")
    new_list: list[dict[str, str]] = []
    if isinstance(raw_keys, list):
        for item in raw_keys:
            if isinstance(item, dict):
                new_list.append(
                    {
                        "name": str(item.get("name") or "API Key"),
                        "key": str(item.get("key") or ""),
                        "created_at": str(item.get("created_at") or ""),
                    }
                )
            elif isinstance(item, str) and item.strip():
                new_list.append(
                    {"name": "API Key", "key": item.strip(), "created_at": ""}
                )

    new_list.append({"name": name, "key": new_key, "created_at": created_at})
    parsed["api_keys"] = new_list

    atomic_write_text(
        config_path,
        yaml.dump(parsed, allow_unicode=True, sort_keys=False),
        mode=0o600,
    )
    invalidate_config_cache()

    logger.info("创建 API Key: 备注=%s, 前缀=%s", name, new_key[:8] + "...")
    return ApiKeyItemModel(name=name, key=new_key, created_at=created_at)


def _delete_api_key_value(key_value: str) -> dict[str, bool]:
    config_path = _resolve_config_path(None)
    content = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed = yaml.safe_load(content) or {}
    if not isinstance(parsed, dict):
        raise HTTPException(404, detail="未找到 API Key")

    raw_keys = parsed.get("api_keys")
    new_list: list[dict[str, str]] = []
    found = False
    if isinstance(raw_keys, list):
        for item in raw_keys:
            item_key = str(item.get("key") if isinstance(item, dict) else item).strip()
            if item_key == key_value:
                found = True
                continue
            if isinstance(item, dict):
                new_list.append(
                    {
                        "name": str(item.get("name") or "API Key"),
                        "key": item_key,
                        "created_at": str(item.get("created_at") or ""),
                    }
                )
            elif item_key:
                new_list.append({"name": "API Key", "key": item_key, "created_at": ""})

    if not found:
        raise HTTPException(404, detail="未找到该 API Key")

    parsed["api_keys"] = new_list
    atomic_write_text(
        config_path,
        yaml.dump(parsed, allow_unicode=True, sort_keys=False),
        mode=0o600,
    )
    invalidate_config_cache()

    logger.info("删除 API Key: 前缀=%s", key_value[:8] + "...")
    return {"ok": True}


def _rename_api_key_value(key_value: str, raw_name: str) -> ApiKeyItemModel:
    config_path = _resolve_config_path(None)
    content = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed = yaml.safe_load(content) or {}
    if not isinstance(parsed, dict):
        raise HTTPException(404, detail="未找到 API Key")

    raw_keys = parsed.get("api_keys")
    new_list: list[dict[str, str]] = []
    updated_item: ApiKeyItemModel | None = None
    new_name = raw_name.strip() if raw_name.strip() else "API Key"

    if isinstance(raw_keys, list):
        for item in raw_keys:
            item_key = str(item.get("key") if isinstance(item, dict) else item).strip()
            created = str(item.get("created_at") if isinstance(item, dict) else "")
            if item_key == key_value:
                updated_item = ApiKeyItemModel(
                    name=new_name, key=item_key, created_at=created or None
                )
                new_list.append(
                    {"name": new_name, "key": item_key, "created_at": created}
                )
            else:
                name_val = str(
                    item.get("name") if isinstance(item, dict) else "API Key"
                )
                new_list.append(
                    {"name": name_val, "key": item_key, "created_at": created}
                )

    if not updated_item:
        raise HTTPException(404, detail="未找到该 API Key")

    parsed["api_keys"] = new_list
    atomic_write_text(
        config_path,
        yaml.dump(parsed, allow_unicode=True, sort_keys=False),
        mode=0o600,
    )
    invalidate_config_cache()
    logger.info("更新 API Key 备注: 前缀=%s, 备注=%s", key_value[:8] + "...", new_name)
    return updated_item


@protected_router.post("/api-keys/delete")
async def delete_api_key_by_body(req: DeleteApiKeyBodyRequest) -> dict[str, bool]:
    """在 config.yaml 中删除指定 API Key（密钥经请求体传递，避免进入 URL 日志）。"""
    return _delete_api_key_value(req.key.strip())


class ToggleApiKeySearchRequest(BaseModel):
    key: str
    allow_web_search: bool | None = None


@protected_router.post("/api-keys/toggle-search")
async def toggle_api_key_search(req: ToggleApiKeySearchRequest) -> dict[str, object]:
    """切换单个 API Key 的联网搜索权限。"""
    from aistudio_api.application import search_settings

    val = search_settings.set_key_web_search(req.key, req.allow_web_search)
    return {"ok": True, "allow_web_search": val}


@protected_router.put("/api-keys/rename", response_model=ApiKeyItemModel)
async def update_api_key_name_by_body(
    req: RenameApiKeyBodyRequest,
) -> ApiKeyItemModel:
    """在 config.yaml 中更新指定 API Key 的备注名（密钥经请求体传递）。"""
    return _rename_api_key_value(req.key.strip(), req.name)


@protected_router.delete("/api-keys/{key_value:path}")
async def delete_api_key(key_value: str) -> dict[str, bool]:
    """在 config.yaml 中删除指定 API Key。"""
    return _delete_api_key_value(key_value)


@protected_router.put("/api-keys/{key_value:path}", response_model=ApiKeyItemModel)
async def update_api_key_name(
    key_value: str, req: UpdateApiKeyRequest
) -> ApiKeyItemModel:
    """在 config.yaml 中更新指定 API Key 的备注名。"""
    return _rename_api_key_value(key_value, req.name)


class MoonUpstreamUpdateRequest(BaseModel):
    enabled: bool | None = None
    base_url: str | None = None
    api_key: str | None = None
    prefix: str | None = None
    max_concurrency: int | None = None


@protected_router.get("/api/moon-upstream")
async def get_moon_upstream():
    """读取独立上游（moon）配置、并发统计与模型列表。"""
    from aistudio_api.application import moon_upstream

    return moon_upstream.get_ui_state()


@protected_router.put("/api/moon-upstream")
async def update_moon_upstream(req: MoonUpstreamUpdateRequest):
    """更新独立上游配置并持久化。"""
    from aistudio_api.application import moon_upstream

    moon_upstream.save_config(req.model_dump(exclude_none=True))
    return moon_upstream.get_ui_state()


class IndependentUpstreamCreateRequest(BaseModel):
    name: str | None = None
    enabled: bool = True
    base_url: str
    api_key: str = ""
    prefix: str
    max_concurrency: int = 1
    expose_native_wrappers: bool = False


class IndependentUpstreamUpdateRequest(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    base_url: str | None = None
    api_key: str | None = None
    prefix: str | None = None
    max_concurrency: int | None = None
    expose_native_wrappers: bool | None = None


@protected_router.get("/api/upstreams")
async def list_independent_upstreams():
    """列出全部独立上游配置、并发统计与模型。"""
    from aistudio_api.application import moon_upstream

    return {"upstreams": moon_upstream.list_ui_upstreams()}


@protected_router.post("/api/upstreams")
async def create_independent_upstream(req: IndependentUpstreamCreateRequest):
    """新增一个独立上游。"""
    from aistudio_api.application import moon_upstream

    try:
        item = moon_upstream.create_upstream(req.model_dump())
        return {"upstream": item, "upstreams": moon_upstream.list_ui_upstreams()}
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@protected_router.put("/api/upstreams/{upstream_id}")
async def update_independent_upstream(
    upstream_id: str, req: IndependentUpstreamUpdateRequest
):
    """更新指定独立上游配置。"""
    from aistudio_api.application import moon_upstream

    try:
        item = moon_upstream.update_upstream(
            upstream_id, req.model_dump(exclude_none=True)
        )
        return {"upstream": item, "upstreams": moon_upstream.list_ui_upstreams()}
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@protected_router.delete("/api/upstreams/{upstream_id}")
async def delete_independent_upstream(upstream_id: str):
    """删除指定独立上游。"""
    from aistudio_api.application import moon_upstream

    try:
        moon_upstream.delete_upstream(upstream_id)
        return {"ok": True, "upstreams": moon_upstream.list_ui_upstreams()}
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@protected_router.post("/api/upstreams/{upstream_id}/refresh")
async def refresh_independent_upstream(upstream_id: str):
    """重新拉取指定独立上游的模型列表。"""
    from aistudio_api.application import moon_upstream

    try:
        return await moon_upstream.refresh_upstream(upstream_id)
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": str(exc),
            "upstreams": moon_upstream.list_ui_upstreams(),
        }


@protected_router.post("/api/moon-upstream/refresh")
async def refresh_moon_upstream_models():
    """立即从独立上游拉取最新模型列表。"""
    from aistudio_api.application import moon_upstream

    t0 = time.monotonic()
    try:
        models = await moon_upstream.fetch_prefixed_models(force=True)
        return {
            "ok": True,
            "count": len(models),
            "models": models,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "state": moon_upstream.get_ui_state(),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": str(exc),
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "state": moon_upstream.get_ui_state(),
        }
