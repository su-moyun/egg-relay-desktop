"""反代端单账号并发（默认 5，可配置）、总并发上限与滑动时间窗频率限制器。"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

DEFAULT_PER_ACCOUNT_MAX_CONCURRENCY = 5
DEFAULT_RATE_LIMIT_WINDOW = 60

_LOCK = threading.RLock()
_GLOBAL_INFLIGHT = 0
_ACCOUNT_INFLIGHT: dict[str, int] = {}
_GLOBAL_WINDOW_HITS: deque[float] = deque()
_ACCOUNT_WINDOW_HITS: dict[str, deque[float]] = {}

_MAX_TRACKED_TIMESTAMPS = 20000


class RateLimitExceededError(Exception):
    """超出反代并发或时间窗限流，用于快速返回 HTTP 429。"""

    def __init__(
        self,
        message: str,
        *,
        retry_after: int = 1,
        scope: str = "rate_limit",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.retry_after = max(1, int(retry_after))
        self.scope = scope


@dataclass(frozen=True)
class RotatorRateLimits:
    per_account_max_concurrency: int = DEFAULT_PER_ACCOUNT_MAX_CONCURRENCY
    global_max_concurrency: int = 0
    auto_distribute_concurrency: bool = True
    per_account_rate_limit_count: int = 0
    per_account_rate_limit_window: int = DEFAULT_RATE_LIMIT_WINDOW
    global_rate_limit_count: int = 0
    global_rate_limit_window: int = DEFAULT_RATE_LIMIT_WINDOW


def _parse_nonneg_int(raw: object, default: int) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, str) and not raw.strip():
        return default
    try:
        val = int(float(raw)) if isinstance(raw, (str, float)) else int(raw)
        return max(0, val)
    except (ValueError, TypeError):
        return default


def _parse_pos_int(raw: object, default: int) -> int:
    val = _parse_nonneg_int(raw, default)
    return val if val >= 1 else default


def get_configured_limits(config_path: object = None) -> RotatorRateLimits:
    """从 config.yaml 的 rotator 节热读取并发与时间窗限制（默认单号 5 并发，可改为 0 不限或任意正整数）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_rotator_settings,
    )

    try:
        rot_cfg = get_configured_rotator_settings(config_path)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        rot_cfg = {}

    raw_auto = rot_cfg.get("auto_distribute_concurrency")
    auto_distribute = raw_auto if isinstance(raw_auto, bool) else True

    return RotatorRateLimits(
        per_account_max_concurrency=_parse_nonneg_int(
            rot_cfg.get("per_account_max_concurrency"),
            DEFAULT_PER_ACCOUNT_MAX_CONCURRENCY,
        ),
        global_max_concurrency=_parse_nonneg_int(
            rot_cfg.get("global_max_concurrency"), 0
        ),
        auto_distribute_concurrency=auto_distribute,
        per_account_rate_limit_count=_parse_nonneg_int(
            rot_cfg.get("per_account_rate_limit_count"), 0
        ),
        per_account_rate_limit_window=_parse_pos_int(
            rot_cfg.get("per_account_rate_limit_window"), DEFAULT_RATE_LIMIT_WINDOW
        ),
        global_rate_limit_count=_parse_nonneg_int(
            rot_cfg.get("global_rate_limit_count"), 0
        ),
        global_rate_limit_window=_parse_pos_int(
            rot_cfg.get("global_rate_limit_window"), DEFAULT_RATE_LIMIT_WINDOW
        ),
    )


def resolve_account_concurrency_limits(
    accounts: Any = None,
    *,
    limits: RotatorRateLimits | None = None,
) -> dict[str, dict[str, Any]]:
    """计算每个账号当前生效的并发上限、手动覆写值及来源（manual/auto/default/disabled）。"""
    lim = limits or get_configured_limits()
    if accounts is None:
        try:
            from aistudio_api.api.state import runtime_state

            svc = runtime_state.account_service
            if svc is None:
                return {}
            accounts = svc.list_accounts()
        except Exception:  # noqa: BLE001
            return {}

    result: dict[str, dict[str, Any]] = {}
    enabled_items: list[tuple[str, int | None]] = []

    for acc in accounts:
        acc_id = str(getattr(acc, "id", "") or "").strip()
        if not acc_id:
            continue
        enabled = bool(getattr(acc, "enabled", True))
        raw_mc = getattr(acc, "max_concurrency", None)
        manual_val: int | None = None
        if raw_mc is not None and not isinstance(raw_mc, bool):
            try:
                parsed_mc = int(raw_mc)
                if parsed_mc >= 0:
                    manual_val = max(0, parsed_mc)
            except (ValueError, TypeError):
                manual_val = None

        if not enabled:
            result[acc_id] = {
                "effective": manual_val if manual_val is not None else 0,
                "manual": manual_val,
                "source": "disabled",
            }
            continue

        enabled_items.append((acc_id, manual_val))

    if lim.global_max_concurrency > 0 and lim.auto_distribute_concurrency:
        manual_sum = 0
        auto_ids: list[str] = []
        for acc_id, manual_val in enabled_items:
            if manual_val is not None:
                result[acc_id] = {
                    "effective": manual_val,
                    "manual": manual_val,
                    "source": "manual",
                }
                if manual_val > 0:
                    manual_sum += manual_val
            else:
                auto_ids.append(acc_id)

        auto_ids.sort()
        if auto_ids:
            remaining = max(0, lim.global_max_concurrency - manual_sum)
            base, rem = divmod(remaining, len(auto_ids))
            for i, acc_id in enumerate(auto_ids):
                alloc = max(1, base + (1 if i < rem else 0))
                result[acc_id] = {
                    "effective": alloc,
                    "manual": None,
                    "source": "auto",
                }
    else:
        for acc_id, manual_val in enabled_items:
            if manual_val is not None:
                result[acc_id] = {
                    "effective": manual_val,
                    "manual": manual_val,
                    "source": "manual",
                }
            else:
                result[acc_id] = {
                    "effective": lim.per_account_max_concurrency,
                    "manual": None,
                    "source": "default",
                }

    return result


def get_effective_account_max_concurrency(
    account_id: str,
    *,
    limits: RotatorRateLimits | None = None,
) -> int:
    """查询单个账号当前实际生效的并发上限；0 表示不限，-1 表示账号已停用，未找到时回落至 per_account_max_concurrency。"""
    lim = limits or get_configured_limits()
    clean_id = (account_id or "").strip()
    if not clean_id:
        return lim.per_account_max_concurrency
    resolved = resolve_account_concurrency_limits(limits=lim)
    info = resolved.get(clean_id)
    if info is not None:
        if info.get("source") == "disabled":
            return -1
        if "effective" in info:
            return max(0, int(info["effective"]))
    return lim.per_account_max_concurrency


def _prune_deque(q: deque[float], cutoff: float) -> None:
    while q and q[0] <= cutoff:
        q.popleft()
    while len(q) > _MAX_TRACKED_TIMESTAMPS:
        q.popleft()


def _count_since(q: deque[float], cutoff: float) -> tuple[int, float | None]:
    count = 0
    earliest: float | None = None
    for ts in q:
        if ts > cutoff:
            if earliest is None:
                earliest = ts
            count += 1
    return count, earliest


class RequestConcurrencyGuard:
    """单个请求生命周期内的反代全局 + 绑定账号并发与滑窗占用守卫（支持流式结束自动释放）。"""

    def __init__(self, limits: RotatorRateLimits | None = None) -> None:
        self.limits = limits or get_configured_limits()
        self._global_held = False
        self._account_id: str | None = None
        self._released = False

    @property
    def current_account_id(self) -> str | None:
        return self._account_id

    def acquire_global(self, *, now: float | None = None) -> None:
        global _GLOBAL_INFLIGHT
        if self._global_held:
            return
        cur_ts = time.monotonic() if now is None else float(now)
        lim = self.limits
        retain_win = max(lim.global_rate_limit_window, 60)
        with _LOCK:
            if lim.global_max_concurrency > 0 and _GLOBAL_INFLIGHT >= lim.global_max_concurrency:
                raise RateLimitExceededError(
                    f"反代总并发已达上限（当前 {_GLOBAL_INFLIGHT}/{lim.global_max_concurrency}），请稍后重试。",
                    retry_after=1,
                    scope="global_concurrency",
                )
            _prune_deque(_GLOBAL_WINDOW_HITS, cur_ts - retain_win)
            if lim.global_rate_limit_count > 0:
                cnt, earliest = _count_since(
                    _GLOBAL_WINDOW_HITS, cur_ts - lim.global_rate_limit_window
                )
                if cnt >= lim.global_rate_limit_count and earliest is not None:
                    retry_after = max(
                        1,
                        int(math.ceil(earliest + lim.global_rate_limit_window - cur_ts)),
                    )
                    raise RateLimitExceededError(
                        f"反代全局请求频率已达上限（{lim.global_rate_limit_window} 秒内限 {lim.global_rate_limit_count} 次），请 {retry_after} 秒后重试。",
                        retry_after=retry_after,
                        scope="global_rate_limit",
                    )
            _GLOBAL_INFLIGHT += 1
            _GLOBAL_WINDOW_HITS.append(cur_ts)
            self._global_held = True
            self._released = False

    def acquire_account(
        self, account_id: str, *, now: float | None = None
    ) -> tuple[bool, str, int]:
        """尝试为当前请求占用目标账号并发槽并校验时间窗频率；若同一账号已占用则直接复用。"""
        clean_id = (account_id or "").strip()
        if not clean_id:
            return True, "", 0
        if self._account_id == clean_id:
            return True, "", 0

        cur_ts = time.monotonic() if now is None else float(now)
        lim = get_configured_limits()
        self.limits = lim
        acc_limit = get_effective_account_max_concurrency(clean_id, limits=lim)
        retain_win = max(lim.per_account_rate_limit_window, 60)

        with _LOCK:
            if self._account_id is not None and self._account_id != clean_id:
                old_id = self._account_id
                cur_old = _ACCOUNT_INFLIGHT.get(old_id, 0)
                if cur_old <= 1:
                    _ACCOUNT_INFLIGHT.pop(old_id, None)
                else:
                    _ACCOUNT_INFLIGHT[old_id] = cur_old - 1
                self._account_id = None

            cur_inflight = _ACCOUNT_INFLIGHT.get(clean_id, 0)
            if acc_limit < 0:
                return (
                    False,
                    f"账号 {clean_id} 已停用",
                    1,
                )
            if acc_limit > 0 and cur_inflight >= acc_limit:
                return (
                    False,
                    f"账号 {clean_id} 当前并发已满（{cur_inflight}/{acc_limit}）",
                    1,
                )

            q = _ACCOUNT_WINDOW_HITS.setdefault(clean_id, deque())
            _prune_deque(q, cur_ts - retain_win)
            if lim.per_account_rate_limit_count > 0:
                cnt, earliest = _count_since(
                    q, cur_ts - lim.per_account_rate_limit_window
                )
                if cnt >= lim.per_account_rate_limit_count and earliest is not None:
                    retry_after = max(
                        1,
                        int(
                            math.ceil(
                                earliest + lim.per_account_rate_limit_window - cur_ts
                            )
                        ),
                    )
                    return (
                        False,
                        f"账号 {clean_id} 请求频率已达上限（{lim.per_account_rate_limit_window} 秒内限 {lim.per_account_rate_limit_count} 次）",
                        retry_after,
                    )

            _ACCOUNT_INFLIGHT[clean_id] = cur_inflight + 1
            q.append(cur_ts)
            self._account_id = clean_id
            return True, "", 0

    def release_account(self) -> None:
        with _LOCK:
            if self._account_id is not None:
                acc = self._account_id
                cur = _ACCOUNT_INFLIGHT.get(acc, 0)
                if cur <= 1:
                    _ACCOUNT_INFLIGHT.pop(acc, None)
                else:
                    _ACCOUNT_INFLIGHT[acc] = cur - 1
                self._account_id = None

    def release_all(self) -> None:
        global _GLOBAL_INFLIGHT
        with _LOCK:
            if self._account_id is not None:
                acc = self._account_id
                cur = _ACCOUNT_INFLIGHT.get(acc, 0)
                if cur <= 1:
                    _ACCOUNT_INFLIGHT.pop(acc, None)
                else:
                    _ACCOUNT_INFLIGHT[acc] = cur - 1
                self._account_id = None
            if self._global_held:
                if _GLOBAL_INFLIGHT > 0:
                    _GLOBAL_INFLIGHT -= 1
                self._global_held = False
            self._released = True

    def __del__(self) -> None:
        try:
            if self._global_held or self._account_id is not None:
                self.release_all()
        except Exception:
            pass


_CURRENT_GUARD: ContextVar[RequestConcurrencyGuard | None] = ContextVar(
    "aistudio_concurrency_guard", default=None
)


def acquire_global_guard(*, now: float | None = None) -> RequestConcurrencyGuard:
    """获取当前请求的全局并发/频率护卫，超出时直接抛 RateLimitExceededError（HTTP 429）。"""
    guard = RequestConcurrencyGuard(get_configured_limits())
    guard.acquire_global(now=now)
    return guard


def get_current_guard() -> RequestConcurrencyGuard | None:
    return _CURRENT_GUARD.get()


def set_current_guard(
    guard: RequestConcurrencyGuard | None,
) -> Token[RequestConcurrencyGuard | None]:
    return _CURRENT_GUARD.set(guard)


def reset_current_guard(token: Token[RequestConcurrencyGuard | None]) -> None:
    try:
        _CURRENT_GUARD.reset(token)
    except ValueError:
        _CURRENT_GUARD.set(None)


def is_account_capacity_available(
    account_id: str,
    *,
    exclude_account_id: str | None = None,
    now: float | None = None,
) -> bool:
    """检查指定账号当前是否仍有并发空位且未触发时间窗频率限制。"""
    clean_id = (account_id or "").strip()
    if not clean_id:
        return True
    lim = get_configured_limits()
    acc_limit = get_effective_account_max_concurrency(clean_id, limits=lim)
    if acc_limit < 0:
        return False
    cur_ts = time.monotonic() if now is None else float(now)
    with _LOCK:
        cur_inflight = _ACCOUNT_INFLIGHT.get(clean_id, 0)
        if clean_id == exclude_account_id and cur_inflight > 0:
            cur_inflight -= 1
        if acc_limit > 0 and cur_inflight >= acc_limit:
            return False
        if lim.per_account_rate_limit_count > 0:
            q = _ACCOUNT_WINDOW_HITS.get(clean_id)
            if q:
                cnt, _ = _count_since(q, cur_ts - lim.per_account_rate_limit_window)
                if cnt >= lim.per_account_rate_limit_count:
                    return False
    return True


def get_concurrency_snapshot(*, now: float | None = None) -> dict[str, Any]:
    """返回全局与逐账号实时并发数与最近时间窗请求统计。"""
    lim = get_configured_limits()
    account_limits = resolve_account_concurrency_limits(limits=lim)
    cur_ts = time.monotonic() if now is None else float(now)
    with _LOCK:
        _prune_deque(_GLOBAL_WINDOW_HITS, cur_ts - max(lim.global_rate_limit_window, 60))
        g_recent, _ = _count_since(_GLOBAL_WINDOW_HITS, cur_ts - lim.global_rate_limit_window)
        all_accs = set(_ACCOUNT_INFLIGHT.keys()) | set(_ACCOUNT_WINDOW_HITS.keys())
        acc_map: dict[str, dict[str, int]] = {}
        for acc_id in sorted(all_accs):
            q = _ACCOUNT_WINDOW_HITS.get(acc_id)
            recent_cnt = 0
            if q:
                _prune_deque(q, cur_ts - max(lim.per_account_rate_limit_window, 60))
                recent_cnt, _ = _count_since(
                    q, cur_ts - lim.per_account_rate_limit_window
                )
            inflight = _ACCOUNT_INFLIGHT.get(acc_id, 0)
            if inflight > 0 or recent_cnt > 0:
                acc_map[acc_id] = {
                    "inflight": inflight,
                    "recent_requests": recent_cnt,
                }
        return {
            "global_inflight": _GLOBAL_INFLIGHT,
            "global_max_concurrency": lim.global_max_concurrency,
            "auto_distribute_concurrency": lim.auto_distribute_concurrency,
            "global_recent_requests": g_recent,
            "global_rate_limit_count": lim.global_rate_limit_count,
            "global_rate_limit_window": lim.global_rate_limit_window,
            "per_account_max_concurrency": lim.per_account_max_concurrency,
            "per_account_rate_limit_count": lim.per_account_rate_limit_count,
            "per_account_rate_limit_window": lim.per_account_rate_limit_window,
            "accounts": acc_map,
            "account_limits": account_limits,
        }


def reset() -> None:
    """清空所有并发计数与时间窗记录（仅测试清理用）。"""
    global _GLOBAL_INFLIGHT
    with _LOCK:
        _GLOBAL_INFLIGHT = 0
        _ACCOUNT_INFLIGHT.clear()
        _GLOBAL_WINDOW_HITS.clear()
        _ACCOUNT_WINDOW_HITS.clear()
