"""Account rotation and sticky dispatch for multi-account management."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from aistudio_api.config import resolve_rotator_state_file, settings
from aistudio_api.infrastructure.utils.common import atomic_write_json

if TYPE_CHECKING:
    from aistudio_api.infrastructure.account.account_store import (
        AccountMeta,
        AccountStore,
    )
from aistudio_api.infrastructure.gateway.model_defaults import normalize_model_name
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("rotator")

# 分模型号池指针在 rotator_state.json 里的保留键（不会和 acc_* 账号 id 冲突）
CURSOR_STATE_KEY = "__model_cursor__"


def quota_reset_hour() -> int:
    """每日配额重置的小时（本地时区）。

    ``AISTUDIO_QUOTA_RESET_HOUR`` 配置，默认 **16（下午 4 点）**。
    取 0~23 的整数；非法值回退到 16。
    """
    raw = os.getenv("AISTUDIO_QUOTA_RESET_HOUR")
    if raw is None or not raw.strip():
        return 16
    try:
        hour = int(raw.strip())
    except ValueError:
        return 16
    return hour if 0 <= hour <= 23 else 16


def _quota_day_start(ts: float | None = None) -> datetime:
    """当前「配额日」的起点（本地时区，重置小时之前算前一天）。"""
    now_dt = datetime.fromtimestamp(ts or time.time()).astimezone()
    start = now_dt.replace(
        hour=quota_reset_hour(), minute=0, second=0, microsecond=0
    )
    if now_dt < start:
        start -= timedelta(days=1)
    return start


def parse_quota_reset_seconds(message: str | None) -> int | None:
    """从 Google 的 429 文案里抠出「配额多久后恢复」的秒数。

    真实文案（实测 2026-11-21）::

        You've reached your usage limit for this model
        (resets in 11 hours, 56 minutes).

    只有解析到明确时间才返回，否则 None（沿用配置里的短冷却）。
    """
    if not message:
        return None
    text = str(message)
    # 只取 "resets in ..." 之后的那一小段，避免误伤其他数字
    match = re.search(r"resets?\s+in\s+([^).\n]{1,80})", text, re.IGNORECASE)
    if not match:
        return None
    segment = match.group(1).lower()

    total = 0
    found = False
    for value, unit in re.findall(
        r"(\d+(?:\.\d+)?)\s*(day|days|hour|hours|hr|hrs|minute|minutes|min|mins|second|seconds|sec|secs)",
        segment,
    ):
        amount = float(value)
        if unit.startswith("day"):
            total += amount * 86400
        elif unit.startswith(("hour", "hr")):
            total += amount * 3600
        elif unit.startswith(("minute", "min")):
            total += amount * 60
        else:
            total += amount
        found = True

    if not found:
        return None
    seconds = int(total)
    # 太短的（<2 分钟）当瞬时限流处理，交给配置里的短冷却
    if seconds < 120:
        return None
    return seconds


def get_pacific_date_key(ts: float | None = None) -> str:
    """获取「配额日」键值 YYYY-MM-DD。

    历史名字里带 pacific，但现在按 ``AISTUDIO_QUOTA_RESET_HOUR``（默认 16:00 本地时间）
    划分配额日：16:00 之后算新的一天，16:00 之前仍算前一天。
    """
    return _quota_day_start(ts).strftime("%Y-%m-%d")


def get_seconds_until_pacific_midnight() -> float:
    """距离下一次配额重置（默认本地 16:00）的秒数。

    名字保留兼容，语义已改为「距下一次重置」。
    """
    try:
        next_reset = next_quota_reset_at()
        return max(0.0, (next_reset - datetime.now().astimezone()).total_seconds())
    except Exception:
        # 保底：按 24 小时内的余数估算
        now = time.time()
        return float(86400 - (int(now) % 86400))


def next_quota_reset_at() -> datetime:
    """下一次配额重置的精确时刻（本地时区，默认明天 16:00:00）。"""
    start = _quota_day_start()
    return start + timedelta(days=1)


def normalize_model_key(model: str | None) -> str | None:
    """统一模型标识（去除 models/ 前缀并转小写），确保单模型统计准确隔离。"""
    if not model:
        return None
    return normalize_model_name(model)


@dataclass(slots=True)
class AccountModelDailyStats:
    """单账号在特定模型当天的统计数据。"""

    requests: int = 0
    success: int = 0
    rate_limited: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    last_used: float = 0.0
    cooldown_until: float = 0.0
    drip_mode: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AccountModelDailyStats:
        def _as_int(v: object) -> int:
            try:
                return int(str(v)) if v is not None else 0
            except (ValueError, TypeError):
                return 0

        def _as_float(v: object) -> float:
            try:
                return float(str(v)) if v is not None else 0.0
            except (ValueError, TypeError):
                return 0.0

        return cls(
            requests=_as_int(data.get("requests")),
            success=_as_int(data.get("success")),
            rate_limited=_as_int(data.get("rate_limited")),
            errors=_as_int(data.get("errors")),
            prompt_tokens=_as_int(data.get("prompt_tokens")),
            completion_tokens=_as_int(data.get("completion_tokens")),
            reasoning_tokens=_as_int(data.get("reasoning_tokens")),
            cached_tokens=_as_int(data.get("cached_tokens")),
            total_tokens=_as_int(data.get("total_tokens")),
            last_used=_as_float(data.get("last_used")),
            cooldown_until=_as_float(data.get("cooldown_until")),
            drip_mode=bool(data.get("drip_mode")),
        )


@dataclass
class AccountStats:
    """账号多维透视与运行调度统计（按 Account x Model x Date 原生划分）。"""

    account_id: str
    total_requests: int = 0
    total_success: int = 0
    total_rate_limited: int = 0
    total_errors: int = 0
    auth_errors: int = 0
    last_used: float = 0.0
    last_rate_limited: float = 0.0
    last_auth_error: float = 0.0
    session_expired: bool = False
    last_session_expired: float = 0.0
    # 账号级「服务受限」冷却：Google 返回 ServiceRestricted / 地区不支持时设置。
    # 不永久禁用账号（地区限制换节点就好），到期自动恢复。
    restricted_until: float = 0.0
    restricted_reason: str = ""
    daily_date_la: str = ""
    daily_models: dict[str, AccountModelDailyStats] = field(default_factory=dict)

    # 快捷属性，保持调用方代码简洁
    @property
    def requests(self) -> int:
        return self.total_requests

    @requests.setter
    def requests(self, val: int) -> None:
        self.total_requests = val

    @property
    def success(self) -> int:
        return self.total_success

    @success.setter
    def success(self, val: int) -> None:
        self.total_success = val

    @property
    def rate_limited(self) -> int:
        return self.total_rate_limited

    @rate_limited.setter
    def rate_limited(self, val: int) -> None:
        self.total_rate_limited = val

    @property
    def errors(self) -> int:
        return self.total_errors

    @errors.setter
    def errors(self, val: int) -> None:
        self.total_errors = val

    def _check_date_reset(self, current_la: str) -> None:
        """若跨入新的一天（美西 00:00 PST），自动清零今日模型统计。"""
        if not self.daily_date_la:
            self.daily_date_la = current_la
            return
        if self.daily_date_la < current_la:
            self.daily_models.clear()
            self.daily_date_la = current_la

    def get_model_daily(self, model: str | None) -> AccountModelDailyStats:
        """获取或创建指定模型在当天的统计对象。"""
        current_la = get_pacific_date_key()
        self._check_date_reset(current_la)
        norm_m = normalize_model_key(model) or "general"
        if norm_m not in self.daily_models:
            self.daily_models[norm_m] = AccountModelDailyStats()
        return self.daily_models[norm_m]

    def _quota_siblings(self, model: str | None) -> tuple[str, ...]:
        if not model:
            return ()
        norm_m = normalize_model_key(model)
        if not norm_m:
            return ()
        try:
            from aistudio_api.infrastructure.gateway.model_discovery import (
                model_discovery,
            )

            siblings = model_discovery.get_quota_family_siblings(norm_m)
            if siblings:
                return siblings
        except Exception:
            pass
        return (norm_m,)

    def is_available(self, model: str | None = None) -> bool:
        """检查账号在指定模型下是否可用（软限额超标不禁用，仅上游真 429 冷却与登录态失效不可用）。"""
        now = time.time()
        if self.session_expired:
            return False
        if self.restricted_until > now:
            return False
        current_la = get_pacific_date_key(now)
        self._check_date_reset(current_la)

        if model:
            for key in self._quota_siblings(model):
                m_stats = self.daily_models.get(key)
                if m_stats and m_stats.cooldown_until > now:
                    return False

        return True

    def get_cooldown_remaining(self, model: str | None = None) -> float:
        """获取距离配额刷新的剩余秒数。"""
        if self.is_available(model):
            return 0.0
        now = time.time()
        if model:
            max_cd = 0.0
            for key in self._quota_siblings(model):
                m_stats = self.daily_models.get(key)
                if m_stats and m_stats.cooldown_until > now:
                    max_cd = max(max_cd, m_stats.cooldown_until - now)
            if max_cd > 0.0:
                return max_cd
        return get_seconds_until_pacific_midnight()

    def record_success(
        self, model: str | None = None, usage: dict[str, object] | None = None
    ) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_success += 1
        self.last_used = now
        self.auth_errors = 0

        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.success += 1
        m_stats.last_used = now
        m_stats.cooldown_until = 0.0
        if not m_stats.drip_mode:
            m_stats.rate_limited = 0

        if usage:
            pt = int(str(usage.get("prompt_tokens") or 0))
            ct = int(str(usage.get("completion_tokens") or 0))
            tt = int(str(usage.get("total_tokens") or 0))
            details = usage.get("completion_tokens_details")
            rt = 0
            if isinstance(details, dict):
                rt = int(str(details.get("reasoning_tokens") or 0))
            cached = int(str(usage.get("cached_tokens") or 0))
            m_stats.prompt_tokens += pt
            m_stats.completion_tokens += ct
            m_stats.reasoning_tokens += rt
            m_stats.cached_tokens += cached
            m_stats.total_tokens += tt if tt else (pt + ct)

    def record_rate_limited(
        self,
        model: str | None = None,
        *,
        message: str | None = None,
        reset_seconds: int | None = None,
    ) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_rate_limited += 1
        self.last_rate_limited = now
        cooldown_seconds = get_seconds_until_pacific_midnight()

        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.rate_limited += 1
        m_stats.last_used = now
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_rotator_settings,
        )

        rot_cfg = get_configured_rotator_settings()
        cooldowns = rot_cfg["cooldowns"]
        if not isinstance(cooldowns, dict):
            raise RuntimeError("rotator 配置缺少 cooldowns 配置块")
        cd_short = float(str(cooldowns["rate_limited_short"]))
        cd_drip = float(str(cooldowns["rate_limited_drip"]))
        cd_drip_ext = float(str(cooldowns["rate_limited_drip_extended"]))

        # 上游明确给了「多久后恢复」就用它 —— 否则 Google 说 12 小时、
        # 我们 10 分钟后又把号派进去，只会反复 429，白耗往返。
        upstream_reset = reset_seconds
        if upstream_reset is None:
            upstream_reset = parse_quota_reset_seconds(message)

        if upstream_reset:
            effective_cooldown = float(upstream_reset)
            m_stats.drip_mode = True
            logger.info(
                "按上游配额重置时间冷却: model=%s, %d 秒（%.1f 小时）",
                model,
                int(effective_cooldown),
                effective_cooldown / 3600,
            )
        else:
            is_drip = m_stats.drip_mode
            limit_count = m_stats.rate_limited
            if is_drip:
                cooldown_duration = cd_drip if limit_count <= 4 else cd_drip_ext
            elif limit_count <= 2:
                cooldown_duration = cd_short
            else:
                m_stats.drip_mode = True
                cooldown_duration = cd_drip

            effective_cooldown = min(cooldown_duration, max(60.0, cooldown_seconds))

        m_stats.cooldown_until = now + effective_cooldown

    def record_error(self, model: str | None = None) -> None:
        self.total_requests += 1
        self.total_errors += 1
        self.last_used = time.time()
        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.errors += 1
        m_stats.last_used = time.time()

    def record_restricted(
        self, model: str | None = None, *, reason: str = "", hours: float = 2.0
    ) -> None:
        """记录「账号服务受限」（ServiceRestricted / 地区不支持）。

        不永久禁用账号——地区限制换个代理节点就恢复，所以只设账号级冷却，
        到期自动重新参与轮换。
        """
        now = time.time()
        self.total_errors += 1
        self.auth_errors += 1
        self.last_auth_error = now
        self.restricted_until = now + max(600.0, hours * 3600)
        self.restricted_reason = (reason or "服务受限")[:200]
        logger.warning(
            "账号服务受限，冷却 %.1f 小时（不永久禁用）: %s",
            hours,
            self.restricted_reason,
        )

    def record_auth_error(self, model: str | None = None) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_errors += 1
        self.auth_errors += 1
        self.last_auth_error = now
        self.last_used = now
        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.errors += 1

    def record_session_expired(self, model: str | None = None) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_errors += 1
        self.auth_errors += 1
        self.session_expired = True
        self.last_session_expired = now
        self.last_auth_error = now
        self.last_used = now
        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.errors += 1

    def clear_cooldown(self, model: str | None = None) -> None:
        """清除冷却与 429/403/失效锁定。"""
        self.auth_errors = 0
        self.session_expired = False
        self.last_session_expired = 0.0
        if model:
            for key in self._quota_siblings(model):
                if key in self.daily_models:
                    st = self.daily_models[key]
                    st.cooldown_until = 0.0
                    st.rate_limited = 0
                    st.drip_mode = False
        else:
            for st in self.daily_models.values():
                st.cooldown_until = 0.0
                st.rate_limited = 0
                st.drip_mode = False

    def to_dict(self) -> dict[str, object]:
        return {
            "account_id": self.account_id,
            "total_requests": self.total_requests,
            "total_success": self.total_success,
            "total_rate_limited": self.total_rate_limited,
            "total_errors": self.total_errors,
            "auth_errors": self.auth_errors,
            "last_used": self.last_used,
            "last_rate_limited": self.last_rate_limited,
            "last_auth_error": self.last_auth_error,
            "session_expired": self.session_expired,
            "restricted_until": self.restricted_until,
            "restricted_reason": self.restricted_reason,
            "last_session_expired": self.last_session_expired,
            "daily_date_la": self.daily_date_la,
            "daily_models": {
                m: m_stats.to_dict() for m, m_stats in list(self.daily_models.items())
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AccountStats:
        def _as_int(v: object) -> int:
            try:
                return int(str(v)) if v is not None else 0
            except (ValueError, TypeError):
                return 0

        def _as_float(v: object) -> float:
            try:
                return float(str(v)) if v is not None else 0.0
            except (ValueError, TypeError):
                return 0.0

        raw_daily = data.get("daily_models")
        daily_models: dict[str, AccountModelDailyStats] = {}
        if isinstance(raw_daily, dict):
            for m, m_data in raw_daily.items():
                if isinstance(m_data, dict):
                    daily_models[str(m)] = AccountModelDailyStats.from_dict(m_data)

        # 兼容旧版本保存的扁平字段
        tot_req = _as_int(data.get("total_requests") or data.get("requests"))
        tot_succ = _as_int(data.get("total_success") or data.get("success"))
        tot_limit = _as_int(data.get("total_rate_limited") or data.get("rate_limited"))
        tot_err = _as_int(data.get("total_errors") or data.get("errors"))

        old_model_reqs = data.get("model_requests")
        old_model_cds = data.get("model_cooldowns")
        old_model_rates = data.get("model_rate_limited")
        old_model_drips = data.get("model_drip_mode")
        if not daily_models and (
            isinstance(old_model_reqs, dict)
            or isinstance(old_model_cds, dict)
            or isinstance(old_model_rates, dict)
            or isinstance(old_model_drips, dict)
        ):
            all_keys: set[str] = set()
            for source in (
                old_model_reqs,
                old_model_cds,
                old_model_rates,
                old_model_drips,
            ):
                if isinstance(source, dict):
                    all_keys.update(str(k) for k in source)
            for m_k in all_keys:
                daily_models[str(m_k)] = AccountModelDailyStats(
                    requests=_as_int(old_model_reqs.get(m_k))
                    if isinstance(old_model_reqs, dict)
                    else 0,
                    rate_limited=_as_int(old_model_rates.get(m_k))
                    if isinstance(old_model_rates, dict)
                    else 0,
                    cooldown_until=_as_float(old_model_cds.get(m_k))
                    if isinstance(old_model_cds, dict)
                    else 0.0,
                    drip_mode=bool(old_model_drips.get(m_k))
                    if isinstance(old_model_drips, dict)
                    else False,
                )
        return cls(
            account_id=str(data.get("account_id") or ""),
            total_requests=tot_req,
            total_success=tot_succ,
            total_rate_limited=tot_limit,
            total_errors=tot_err,
            auth_errors=_as_int(data.get("auth_errors")),
            last_used=_as_float(data.get("last_used")),
            last_rate_limited=_as_float(data.get("last_rate_limited")),
            last_auth_error=_as_float(data.get("last_auth_error")),
            session_expired=bool(data.get("session_expired")),
            restricted_until=_as_float(data.get("restricted_until")),
            restricted_reason=str(data.get("restricted_reason") or ""),
            last_session_expired=_as_float(data.get("last_session_expired")),
            daily_date_la=str(data.get("daily_date_la") or get_pacific_date_key()),
            daily_models=daily_models,
        )


class AccountRotator:
    """账号调度管理器。

    核心流程：
    1. 候选过滤（使能开关、登录态、分组、订阅要求、429 冷却）；
    2. 基于配额消耗比与订阅保护的打分择优；
    3. 业务分组与方案预设。
    """

    def __init__(self, account_store: AccountStore) -> None:
        self._store = account_store
        self._stats: dict[str, AccountStats] = {}
        # 分模型号池指针：{模型名: 下次该使用的账号 id}
        # 每个模型各自独立，A 模型用了 1 号会指向 2 号，但 B 模型完全不受影响。
        self._model_cursor: dict[str, str] = {}
        # 每个模型最近一次 get_next_account 实际使用的池顺序（已按 tier/分组过滤）
        self._model_pool: dict[str, list[str]] = {}
        self._lock = asyncio.Lock()
        self._last_saved_time: float = 0.0
        self._save_task: asyncio.Task[None] | None = None
        self.load_state()
        self.cleanup_ghost_accounts()
        for account in self._store.list_accounts():
            if account.id not in self._stats:
                self._stats[account.id] = AccountStats(account_id=account.id)

    def load_state(self) -> None:
        """从持久化文件恢复账号统计状态。"""
        if not settings.persist_rotator:
            return
        state_file = resolve_rotator_state_file()
        if not state_file.is_file():
            return
        try:
            raw = state_file.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                for acc_id, item in data.items():
                    if acc_id == CURSOR_STATE_KEY:
                        if isinstance(item, dict):
                            self._model_cursor = {
                                str(k): str(v)
                                for k, v in item.items()
                                if isinstance(v, str) and v
                            }
                        continue
                    if isinstance(item, dict):
                        self._stats[str(acc_id)] = AccountStats.from_dict(item)
                logger.info(
                    "加载账号统计: path=%s, 数量=%d",
                    state_file,
                    len(self._stats),
                )
        except Exception as e:
            logger.warning("读取账号统计失败 (%s): %s", state_file, e)

    def save_state(self) -> None:
        """持久化保存账号调度与统计状态。"""
        if not settings.persist_rotator:
            return
        state_file = resolve_rotator_state_file()
        try:
            payload: dict[str, object] = {
                acc_id: stats.to_dict() for acc_id, stats in list(self._stats.items())
            }
            # 分模型指针单独存一个保留键，避免和账号 id 混淆
            payload[CURSOR_STATE_KEY] = dict(list(self._model_cursor.items()))
            atomic_write_json(state_file, payload)
            self._last_saved_time = time.time()
        except Exception as e:
            logger.warning("保存账号统计失败 (%s): %s", state_file, e)

    def _schedule_debounced_save(self, delay: float = 2.0) -> None:
        if not settings.persist_rotator:
            return
        now = time.time()
        if now - self._last_saved_time >= 5.0:
            self.save_state()
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.save_state()
            return

        if self._save_task is not None and not self._save_task.done():
            return

        async def _delayed():
            await asyncio.sleep(delay)
            await asyncio.to_thread(self.save_state)

        self._save_task = loop.create_task(_delayed())

    def get_account_stats(self, account_id: str) -> AccountStats | None:
        """获取指定账号的统计对象。"""
        stats = self._stats.get(account_id)
        if stats is None and any(
            a.id == account_id for a in self._store.list_accounts()
        ):
            stats = AccountStats(account_id=account_id)
            self._stats[account_id] = stats
        return stats

    def is_account_available(self, account_id: str, model: str | None = None) -> bool:
        """检查指定账号在特定模型与当前请求来源下是否可用（遵循使能开关、用途范围、ACL、登录态与真 429 冷却）。"""
        from aistudio_api.infrastructure.account.account_store import (
            is_account_allowed_for_source,
        )

        account = self._store.get_account(account_id)
        if not account or not account.enabled:
            return False
        if not is_account_allowed_for_source(
            getattr(account, "route_scope", "both"),
            model=model,
            model_route_scopes=getattr(account, "model_route_scopes", None),
        ):
            return False
        stats = self.get_account_stats(account_id)
        if not (stats and stats.is_available(model)):
            return False

        if model:
            try:
                from aistudio_api.application import account_acl

                base = normalize_model_key(model) or ""
                if base and account_acl.load() and not account_acl.is_allowed(account_id, base):
                    # 仅当至少存在一个同样可用的账号被 ACL 放行时才拒绝；全池被阻断时保持回退一致
                    for other in self._store.list_accounts():
                        if not other.enabled or other.id == account_id:
                            continue
                        other_stats = self.get_account_stats(other.id)
                        if (
                            other_stats
                            and other_stats.is_available(model)
                            and account_acl.is_allowed(other.id, base)
                        ):
                            return False
            except Exception:  # noqa: BLE001
                pass
        return True

    def get_all_stats(self) -> dict[str, dict[str, object]]:
        """获取所有账号的运行透视与配额状态。"""
        from aistudio_api.infrastructure.gateway.model_defaults import (
            resolve_tier_quota_limits,
        )

        result: dict[str, dict[str, object]] = {}
        current_la = get_pacific_date_key()

        for account in self._store.list_accounts():
            stats = self._stats.get(account.id, AccountStats(account_id=account.id))
            stats._check_date_reset(current_la)
            tier_str = getattr(account, "tier", "Free") or "Free"

            today_models_data: dict[str, dict[str, object]] = {}
            model_cooldowns_dict: dict[str, int] = {}
            today_total_requests = 0
            today_total_tokens = 0

            for m_key, m_stats in stats.daily_models.items():
                today_total_requests += m_stats.requests
                today_total_tokens += m_stats.total_tokens
                limits = resolve_tier_quota_limits(tier_str, m_key)
                quota = limits.daily_limit
                token_quota = limits.daily_token_limit
                req_pct = round((m_stats.requests / max(1, quota)) * 100, 1)
                tok_pct = (
                    round((m_stats.total_tokens / token_quota) * 100, 1)
                    if token_quota and token_quota > 0
                    else 0.0
                )
                used_pct = max(req_pct, tok_pct)
                rem_cd = (
                    max(0, int(m_stats.cooldown_until - time.time()))
                    if m_stats.cooldown_until > time.time()
                    else 0
                )
                if rem_cd > 0:
                    model_cooldowns_dict[m_key] = rem_cd

                today_models_data[m_key] = {
                    "requests": m_stats.requests,
                    "success": m_stats.success,
                    "rate_limited": m_stats.rate_limited,
                    "errors": m_stats.errors,
                    "prompt_tokens": m_stats.prompt_tokens,
                    "completion_tokens": m_stats.completion_tokens,
                    "reasoning_tokens": m_stats.reasoning_tokens,
                    "cached_tokens": m_stats.cached_tokens,
                    "total_tokens": m_stats.total_tokens,
                    "configured_quota": quota,
                    "configured_token_quota": token_quota,
                    "quota_used_percent": used_pct,
                    "token_quota_used_percent": tok_pct,
                    "cooldown_remaining": rem_cd,
                    "drip_mode": m_stats.drip_mode,
                    "is_available": rem_cd == 0,
                }
            result[account.id] = {
                "name": account.name,
                "email": account.email,
                "auth_user": account.auth_user,
                "tier": tier_str,
                "enabled": account.enabled,
                "group": account.group,
                "notes": account.notes,
                "restricted_remaining": max(0, int(stats.restricted_until - time.time()))
                if stats.restricted_until > time.time()
                else 0,
                "restricted_reason": stats.restricted_reason,
                "requests": stats.total_requests,
                "success": stats.total_success,
                "rate_limited": stats.total_rate_limited,
                "errors": stats.total_errors,
                "today_total_requests": today_total_requests,
                "today_total_tokens": today_total_tokens,
                "last_used": (
                    datetime.fromtimestamp(stats.last_used, tz=UTC).isoformat()
                    if stats.last_used
                    else None
                ),
                "last_rate_limited": (
                    datetime.fromtimestamp(stats.last_rate_limited, tz=UTC).isoformat()
                    if stats.last_rate_limited
                    else None
                ),
                "is_available": account.enabled and stats.is_available(),
                "session_expired": stats.session_expired,
                "auth_errors": stats.auth_errors,
                "cooldown_remaining": int(stats.get_cooldown_remaining()),
                "model_cooldowns": model_cooldowns_dict,
                "today_models": today_models_data,
                # 保持前端现有组件向下读取容错
                "model_requests": {
                    m: s.requests for m, s in stats.daily_models.items()
                },
                "model_rate_limited": {
                    m: s.rate_limited for m, s in stats.daily_models.items()
                },
                "model_drip_mode": {
                    m: s.drip_mode for m, s in stats.daily_models.items()
                },
            }
        return result

    def _get_eligible_candidates(
        self,
        model: str | None = None,
        required_tiers: tuple[str, ...] | list[str] | None = None,
        active_groups: tuple[str, ...] | list[str] | None = None,
    ) -> list[tuple[AccountMeta, AccountStats]]:
        """过滤可用账号候选（使能开关、登录态、分组、订阅准入、429 冷却）。"""
        accounts = self._store.list_accounts()
        candidates: list[tuple[AccountMeta, AccountStats]] = []

        from aistudio_api.infrastructure.account.account_store import (
            is_account_allowed_for_source,
        )
        from aistudio_api.infrastructure.account.cookie_parser import (
            normalize_benefit_tier,
        )

        allowed_tier_keys = (
            {normalize_benefit_tier(t).lower() for t in required_tiers}
            if required_tiers
            else set()
        )
        for account in accounts:
            # 1. 主开关门禁
            if not account.enabled:
                continue
            # 1.5 本地直连 / 中转站用途隔离（支持按模型单独覆写）
            if not is_account_allowed_for_source(
                getattr(account, "route_scope", "both"),
                model=model,
                model_route_scopes=getattr(account, "model_route_scopes", None),
            ):
                continue
            # 2. 业务分组过滤
            if active_groups and account.group not in active_groups:
                continue
            # 3. 目标模型显式要求订阅过滤 (如 Pro/Ultra 抢切)
            if (
                allowed_tier_keys
                and normalize_benefit_tier(account.tier).lower()
                not in allowed_tier_keys
            ):
                continue
            stats = self._stats.setdefault(
                account.id, AccountStats(account_id=account.id)
            )
            # 4. 登录态与真 429 冷却检查
            if not stats.is_available(model):
                continue

            candidates.append((account, stats))

        # 5. 账号 × 模型 ACL：**过滤后为空就回退**，避免用户误配置把整池清空
        if model and candidates:
            try:
                from aistudio_api.application import account_acl

                _base = normalize_model_key(model) or ""
                if _base:
                    acl_cfg = account_acl.load()
                    if acl_cfg:
                        allowed = [
                            (acc, st)
                            for acc, st in candidates
                            if account_acl.is_allowed(acc.id, _base)
                        ]
                        if allowed:
                            candidates = allowed
                        elif acl_cfg:
                            logger.warning(
                                "账号模型 ACL 过滤后无可用候选，本次忽略 ACL: model=%s",
                                _base,
                            )
            except Exception:  # noqa: BLE001
                pass

        # 5. 上游模型能力要求过滤 (如果未传 required_tiers，按模型自身 accessModes 过滤)
        if model and candidates and not required_tiers:
            try:
                from aistudio_api.infrastructure.gateway.model_discovery import (
                    model_discovery,
                )

                tier_matched = [
                    (acc, st)
                    for acc, st in candidates
                    if model_discovery.is_model_allowed_for_tier(
                        model, getattr(acc, "tier", "Free")
                    )
                ]
                if tier_matched:
                    return tier_matched
            except Exception:
                pass

        return candidates

    def _score_candidate(
        self,
        account: AccountMeta,
        stats: AccountStats,
        model: str | None,
        current_account_id: str | None,
    ) -> float:
        """评估候选账号权重，综合考虑配额使用率、订阅层级、错误历史与空闲时间，选择成本最低的可用账号。"""
        from aistudio_api.infrastructure.gateway.model_defaults import (
            resolve_tier_quota_limits,
        )

        limits = resolve_tier_quota_limits(account.tier, model)
        m_stats = stats.get_model_daily(model)
        req_today = m_stats.requests

        # 1. 配额消耗比 (请求次数与 Token 数取最大消耗比，超额不禁用，仅增加成本分)
        req_exhaustion = req_today / max(1, limits.daily_limit)
        tok_exhaustion = (
            (m_stats.total_tokens / limits.daily_token_limit)
            if limits.daily_token_limit and limits.daily_token_limit > 0
            else 0.0
        )
        exhaustion_rate = max(req_exhaustion, tok_exhaustion)
        # 2. 调度配置与加权读取 (严格由 config.yaml 驱动，禁止硬编码与 fallback)
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_rotator_settings,
        )

        rot_cfg = get_configured_rotator_settings()
        raw_weights = rot_cfg["tier_weights"]
        if not isinstance(raw_weights, dict):
            raise RuntimeError("rotator 配置缺少 tier_weights 配置块")
        tier_clean = (account.tier or "Free").strip()
        lowered_weights = {str(k).lower(): float(str(v)) for k, v in raw_weights.items()}
        matched_weight = lowered_weights.get(tier_clean.lower())
        if matched_weight is None:
            if tier_clean.lower() == "pro_trial":
                matched_weight = lowered_weights.get("pro")
            elif tier_clean.lower() in ("ultra_trial", "ultra_20x"):
                matched_weight = lowered_weights.get("ultra")
        if matched_weight is None:
            matched_weight = float(str(raw_weights.get("Free", 0.0)))
        tier_weight = matched_weight

        strategy = str(rot_cfg.get("strategy") or "sticky").strip().lower()
        bonus_val = float(str(rot_cfg["stickiness_bonus"]))
        stick_threshold = float(str(rot_cfg["stickiness_threshold"]))
        drip_val = float(str(rot_cfg["drip_penalty"]))

        # 3. 黏性奖励：若启用 sticky 策略且当前账号为活跃账号且未超设定配额阈值，给予减分奖励
        stickiness_bonus = (
            -bonus_val
            if (
                strategy == "sticky"
                and account.id == current_account_id
                and exhaustion_rate < stick_threshold
            )
            else 0.0
        )
        drip_penalty = drip_val if m_stats.drip_mode else 0.0

        # 5. 错误与空闲时间
        now = time.time()
        idle_minutes = max(0.0, (now - stats.last_used) / 60.0)

        # 综合成本分：得分越低越优先选派
        return (
            (exhaustion_rate * 1000.0)
            + (tier_weight * 150.0)
            + (req_today * 5.0)
            + (stats.auth_errors * 200.0)
            + (stats.total_errors * 20.0)
            + drip_penalty
            + stickiness_bonus
            - min(100.0, idle_minutes * 0.5)
        )

    async def get_next_account(
        self,
        model: str | None = None,
        current_account_id: str | None = None,
        failed_account_id: str | None = None,
        required_tiers: tuple[str, ...] | list[str] | None = None,
        active_groups: tuple[str, ...] | list[str] | None = None,
        *,
        is_session_expired: bool = False,
        failed_account_ids: set[str] | list[str] | None = None,
        respect_capacity: bool = False,
    ) -> AccountMeta | None:
        """通过硬性过滤与软配额打分挑选最佳就绪账号。"""
        async with self._lock:
            candidates = self._get_eligible_candidates(
                model=model,
                required_tiers=required_tiers,
                active_groups=active_groups,
            )
            if not candidates:
                return None

            excluded = {aid for aid in (failed_account_ids or []) if aid}
            if failed_account_id:
                excluded.add(failed_account_id)

            # 过滤失败账号与已占用满并发/超时间窗频率限制的账号
            valid_candidates = [
                (a, s)
                for a, s in candidates
                if a.id not in excluded
            ]
            if respect_capacity and valid_candidates:
                from aistudio_api.application.concurrency_limiter import (
                    is_account_capacity_available,
                )

                valid_candidates = [
                    (a, s)
                    for a, s in valid_candidates
                    if is_account_capacity_available(a.id)
                ]
            if not valid_candidates:
                if is_session_expired or respect_capacity:
                    return None
                # 单账号重置刷新场景
                if failed_account_id:
                    for a, _ in candidates:
                        if a.id == failed_account_id:
                            return a
                return candidates[0][0]

            # 分模型严格轮换：每个模型维护一个独立指针，指向「本次该用哪个号」。
            # 语义（用户明确要求）：
            #   A 模型调用一次 → A 的指针从 1 号移到 2 号；
            #   B 模型没被调用过 → B 的指针仍在 1 号，下次调 B 还走 1 号。
            from aistudio_api.infrastructure.gateway.model_defaults import (
                get_configured_rotator_settings,
            )

            cfg = get_configured_rotator_settings()
            if str(cfg.get("strategy") or "sticky").strip().lower() in {
                "round_robin",
                "round-robin",
                "rr",
                "per_model_round_robin",
            }:
                key = normalize_model_key(model) or "general"
                by_id = {a.id: a for a, _ in valid_candidates}
                # 池顺序按账号 id 稳定排序，避免每次顺序漂移
                pool = sorted(by_id)
                # 记录本次实际使用的池，advance 时按同一顺序推进，避免和全量池错位
                self._model_pool[key] = pool
                cursor = self._model_cursor.get(key)

                chosen: AccountMeta | None = None
                if cursor in by_id:
                    chosen = by_id[cursor]
                elif cursor in pool:
                    # 指针指向的号本次不可用（失败/冷却/被过滤）→ 顺延到池里下一个可用号
                    start = pool.index(cursor)
                    for step in range(1, len(pool) + 1):
                        candidate_id = pool[(start + step) % len(pool)]
                        if candidate_id in by_id:
                            chosen = by_id[candidate_id]
                            break
                if chosen is None:
                    chosen = by_id[pool[0]]

                # 派号即推进：不依赖 success 事件（历史上有 success 被世代检查丢弃，
                # 导致指针永远不动、同一模型死磕同一个号）。每次派号只推进一次，
                # 因为 ensure_active_account 只在 attempt==0 时调用本方法。
                next_id = pool[(pool.index(chosen.id) + 1) % len(pool)]
                self._model_cursor[key] = next_id
                logger.info(
                    "分模型轮换: model=%s 派给 %s → 下次 %s",
                    key,
                    chosen.id,
                    next_id,
                )
                self._schedule_debounced_save()
                return chosen

            # 多维软打分选优
            best_account, _ = min(
                valid_candidates,
                key=lambda item: self._score_candidate(
                    item[0], item[1], model, current_account_id
                ),
            )
            if current_account_id and best_account.id != current_account_id:
                logger.debug(
                    "调度选中候选账号: %s -> %s, model=%s, tier=%s",
                    current_account_id,
                    best_account.id,
                    model,
                    best_account.tier,
                )
            return best_account

    def advance_model_cursor(self, model: str | None, account_id: str) -> None:
        """把「该模型」的号池指针移到下一个账号（只影响这一个模型）。

        由 record_success 在真实交付成功后调用，因此：
          - 失败/重试不会推进指针，同一个模型下次仍从原指针开始；
          - 其它模型各自的指针完全不受影响。

        池顺序优先取 `_model_pool`（get_next_account 本次实际使用的、已按
        tier/分组过滤的池），避免用全量账号池推进导致指针落到该模型不可用的号上。
        """
        key = normalize_model_key(model) or "general"
        all_ids = sorted(
            a.id for a in self._store.list_accounts() if getattr(a, "enabled", True)
        )
        pool = self._model_pool.get(key) or []
        # 缓存的池若已失效（账号被删/禁用），回退到全量池
        if not pool or any(pid not in all_ids for pid in pool):
            pool = all_ids
        if not pool:
            return
        if account_id in pool:
            nxt = pool[(pool.index(account_id) + 1) % len(pool)]
        else:
            nxt = pool[0]
        previous = self._model_cursor.get(key)
        self._model_cursor[key] = nxt
        if previous != nxt:
            logger.info(
                "分模型轮换推进: model=%s, 用 %s → 下次 %s", model, account_id, nxt
            )

    def get_model_cursor(self, model: str | None) -> str | None:
        return self._model_cursor.get(normalize_model_key(model) or "general")

    def get_all_model_cursors(self) -> dict[str, str]:
        """返回 {模型: 下次该用的账号 id}，供控制台展示。"""
        return dict(self._model_cursor)

    def record_success(
        self,
        account_id: str,
        model: str | None = None,
        usage: dict[str, object] | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_success(model, usage=usage)
        # 指针已在 get_next_account 派号时推进，这里不再推进（否则一次请求走两格）。
        self._schedule_debounced_save()

    def record_rate_limited(
        self,
        account_id: str,
        model: str | None = None,
        *,
        message: str | None = None,
        reset_seconds: int | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_rate_limited(
            model, message=message, reset_seconds=reset_seconds
        )
        left = self._stats[account_id].get_cooldown_remaining(model)
        logger.warning(
            "账号 %s 触发 429 限流: model=%s, 冷却 %d 秒（%.1f 小时）",
            account_id,
            model or "all",
            int(left),
            left / 3600,
        )
        self.save_state()

    def record_error(self, account_id: str, model: str | None = None) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_error(model)
        self.save_state()

    def record_auth_error(
        self,
        account_id: str,
        model: str | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_auth_error(model)
        logger.warning(
            "账号 %s 触发 HTTP 403",
            account_id,
        )
        self.save_state()

    def record_session_expired(
        self,
        account_id: str,
        model: str | None = None,
    ) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_session_expired(model)
        logger.error("账号 %s 登录态失效，已隔离", account_id)
        self.save_state()

    def record_restricted(
        self,
        account_id: str,
        *,
        reason: str = "",
        hours: float = 2.0,
    ) -> None:
        """账号服务受限：设账号级冷却（不永久禁用，到期自动恢复）。"""
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].record_restricted(reason=reason, hours=hours)
        self.save_state()

    def clear_restricted(self, account_id: str) -> bool:
        """手动解除账号的服务受限冷却状态。"""
        st = self._stats.get(account_id)
        if st is None:
            return False
        st.restricted_until = 0.0
        st.restricted_reason = ""
        self.save_state()
        return True


    def clear_cooldown(self, account_id: str, model: str | None = None) -> None:
        """清除指定账号的 429 锁定。"""
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self._stats[account_id].clear_cooldown(model)
        logger.info("清除账号冷却: account=%s, model=%s", account_id, model)
        self.save_state()

    def clear_all_cooldowns(self) -> None:
        """清除全部账号的所有模型 429 锁定。"""
        for stats in self._stats.values():
            stats.clear_cooldown()
        logger.info("已清除全部账号冷却状态")
        self.save_state()

    def add_account(self, account_id: str) -> None:
        if account_id not in self._stats:
            self._stats[account_id] = AccountStats(account_id=account_id)
        self.save_state()

    def _purge_ids_from_pools(self, account_ids: set[str]) -> None:
        """从统计与分模型号池/指针中移除指定账号。"""
        if not account_ids:
            return
        for acc_id in account_ids:
            self._stats.pop(acc_id, None)
        for model_key, pool in list(self._model_pool.items()):
            self._model_pool[model_key] = [
                acc_id for acc_id in pool if acc_id not in account_ids
            ]
        for model_key, cursor_id in list(self._model_cursor.items()):
            if cursor_id in account_ids:
                remaining = self._model_pool.get(model_key) or []
                if remaining:
                    self._model_cursor[model_key] = remaining[0]
                else:
                    self._model_cursor.pop(model_key, None)

    def remove_account(self, account_id: str) -> None:
        self._purge_ids_from_pools({account_id})
        self.save_state()

    def cleanup_ghost_accounts(self) -> list[str]:
        """清理已从 AccountStore 中删除但仍残留在 rotator_state 中的幽灵账号与残留指针。"""
        existing_ids = {a.id for a in self._store.list_accounts()}
        ghost_ids = [
            acc_id for acc_id in list(self._stats.keys()) if acc_id not in existing_ids
        ]
        cursor_ghost_ids = {
            cid
            for cid in self._model_cursor.values()
            if cid and cid not in existing_ids
        }
        pool_ghost_ids = {
            pid
            for pool in self._model_pool.values()
            for pid in pool
            if pid and pid not in existing_ids
        }
        all_ghosts = set(ghost_ids) | cursor_ghost_ids | pool_ghost_ids
        if all_ghosts:
            self._purge_ids_from_pools(all_ghosts)
            logger.info(
                "清理已删除账号残留状态: count=%d, ids=%s",
                len(all_ghosts),
                sorted(all_ghosts),
            )
            self.save_state()
        return sorted(all_ghosts)


_rotator: AccountRotator | None = None


def init_rotator(account_store: AccountStore) -> AccountRotator:
    global _rotator
    _rotator = AccountRotator(account_store)
    return _rotator
