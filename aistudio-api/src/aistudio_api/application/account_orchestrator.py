"""Account failover and concurrency orchestration."""

from __future__ import annotations

import asyncio
import inspect
import os
import time

from aistudio_api.api.state import runtime_state
from aistudio_api.application.concurrency_limiter import (
    get_current_guard,
    is_account_capacity_available,
)
from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("orchestrator")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(1, int(raw.strip()))
    except ValueError:
        return default


# 失败后是否自动换号重试。**默认 1 = 不重试**：请求失败就直接返回错误，
# 由客户端（用户）自己决定何时再发。设成 2~5 才会自动换号重试。
# 注意：这里的「重试」只指「请求失败后换号再打一次」，
# 不影响 ensure_active_account 在请求前挑选可用账号。
MAX_RETRIES = _env_int("AISTUDIO_MAX_RETRIES", 1)

_switch_lock: asyncio.Lock | None = None
_switch_lock_loop: asyncio.AbstractEventLoop | None = None
_last_switch_time: float = 0.0


def _get_switch_lock() -> asyncio.Lock:
    global _switch_lock, _switch_lock_loop
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _switch_lock is None or _switch_lock_loop is not loop:
        _switch_lock = asyncio.Lock()
        _switch_lock_loop = loop
    return _switch_lock


def _is_session_bound_to_account(account_id: str) -> bool:
    """注册表目标、凭据路径、Cookie 代际、登录索引和权益一致时才能复用会话。"""
    account_service = runtime_state.account_service
    client = runtime_state.client
    if account_service is None or client is None or client.session is None:
        return False
    account = account_service.get_active_account()
    context = client.session.active_context
    if (
        account is None
        or account.id != account_id
        or not account.enabled
        or not isinstance(context, SessionContext)
        or not client.session.is_ready
        or not context.cookies
    ):
        return False
    auth_path = account_service.get_account_auth_path(account_id)
    if auth_path is None or context.auth_file != str(auth_path):
        return False
    from aistudio_api.infrastructure.account.cookie_parser import normalize_benefit_tier

    return bool(
        context.cookie_id == (account.cookie_id or "")
        and context.auth_user == (account.auth_user or "0")
        and normalize_benefit_tier(context.tier) == normalize_benefit_tier(account.tier)
    )


def _clear_gateway_context() -> None:
    """无可用目标时清空内存凭据，禁止旧的禁用会话继续被新请求使用。"""
    client = runtime_state.client
    if client is not None and client.session is not None:
        client.session.set_ready_context(SessionContext())


async def _ensure_bound_account(
    account_id: str, *, force_refresh: bool = False
) -> bool:
    """持有切号锁时完成实际会话交接，并验证激活结果。"""
    global _last_switch_time
    if not force_refresh and _is_session_bound_to_account(account_id):
        return True
    account_service = runtime_state.account_service
    client = runtime_state.client
    if account_service is None or client is None or client.session is None:
        _clear_gateway_context()
        return False
    account = account_service.get_account(account_id)
    if (
        account is None
        or not account.enabled
        or account_service.get_account_auth_path(account_id) is None
    ):
        _clear_gateway_context()
        return False
    try:
        result = await account_service.activate_account(account_id, client.session)
    except Exception:
        _clear_gateway_context()
        raise
    if result is None or not _is_session_bound_to_account(account_id):
        _clear_gateway_context()
        return False
    _last_switch_time = time.time()
    return True


async def _try_switch_account_with_id(
    model: str | None = None,
    failed_account_id: str | None = None,
    required_tiers: tuple[str, ...] | list[str] | None = None,
    *,
    is_session_expired: bool = False,
    expected_cookie_id: str | None = None,
    failed_account_ids: set[str] | list[str] | None = None,
    respect_capacity: bool = False,
) -> tuple[bool, str | None]:
    """尝试切换到下一个对目标 model 可用的账号并返回 `(是否成功, 选中的 account_id)`。"""
    global _last_switch_time
    entry_time = time.time()

    if model and not required_tiers:
        from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

        tiers = model_discovery.get_required_tiers(model)
        if tiers:
            required_tiers = tuple(tiers)

    from aistudio_api.infrastructure.account.cookie_parser import normalize_benefit_tier

    allowed_tier_keys = (
        {normalize_benefit_tier(t).lower() for t in required_tiers}
        if required_tiers
        else set()
    )

    # 乐观快速预检：若无需记录永久失效/短时隔离，且当前活跃账号已被并发请求切换至健康状态，直接免锁复用
    if failed_account_id and not is_session_expired:
        rotator = runtime_state.rotator
        account_service = runtime_state.account_service
        if rotator is not None and account_service is not None:
            cur_active = account_service.get_active_account()
            excluded_set = set(failed_account_ids or ())
            excluded_set.add(failed_account_id)
            if (
                cur_active
                and (
                    cur_active.id not in excluded_set
                    or (_last_switch_time >= entry_time and not respect_capacity)
                )
                and (
                    not allowed_tier_keys
                    or normalize_benefit_tier(cur_active.tier).lower()
                    in allowed_tier_keys
                )
                and rotator.is_account_available(cur_active.id, model=model)
                and (not respect_capacity or is_account_capacity_available(cur_active.id))
                and _is_session_bound_to_account(cur_active.id)
            ):
                return True, cur_active.id

    async with _get_switch_lock():
        rotator = runtime_state.rotator
        account_service = runtime_state.account_service
        client = runtime_state.client

        if (
            rotator is None
            or account_service is None
            or client is None
            or client.session is None
        ):
            _clear_gateway_context()
            return False, None

        current_active = account_service.get_active_account()
        current_id = current_active.id if current_active else None

        # 等待切号锁期间可能已重新导入，旧认证结果不得处罚新代际。
        if (
            failed_account_id
            and expected_cookie_id is not None
            and not account_service.is_cookie_generation_current(
                failed_account_id, expected_cookie_id
            )
        ):
            logger.info(
                "忽略等待切号锁期间过期的认证结果: account=%s", failed_account_id
            )
            if (
                current_active is not None
                and current_id
                and (
                    not allowed_tier_keys
                    or normalize_benefit_tier(current_active.tier).lower()
                    in allowed_tier_keys
                )
                and rotator.is_account_available(current_id, model=model)
                and (not respect_capacity or is_account_capacity_available(current_id))
            ):
                ok = await _ensure_bound_account(current_id)
                return (True, current_id) if ok else (False, None)
            # 忽略旧代际处罚，但仍须选择并绑定一个当前可用账号。
            failed_account_id = None
            is_session_expired = False

        # 当前代际的失效必须先记到失败账号，随后才能复用并发已切换的健康会话。
        if failed_account_id and is_session_expired:
            rotator.record_session_expired(failed_account_id, model=model)

        # 双重检查 1：如果已有并发协程在 entry_time 之后完成切号或在位自愈刷新，且当前账号对该模型可用，则直接复用
        excluded_ids = {aid for aid in (failed_account_ids or ()) if aid}
        if failed_account_id:
            excluded_ids.add(failed_account_id)
        if (
            _last_switch_time >= entry_time
            and current_id
            and (not respect_capacity or current_id not in excluded_ids)
            and (not is_session_expired or current_id != failed_account_id)
            and (
                not allowed_tier_keys
                or (
                    current_active
                    and normalize_benefit_tier(current_active.tier).lower()
                    in allowed_tier_keys
                )
            )
            and rotator.is_account_available(current_id, model=model)
            and (not respect_capacity or is_account_capacity_available(current_id))
        ):
            logger.info(
                "复用并发已切换账号: account=%s, model=%s",
                current_id,
                model,
            )
            ok = await _ensure_bound_account(current_id)
            return (True, current_id) if ok else (False, None)
        # 双重检查 2：如果已经由并发协程切换到了新账号，且新账号对当前 model 可用，则直接复用
        if (
            failed_account_id
            and current_id
            and current_id not in excluded_ids
            and (
                not allowed_tier_keys
                or (
                    current_active
                    and normalize_benefit_tier(current_active.tier).lower()
                    in allowed_tier_keys
                )
            )
            and rotator.is_account_available(current_id, model=model)
            and (not respect_capacity or is_account_capacity_available(current_id))
        ):
            logger.info(
                "复用并发已切换账号: account=%s, model=%s",
                current_id,
                model,
            )
            ok = await _ensure_bound_account(current_id)
            return (True, current_id) if ok else (False, None)
        next_account = await rotator.get_next_account(
            model=model,
            current_account_id=current_id,
            failed_account_id=failed_account_id,
            failed_account_ids=excluded_ids,
            required_tiers=required_tiers,
            is_session_expired=is_session_expired,
            respect_capacity=respect_capacity,
        )
        if next_account is None:
            if is_session_expired:
                logger.error(
                    "账号 %s 登录态失效且无备用账号可用",
                    failed_account_id,
                )
            else:
                logger.warning(
                    "无可用备用账号: model=%s, failed=%s",
                    model,
                    failed_account_id,
                )
            _clear_gateway_context()
            return False, None

        if (
            current_id is None
            or next_account.id != current_id
            or not _is_session_bound_to_account(next_account.id)
        ):
            activated = await _ensure_bound_account(next_account.id, force_refresh=True)
            if activated:
                rotator.clear_cooldown(next_account.id, model=model)
                _last_switch_time = time.time()
                logger.info(
                    "切换账号: %s -> %s (tier=%s), model=%s",
                    current_id,
                    next_account.id,
                    next_account.tier,
                    model,
                )
            return (True, next_account.id) if activated else (False, None)
        # 登录态失效严禁在原账号原地重试
        if is_session_expired and (
            failed_account_id == current_id or next_account.id == failed_account_id
        ):
            logger.error("账号 %s 登录态已失效，跳过原地重试", failed_account_id)
            _clear_gateway_context()
            return False, None

        # 单账号模式或所有其他账号均不可用时（非登录态失效，如偶发 403 鉴权波动），如果指定了 failed_account_id，强制刷新当前会话
        if failed_account_id and failed_account_id == current_id:
            logger.info(
                "无其他备用账号，重置当前会话: account=%s",
                current_id,
            )
            activated = await _ensure_bound_account(current_id, force_refresh=True)
            if activated:
                rotator.clear_cooldown(current_id, model=model)
                _last_switch_time = time.time()
            return (True, current_id) if activated else (False, None)
        if (
            current_id
            and (
                not allowed_tier_keys
                or (
                    current_active
                    and normalize_benefit_tier(current_active.tier).lower()
                    in allowed_tier_keys
                )
            )
            and rotator.is_account_available(current_id, model=model)
            and (not respect_capacity or is_account_capacity_available(current_id))
        ):
            ok = await _ensure_bound_account(current_id)
            return (True, current_id) if ok else (False, None)
        _clear_gateway_context()
        return False, None


async def try_switch_account(
    model: str | None = None,
    failed_account_id: str | None = None,
    required_tiers: tuple[str, ...] | list[str] | None = None,
    *,
    is_session_expired: bool = False,
    expected_cookie_id: str | None = None,
    failed_account_ids: set[str] | list[str] | None = None,
    respect_capacity: bool = False,
) -> bool:
    """尝试切换到下一个对目标 model 可用的账号。防止并发级联切号。"""
    ok, _ = await _try_switch_account_with_id(
        model=model,
        failed_account_id=failed_account_id,
        required_tiers=required_tiers,
        is_session_expired=is_session_expired,
        expected_cookie_id=expected_cookie_id,
        failed_account_ids=failed_account_ids,
        respect_capacity=respect_capacity,
    )
    return ok


async def _resolve_active_session_context(
    target_account_id: str | None = None,
) -> SessionContext | None:
    """解析并返回指定账号（或当前活跃账号）对应的内存 SessionContext 快照。"""
    client = runtime_state.client
    session = getattr(client, "session", None) if client is not None else None
    if not isinstance(session, GatewaySession):
        return None
    account_svc = runtime_state.account_service
    if account_svc is not None:
        acc_id = target_account_id
        if not acc_id:
            active_acc = account_svc.get_active_account()
            acc_id = active_acc.id if active_acc is not None else None
        if acc_id:
            auth_path = account_svc.get_account_auth_path(acc_id)
            if auth_path is not None:
                return await session.transition_to_account(
                    str(auth_path), force_refresh=False
                )
    if session.is_ready:
        return session.active_context
    return None


def _rotator_strategy() -> str:
    """读取 config.yaml 的 rotator.strategy（每次现读，支持热重载）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_rotator_settings,
    )

    try:
        cfg = get_configured_rotator_settings()
    except Exception:  # noqa: BLE001
        return "sticky"
    return str(cfg.get("strategy") or "sticky").strip().lower()


async def ensure_active_account(
    attempt: int, model: str | None = None
) -> SessionContext | None:
    """每次尝试核对真实会话绑定并返回 SessionContext 快照，权益不足时抢切，无可用账号时立即拒绝。"""
    from fastapi import HTTPException

    account_svc = runtime_state.account_service
    rotator = runtime_state.rotator
    current = account_svc.get_active_account() if account_svc else None
    guard = get_current_guard()
    allowed_tiers: set[str] | None = None
    tier_tuple: tuple[str, ...] | None = None

    async def _claim_and_resolve(
        candidate_id: str | None,
        *,
        required_tiers: tuple[str, ...] | None = None,
    ) -> SessionContext | None:
        if not candidate_id:
            return await _resolve_active_session_context()
        if guard is None:
            return await _resolve_active_session_context(candidate_id)

        busy_ids: set[str] = set()
        last_reason = ""
        last_retry = 1
        cur_id: str | None = candidate_id
        max_hops = max(2, len(account_svc.list_accounts()) + 1 if account_svc else 2)
        for _ in range(max_hops):
            if not cur_id:
                break
            ok, reason, retry_after = guard.acquire_account(cur_id)
            if ok:
                return await _resolve_active_session_context(cur_id)
            busy_ids.add(cur_id)
            last_reason = reason
            last_retry = max(1, retry_after)
            logger.info("账号 %s 并发或频率已满（%s），尝试分流其他可用账号", cur_id, reason)
            switched, picked_id = await _try_switch_account_with_id(
                model=model,
                failed_account_id=cur_id,
                required_tiers=required_tiers,
                failed_account_ids=busy_ids,
                respect_capacity=True,
            )
            if not switched:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": f"{last_reason}，且账号池暂无空闲可用账号，请稍后重试。",
                        "type": "rate_limit_error",
                    },
                    headers={"Retry-After": str(last_retry)},
                )
            if picked_id:
                cur_id = picked_id
            else:
                next_acc = account_svc.get_active_account() if account_svc else None
                cur_id = next_acc.id if next_acc else None
        raise HTTPException(
            status_code=429,
            detail={
                "message": f"{last_reason or '账号并发或频率已达上限'}，请稍后重试。",
                "type": "rate_limit_error",
            },
            headers={"Retry-After": str(last_retry)},
        )

    # 核心拦截：检测目标模型是否为 Paid 模型且当前账号层级不满足要求（含重试期间被并发请求切到 Free 的场景）
    if model:
        from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

        if model_discovery.is_paid_model(model):
            req_tier = model_discovery.get_required_tier(model)
            req_tiers = model_discovery.get_required_tiers(model)
            from aistudio_api.infrastructure.account.cookie_parser import (
                normalize_benefit_tier,
            )

            allowed_tiers = (
                {normalize_benefit_tier(t).lower() for t in req_tiers}
                if req_tiers
                else (
                    {"pro", "ultra", "ultra_20x"}
                    if req_tier == "Pro"
                    else {"ultra", "ultra_20x"}
                )
            )
            from aistudio_api.infrastructure.account.account_store import (
                is_account_allowed_for_source,
            )

            tier_tuple = tuple(req_tiers) if req_tiers else tuple(allowed_tiers)
            cur_tier = normalize_benefit_tier(current.tier if current else None)
            if (
                not current
                or cur_tier.lower() not in allowed_tiers
                or not is_account_allowed_for_source(
                    getattr(current, "route_scope", "both"),
                    model=model,
                    model_route_scopes=getattr(current, "model_route_scopes", None),
                )
            ):
                logger.info(
                    "模型 %s 要求 %s 订阅，当前账号 %s (%s)，切换至对应等级账号",
                    model,
                    req_tier,
                    current.id if current else "none",
                    cur_tier,
                )
                switched, picked_id = await _try_switch_account_with_id(
                    model=model,
                    required_tiers=tier_tuple,
                    respect_capacity=(guard is not None),
                )
                if not switched:
                    if guard is not None and rotator is not None:
                        raw_eligible = rotator._get_eligible_candidates(
                            model=model, required_tiers=tier_tuple
                        )
                        if any(not is_account_capacity_available(a.id) for a, _ in raw_eligible):
                            raise HTTPException(
                                status_code=429,
                                detail={
                                    "message": f"模型 '{model}' 可用的付费账号当前并发或请求频率均已达上限，请稍后重试。",
                                    "type": "rate_limit_error",
                                },
                                headers={"Retry-After": "1"},
                            )
                    logger.warning(
                        "模型 %s 要求 %s 订阅，当前无可用对应等级账号",
                        model,
                        req_tier,
                    )
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "message": f"模型 '{model}' 需要 Google AI Studio {req_tier} 订阅，当前账号池中无就绪的付费账号。",
                            "type": "permission_denied",
                        },
                    )
                if not picked_id and account_svc is not None:
                    picked_acc = account_svc.get_active_account()
                    picked_id = picked_acc.id if picked_acc else None
                return await _claim_and_resolve(picked_id, required_tiers=tier_tuple)

    if (
        current is not None
        and rotator is not None
        and model
        and attempt == 0
        and _rotator_strategy() in ("round_robin", "round-robin", "rr", "per_model_round_robin")
    ):
        # 分模型严格轮换：取号、绑定与上下文快照都在切号锁内完成，避免并发协程互相踩踏。
        picked_id: str | None = None
        async with _get_switch_lock():
            latest = account_svc.get_active_account() if account_svc else None
            best = await rotator.get_next_account(
                model=model,
                current_account_id=latest.id if latest else current.id,
                required_tiers=tier_tuple,
                respect_capacity=guard is not None,
            )
            if best is not None:
                need_refresh = latest is None or latest.id != best.id or not _is_session_bound_to_account(best.id)
                if not need_refresh or await _ensure_bound_account(
                    best.id, force_refresh=(latest is None or latest.id != best.id)
                ):
                    if latest is None or latest.id != best.id:
                        logger.info(
                            "分模型轮换: %s -> %s, model=%s",
                            latest.id if latest else current.id,
                            best.id,
                            model,
                        )
                    picked_id = best.id
        if picked_id:
            return await _claim_and_resolve(picked_id, required_tiers=tier_tuple)

    if (
        current is not None
        and rotator is not None
        and rotator.is_account_available(current.id, model=model)
    ):
        if _is_session_bound_to_account(current.id):
            return await _claim_and_resolve(current.id, required_tiers=tier_tuple)
        sync_target_id: str | None = None
        async with _get_switch_lock():
            from aistudio_api.infrastructure.account.cookie_parser import (
                normalize_benefit_tier,
            )

            # 等锁期间目标可能变化，只为最新且可用的注册表目标同步凭据，并在锁内取回快照。
            current = account_svc.get_active_account() if account_svc else None
            if (
                current is not None
                and (
                    not allowed_tiers
                    or normalize_benefit_tier(current.tier).lower() in allowed_tiers
                )
                and rotator.is_account_available(current.id, model=model)
            ):
                logger.info(
                    "同步注册表与实际会话: account=%s, 尝试=%d",
                    current.id,
                    attempt + 1,
                )
                if await _ensure_bound_account(current.id):
                    sync_target_id = current.id
                # 当前账号凭据损坏时退出锁，继续尝试健康备用账号。
        if sync_target_id:
            return await _claim_and_resolve(sync_target_id, required_tiers=tier_tuple)

    switched, picked_after_id = await _try_switch_account_with_id(
        model=model,
        failed_account_id=current.id if current else None,
        required_tiers=tier_tuple,
        respect_capacity=guard is not None,
    )
    if not switched:
        # 区分「账号全部并发/频率占满(429)」与「无健康可用账号(503)」
        if guard is not None and rotator is not None:
            raw_eligible = rotator._get_eligible_candidates(
                model=model, required_tiers=tier_tuple
            )
            if any(not is_account_capacity_available(a.id) for a, _ in raw_eligible):
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": "当前可用账号并发或请求频率均已达上限，请稍后重试。",
                        "type": "rate_limit_error",
                    },
                    headers={"Retry-After": "1"},
                )
        raise HTTPException(503, detail="No available accounts for this request.")
    if not picked_after_id and account_svc is not None:
        picked_after = account_svc.get_active_account()
        picked_after_id = picked_after.id if picked_after else None
    return await _claim_and_resolve(picked_after_id, required_tiers=tier_tuple)


def record_rotator_event(
    event: str,
    model: str | None = None,
    usage: dict[str, object] | None = None,
    account_id: str | None = None,
    message: str | None = None,
) -> None:
    """记录指定账号事件；未指定时沿用活跃账号，显式未知目标不能回退。

    ``message`` 只在 ``rate_limited`` 时有意义：用来从 Google 的 429 文案里
    解析「resets in X hours」并据此设置冷却时长。
    """
    rotator = runtime_state.rotator
    if not rotator:
        return
    account_service = runtime_state.account_service
    if account_id is not None:
        if not account_id or (
            account_service is not None
            and account_service.get_account(account_id) is None
        ):
            return
        target_account_id = account_id
    else:
        account = account_service.get_active_account() if account_service else None
        if account is None:
            return
        target_account_id = account.id
    if event == "success":
        rotator.record_success(target_account_id, model=model, usage=usage)
    elif event == "rate_limited":
        rotator.record_rate_limited(target_account_id, model=model, message=message)
    elif event == "auth_error":
        rotator.record_auth_error(target_account_id, model=model)
    elif event == "error":
        rotator.record_error(target_account_id, model=model)


def _pick_duplicate_survivor(group: list[object]) -> object:
    """在同一邮箱的重复账号中选择保留最健康/最新一条。"""
    rotator = runtime_state.rotator

    def _rank(acc: object) -> tuple[bool, bool, float, str, str]:
        acc_id = str(getattr(acc, "id", "") or "")
        enabled = bool(getattr(acc, "enabled", False))
        st = rotator.get_account_stats(acc_id) if rotator and acc_id else None
        healthy = not bool(
            st and getattr(st, "session_expired", False) is True
        )
        rotated = float(getattr(acc, "last_rotated_at", 0.0) or 0.0)
        created = str(getattr(acc, "created_at", "") or "")
        last_used = str(getattr(acc, "last_used", "") or "")
        return (enabled, healthy, rotated, created, last_used)

    return max(group, key=_rank)


async def _rebind_session_after_delete(
    account_service: object,
    rotator: object | None,
    client: object | None,
    deleted_ids: set[str],
    deleted_paths: set[str],
) -> None:
    """删号后若活跃会话受影响，自动交接到健康备用账号或清空会话。"""
    session = getattr(client, "session", None) if client is not None else None
    active_acc = account_service.get_active_account()
    active_id = active_acc.id if active_acc is not None else None
    ctx = getattr(session, "active_context", None) if session is not None else None
    ctx_file = str(getattr(ctx, "auth_file", "") or "")
    affected = (
        active_id is None
        or active_id in deleted_ids
        or (ctx_file and any(p and p == ctx_file for p in deleted_paths))
    )
    if not affected:
        return

    next_acc = None
    if rotator is not None and hasattr(rotator, "get_next_account"):
        next_res = rotator.get_next_account(current_account_id=None)
        if inspect.isawaitable(next_res):
            next_acc = await next_res
    if next_acc is None or not getattr(next_acc, "id", None):
        raw_accounts = account_service.list_accounts()
        accounts = raw_accounts if isinstance(raw_accounts, list) else []
        next_acc = next((a for a in accounts if getattr(a, "enabled", False)), None)

    if next_acc is not None:
        if hasattr(account_service, "set_active_account"):
            account_service.set_active_account(next_acc.id)
        if session is not None and hasattr(session, "switch_auth"):
            next_path = account_service.get_account_auth_path(next_acc.id)
            res = session.switch_auth(str(next_path) if next_path else None)
            if inspect.isawaitable(res):
                await res
            if hasattr(session, "ensure_ready"):
                ready_res = session.ensure_ready()
                if inspect.isawaitable(ready_res):
                    await ready_res
        return

    _clear_gateway_context()
    if session is not None and hasattr(session, "switch_auth"):
        res = session.switch_auth(None)
        if inspect.isawaitable(res):
            await res


async def purge_unusable_account(
    account_id: str,
    *,
    reason: str = "session_expired",
    expected_cookie_id: str | None = None,
    account_service: object | None = None,
    rotator: object | None = None,
    client: object | None = None,
) -> bool:
    """在确认凭据代际仍一致的前提下，自动删除不可用账号并交接活跃会话。"""
    if not account_id:
        return False
    async with _get_switch_lock():
        svc = account_service or runtime_state.account_service
        rot = rotator if rotator is not None else runtime_state.rotator
        cli = client if client is not None else runtime_state.client
        if svc is None:
            return False

        acc = svc.get_account(account_id)
        if acc is None:
            if rot is not None and hasattr(rot, "remove_account"):
                rot.remove_account(account_id)
            return False

        if expected_cookie_id is not None and not svc.is_cookie_generation_current(
            account_id, expected_cookie_id
        ):
            logger.info("忽略过期代际的自动删号请求: account=%s", account_id)
            return False

        auth_path = svc.get_account_auth_path(account_id)
        deleted_paths = {str(auth_path)} if auth_path else set()
        deleted = bool(svc.delete_account(account_id))
        if rot is not None and hasattr(rot, "remove_account"):
            rot.remove_account(account_id)
        if deleted:
            logger.warning(
                "已自动删除不可用账号: id=%s, email=%s, reason=%s",
                account_id,
                getattr(acc, "email", None) or "-",
                reason,
            )
            await _rebind_session_after_delete(
                svc, rot, cli, {account_id}, deleted_paths
            )
        return deleted


async def purge_existing_unusable_accounts(
    *,
    probe_sessions: bool = False,
    account_service: object | None = None,
    rotator: object | None = None,
    client: object | None = None,
) -> list[str]:
    """清理库中已失效、缺凭据或同邮箱重复的账号。"""
    from aistudio_api.infrastructure.account.cookie_parser import (
        load_cookies_from_auth_file,
        probe_aistudio_session,
    )

    svc = account_service or runtime_state.account_service
    rot = rotator if rotator is not None else runtime_state.rotator
    cli = client if client is not None else runtime_state.client
    if svc is None:
        return []

    raw_accounts = svc.list_accounts()
    accounts = list(raw_accounts) if isinstance(raw_accounts, list) else []
    if not accounts:
        return []

    targets: dict[str, tuple[str, str]] = {}
    survivors_by_email: dict[str, list[object]] = {}

    for acc in accounts:
        cid = str(getattr(acc, "cookie_id", None) or "")
        apath = svc.get_account_auth_path(acc.id)
        cdict = load_cookies_from_auth_file(apath) if apath else {}
        if not cdict:
            targets[acc.id] = ("empty_cookies", cid)
            continue
        st = rot.get_account_stats(acc.id) if rot is not None else None
        if st is not None and getattr(st, "session_expired", False) is True:
            targets[acc.id] = ("session_expired", cid)
            continue
        norm_email = str(getattr(acc, "email", None) or "").strip().lower()
        if norm_email:
            survivors_by_email.setdefault(norm_email, []).append(acc)

    for norm_email, group in survivors_by_email.items():
        if len(group) <= 1:
            continue
        keep = _pick_duplicate_survivor(group)
        for acc in group:
            if acc.id != keep.id:
                targets[acc.id] = (
                    f"duplicate_email:{norm_email}",
                    str(getattr(acc, "cookie_id", None) or ""),
                )

    if probe_sessions:
        sem = asyncio.Semaphore(4)
        to_probe = [
            (acc.id, str(getattr(acc, "cookie_id", None) or ""), svc.get_account_auth_path(acc.id))
            for acc in accounts
            if acc.id not in targets and getattr(acc, "enabled", False)
        ]

        async def _probe_one(aid: str, cid: str, apath: object) -> tuple[str, str, bool, str]:
            cdict = load_cookies_from_auth_file(apath) if apath else {}
            if not cdict:
                return aid, cid, False, "no_cookies"
            async with sem:
                alive, reason = await probe_aistudio_session(cdict)
                return aid, cid, alive, reason

        probe_results = await asyncio.gather(
            *(_probe_one(aid, cid, apath) for aid, cid, apath in to_probe)
        )
        for aid, cid, alive, reason in probe_results:
            if not alive:
                targets[aid] = (f"probe_{reason}", cid)

    deleted_ids: list[str] = []
    for aid, (reason, cid) in targets.items():
        if await purge_unusable_account(
            aid,
            reason=reason,
            expected_cookie_id=cid,
            account_service=svc,
            rotator=rot,
            client=cli,
        ):
            deleted_ids.append(aid)
    return deleted_ids


__all__ = [
    "MAX_RETRIES",
    "ensure_active_account",
    "purge_existing_unusable_accounts",
    "purge_unusable_account",
    "record_rotator_event",
    "try_switch_account",
]
