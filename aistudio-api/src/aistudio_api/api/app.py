"""FastAPI application entrypoint."""

from __future__ import annotations

import argparse
import os
import asyncio
import re
import secrets
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from aistudio_api.application.api_service_gemini import classify_gemini_error_payload
from aistudio_api.application import request_log
from aistudio_api.config import ensure_web_password_initialized, settings
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_defaults import (
    get_configured_logging_settings,
)
from aistudio_api.infrastructure.utils.logger import (
    dump_request_exchange,
    get_log_level,
    get_logger,
    is_dump_requests_enabled,
    is_dump_to_file_enabled,
    setup_logging,
)

from .dependencies import require_api_key, require_web_auth
from .routes_accounts import router as accounts_router
from .routes_gemini import router as gemini_router
from .routes_models import router as models_router
from .routes_openai import router as openai_router
from .routes_system import (
    protected_router as system_protected_router,
    public_router as system_public_router,
)
from .state import runtime_state

_log_cfg = get_configured_logging_settings()
setup_logging(str(_log_cfg.get("level", "INFO")))
logger = get_logger("server")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 真实服务运行时确保管理密码已初始化（fail-closed）；pytest 环境下保持
    # settings.web_password 默认值，避免依赖“未设密码”的既有单测被意外改写。
    if "pytest" not in sys.modules:
        ensure_web_password_initialized(settings)

    from aistudio_api.infrastructure.waa.daemon import (
        ensure_signer_ready,
        stop_signer_daemon,
    )

    # 启动时预热本地 WAA IPC 签名子进程
    await ensure_signer_ready()

    # 安装 HTTP/2 PING 心跳：上游对空闲连接约 125 秒超时，
    # 工具包裹模式等待首字节会踩线，靠 PING 帧保活。
    try:
        from aistudio_api.infrastructure.gateway import h2_heartbeat

        h2_heartbeat.install()
    except Exception as exc:  # noqa: BLE001
        logger.warning("安装 HTTP/2 心跳失败: %s", exc)

    # 恢复持久化的请求历史（重启不丢）
    try:
        from aistudio_api.application import request_log

        request_log.load()
    except Exception as exc:  # noqa: BLE001
        logger.warning("加载请求历史失败: %s", exc)

    # 恢复「按模型重放缓存」
    try:
        from aistudio_api.application import response_cache

        response_cache.load()
    except Exception as exc:  # noqa: BLE001
        logger.warning("加载响应缓存失败: %s", exc)

    # 恢复 OpenAI 工具调用 thoughtSignature 缓存（重启不丢失签名）
    try:
        from aistudio_api.application import openai_compat

        openai_compat.load_tool_cache()
    except Exception as exc:  # noqa: BLE001
        logger.warning("加载工具签名缓存失败: %s", exc)

    from aistudio_api.application.account_rotator import init_rotator
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    client = AIStudioClient()
    runtime_state.client = client

    # 初始化账号管理服务
    account_store = AccountStore()
    account_service = AccountService(account_store)
    runtime_state.account_service = account_service

    # 初始化黏性账号调度器
    rotator = init_rotator(account_store)
    runtime_state.rotator = rotator

    # 启动时清理已标记失效、凭据缺失或同邮箱重复的旧账号
    from aistudio_api.application.account_orchestrator import (
        purge_existing_unusable_accounts,
        purge_unusable_account,
    )

    try:
        purged_ids = await purge_existing_unusable_accounts(probe_sessions=False)
        if purged_ids:
            logger.info("启动清理不可用账号完成: 数量=%d, ids=%s", len(purged_ids), purged_ids)
    except Exception as exc:  # noqa: BLE001
        logger.warning("启动清理不可用账号失败: %s", exc)

    active_auth_path = account_store.get_active_auth_path()
    if active_auth_path is not None:
        await client.switch_auth(str(active_auth_path))
    logger.info(
        "服务启动完成: port=%d, 账号数=%d",
        settings.port,
        len(account_store.list_accounts()),
    )
    logger.debug(
        "账号列表: %s",
        [
            f"{a.id}(u/{a.auth_user},tier={a.tier},enabled={a.enabled})"
            for a in account_store.list_accounts()
        ],
    )

    async def _auto_refresh_tiers() -> None:
        import httpx

        from aistudio_api.infrastructure.account.cookie_parser import (
            load_cookies_from_auth_file,
            probe_account_benefit_tier,
            probe_account_email,
        )

        now_ts = time.time()
        accounts_to_check = [
            a
            for a in account_store.list_accounts()
            if not a.email
            or (a.tier_checked_at is None)
            or (now_ts - (a.tier_checked_at or 0) > 86400 * 3)
        ]
        if not accounts_to_check:
            return

        logger.info("校验账号邮箱与订阅等级: 待检测=%d", len(accounts_to_check))
        upgraded_count = 0
        checked_count = 0
        sem = asyncio.Semaphore(4)

        async with httpx.AsyncClient(
            timeout=8.0,
            proxy=settings.proxy_url,
            trust_env=not bool(settings.proxy_url),
            follow_redirects=True,
        ) as probe_client:

            async def _check_one(a):
                nonlocal checked_count, upgraded_count
                apath = account_store.get_auth_path(a.id)
                if not apath:
                    return
                async with sem:
                    try:
                        cdict = load_cookies_from_auth_file(apath)
                        if not cdict:
                            return
                        if not a.email:
                            em = await probe_account_email(
                                cdict,
                                auth_user=a.auth_user or "0",
                                client=probe_client,
                            )
                            if em:
                                account_store.update_account_email(a.id, em)
                        old_tier = a.tier or "Free"
                        probed_tier = await probe_account_benefit_tier(
                            cdict,
                            auth_user=a.auth_user or "0",
                            client=probe_client,
                            default=None,
                        )
                        if probed_tier is None:
                            logger.debug(
                                "账号 %s (u/%s) 订阅等级探测未成功，保留原等级 %s",
                                a.id,
                                a.auth_user,
                                old_tier,
                            )
                            return
                        checked_count += 1
                        resolved_tier = (
                            "Ultra_20X"
                            if old_tier == "Ultra_20X" and probed_tier == "Ultra"
                            else probed_tier
                        )
                        account_store.update_account_tier(
                            a.id, resolved_tier, checked_at=now_ts
                        )
                        if resolved_tier != old_tier:
                            if old_tier == "Free" and resolved_tier != "Free":
                                upgraded_count += 1
                            logger.info(
                                "账号订阅等级更新: id=%s (u/%s) %s -> %s",
                                a.id,
                                a.auth_user,
                                old_tier,
                                resolved_tier,
                            )
                    except Exception as e:
                        logger.debug("账号 %s 订阅检测失败: %s", a.id, e)

            await asyncio.gather(*(_check_one(a) for a in accounts_to_check))

        logger.info(
            "账号校验完成: 已检测=%d, 付费升级=%d",
            checked_count,
            upgraded_count,
        )

    async def _cookie_rotation_loop() -> None:
        """后台定时轮换账号滚动 Cookie (__Secure-1PSIDTS / SIDCC)，间隔 7 分钟。"""
        import httpx

        from aistudio_api.infrastructure.account.cookie_parser import (
            compute_session_anchor,
            has_dbsc_cookies,
            load_cookies_from_auth_file,
            probe_aistudio_session,
        )
        from aistudio_api.infrastructure.browser import embedded_browser_manager

        await asyncio.sleep(5.0)
        external_keepalive = (
            os.getenv("EGG_RELAY_DESKTOP", "").strip() == "1"
            or os.getenv("AISTUDIO_EXTERNAL_KEEPALIVE", "").strip() == "1"
        )
        while True:
            try:
                now_ts = time.time()
                seen_anchors: set[tuple[str, str]] = set()
                accounts = account_store.list_accounts()
                async with httpx.AsyncClient(
                    timeout=15.0,
                    proxy=settings.proxy_url,
                    trust_env=not bool(settings.proxy_url),
                    follow_redirects=False,
                ) as rot_client:
                    for acc in accounts:
                        cookie_id = acc.cookie_id or ""
                        st = rotator.get_account_stats(acc.id)
                        if st and getattr(st, "session_expired", False) is True:
                            if embedded_browser_manager.can_auto_recover(acc):
                                embedded_browser_manager.trigger_background_recovery(
                                    account_service=account_service,
                                    rotator=rotator,
                                    client=client,
                                )
                                continue
                            if external_keepalive:
                                continue
                            await purge_unusable_account(
                                acc.id,
                                reason="session_expired",
                                expected_cookie_id=cookie_id,
                            )
                            continue
                        if not acc.enabled:
                            continue
                        last_rot = acc.last_rotated_at or 0.0
                        if last_rot and (now_ts - last_rot < 420.0):
                            continue
                        apath = account_store.get_auth_path(acc.id)
                        if not apath:
                            continue
                        cdict = load_cookies_from_auth_file(apath)
                        if not cdict:
                            await purge_unusable_account(
                                acc.id,
                                reason="empty_cookies",
                                expected_cookie_id=cookie_id,
                            )
                            continue
                        # 同源 Cookie 不同导入代际分别轮换，且在异步操作前保存代际。
                        anchor = compute_session_anchor(cdict)
                        if anchor:
                            session_key = (anchor, cookie_id)
                            if session_key in seen_anchors:
                                continue
                            seen_anchors.add(session_key)
                        is_dbsc = has_dbsc_cookies(cdict)
                        # DBSC 设备绑定凭据 (__Secure-1PSIDRTS / 3PSIDRTS) 只能由原浏览器环境原生续期，
                        # 禁止用 httpx(Firefox UA、无设备签名) 抢跑 RotateCookies，避免加速 401/风控踢出；
                        # 改为只读探活，发现登录态失效后标记 session_expired 并交由托管浏览器续期。
                        if is_dbsc:
                            can_recover = embedded_browser_manager.can_auto_recover(acc)
                            logger.debug(
                                "账号 %s 含 DBSC 设备绑定凭据 (__Secure-1PSIDRTS)，跳过 httpx RotateCookies 并执行只读探活 (can_recover=%s, external_keepalive=%s)",
                                acc.id,
                                can_recover,
                                external_keepalive,
                            )
                            alive, reason = await probe_aistudio_session(
                                cdict, client=rot_client
                            )
                            if not account_service.is_cookie_generation_current(
                                acc.id, cookie_id
                            ):
                                continue
                            if not alive:
                                rotator.record_session_expired(acc.id)
                                if can_recover:
                                    logger.warning(
                                        "账号 %s (DBSC) 只读探活失效 (%s)，标记 session_expired 并触发内置浏览器后台重拉",
                                        acc.id,
                                        reason,
                                    )
                                    embedded_browser_manager.trigger_background_recovery(
                                        account_service=account_service,
                                        rotator=rotator,
                                        client=client,
                                    )
                                    continue
                                if external_keepalive:
                                    logger.warning(
                                        "账号 %s (DBSC) 只读探活失效 (%s)，标记 session_expired 并暂不删号，等待桌面端/外部内置浏览器续期",
                                        acc.id,
                                        reason,
                                    )
                                    continue
                                logger.warning(
                                    "账号 %s 含 Chrome/Edge 设备绑定凭据 (__Secure-1PSIDRTS)，仅靠 httpx RotateCookies 无法续期，建议改用「内置浏览器登录」或 Firefox 导入",
                                    acc.id,
                                )
                                await purge_unusable_account(
                                    acc.id,
                                    reason=f"probe_{reason}",
                                    expected_cookie_id=cookie_id,
                                )
                            continue
                        before_ts = cdict.get("__Secure-1PSIDTS", "")
                        rot_res = await account_service.rotate_account_cookies(
                            acc.id, client.session, client=rot_client
                        )
                        if rot_res.get(
                            "stale"
                        ) is True or not account_service.is_cookie_generation_current(
                            acc.id, cookie_id
                        ):
                            continue
                        status_code = rot_res.get("status", 0)
                        if status_code == 401 or rot_res.get("skipped") == "missing_seed":
                            alive, reason = await probe_aistudio_session(
                                cdict, client=rot_client
                            )
                            if not account_service.is_cookie_generation_current(
                                acc.id, cookie_id
                            ):
                                continue
                            if not alive:
                                rotator.record_session_expired(acc.id)
                                if embedded_browser_manager.can_auto_recover(acc):
                                    logger.warning(
                                        "账号 %s 会话需续期 (%s)，暂不删除，交由内置浏览器后台重拉",
                                        acc.id,
                                        reason,
                                    )
                                    embedded_browser_manager.trigger_background_recovery(
                                        account_service=account_service,
                                        rotator=rotator,
                                        client=client,
                                    )
                                    continue
                                if external_keepalive:
                                    logger.warning(
                                        "账号 %s 会话需续期 (%s)，暂不删除，等待桌面端/外部内置浏览器续期",
                                        acc.id,
                                        reason,
                                    )
                                    continue
                                if is_dbsc:
                                    logger.warning(
                                        "账号 %s 含 Chrome/Edge 设备绑定凭据 (__Secure-1PSIDRTS)，仅靠 httpx RotateCookies 无法续期，建议改用「内置浏览器登录」或 Firefox 导入",
                                        acc.id,
                                    )
                                await purge_unusable_account(
                                    acc.id,
                                    reason=f"probe_{reason}",
                                    expected_cookie_id=cookie_id,
                                )
                            continue
                        new_cdict = rot_res.get("cookies")
                        after_ts = (
                            new_cdict.get("__Secure-1PSIDTS", "")
                            if isinstance(new_cdict, dict)
                            else ""
                        )
                        if (
                            status_code == 200
                            and before_ts
                            and after_ts
                            and before_ts == after_ts
                        ):
                            alive, reason = await probe_aistudio_session(
                                new_cdict if isinstance(new_cdict, dict) else cdict,
                                client=rot_client,
                            )
                            if not account_service.is_cookie_generation_current(
                                acc.id, cookie_id
                            ):
                                continue
                            if not alive:
                                rotator.record_session_expired(acc.id)
                                if embedded_browser_manager.can_auto_recover(acc):
                                    logger.warning(
                                        "账号 %s 会话需续期 (%s)，暂不删除，交由内置浏览器后台重拉",
                                        acc.id,
                                        reason,
                                    )
                                    embedded_browser_manager.trigger_background_recovery(
                                        account_service=account_service,
                                        rotator=rotator,
                                        client=client,
                                    )
                                    continue
                                if external_keepalive:
                                    logger.warning(
                                        "账号 %s 会话需续期 (%s)，暂不删除，等待桌面端/外部内置浏览器续期",
                                        acc.id,
                                        reason,
                                    )
                                    continue
                                if is_dbsc:
                                    logger.warning(
                                        "账号 %s 含 Chrome/Edge 设备绑定凭据 (__Secure-1PSIDRTS)，仅靠 httpx RotateCookies 无法续期，建议改用「内置浏览器登录」或 Firefox 导入",
                                        acc.id,
                                    )
                                await purge_unusable_account(
                                    acc.id,
                                    reason=f"probe_{reason}",
                                    expected_cookie_id=cookie_id,
                                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug("后台 Cookie 轮换巡检异常: %s", e)
            await asyncio.sleep(60.0)

    async def _embedded_browser_keepalive_loop() -> None:
        """后台巡检内置浏览器持久化 Profile，每 60 秒按需无头重拉并同步 Cookie。"""
        from aistudio_api.infrastructure.browser import embedded_browser_manager

        await asyncio.sleep(8.0)
        while True:
            try:
                await embedded_browser_manager.run_keepalive_tick(
                    account_service=account_service,
                    rotator=rotator,
                    client=client,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("内置浏览器后台保活巡检异常: %s", exc)
            await asyncio.sleep(60.0)

    tier_task = asyncio.create_task(_auto_refresh_tiers())
    rotate_task = asyncio.create_task(_cookie_rotation_loop())
    embedded_browser_task = asyncio.create_task(_embedded_browser_keepalive_loop())

    yield
    logger.info("正在关闭服务")
    # 关闭前把请求历史与工具签名缓存刷盘，避免丢掉最后几秒的记录
    try:
        from aistudio_api.application import request_log

        request_log.save(force=True)
        logger.info("请求历史已保存: %s", request_log.storage_path())
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存请求历史失败: %s", exc)
    try:
        from aistudio_api.application import openai_compat

        openai_compat.save_tool_cache(force=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存工具签名缓存失败: %s", exc)
    for bg_task in (tier_task, rotate_task, embedded_browser_task):
        if bg_task and not bg_task.done():
            bg_task.cancel()
    try:
        from aistudio_api.infrastructure.browser import embedded_browser_manager

        await embedded_browser_manager.shutdown()
    except Exception as exc:
        logger.debug("关闭内置浏览器异常: %s", exc)
    if client:
        try:
            await client.close()
        except Exception as e:
            logger.debug("关闭客户端异常: %s", e)
    await stop_signer_daemon()
    runtime_state.client = None
    runtime_state.account_service = None
    runtime_state.rotator = None


app = FastAPI(title="AI Studio API", lifespan=lifespan)

# CORS：SillyTavern 等前端插件从别的端口（如 8000）调用本服务时需要跨域许可。
# 用 Bearer token 鉴权，不依赖 Cookie，所以不需要 allow_credentials。
#
# 安全策略：
# - 显式配置 AISTUDIO_CORS_ORIGINS 且不为 "*" 时，按配置白名单放行；
# - 默认（未配置或配置为 "*"）仅对推理/健康路由（/v1/、/v1beta/、/health）保留
#   allow_origins=["*"]，管理控制台路由（/api/、/config、/api-keys、/accounts、
#   /upstreams、/stats、/rotation、/requests、/auth/ 等）禁止通配跨域，仅允许同源。
_CORS_PUBLIC_PATHS = ("/v1/", "/v1beta/", "/health")


def _is_public_cors_path(path: str) -> bool:
    return path.startswith(_CORS_PUBLIC_PATHS) or path in ("/v1", "/v1beta")


def _is_same_origin_request(origin: str, scope: dict, headers: dict[str, str]) -> bool:
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False
    request_scheme = (
        (headers.get("x-forwarded-proto") or "").split(",")[0].strip()
        or scope.get("scheme", "http")
    ).lower()
    host = (headers.get("host") or "").strip().lower()
    if not host:
        return False
    return parsed.scheme.lower() == request_scheme and parsed.netloc.lower() == host


class _AdminOriginRestrictedCORSMiddleware:
    """默认 CORS 策略：公共推理路由放通 "*"，管理路由仅允许同源。

    跨域 OPTIONS 预检直接返回 403，且不回传 Access-Control-Allow-Origin: *。
    """

    def __init__(self, app):
        self.app = app
        self._public_cors = CORSMiddleware(
            app,
            allow_origins=["*"],
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["*"],
            max_age=86400,
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if _is_public_cors_path(path):
            await self._public_cors(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        origin = (headers.get("origin") or "").strip()
        method = (scope.get("method") or "GET").upper()

        if method == "OPTIONS":
            if not origin:
                await self.app(scope, receive, send)
                return
            if _is_same_origin_request(origin, scope, headers):
                response = JSONResponse(
                    content={"ok": True},
                    status_code=200,
                    headers={
                        "Access-Control-Allow-Origin": origin,
                        "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
                        "Access-Control-Allow-Headers": headers.get(
                            "access-control-request-headers", "*"
                        )
                        or "*",
                        "Access-Control-Max-Age": "86400",
                        "Vary": "Origin",
                    },
                )
                await response(scope, receive, send)
                return
            # 跨域预检：拒绝，不返回任何 CORS 许可头。
            response = JSONResponse(
                status_code=403,
                content={
                    "error": {
                        "code": 403,
                        "message": "管理控制台接口禁止跨域访问",
                    }
                },
            )
            await response(scope, receive, send)
            return

        if origin and _is_same_origin_request(origin, scope, headers):

            async def send_with_same_origin(message):
                if message["type"] == "http.response.start":
                    raw_headers = list(message.get("headers", []))
                    raw_headers.append(
                        (b"access-control-allow-origin", origin.encode("latin-1"))
                    )
                    raw_headers.append((b"vary", b"Origin"))
                    message = {**message, "headers": raw_headers}
                await send(message)

            await self.app(scope, receive, send_with_same_origin)
            return

        # 跨域简单请求不附加任何 Access-Control-Allow-Origin 头，浏览器会阻止读取。
        await self.app(scope, receive, send)


_cors_origins = [
    o.strip()
    for o in (os.getenv("AISTUDIO_CORS_ORIGINS") or "").split(",")
    if o.strip()
]
if _cors_origins and "*" not in _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_origin_regex=os.getenv("AISTUDIO_CORS_ORIGIN_REGEX") or None,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"],
        max_age=86400,
    )
else:
    app.add_middleware(_AdminOriginRestrictedCORSMiddleware)
app.include_router(system_public_router)
app.include_router(system_protected_router, dependencies=[Depends(require_web_auth)])
app.include_router(
    accounts_router, prefix="/api", dependencies=[Depends(require_web_auth)]
)
app.include_router(accounts_router, dependencies=[Depends(require_web_auth)])
app.include_router(gemini_router, dependencies=[Depends(require_api_key)])
app.include_router(models_router, dependencies=[Depends(require_api_key)])
app.include_router(openai_router, dependencies=[Depends(require_api_key)])


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    code, msg, status_str = classify_gemini_error_payload(exc)
    if code >= 500:
        logger.error(
            "HTTP %d 异常: path=%s, message=%s",
            code,
            _request.url.path,
            msg,
        )
    elif code in (401, 403, 429):
        logger.warning(
            "HTTP %d: path=%s, message=%s",
            code,
            _request.url.path,
            msg,
        )
    else:
        logger.info(
            "HTTP %d: path=%s, message=%s",
            code,
            _request.url.path,
            msg,
        )
    return JSONResponse(
        status_code=code,
        content={
            "error": {
                "code": code,
                "message": msg,
                "status": status_str,
            }
        },
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    code, msg, status_str = 400, str(exc), "INVALID_ARGUMENT"
    logger.warning("请求参数校验失败: path=%s, error=%s", _request.url.path, exc)
    return JSONResponse(
        status_code=code,
        content={
            "error": {
                "code": code,
                "message": msg,
                "status": status_str,
            }
        },
    )


def _is_generation_log_path(path: str, method: str = "POST") -> bool:
    """仅记录实际生成/决策请求，避免 /v1/models、OPTIONS、:countTokens 等元数据接口污染请求历史。"""
    return request_log.is_generation_request(method, path)


def _detect_request_source(request: Request) -> str:
    """区分来自中转站（Tailscale / X-Relay-Source）与本地直连的请求。"""
    return request_log.detect_request_source(request.headers)


def _attributed_account(
    slot: list[str | None] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """优先取当前请求上下文绑定的账号，避免并发切号后按全局活跃账号误归因。"""
    acc_id, email, tier = request_log.get_request_account(slot)
    if acc_id is not None or email is not None:
        return acc_id, email, tier
    active_acc = (
        runtime_state.account_service.get_active_account()
        if runtime_state.account_service
        else None
    )
    if active_acc is None:
        return None, None, None
    return (
        active_acc.id,
        getattr(active_acc, "email", None),
        getattr(active_acc, "tier", None),
    )


def _inspect_non_stream_payload(
    raw_text: str,
) -> tuple[str | None, bool, dict[str, object] | None]:
    """解析非流式 JSON 响应的 (finish_reason, has_output, gemini_usage)。"""
    import json as _json

    text = (raw_text or "").strip()
    if not text:
        return None, False, None
    try:
        obj = _json.loads(text)
    except ValueError:
        return None, False, None
    if not isinstance(obj, dict):
        return None, False, None

    usage_meta = obj.get("usageMetadata") if isinstance(obj.get("usageMetadata"), dict) else None

    choices = obj.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        ch = choices[0]
        fr = ch.get("finish_reason")
        msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
        has_out = bool(
            msg.get("content")
            or msg.get("reasoning_content")
            or msg.get("tool_calls")
            or str(fr or "").lower() == "content_filter"
        )
        return (str(fr) if fr else None), has_out, usage_meta

    cands = obj.get("candidates")
    if isinstance(cands, list) and cands and isinstance(cands[0], dict):
        cand = cands[0]
        fr = cand.get("finishReason")
        content = cand.get("content") if isinstance(cand.get("content"), dict) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        has_out = any(
            isinstance(p, dict)
            and (
                bool(p.get("text"))
                or p.get("functionCall") is not None
                or p.get("inlineData") is not None
                or p.get("executableCode") is not None
                or p.get("codeExecutionResult") is not None
            )
            for p in parts
        ) or str(fr or "").upper() in {
            "SAFETY",
            "RECITATION",
            "BLOCKLIST",
            "PROHIBITED_CONTENT",
            "SPII",
            "IMAGE_SAFETY",
        }
        return (str(fr) if fr else None), has_out, usage_meta

    if isinstance(obj.get("answers"), dict):
        return "STOP", True, usage_meta

    return None, False, usage_meta


@app.middleware("http")
async def logging_and_dump_middleware(request, call_next):
    """统一请求生命周期日志与请求转储 (DEBUG) 中间件。"""

    start_time = time.perf_counter()
    path = request.url.path

    is_static = path.startswith(("/static", "/assets")) or path in ("/favicon.ico",)
    is_gen_api = not is_static and _is_generation_log_path(path, request.method)
    console_dump = is_dump_requests_enabled() and not is_static
    file_dump = is_dump_to_file_enabled() and not is_static
    dump_enabled = console_dump or file_dump

    req_id = ""
    body_text = None
    client_str = ""
    headers_dict = None
    query_dict = None
    req_model: str | None = None
    if path.startswith("/v1beta/models/"):
        req_model = path.removeprefix("/v1beta/models/").split(":", 1)[0] or None
    elif path == "/v1beta/decisions":
        req_model = "gemini-decision-1"

    # 请求列表用的轻量元数据（不落盘、不含正文）
    log_stream = "streamGenerateContent" in path
    log_channel = "Gemini"
    try:
        _ua = (request.headers.get("user-agent") or "")[:200]
    except Exception:  # noqa: BLE001
        _ua = None
    _prompt_chars: int | None = None
    if path.startswith("/v1/chat/completions"):
        try:
            _log_body = await request.body()
        except Exception:
            _log_body = b""
        try:
            _body_text = _log_body.decode("utf-8", "replace")
        except Exception:
            _body_text = ""
        _m = re.search(r'"model"\s*:\s*"([^"]{1,120})"', _body_text)
        if _m and not req_model:
            req_model = _m.group(1).removeprefix("models/")
        if re.search(r'"stream"\s*:\s*true', _body_text):
            log_stream = True
        log_channel = "OpenAI"
        try:
            _prompt_chars = sum(
                len(m) for m in re.findall(r'"content"\s*:\s*"([^"]*)"', _body_text)
            )
        except Exception:  # noqa: BLE001
            _prompt_chars = None

    if dump_enabled:
        req_id = f"req_{secrets.token_hex(4)}"
        client_str = (
            f"{request.client.host}:{request.client.port}"
            if request.client
            else "unknown"
        )
        headers_dict = dict(request.headers)
        query_dict = dict(request.query_params)
        try:
            body_bytes = await request.body()
            body_text = body_bytes.decode("utf-8", errors="replace")
        except Exception:
            body_text = "(failed to read request body)"

    from aistudio_api.application import thinking_settings as _thinking_settings

    acct_token, acct_slot = request_log.begin_request_account()
    _thinking_src_token = _thinking_settings.begin_request_source(
        _detect_request_source(request)
    )
    try:
        response = await call_next(request)
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - start_time) * 1000
        acc_id, acc_email, acc_tier = _attributed_account(acct_slot)
        active_acc = (
            runtime_state.account_service.get_active_account()
            if runtime_state.account_service
            else None
        )
        if is_gen_api:
            request_log.record(
                method=request.method,
                path=path,
                model=req_model,
                status=500,
                duration_ms=elapsed_ms,
                account=acc_email,
                tier=acc_tier,
                stream=log_stream,
                channel=log_channel,
                error=str(exc)[:300],
                source=_detect_request_source(request),
            )
        if dump_enabled:
            dump_request_exchange(
                req_id=req_id,
                method=request.method,
                url=str(request.url),
                client=client_str,
                headers=headers_dict or {},
                query_params=query_dict or {},
                body_text=body_text,
                status_code=500,
                elapsed_ms=elapsed_ms,
                response_text=f"Internal Server Error (Exception: {exc})",
                model=req_model,
                account_id=acc_id or (active_acc.id if active_acc else None),
                auth_user=active_acc.auth_user if active_acc else None,
                error_detail=str(exc),
                emit_console=console_dump,
            )
        else:
            logger.error(
                "HTTP %s %s -> 500 (%.1fms, %s)",
                request.method,
                path,
                elapsed_ms,
                exc,
            )
        raise exc
    finally:
        _thinking_settings.end_request_source(_thinking_src_token)
        request_log.end_request_account(acct_token)

    elapsed_ms = (time.perf_counter() - start_time) * 1000
    content_type = response.headers.get("content-type", "")
    is_event_stream = "text/event-stream" in content_type
    is_streaming_resp = (
        is_event_stream or response.headers.get("x-accel-buffering", "").lower() == "no"
    )
    is_cache_hit = response.headers.get("x-aistudio-cache", "").lower() == "hit"

    # ---- 请求列表记录（仅实际生成/决策接口，元数据与静态资源不记）----
    log_entry_id: int | None = None
    _buffered_resp_text: str | None = None
    if is_gen_api:
        _, acc_email, acc_tier = _attributed_account(acct_slot)
        _err_msg: str | None = None
        _err_detail: str | None = None
        _tok_in: int | None = None
        _tok_out: int | None = None
        _tok_reasoning: int | None = None
        _body_text: str = ""

        if not is_streaming_resp:
            try:
                _chunks = [c async for c in response.body_iterator]
                _raw = b"".join(
                    c if isinstance(c, bytes) else str(c).encode("utf-8")
                    for c in _chunks
                )

                async def _replay_error_body():
                    for _c in _chunks:
                        yield _c

                response.body_iterator = _replay_error_body()
                _err_text = _raw.decode("utf-8", "replace")
                _buffered_resp_text = _err_text
                _tok_in, _tok_out, _tok_reasoning = request_log.extract_usage_detail(_err_text)
                _body_err, _body_blob = request_log.extract_error_info(_err_text)
                if _body_err:
                    _err_msg = _body_err
                    _err_detail = _body_blob
                elif response.status_code >= 400:
                    _err_msg = _err_text[:300] or f"HTTP {response.status_code}"
                    _err_detail = _err_text[:4000]
                else:
                    _body_text = _err_text
            except Exception:
                _err_msg = None

        _req_source = _detect_request_source(request)
        log_entry_id = request_log.record(
            method=request.method,
            path=path,
            model=req_model,
            status=response.status_code,
            duration_ms=elapsed_ms,
            account=acc_email,
            tier=acc_tier,
            stream=is_streaming_resp or log_stream,
            channel=log_channel,
            error=_err_msg,
            error_detail=_err_detail,
            state="streaming" if is_streaming_resp else "done",
            tokens_in=_tok_in,
            tokens_out=_tok_out,
            tokens_reasoning=_tok_reasoning,
            prompt_chars=_prompt_chars,
            user_agent=_ua,
            source=_req_source,
        )

        # 仅本地直连请求保存「该模型最近一次成功响应」到重放缓存（重放命中自身不覆盖）
        if log_entry_id is not None and not is_streaming_resp and not _err_msg:
            try:
                from aistudio_api.application import response_cache

                _base_model = response_cache.normalize_model(req_model or "")
                _cache_text, _cache_finish = response_cache.extract_text(_body_text)
                _fr, _has_output, _usage_meta = _inspect_non_stream_payload(_body_text)
                request_log.update(
                    log_entry_id,
                    content_chars=len(_cache_text or ""),
                    has_output=_has_output or bool(_cache_text),
                    finish_reason=_fr or _cache_finish,
                )
                if _req_source == "本地直连" and not is_cache_hit and _cache_text and _base_model:
                    response_cache.save(
                        _base_model,
                        _cache_text,
                        finish_reason=_cache_finish or _fr,
                        usage=_usage_meta,
                        entry_id=log_entry_id,
                    )
            except Exception as _cache_exc:  # noqa: BLE001
                logger.debug("保存响应缓存失败: %s", _cache_exc)

        if is_streaming_resp and log_entry_id is not None:
            _orig_stream = response.body_iterator
            _stream_started = time.perf_counter()
            _usage_tail = bytearray()
            _text_buf = bytearray()
            _ttft_ms: float | None = None

            async def _log_tee_stream():
                nonlocal _ttft_ms
                _failed: str | None = None
                try:
                    async for _chunk in _orig_stream:
                        if _ttft_ms is None:
                            _probe = (
                                _chunk
                                if isinstance(_chunk, bytes)
                                else str(_chunk).encode("utf-8")
                            )
                            if _probe.strip():
                                _ttft_ms = round(
                                    (
                                        time.perf_counter()
                                        - _stream_started
                                        + elapsed_ms / 1000
                                    )
                                    * 1000,
                                    1,
                                )
                        _probe2 = (
                            _chunk
                            if isinstance(_chunk, bytes)
                            else str(_chunk).encode("utf-8")
                        )
                        _usage_tail.extend(_probe2)
                        if len(_usage_tail) > 65536:
                            del _usage_tail[: len(_usage_tail) - 65536]
                        if len(_text_buf) < 512 * 1024:
                            _text_buf.extend(_probe2)
                        yield _chunk
                except Exception as _stream_exc:
                    _failed = str(_stream_exc)
                    raise
                finally:
                    _tail_text = _usage_tail.decode("utf-8", "replace")
                    _tok_i, _tok_o, _tok_r = request_log.extract_usage_detail(_tail_text)
                    _frame_err, _frame_blob = request_log.extract_error_info(_tail_text)
                    _final_err = _failed or _frame_err
                    _final_detail = _frame_blob
                    if _failed and not _frame_blob:
                        _final_detail = _failed
                    _sse_text = _text_buf.decode("utf-8", "replace")
                    _cache_text = ""
                    _cache_finish: str | None = None
                    _stream_chars: int | None = None
                    _stream_has_output = False
                    try:
                        from aistudio_api.application import response_cache

                        _cache_text, _cache_finish = response_cache.extract_text(
                            _sse_text
                        )
                        _stream_chars = len(_cache_text)
                        _stream_has_output = bool(_cache_text) or any(
                            marker in _sse_text
                            for marker in (
                                '"functionCall"',
                                '"tool_calls"',
                                '"inlineData"',
                                '"reasoning_content"',
                            )
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    if _final_err is None and not _stream_has_output and not _cache_finish:
                        _final_err = "上游流式返回空回复（无正文且无结束原因）"
                        _final_detail = _tail_text[:1000] if _tail_text.strip() else _final_err
                    _, _stream_email, _stream_tier = _attributed_account(acct_slot)
                    _aligned_status = (
                        request_log.extract_error_status(_final_detail or _final_err or _tail_text)
                        if _final_err is not None
                        else None
                    )
                    _upd_fields: dict[str, object] = {
                        "duration_ms": round(
                            (time.perf_counter() - _stream_started) * 1000 + elapsed_ms, 1
                        ),
                        "state": "done",
                        "error": _final_err,
                        "error_detail": _final_detail,
                        "ok": _final_err is None and 200 <= response.status_code < 400,
                        "ttft_ms": _ttft_ms,
                        "tokens_in": _tok_i,
                        "tokens_out": _tok_o,
                        "tokens_reasoning": _tok_r,
                        "content_chars": _stream_chars,
                        "has_output": _stream_has_output,
                        "finish_reason": _cache_finish,
                    }
                    if _aligned_status is not None and 200 <= response.status_code < 400:
                        _upd_fields["status"] = _aligned_status
                    if _stream_email:
                        _upd_fields["account"] = _stream_email
                    if _stream_tier:
                        _upd_fields["tier"] = _stream_tier
                    request_log.update(log_entry_id, **_upd_fields)
                    if not _final_err and not is_cache_hit:
                        _stream_secs = time.perf_counter() - _stream_started
                        if (
                            (req_model or "").startswith("抗截断-")
                            and _stream_secs > 100
                        ):
                            logger.warning(
                                "工具包裹请求耗时 %.0f 秒，已接近上游 125 秒空闲断连阈值；"
                                "长正文建议改用「流式扛截断-%s」或直连模式",
                                _stream_secs,
                                (req_model or "")[4:],
                            )
                        try:
                            from aistudio_api.application import response_cache

                            _base_model = response_cache.normalize_model(req_model or "")
                            if (
                                _req_source == "本地直连"
                                and not is_cache_hit
                                and _cache_text
                                and _base_model
                            ):
                                response_cache.save(
                                    _base_model,
                                    _cache_text,
                                    finish_reason=_cache_finish,
                                    usage=None,
                                    entry_id=log_entry_id,
                                )
                        except Exception as _cache_exc:  # noqa: BLE001
                            logger.debug("保存流式响应缓存失败: %s", _cache_exc)

            response.body_iterator = _log_tee_stream()

    if dump_enabled:
        req_acc_id, _, _ = _attributed_account(acct_slot)
        active_acc = (
            runtime_state.account_service.get_active_account()
            if runtime_state.account_service
            else None
        )
        req_acc_id = req_acc_id or (active_acc.id if active_acc else None)
        req_auth_user = active_acc.auth_user if active_acc else None

        if is_streaming_resp:
            orig_iterator = response.body_iterator
            captured_chunks: list[bytes] = []
            captured_size = 0
            max_capture_bytes = 512 * 1024

            async def _tee_stream():
                nonlocal captured_size
                stream_err: str | None = None
                try:
                    async for chunk in orig_iterator:
                        raw_chunk = (
                            chunk
                            if isinstance(chunk, bytes)
                            else str(chunk).encode("utf-8")
                        )
                        if captured_size < max_capture_bytes:
                            remaining = max_capture_bytes - captured_size
                            captured_chunks.append(raw_chunk[:remaining])
                            captured_size += len(raw_chunk[:remaining])
                        yield chunk
                except Exception as stream_exc:
                    stream_err = str(stream_exc)
                    raise
                finally:
                    total_ms = (time.perf_counter() - start_time) * 1000
                    resp_text = b"".join(captured_chunks).decode(
                        "utf-8", errors="replace"
                    )
                    dump_request_exchange(
                        req_id=req_id,
                        method=request.method,
                        url=str(request.url),
                        client=client_str,
                        headers=headers_dict or {},
                        query_params=query_dict or {},
                        body_text=body_text,
                        status_code=response.status_code,
                        elapsed_ms=total_ms,
                        response_headers=dict(response.headers),
                        response_text=resp_text or "(empty stream)",
                        is_stream=is_event_stream,
                        model=req_model,
                        account_id=req_acc_id,
                        auth_user=req_auth_user,
                        error_detail=stream_err,
                        emit_console=console_dump,
                    )

            response.body_iterator = _tee_stream()
            if not console_dump:
                logger.info(
                    "HTTP %s %s -> %d (%.1fms)",
                    request.method,
                    path,
                    response.status_code,
                    elapsed_ms,
                )
        else:
            if _buffered_resp_text is not None:
                resp_text = _buffered_resp_text
            else:
                try:
                    chunks = [chunk async for chunk in response.body_iterator]
                    resp_bytes = b"".join(chunks)
                    resp_text = resp_bytes.decode("utf-8", errors="replace")

                    async def _replay_iterator():
                        for c in chunks:
                            yield c

                    response.body_iterator = _replay_iterator()
                except Exception:
                    resp_text = "(failed to read response body)"

            dump_request_exchange(
                req_id=req_id,
                method=request.method,
                url=str(request.url),
                client=client_str,
                headers=headers_dict or {},
                query_params=query_dict or {},
                body_text=body_text,
                status_code=response.status_code,
                elapsed_ms=elapsed_ms,
                response_headers=dict(response.headers),
                response_text=resp_text,
                is_stream=False,
                model=req_model,
                account_id=req_acc_id,
                auth_user=req_auth_user,
                emit_console=console_dump,
            )
            if not console_dump:
                logger.info(
                    "HTTP %s %s -> %d (%.1fms)",
                    request.method,
                    path,
                    response.status_code,
                    elapsed_ms,
                )
    elif not is_static:
        logger.info(
            "HTTP %s %s -> %d (%.1fms)",
            request.method,
            path,
            response.status_code,
            elapsed_ms,
        )

    return response


# 挂载前端静态资源与 SPA 路由支持
static_dir = Path(__file__).resolve().parents[1] / "static"
index_html_path = static_dir / "index.html"

if static_dir.is_dir():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")


@app.get("/api/requests")
async def list_request_log(
    _guard: None = Depends(require_web_auth),
    limit: int = 1000,
    after_id: int = 0,
    cycle: str | None = None,
):
    """最近的模型请求列表（内存环形缓冲，上限由 AISTUDIO_REQUEST_LOG_MAX 决定，默认 1000 条）。"""
    cap = max(100, request_log.max_entries())
    limit = max(1, min(limit, cap))
    return {
        "entries": request_log.list_entries(
            limit=limit, after_id=after_id, cycle=cycle
        ),
        "stats": request_log.stats(),
    }


@app.delete("/api/requests")
async def clear_request_log(_guard: None = Depends(require_web_auth)):
    request_log.clear()
    return {"ok": True}


# ---------------------------------------------------------------- 重放缓存


@app.get("/api/response-cache")
async def get_response_cache(_guard: None = Depends(require_web_auth)):
    """按模型的「最近一次响应」缓存状态。"""
    from aistudio_api.application import response_cache

    return {
        "enabled": response_cache.enabled(),
        "ttl_seconds": response_cache.ttl_seconds(),
        "items": response_cache.snapshot(),
    }


@app.get("/api/response-cache/{model:path}")
async def get_response_cache_item(model: str, _guard: None = Depends(require_web_auth)):
    """取某个模型缓存的**完整正文**（页面弹窗用）。"""
    from aistudio_api.application import response_cache

    item = response_cache.peek(model)
    if item is None:
        return JSONResponse(status_code=404, content={"error": "该模型还没有缓存"})
    return {
        "model": model,
        "text": item.get("text") or "",
        "chars": len(item.get("text") or ""),
        "finish_reason": item.get("finish_reason"),
        "entry_id": item.get("entry_id"),
        "armed": item.get("armed", False),
        "saved_at": item.get("saved_at"),
    }


@app.post("/api/response-cache/{model:path}/arm")
async def arm_response_cache(
    model: str,
    _guard: None = Depends(require_web_auth),
    entry_id: int | None = None,
):
    """把该模型的缓存标记为「下一次请求直接返回」。"""
    from aistudio_api.application import response_cache

    item = response_cache.arm(model, entry_id=entry_id)
    if item is None:
        return JSONResponse(
            status_code=404,
            content={
                "error": "该模型还没有可用缓存，或指定的记录不是最新一条"
            },
        )
    return {"ok": True, "model": model, "chars": len(item.get("text") or "")}


@app.delete("/api/response-cache/{model:path}")
async def disarm_response_cache(model: str, _guard: None = Depends(require_web_auth)):
    from aistudio_api.application import response_cache

    return {"ok": response_cache.disarm(model)}


@app.delete("/api/response-cache")
async def clear_response_cache(
    _guard: None = Depends(require_web_auth), model: str | None = None
):
    from aistudio_api.application import response_cache

    response_cache.clear(model)
    return {"ok": True}




@app.get("/auth/check")
async def auth_check():
    """检查认证状态，用于前端判断是否需要登录。"""
    from aistudio_api.config import settings

    return {"auth_enabled": settings.auth_enabled}


@app.middleware("http")
async def spa_navigation_middleware(request: Request, call_next):
    """统一处理前端 SPA 单页应用导航：浏览器页面直达/刷新响应 index.html，API 请求直通 JSON。"""
    accept = request.headers.get("accept", "")
    is_html_nav = (
        request.method == "GET"
        and "text/html" in accept
        and "application/json" not in accept
    )
    is_api = request.url.path.startswith(
        (
            "/api",
            "/v1",
            "/v1beta",
            "/auth",
            "/assets",
            "/static",
            "/health",
            "/stats",
            "/rotation",
            "/config",
            "/api-keys",
            "/thinking-config",
            "/account-acl",
            "/model-filter",
        )
    )
    is_accounts_spa = request.url.path in ("/accounts", "/accounts/")
    if is_html_nav and (is_accounts_spa or not is_api) and index_html_path.is_file():
        response = FileResponse(index_html_path)
        response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response

    response = await call_next(request)

    if request.url.path.startswith(("/accounts", "/api/accounts")) or is_html_nav:
        existing_vary = response.headers.get("Vary")
        if existing_vary:
            if "Accept" not in [v.strip() for v in existing_vary.split(",")]:
                response.headers["Vary"] = f"{existing_vary}, Accept"
        else:
            response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )

    return response


@app.get("/")
async def root_index():
    """根路径兜底响应。"""
    if index_html_path.is_file():
        response = FileResponse(index_html_path)
        response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    return JSONResponse({"message": "AI Studio API Web UI"})


def main():
    from aistudio_api.config import settings

    parser = argparse.ArgumentParser(description="AI Studio API Server")
    parser.add_argument("--port", type=int, default=settings.port)
    parser.add_argument(
        "--host",
        default=os.getenv("AISTUDIO_HOST", "127.0.0.1"),
        help="Bind address (default 127.0.0.1 local-only; override with AISTUDIO_HOST)",
    )
    args = parser.parse_args()

    ensure_web_password_initialized(settings)

    loopback_hosts = ("127.0.0.1", "localhost", "::1")
    if not settings.auth_enabled:
        if args.host not in loopback_hosts:
            logger.error(
                "拒绝启动: 绑定非回环地址 %s 但未启用管理密码；"
                "请配置 AISTUDIO_WEB_PASSWORD（或移除 AISTUDIO_ALLOW_NO_AUTH）或将 --host/AISTUDIO_HOST 设为 127.0.0.1",
                args.host,
            )
            sys.exit(1)
        logger.warning(
            "安全提示: 当前以 AISTUDIO_ALLOW_NO_AUTH 免密模式运行，仅监听回环地址 %s",
            args.host,
        )

    import uvicorn

    logger.info(
        "启动服务: 监听端口=%d, 主机=%s, 日志级别=%s",
        args.port,
        args.host,
        get_log_level(),
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level=get_log_level().lower(),
        log_config=None,
        access_log=False,
    )
