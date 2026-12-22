"""InstaBox scheduled sandbox restarter (replaces continuous keep-alive).

Triggers sandbox restart/wake + start.sh ONLY at user-configured fixed times
(daily HH:MM schedule or fixed interval) or on demand via `--once`.
Between scheduled runs it performs zero polling, zero public pings, and zero
in-sandbox exec probes, allowing free sandboxes to suspend naturally when idle.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence
from zoneinfo import ZoneInfo

import httpx

try:
    from dotenv import load_dotenv

    _REPO_ROOT = Path(__file__).resolve().parents[1]
    load_dotenv(_REPO_ROOT / ".env", override=False)
    load_dotenv(override=False)
except ImportError:
    pass

API_BASE = os.getenv("INSTABOX_API_BASE", "https://api.instabox.sh").rstrip("/")
API_KEY = os.getenv("INSTABOX_API_KEY", "").strip()
MACHINE_ID = os.getenv("INSTABOX_MACHINE_ID", "").strip()
PROXY_URL = os.getenv("RELAY_PROXY_URL", "").strip() or None

DEFAULT_RESTART_TIMES = "00:00,06:00,12:00,18:00"
DEFAULT_MAX_COOLDOWN_WAIT = 8400
LOG_PATH = Path(os.getenv("INSTABOX_SCHEDULER_LOG_PATH", "instabox-scheduler.log"))

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_INTERVAL_RE = re.compile(r"^(\d+)\s*([smhd]?)$", re.IGNORECASE)
_STOP_EVENT = threading.Event()


def is_scheduler_enabled(raw: str | None = None) -> bool:
    """InstaBox 自动重启保活总开关：默认关闭（仅 1/true/yes/on 开启）。"""
    val = (
        raw
        if raw is not None
        else os.getenv("INSTABOX_SCHEDULER_ENABLED", "0")
    ).strip().lower()
    return val in {"1", "true", "yes", "on"}


def _setup_logging() -> logging.Logger:
    logger = logging.getLogger("instabox-scheduler")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    try:
        fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass
    return logger


log = _setup_logging()


def _is_placeholder(val: str) -> bool:
    low = (val or "").strip().lower()
    return not low or low.startswith(("ibk_your_", "m_your_", "replace_with", "your_"))


def parse_restart_times(raw: str) -> list[tuple[int, int]]:
    """Parse comma-separated HH:MM list into sorted unique (hour, minute) tuples."""
    text = (raw or "").strip()
    if not text:
        return []
    parsed: set[tuple[int, int]] = set()
    for part in text.split(","):
        item = part.strip()
        if not item:
            continue
        m = _TIME_RE.fullmatch(item)
        if not m:
            raise ValueError(
                f"无效的固定重启时刻 '{item}'，请使用 24 小时制 HH:MM（例如 09:00,14:00,20:00）"
            )
        hour, minute = int(m.group(1)), int(m.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"时刻超出范围 '{item}'（小时 0-23，分钟 0-59）")
        parsed.add((hour, minute))
    return sorted(parsed)


def parse_interval_seconds(raw: str) -> int | None:
    """Parse interval like '4h', '120m', '7200', '7200s', '1d' into seconds."""
    text = (raw or "").strip()
    if not text:
        return None
    m = _INTERVAL_RE.fullmatch(text)
    if not m:
        raise ValueError(
            f"无效的重启间隔 '{text}'，示例：7200、120m、4h、1d"
        )
    num = int(m.group(1))
    unit = (m.group(2) or "s").lower()
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    seconds = num * mult
    if seconds <= 0:
        raise ValueError(f"重启间隔必须大于 0（当前: {text}）")
    return seconds


def resolve_tz(tz_name: str | None = None):
    name = (tz_name if tz_name is not None else os.getenv("INSTABOX_SCHEDULE_TZ", "")).strip()
    if name:
        return ZoneInfo(name)
    return datetime.now().astimezone().tzinfo


def compute_next_time_run(
    now: datetime, times: Sequence[tuple[int, int]]
) -> datetime:
    """Compute the earliest scheduled datetime strictly after `now`."""
    if not times:
        raise ValueError("times cannot be empty")
    for day_offset in (0, 1):
        base = now + timedelta(days=day_offset)
        for hour, minute in times:
            cand = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if cand > now:
                return cand
    raise RuntimeError("unreachable")


def _headers(api_key: str, json_body: bool = False) -> dict[str, str]:
    h = {"X-API-Key": api_key}
    if json_body:
        h["Content-Type"] = "application/json"
        h["Idempotency-Key"] = str(uuid.uuid4())
    return h


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def get_machine(client: httpx.Client, api_base: str, api_key: str, machine_id: str) -> dict:
    r = client.get(
        f"{api_base}/v1/machines/{machine_id}",
        headers=_headers(api_key),
        timeout=20,
    )
    r.raise_for_status()
    data = r.json()
    return data.get("machine", data)


def exec_cmd(
    client: httpx.Client,
    api_base: str,
    api_key: str,
    machine_id: str,
    cmd: str,
    timeout: float = 60.0,
) -> dict:
    r = client.post(
        f"{api_base}/v1/machines/{machine_id}/exec",
        headers=_headers(api_key, json_body=True),
        json={"cmd": cmd},
        timeout=timeout,
    )
    r.raise_for_status()
    return r.json()


def post_lifecycle(
    client: httpx.Client,
    api_base: str,
    api_key: str,
    machine_id: str,
    action: str,
) -> httpx.Response:
    r = client.post(
        f"{api_base}/v1/machines/{machine_id}/{action}",
        headers=_headers(api_key, json_body=True),
        json={},
        timeout=30,
    )
    r.raise_for_status()
    return r


def wait_for_state(
    client: httpx.Client,
    api_base: str,
    api_key: str,
    machine_id: str,
    target_states: set[str],
    require_ready: bool = False,
    timeout_sec: int = 150,
) -> dict:
    deadline = time.monotonic() + timeout_sec
    last_state = None
    while time.monotonic() < deadline:
        m = get_machine(client, api_base, api_key, machine_id)
        state = m.get("state")
        ready = bool((m.get("runtime") or {}).get("ready"))
        if state != last_state:
            log.info("machine state -> %s (ready=%s)", state, ready)
            last_state = state
        if state in target_states and (not require_ready or ready):
            return m
        time.sleep(3)
    raise TimeoutError(f"Timed out waiting for {target_states}, last={last_state}")


def build_remote_start_command() -> str:
    remote_dir = os.getenv("KEEPALIVE_REMOTE_DIR", "/data/relay").rstrip("/")
    custom_cmd = os.getenv("INSTABOX_REMOTE_START_CMD", "").strip() or os.getenv(
        "KEEPALIVE_REMOTE_START_CMD", ""
    ).strip()
    if custom_cmd:
        return custom_cmd
    return f"bash {remote_dir}/start.sh"


def restart_and_boot_relay(
    client: httpx.Client,
    *,
    api_base: str | None = None,
    api_key: str | None = None,
    machine_id: str | None = None,
    restart_action: str | None = None,
    run_start_cmd: bool = True,
) -> dict:
    """Restart or wake the sandbox once, then run start.sh to bring up Egg Relay."""
    base = (
        api_base
        if api_base is not None
        else os.getenv("INSTABOX_API_BASE", API_BASE)
    ).rstrip("/")
    key = (api_key if api_key is not None else os.getenv("INSTABOX_API_KEY", API_KEY)).strip()
    mid = (
        machine_id
        if machine_id is not None
        else os.getenv("INSTABOX_MACHINE_ID", MACHINE_ID)
    ).strip()
    action_mode = (
        restart_action
        if restart_action is not None
        else os.getenv("INSTABOX_RESTART_ACTION", "pause_resume").strip().lower()
    )
    m = get_machine(client, base, key, mid)
    state = m.get("state")
    cooldown = _parse_iso(m.get("cooldownUntil"))
    now = datetime.now(timezone.utc)
    if cooldown and cooldown > now:
        try:
            max_wait = max(0, int(os.getenv("INSTABOX_MAX_COOLDOWN_WAIT", str(DEFAULT_MAX_COOLDOWN_WAIT))))
        except ValueError:
            max_wait = DEFAULT_MAX_COOLDOWN_WAIT
        remaining = int((cooldown - now).total_seconds()) + 2
        wait_s = min(remaining, max_wait) if max_wait > 0 else remaining
        log.warning("machine in cooldown until %s; sleeping %ds", cooldown.isoformat(), wait_s)
        time.sleep(wait_s)
        m = get_machine(client, base, key, mid)
        state = m.get("state")

    log.info("scheduled restart triggered (current state=%s, mode=%s)", state, action_mode)

    if state == "running":
        used_direct_restart = False
        if action_mode == "restart":
            try:
                post_lifecycle(client, base, key, mid, "restart")
                used_direct_restart = True
                time.sleep(2)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (404, 405, 501):
                    raise
                log.info("/restart endpoint unavailable (%d), falling back to pause -> resume", exc.response.status_code)

        if not used_direct_restart:
            post_lifecycle(client, base, key, mid, "pause")
            m = wait_for_state(
                client, base, key, mid, {"paused", "stopped"}, timeout_sec=120
            )
            state = m.get("state")
            time.sleep(2)

    if state in {"paused", "suspended"}:
        log.info("resuming machine...")
        post_lifecycle(client, base, key, mid, "resume")
    elif state in {"stopped", "off"}:
        log.info("starting machine...")
        post_lifecycle(client, base, key, mid, "start")

    m = wait_for_state(
        client, base, key, mid, {"running"}, require_ready=True, timeout_sec=150
    )
    log.info("machine running; runStartedAt=%s", m.get("runStartedAt"))

    if run_start_cmd and os.getenv("INSTABOX_RUN_START_ON_RESTART", "1") != "0":
        cmd = build_remote_start_command()
        res = exec_cmd(client, base, key, mid, f"{cmd} && echo STARTED", timeout=60)
        out = (res.get("stdout") or "").strip()
        log.info("remote start.sh result: %s", out or f"exit={res.get('exitCode')}")
    return m


def _install_signal_handlers() -> None:
    def _handle(_signum, _frame) -> None:
        _STOP_EVENT.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle)
            except Exception:
                pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="InstaBox scheduled sandbox restarter")
    p.add_argument(
        "--once",
        action="store_true",
        help="立即执行一次沙箱重启并拉起服务后退出（适合搭配 cron / 任务计划程序）",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="仅打印解析后的调度计划与下一次重启时间，不发起 API 请求",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="忽略 INSTABOX_SCHEDULER_ENABLED=0 默认关闭限制，强制启动常驻调度",
    )
    p.add_argument(
        "--mode",
        choices=("keepalive", "times", "interval"),
        default=None,
        help="运行模式：keepalive（持续保活）/ times（每日固定时刻）/ interval（固定间隔），默认读取 INSTABOX_KEEPALIVE_MODE",
    )
    return p


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    _install_signal_handlers()

    if not args.once and not args.dry_run and not args.force and not is_scheduler_enabled():
        log.info(
            "InstaBox 自动重启保活默认关闭（INSTABOX_SCHEDULER_ENABLED=0）。"
            "如需开启请在 .env 设置 INSTABOX_SCHEDULER_ENABLED=1 或使用 --once / --force。"
        )
        return

    mode_raw = (
        args.mode
        if args.mode is not None
        else os.getenv("INSTABOX_KEEPALIVE_MODE", "")
    ).strip().lower()

    if mode_raw == "keepalive":
        if args.dry_run:
            ping_iv = os.getenv("KEEPALIVE_PING_INTERVAL", "600").strip() or "600"
            renew_bf = os.getenv("KEEPALIVE_RENEW_BEFORE", "360").strip() or "360"
            check_iv = os.getenv("KEEPALIVE_CHECK_INTERVAL", "60").strip() or "60"
            print(
                f"mode=持续保活 (keepalive: ping={ping_iv}s, renew_before={renew_bf}s, check={check_iv}s)"
            )
            return
        try:
            from keeper import instabox_keepalive as _keepalive
        except ImportError:
            import instabox_keepalive as _keepalive

        keepalive_argv: list[str] = []
        if args.once:
            keepalive_argv.append("--once")
        if args.force:
            keepalive_argv.append("--force")
        _keepalive.main(keepalive_argv)
        return

    interval_raw = os.getenv("INSTABOX_RESTART_INTERVAL", "").strip()
    times_raw = os.getenv("INSTABOX_RESTART_TIMES", DEFAULT_RESTART_TIMES).strip()

    if mode_raw == "times":
        interval_sec = None
        times = parse_restart_times(times_raw)
    elif mode_raw == "interval":
        interval_sec = parse_interval_seconds(interval_raw) if interval_raw else None
        times = []
    else:
        interval_sec = parse_interval_seconds(interval_raw) if interval_raw else None
        times = parse_restart_times(times_raw) if not interval_sec else []

    if not args.once and interval_sec is None and not times:
        raise SystemExit(
            "未配置调度计划：请设置 INSTABOX_RESTART_TIMES（如 00:00,06:00,12:00,18:00）"
            "或 INSTABOX_RESTART_INTERVAL（如 6h），或使用 --once 单次执行。"
        )

    tz = resolve_tz()
    now = datetime.now(tz)
    if interval_sec is not None:
        mode_desc = f"固定间隔每 {interval_sec}s"
        if interval_sec < 1800:
            log.warning(
                "INSTABOX_RESTART_INTERVAL=%ds 小于 30 分钟空闲窗口，频繁重启仍可能触发 InstaBox 免费套餐条款 2(e)(ii) 限制。",
                interval_sec,
            )
    elif times:
        fmt_times = ",".join(f"{h:02d}:{m:02d}" for h, m in times)
        mode_desc = f"每日固定时刻 [{fmt_times}]"
    else:
        mode_desc = "单次立即执行 (--once)"

    if args.dry_run:
        if interval_sec is not None:
            nxt = now + timedelta(seconds=interval_sec)
        elif times:
            nxt = compute_next_time_run(now, times)
        else:
            nxt = now
        print(f"mode={mode_desc} next_run={nxt.isoformat()}")
        return

    api_base = os.getenv("INSTABOX_API_BASE", API_BASE).rstrip("/")
    api_key = os.getenv("INSTABOX_API_KEY", API_KEY).strip()
    machine_id = os.getenv("INSTABOX_MACHINE_ID", MACHINE_ID).strip()
    proxy_url = os.getenv("RELAY_PROXY_URL", PROXY_URL or "").strip() or None

    if _is_placeholder(api_key) or _is_placeholder(machine_id):
        raise SystemExit(
            "Missing or placeholder INSTABOX_API_KEY / INSTABOX_MACHINE_ID in environment / .env"
        )

    log.info("instabox-scheduler started for machine=%s (%s)", machine_id, mode_desc)

    with httpx.Client(proxy=proxy_url, timeout=20) as client:
        if args.once:
            restart_and_boot_relay(
                client, api_base=api_base, api_key=api_key, machine_id=machine_id
            )
            return

        next_run = (
            now + timedelta(seconds=interval_sec)
            if interval_sec is not None
            else compute_next_time_run(now, times)
        )

        while not _STOP_EVENT.is_set():
            now = datetime.now(tz)
            wait_sec = (next_run - now).total_seconds()
            if wait_sec > 0:
                log.info(
                    "next scheduled restart at %s (sleeping %.1f min, zero polling/keepalive)",
                    next_run.strftime("%Y-%m-%d %H:%M:%S"),
                    wait_sec / 60.0,
                )
                if _STOP_EVENT.wait(timeout=wait_sec):
                    break

            try:
                restart_and_boot_relay(
                    client, api_base=api_base, api_key=api_key, machine_id=machine_id
                )
            except Exception as exc:
                log.error("scheduled restart failed: %s", exc)

            now_after = datetime.now(tz)
            next_run = (
                now_after + timedelta(seconds=interval_sec)
                if interval_sec is not None
                else compute_next_time_run(now_after, times)
            )


if __name__ == "__main__":
    main()
