"""InstaBox continuous keep-alive daemon for Egg Relay.

Periodically probes sandbox health / executes idempotent start.sh and optional
public heartbeat pings to prevent the 30-minute idle suspension on free-tier
sandboxes, and proactively renews (pause -> resume -> start.sh) before hitting
`maxRunMinutes`.

Default-off (`INSTABOX_SCHEDULER_ENABLED=0`); enable explicitly in `.env` or
run with `--once` / `--force`.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import httpx

try:
    from dotenv import load_dotenv

    _REPO_ROOT = Path(__file__).resolve().parents[1]
    load_dotenv(_REPO_ROOT / ".env", override=False)
    load_dotenv(override=False)
except ImportError:
    pass

try:
    from keeper import instabox_scheduler as _scheduler
except ImportError:
    import instabox_scheduler as _scheduler

API_BASE = _scheduler.API_BASE
API_KEY = _scheduler.API_KEY
MACHINE_ID = _scheduler.MACHINE_ID
PROXY_URL = _scheduler.PROXY_URL
DEFAULT_MAX_COOLDOWN_WAIT = _scheduler.DEFAULT_MAX_COOLDOWN_WAIT

restart_and_boot_relay = _scheduler.restart_and_boot_relay
get_machine = _scheduler.get_machine
exec_cmd = _scheduler.exec_cmd
post_lifecycle = _scheduler.post_lifecycle
wait_for_state = _scheduler.wait_for_state
build_remote_start_command = _scheduler.build_remote_start_command
_parse_iso = _scheduler._parse_iso
is_scheduler_enabled = _scheduler.is_scheduler_enabled
_is_placeholder = _scheduler._is_placeholder
compute_next_time_run = _scheduler.compute_next_time_run
parse_interval_seconds = _scheduler.parse_interval_seconds
parse_restart_times = _scheduler.parse_restart_times

DEFAULT_PING_INTERVAL = 600
DEFAULT_RENEW_BEFORE = 360
DEFAULT_CHECK_INTERVAL = 60
DEFAULT_REMOTE_DIR = "/data/relay"

PING_URL = os.getenv("RELAY_PING_URL", "").strip()
LOG_PATH = Path(os.getenv("KEEPALIVE_LOG_PATH", "logs/instabox-keepalive.log"))

_STOP_EVENT = threading.Event()


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _setup_logging(*, attach_file: bool = False) -> logging.Logger:
    logger = logging.getLogger("instabox-keepalive")
    fmt = logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    if attach_file and not any(isinstance(h, logging.FileHandler) for h in logger.handlers):
        log_path = Path(os.getenv("KEEPALIVE_LOG_PATH", str(LOG_PATH)))
        try:
            if log_path.parent and str(log_path.parent) not in ("", "."):
                log_path.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(log_path, encoding="utf-8")
            fh.setFormatter(fmt)
            logger.addHandler(fh)
        except OSError:
            pass
    return logger


log = _setup_logging(attach_file=False)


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


def _resolve_start_command(
    *, remote_dir: str | None = None, start_cmd: str | None = None
) -> str:
    if start_cmd and start_cmd.strip():
        return start_cmd.strip()
    if remote_dir is not None and remote_dir.strip():
        return f"bash {remote_dir.strip().rstrip('/')}/start.sh"
    return build_remote_start_command()


def _remaining_run_seconds(m: dict, *, now: datetime | None = None) -> float | None:
    runtime = m.get("runtime") or {}
    limits = m.get("limits") or {}
    max_run_min = (
        m.get("maxRunMinutes")
        if m.get("maxRunMinutes") is not None
        else runtime.get("maxRunMinutes", limits.get("maxRunMinutes"))
    )
    started_raw = (
        m.get("runStartedAt")
        or runtime.get("runStartedAt")
        or runtime.get("startedAt")
    )
    started = _parse_iso(started_raw)
    if max_run_min is None or started is None:
        return None
    try:
        max_sec = float(max_run_min) * 60.0
    except (TypeError, ValueError):
        return None
    if max_sec <= 0:
        return None
    cur = now if now is not None else datetime.now(timezone.utc)
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    elapsed = (cur - started).total_seconds()
    return max_sec - elapsed


def ensure_relay_started(
    client: httpx.Client,
    *,
    api_base: str | None = None,
    api_key: str | None = None,
    machine_id: str | None = None,
    remote_dir: str | None = None,
    start_cmd: str | None = None,
    health_port: int | None = None,
    timeout: float = 60.0,
) -> dict:
    """Check gateway health inside the sandbox via exec_cmd and start it if down."""
    base = (
        api_base
        if api_base is not None
        else os.getenv("INSTABOX_API_BASE", API_BASE)
    ).rstrip("/")
    key = (
        api_key if api_key is not None else os.getenv("INSTABOX_API_KEY", API_KEY)
    ).strip()
    mid = (
        machine_id
        if machine_id is not None
        else os.getenv("INSTABOX_MACHINE_ID", MACHINE_ID)
    ).strip()
    cmd = _resolve_start_command(remote_dir=remote_dir, start_cmd=start_cmd)
    port = (
        health_port
        if health_port is not None
        else _env_int("GATEWAY_PORT", 3001, minimum=1)
    )
    probe_cmd = (
        f"if curl -fsS --max-time 5 http://127.0.0.1:{port}/health >/dev/null 2>&1; "
        f"then echo ALIVE; else {cmd} && echo STARTED; fi"
    )
    res = exec_cmd(client, base, key, mid, probe_cmd, timeout=timeout)
    out = (res.get("stdout") or "").strip()
    log.info("remote keepalive probe result: %s", out or f"exit={res.get('exitCode')}")
    return res


def ping_public(
    ping_url: str | None,
    *,
    proxy_url: str | None = None,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> bool:
    """Send an optional public HTTP GET heartbeat ping (e.g. Cloudflare tunnel /health)."""
    url = (ping_url or "").strip()
    if not url:
        return False
    try:
        if client is not None:
            resp = client.get(url, timeout=timeout)
        else:
            with httpx.Client(
                proxy=proxy_url, timeout=timeout, follow_redirects=True
            ) as hc:
                resp = hc.get(url)
        ok = 200 <= resp.status_code < 400
        if ok:
            log.info("public ping OK (%d): %s", resp.status_code, url)
        else:
            log.warning("public ping HTTP %d: %s", resp.status_code, url)
        return ok
    except Exception as exc:
        log.warning("public ping failed (%s): %s", url, exc)
        return False


def renew_machine(
    client: httpx.Client,
    m: dict | None = None,
    *,
    api_base: str | None = None,
    api_key: str | None = None,
    machine_id: str | None = None,
    max_cooldown_wait: int | None = None,
    remote_dir: str | None = None,
    start_cmd: str | None = None,
) -> dict:
    """Wait out cooldown if any, wake/renew the machine to running+ready, then start relay."""
    base = (
        api_base
        if api_base is not None
        else os.getenv("INSTABOX_API_BASE", API_BASE)
    ).rstrip("/")
    key = (
        api_key if api_key is not None else os.getenv("INSTABOX_API_KEY", API_KEY)
    ).strip()
    mid = (
        machine_id
        if machine_id is not None
        else os.getenv("INSTABOX_MACHINE_ID", MACHINE_ID)
    ).strip()
    if max_cooldown_wait is None:
        cooldown_cap = _env_int(
            "INSTABOX_MAX_COOLDOWN_WAIT", DEFAULT_MAX_COOLDOWN_WAIT, minimum=0
        )
    else:
        cooldown_cap = max(0, int(max_cooldown_wait))

    if m is None:
        m = get_machine(client, base, key, mid)

    cooldown = _parse_iso(m.get("cooldownUntil"))
    now = datetime.now(timezone.utc)
    if cooldown and cooldown > now:
        remaining = int((cooldown - now).total_seconds()) + 2
        wait_s = min(remaining, cooldown_cap) if cooldown_cap > 0 else remaining
        log.warning(
            "machine in cooldown until %s; sleeping %ds", cooldown.isoformat(), wait_s
        )
        time.sleep(wait_s)
        m = get_machine(client, base, key, mid)

    state = m.get("state")
    if state == "running":
        log.info("renewing running machine via pause -> resume...")
        post_lifecycle(client, base, key, mid, "pause")
        m = wait_for_state(
            client, base, key, mid, {"paused", "stopped"}, timeout_sec=120
        )
        state = m.get("state")
        time.sleep(2)

    if state in {"paused", "suspended"}:
        log.info("resuming machine (state=%s)...", state)
        post_lifecycle(client, base, key, mid, "resume")
    elif state in {"stopped", "off"}:
        log.info("starting machine (state=%s)...", state)
        post_lifecycle(client, base, key, mid, "start")

    m = wait_for_state(
        client, base, key, mid, {"running"}, require_ready=True, timeout_sec=150
    )
    log.info("machine running and ready; runStartedAt=%s", m.get("runStartedAt"))

    ensure_relay_started(
        client,
        api_base=base,
        api_key=key,
        machine_id=mid,
        remote_dir=remote_dir,
        start_cmd=start_cmd,
    )
    return m


def run_keepalive_step(
    client: httpx.Client,
    m: dict,
    state_tracker: dict[str, Any],
    *,
    api_base: str | None = None,
    api_key: str | None = None,
    machine_id: str | None = None,
    ping_url: str | None = None,
    proxy_url: str | None = None,
    ping_interval: int | None = None,
    renew_before: int | None = None,
    max_cooldown_wait: int | None = None,
    remote_dir: str | None = None,
    start_cmd: str | None = None,
    now_mono: float | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Execute one keep-alive evaluation step against machine status `m`.

    - Renews when state != 'running', runtime.ready is False, or remaining runtime
      before `maxRunMinutes` is <= `renew_before`.
    - Otherwise executes `ensure_relay_started` + `ping_public` every `ping_interval` seconds.
    """
    base = (
        api_base
        if api_base is not None
        else os.getenv("INSTABOX_API_BASE", API_BASE)
    ).rstrip("/")
    key = (
        api_key if api_key is not None else os.getenv("INSTABOX_API_KEY", API_KEY)
    ).strip()
    mid = (
        machine_id
        if machine_id is not None
        else os.getenv("INSTABOX_MACHINE_ID", MACHINE_ID)
    ).strip()
    eff_ping_url = (
        ping_url if ping_url is not None else os.getenv("RELAY_PING_URL", PING_URL)
    ).strip()
    eff_proxy_url = (
        proxy_url
        if proxy_url is not None
        else (os.getenv("RELAY_PROXY_URL", PROXY_URL or "").strip() or None)
    )
    eff_ping_interval = (
        max(0, int(ping_interval))
        if ping_interval is not None
        else _env_int("KEEPALIVE_PING_INTERVAL", DEFAULT_PING_INTERVAL, minimum=1)
    )
    eff_renew_before = (
        max(0, int(renew_before))
        if renew_before is not None
        else _env_int("KEEPALIVE_RENEW_BEFORE", DEFAULT_RENEW_BEFORE, minimum=0)
    )
    mono = time.monotonic() if now_mono is None else float(now_mono)

    state = m.get("state")
    ready = bool((m.get("runtime") or {}).get("ready"))
    remaining_s = _remaining_run_seconds(m, now=now_utc)

    needs_renew = (
        state != "running"
        or not ready
        or (remaining_s is not None and remaining_s <= eff_renew_before)
    )
    if needs_renew:
        if state != "running" or not ready:
            log.warning(
                "machine needs recovery (state=%s, ready=%s); renewing...",
                state,
                ready,
            )
        else:
            log.info(
                "machine remaining runtime %.0fs <= renew_before %ds; renewing...",
                remaining_s or 0.0,
                eff_renew_before,
            )
        new_m = renew_machine(
            client,
            m,
            api_base=base,
            api_key=key,
            machine_id=mid,
            max_cooldown_wait=max_cooldown_wait,
            remote_dir=remote_dir,
            start_cmd=start_cmd,
        )
        state_tracker["last_ping_mono"] = mono
        state_tracker["last_renew_mono"] = mono
        return {
            "action": "renewed",
            "state": new_m.get("state"),
            "ready": bool((new_m.get("runtime") or {}).get("ready")),
            "machine": new_m,
            "remaining_seconds": _remaining_run_seconds(new_m, now=now_utc),
        }

    last_ping = state_tracker.get("last_ping_mono")
    if last_ping is None or (mono - float(last_ping)) >= eff_ping_interval:
        exec_res = ensure_relay_started(
            client,
            api_base=base,
            api_key=key,
            machine_id=mid,
            remote_dir=remote_dir,
            start_cmd=start_cmd,
        )
        ping_ok = ping_public(eff_ping_url, proxy_url=eff_proxy_url)
        state_tracker["last_ping_mono"] = mono
        return {
            "action": "pinged",
            "state": state,
            "ready": ready,
            "ping_ok": ping_ok,
            "exec_result": exec_res,
            "remaining_seconds": remaining_s,
        }

    return {
        "action": "idle",
        "state": state,
        "ready": ready,
        "remaining_seconds": remaining_s,
    }


def run_keepalive_once(
    client: httpx.Client,
    *,
    api_base: str | None = None,
    api_key: str | None = None,
    machine_id: str | None = None,
    ping_url: str | None = None,
    proxy_url: str | None = None,
    renew_before: int | None = None,
    max_cooldown_wait: int | None = None,
    remote_dir: str | None = None,
    start_cmd: str | None = None,
) -> dict[str, Any]:
    """Fetch machine status and execute one probe or recovery action."""
    base = (
        api_base
        if api_base is not None
        else os.getenv("INSTABOX_API_BASE", API_BASE)
    ).rstrip("/")
    key = (
        api_key if api_key is not None else os.getenv("INSTABOX_API_KEY", API_KEY)
    ).strip()
    mid = (
        machine_id
        if machine_id is not None
        else os.getenv("INSTABOX_MACHINE_ID", MACHINE_ID)
    ).strip()
    m = get_machine(client, base, key, mid)
    return run_keepalive_step(
        client,
        m,
        {},
        api_base=base,
        api_key=key,
        machine_id=mid,
        ping_url=ping_url,
        proxy_url=proxy_url,
        ping_interval=0,
        renew_before=renew_before,
        max_cooldown_wait=max_cooldown_wait,
        remote_dir=remote_dir,
        start_cmd=start_cmd,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="InstaBox continuous keep-alive daemon")
    p.add_argument(
        "--once",
        action="store_true",
        help="立即执行一次探活或唤醒恢复后退出",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="忽略 INSTABOX_SCHEDULER_ENABLED=0 默认关闭限制，强制启动持续保活守护",
    )
    p.add_argument(
        "--ping-interval",
        type=int,
        default=None,
        help="心跳探活间隔秒数（默认读取 KEEPALIVE_PING_INTERVAL 或 600）",
    )
    p.add_argument(
        "--renew-before",
        type=int,
        default=None,
        help="距离 maxRunMinutes 到期前多少秒主动续期（默认读取 KEEPALIVE_RENEW_BEFORE 或 360）",
    )
    p.add_argument(
        "--ping-url",
        type=str,
        default=None,
        help="可选公网心跳探活 URL（默认读取 RELAY_PING_URL）",
    )
    p.add_argument(
        "--check-interval",
        type=int,
        default=None,
        help="状态检查轮询间隔秒数（默认读取 KEEPALIVE_CHECK_INTERVAL 或 60）",
    )
    return p


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    _install_signal_handlers()

    if not args.once and not args.force and not is_scheduler_enabled():
        log.info(
            "InstaBox 持续保活默认关闭（INSTABOX_SCHEDULER_ENABLED=0）。"
            "如需开启请在 .env 设置 INSTABOX_SCHEDULER_ENABLED=1 或使用 --once / --force。"
        )
        return

    _setup_logging(attach_file=True)

    api_base = os.getenv("INSTABOX_API_BASE", API_BASE).rstrip("/")
    api_key = os.getenv("INSTABOX_API_KEY", API_KEY).strip()
    machine_id = os.getenv("INSTABOX_MACHINE_ID", MACHINE_ID).strip()
    proxy_url = os.getenv("RELAY_PROXY_URL", PROXY_URL or "").strip() or None
    ping_url = (
        args.ping_url
        if args.ping_url is not None
        else os.getenv("RELAY_PING_URL", PING_URL)
    ).strip()
    ping_interval = (
        max(1, args.ping_interval)
        if args.ping_interval is not None
        else _env_int("KEEPALIVE_PING_INTERVAL", DEFAULT_PING_INTERVAL, minimum=1)
    )
    renew_before = (
        max(0, args.renew_before)
        if args.renew_before is not None
        else _env_int("KEEPALIVE_RENEW_BEFORE", DEFAULT_RENEW_BEFORE, minimum=0)
    )
    check_interval = (
        max(1, args.check_interval)
        if args.check_interval is not None
        else _env_int("KEEPALIVE_CHECK_INTERVAL", DEFAULT_CHECK_INTERVAL, minimum=1)
    )
    max_cooldown_wait = _env_int(
        "INSTABOX_MAX_COOLDOWN_WAIT", DEFAULT_MAX_COOLDOWN_WAIT, minimum=0
    )

    if _is_placeholder(api_key) or _is_placeholder(machine_id):
        raise SystemExit(
            "Missing or placeholder INSTABOX_API_KEY / INSTABOX_MACHINE_ID in environment / .env"
        )

    log.info(
        "instabox-keepalive started for machine=%s (ping=%ds, renew_before=%ds, check=%ds)",
        machine_id,
        ping_interval,
        renew_before,
        check_interval,
    )

    with httpx.Client(proxy=proxy_url, timeout=20) as client:
        if args.once:
            run_keepalive_once(
                client,
                api_base=api_base,
                api_key=api_key,
                machine_id=machine_id,
                ping_url=ping_url,
                proxy_url=proxy_url,
                renew_before=renew_before,
                max_cooldown_wait=max_cooldown_wait,
            )
            return

        state_tracker: dict[str, Any] = {}
        while not _STOP_EVENT.is_set():
            try:
                m = get_machine(client, api_base, api_key, machine_id)
                result = run_keepalive_step(
                    client,
                    m,
                    state_tracker,
                    api_base=api_base,
                    api_key=api_key,
                    machine_id=machine_id,
                    ping_url=ping_url,
                    proxy_url=proxy_url,
                    ping_interval=ping_interval,
                    renew_before=renew_before,
                    max_cooldown_wait=max_cooldown_wait,
                )
                log.debug("keepalive step action=%s state=%s", result.get("action"), result.get("state"))
            except Exception as exc:
                log.error("keepalive step failed: %s", exc)

            if _STOP_EVENT.wait(timeout=check_interval):
                break


__all__ = [
    "API_BASE",
    "DEFAULT_CHECK_INTERVAL",
    "DEFAULT_MAX_COOLDOWN_WAIT",
    "DEFAULT_PING_INTERVAL",
    "DEFAULT_REMOTE_DIR",
    "DEFAULT_RENEW_BEFORE",
    "LOG_PATH",
    "_STOP_EVENT",
    "_parse_iso",
    "build_parser",
    "build_remote_start_command",
    "compute_next_time_run",
    "ensure_relay_started",
    "exec_cmd",
    "get_machine",
    "is_scheduler_enabled",
    "main",
    "parse_interval_seconds",
    "parse_restart_times",
    "ping_public",
    "post_lifecycle",
    "renew_machine",
    "restart_and_boot_relay",
    "run_keepalive_once",
    "run_keepalive_step",
    "wait_for_state",
]


if __name__ == "__main__":
    main()

