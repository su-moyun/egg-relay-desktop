"""Lifecycle supervisor for the desktop backend worker processes."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import httpx

from .config_init import (
    CLOUDFLARED_PROTOCOLS,
    CLOUDFLARED_PROXY_MODES,
    DesktopSettings,
    build_aistudio_env,
    build_gateway_env,
    build_worker_base_env,
    ensure_aistudio_config,
    load_desktop_settings,
    normalize_cloudflared_proxy_mode,
    save_desktop_settings,
)
from .constants import (
    DEFAULT_AI_PORT,
    DEFAULT_GATEWAY_PORT,
    WORKER_AISTUDIO,
    WORKER_GATEWAY,
)
from .paths import AppPaths, is_frozen, resolve_app_paths
from .process_guard import ProcessGuard
from .proxy import detect_system_proxy, normalize_proxy_url
from .secrets_mgr import SecretsBundle, ensure_secrets

_UNSET = object()


def find_free_port(preferred: int) -> int:
    """Return ``preferred`` when bindable on 127.0.0.1, else an ephemeral port."""
    preferred_port = int(preferred)

    def _bindable(port: int) -> bool:
        if not (0 < port < 65536):
            return False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return True
            except OSError:
                return False

    if _bindable(preferred_port):
        return preferred_port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class RotatingLogWriter:
    """Minimal thread-safe size-based rotating append-only log writer."""

    def __init__(
        self,
        path: Path,
        max_bytes: int = 2 * 1024 * 1024,
        backups: int = 3,
    ) -> None:
        self.path = Path(path)
        self.max_bytes = max(1024, int(max_bytes))
        self.backups = max(1, int(backups))
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _rotate_if_needed(self) -> None:
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size < self.max_bytes:
            return
        for index in range(self.backups - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            target = self.path.with_name(f"{self.path.name}.{index + 1}")
            if source.exists():
                with contextlib.suppress(OSError):
                    os.replace(source, target)
        with contextlib.suppress(OSError):
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))

    def write(self, data: bytes) -> None:
        """Append bytes, rotating first when the current file is too large."""
        if not data:
            return
        with self._lock:
            self._rotate_if_needed()
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("ab") as handle:
                    handle.write(data)
            except OSError:
                return

    def write_line(self, text: str) -> None:
        """Append a single UTF-8 line."""
        self.write((text.rstrip("\n") + "\n").encode("utf-8", errors="replace"))


@dataclass
class WorkerState:
    """Tracked runtime state for a single worker process."""

    name: str
    port: int
    command: list[str]
    log_path: Path
    sink: RotatingLogWriter
    proc: subprocess.Popen[bytes] | None = None
    reader: threading.Thread | None = None

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc is not None else None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


def _format_http_error(prefix: str, response: httpx.Response) -> str:
    """Extract a readable error message without truncating Windows log paths."""
    detail = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, Mapping):
        for key in ("message", "detail", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                detail = value.strip()
                break
    if not detail:
        detail = str(getattr(response, "text", "") or "").strip()
    if len(detail) > 600:
        detail = detail[:600] + "..."
    return f"{prefix}: HTTP {response.status_code} {detail}".rstrip()


_QUICK_URL_EXTRACT_RE = re.compile(
    r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE
)
_QUICK_REG_CHECK_RE = re.compile(r"Registered tunnel connection\b")


def _select_latest_quick_log(target: Path) -> Path | None:
    if target.is_file():
        return target
    if not target.is_dir():
        return None
    candidates = [
        target / name for name in ("quick-gw.log", "quick-gw.alt.log") if (target / name).is_file()
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime_ns)


def inspect_quick_tunnel_log(target: Path) -> dict[str, Any]:
    """Parse structured JSON or text lines from ``quick-gw.log`` for diagnostics."""
    log_file = _select_latest_quick_log(Path(target))
    result: dict[str, Any] = {
        "log_file": str(log_file) if log_file is not None else "",
        "url": "",
        "registered": False,
        "last_error": "",
        "suggested_protocol": "",
        "stalled_at_request": False,
    }
    if log_file is None:
        return result
    try:
        text = log_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return result
    if not text.strip():
        return result

    url_match = _QUICK_URL_EXTRACT_RE.search(text)
    if url_match:
        result["url"] = url_match.group(0).rstrip("/")
    result["registered"] = bool(_QUICK_REG_CHECK_RE.search(text))

    last_error = ""
    suggested_protocol = ""
    saw_request = False
    udp_failed = False
    tcp_passed = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "Requesting new quick Tunnel" in line:
            saw_request = True
        parsed: dict[str, Any] | None = None
        if line.startswith("{") and line.endswith("}"):
            with contextlib.suppress(ValueError, TypeError):
                obj = json.loads(line)
                if isinstance(obj, dict):
                    parsed = obj
        if parsed is not None:
            level = str(parsed.get("level") or "").strip().lower()
            msg = str(parsed.get("message") or "").strip()
            err = str(parsed.get("error") or "").strip()
            details = str(parsed.get("details") or "").strip()
            component = str(parsed.get("component") or "").strip()
            status = str(parsed.get("status") or "").strip().lower()
            sug = str(parsed.get("suggested_protocol") or "").strip().lower()
            if sug in ("quic", "http2"):
                suggested_protocol = sug
            if component == "UDP Connectivity" and status == "fail":
                udp_failed = True
            if component == "TCP Connectivity" and status == "pass":
                tcp_passed = True
            if level == "error":
                if msg and err:
                    last_error = f"{msg}: {err}"
                else:
                    last_error = err or msg or line
            elif status == "fail" and details:
                last_error = last_error or f"{component}: {details}"
            continue

        low = line.lower()
        if "udp connectivity" in low and "fail" in low:
            udp_failed = True
        if "tcp connectivity" in low and "pass" in low:
            tcp_passed = True
        if any(
            marker in low
            for marker in (
                "err ",
                "tls handshake with edge error",
                "unable to establish connection",
                "failed to dial",
                "failed to request quick tunnel",
                "context deadline exceeded",
                "no recent network activity",
                "serve tunnel error",
                "connection refused",
                "connection reset",
                "i/o timeout",
            )
        ):
            last_error = line

    if not suggested_protocol and udp_failed and tcp_passed:
        suggested_protocol = "http2"
    if not suggested_protocol and last_error:
        low_err = last_error.lower()
        if "quic" in low_err or "no recent network activity" in low_err:
            suggested_protocol = "http2"
        elif "tls handshake with edge error" in low_err or "eof" in low_err:
            suggested_protocol = "quic"

    result["last_error"] = last_error
    result["suggested_protocol"] = suggested_protocol
    result["stalled_at_request"] = bool(
        saw_request and not result["url"] and not result["registered"] and not last_error
    )
    return result


class RelaySupervisor:
    """Start, monitor, reconfigure and gracefully stop both backend workers."""

    def __init__(
        self,
        paths: AppPaths | None = None,
        *,
        settings: DesktopSettings | None = None,
        secrets: SecretsBundle | None = None,
        python_executable: str | None = None,
        startup_timeout: float = 35.0,
        log_max_bytes: int = 2 * 1024 * 1024,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self.paths = paths or resolve_app_paths()
        self.paths.ensure_user_dirs()
        self.settings = settings or load_desktop_settings(self.paths)
        self._secrets = secrets
        self.python_executable = python_executable or sys.executable
        self.startup_timeout = float(startup_timeout)
        self.log_max_bytes = int(log_max_bytes)
        self._base_env_override = dict(base_env) if base_env is not None else None
        self._guard = ProcessGuard()
        self._workers: dict[str, WorkerState] = {}
        self._ai_port: int | None = None
        self._gateway_port: int | None = None
        self._gateway_cloudflared_proxy: str = ""
        self._started = False
        self._supervisor_log = RotatingLogWriter(
            self.paths.logs_dir / "supervisor.log", self.log_max_bytes
        )

    # ------------------------------------------------------------------ properties

    @property
    def secrets(self) -> SecretsBundle:
        """Lazy secrets bundle (loaded or generated under secrets_dir)."""
        if self._secrets is None:
            self._secrets = ensure_secrets(self.paths)
        return self._secrets

    @property
    def ai_port(self) -> int | None:
        """Port currently assigned to the aistudio-api worker."""
        return self._ai_port

    @property
    def gateway_port(self) -> int | None:
        """Port currently assigned to the gateway worker."""
        return self._gateway_port

    @property
    def ai_base_url(self) -> str:
        """Base URL of the aistudio-api worker."""
        return f"http://127.0.0.1:{self._ai_port}" if self._ai_port else ""

    @property
    def gateway_base_url(self) -> str:
        """Base URL of the gateway worker."""
        return (
            f"http://127.0.0.1:{self._gateway_port}" if self._gateway_port else ""
        )

    @property
    def is_running(self) -> bool:
        """True when both workers are alive."""
        if not self._workers:
            return False
        return all(state.alive() for state in self._workers.values())

    @property
    def worker_pids(self) -> dict[str, int | None]:
        """Mapping of worker name to current PID."""
        return {name: state.pid for name, state in self._workers.items()}

    # ------------------------------------------------------------------ logging

    def _log(self, message: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self._supervisor_log.write_line(f"{stamp} {message}")

    @staticmethod
    def _redact_proxy(proxy_value: str | None) -> str:
        if not proxy_value:
            return ""
        if "@" in proxy_value and "://" in proxy_value:
            scheme, rest = proxy_value.split("://", 1)
            _userinfo, host = rest.split("@", 1)
            return f"{scheme}://***@{host}"
        return proxy_value

    # ------------------------------------------------------------------ proxy / env

    def effective_proxy(self) -> str:
        """Resolve the effective ``AISTUDIO_PROXY`` value for the current settings."""
        mode = self.settings.proxy_mode
        if mode == "direct":
            return "direct"
        if mode == "custom":
            normalized = normalize_proxy_url(self.settings.proxy_url)
            if not normalized:
                raise ValueError("自定义代理地址不能为空")
            return normalized
        return detect_system_proxy() or "direct"

    def _base_env(self) -> dict[str, str]:
        if self._base_env_override is not None:
            return dict(self._base_env_override)
        return build_worker_base_env()

    def _compute_pythonpath(self, env: Mapping[str, str]) -> str:
        if is_frozen():
            return str(env.get("PYTHONPATH") or "")
        parts: list[str] = []
        desktop_src = Path(__file__).resolve().parent.parent  # desktop/src
        if desktop_src.is_dir():
            parts.append(str(desktop_src))
        if self.paths.aistudio_src_dir is not None:
            parts.append(str(self.paths.aistudio_src_dir))
        elif (self.paths.repo_root / "aistudio-api" / "src").is_dir():
            parts.append(str(self.paths.repo_root / "aistudio-api" / "src"))
        if self.paths.gateway_source_dir is not None:
            parts.append(str(self.paths.gateway_source_dir))
        existing = str(env.get("PYTHONPATH") or "")
        for item in existing.split(os.pathsep):
            if item and item not in parts:
                parts.append(item)
        deduped: list[str] = []
        for item in parts:
            if item not in deduped:
                deduped.append(item)
        return os.pathsep.join(deduped)

    def _worker_command(self, name: str) -> list[str]:
        if is_frozen():
            return [self.python_executable, "--worker", name]
        return [
            self.python_executable,
            "-m",
            "egg_relay_desktop.worker_entry",
            "--worker",
            name,
        ]

    def aistudio_env(self, port: int, proxy_value: str) -> dict[str, str]:
        """Build the full child environment for an aistudio-api worker."""
        env = build_aistudio_env(
            self.paths,
            self.secrets,
            port,
            proxy_value,
            base_env=self._base_env(),
        )
        pythonpath = self._compute_pythonpath(env)
        if pythonpath:
            env["PYTHONPATH"] = pythonpath
        return env

    def resolved_cloudflared_proxy(self) -> str:
        """Return ``GATEWAY_CLOUDFLARED_PROXY`` for the current settings."""
        mode = normalize_cloudflared_proxy_mode(
            getattr(self.settings, "cloudflared_proxy_mode", "direct")
        )
        if mode != "follow":
            return ""
        eff = str(self.effective_proxy() or "").strip()
        if eff.lower() in ("", "direct", "none", "off"):
            return ""
        return eff

    def gateway_env(self, gw_port: int) -> dict[str, str]:
        """Build the full child environment for a gateway worker."""
        ai_port = self._ai_port or DEFAULT_AI_PORT
        protocol = getattr(self.settings, "cloudflared_protocol", "auto")
        cf_proxy = self.resolved_cloudflared_proxy()
        env = build_gateway_env(
            self.paths,
            self.secrets,
            ai_port,
            gw_port,
            base_env=self._base_env(),
            cloudflared_protocol=protocol,
            cloudflared_proxy=cf_proxy,
        )
        pythonpath = self._compute_pythonpath(env)
        if pythonpath:
            env["PYTHONPATH"] = pythonpath
        return env

    # ------------------------------------------------------------------ startup

    def start(self) -> None:
        """Prepare config/secrets, launch both workers and wait for health."""
        if self.is_running:
            raise RuntimeError("RelaySupervisor 已经在运行")

        self.paths.ensure_user_dirs()
        if not self._guard.available:
            self._guard = ProcessGuard()
        secrets_bundle = self.secrets
        ensure_aistudio_config(
            self.paths.aistudio_config_file,
            self.paths.aistudio_default_config,
            secrets_bundle.upstream_api_key,
        )
        proxy_value = self.effective_proxy()
        self._ai_port = find_free_port(DEFAULT_AI_PORT)
        self._start_worker(WORKER_AISTUDIO, self._ai_port, proxy_value)
        try:
            self._wait_healthy(WORKER_AISTUDIO, self.startup_timeout)
            self._gateway_port = find_free_port(DEFAULT_GATEWAY_PORT)
            self._start_worker(WORKER_GATEWAY, self._gateway_port, proxy_value)
            self._wait_healthy(WORKER_GATEWAY, self.startup_timeout)
        except Exception:
            self.stop_all()
            raise
        self._started = True
        self._log(
            "started workers: "
            f"aistudio-api=:{self._ai_port} gateway=:{self._gateway_port} "
            f"proxy={self._redact_proxy(proxy_value)}"
        )

    def _start_worker(self, name: str, port: int, proxy_value: str) -> None:
        if name == WORKER_AISTUDIO:
            env = self.aistudio_env(port, proxy_value)
        else:
            env = self.gateway_env(port)
            self._gateway_cloudflared_proxy = str(
                env.get("GATEWAY_CLOUDFLARED_PROXY") or ""
            )
        log_path = self.paths.logs_dir / f"{name}.log"
        sink = RotatingLogWriter(log_path, self.log_max_bytes)
        command = self._worker_command(name)
        popen_kwargs: dict[str, Any] = {
            "env": env,
            "cwd": str(self.paths.user_data_dir),
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "bufsize": 0,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(command, **popen_kwargs)
        self._guard.assign_process(proc)
        state = WorkerState(
            name=name,
            port=port,
            command=command,
            log_path=log_path,
            sink=sink,
            proc=proc,
        )
        state.reader = threading.Thread(
            target=self._pump_logs,
            args=(state,),
            name=f"egg-relay-log-{name}",
            daemon=True,
        )
        state.reader.start()
        self._workers[name] = state
        self._log(f"spawned {name} pid={proc.pid} port={port}")

    @staticmethod
    def _pump_logs(state: WorkerState) -> None:
        proc = state.proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                state.sink.write(chunk)
        except Exception:  # noqa: BLE001 - log pump must never crash supervisor
            pass
        finally:
            with contextlib.suppress(Exception):
                proc.stdout.close()

    # ------------------------------------------------------------------ health

    def _health_ok(self, port: int, timeout: float = 1.0) -> bool:
        try:
            with httpx.Client(
                trust_env=False,
                timeout=timeout,
                follow_redirects=False,
            ) as client:
                response = client.get(f"http://127.0.0.1:{int(port)}/health")
            return response.status_code == 200
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _tail_log(path: Path, max_chars: int = 2000) -> str:
        try:
            data = path.read_bytes()
        except OSError:
            return ""
        text = data[-max_chars:].decode("utf-8", errors="replace").strip()
        return text

    def _wait_healthy(self, name: str, timeout: float) -> None:
        state = self._workers.get(name)
        if state is None:
            raise RuntimeError(f"worker {name} 未启动")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            proc = state.proc
            if proc is not None and proc.poll() is not None:
                tail = self._tail_log(state.log_path)
                raise RuntimeError(
                    f"{name} worker 提前退出 (exit={proc.returncode}): {tail}"
                )
            if self._health_ok(state.port, timeout=0.8):
                return
            time.sleep(0.15)
        tail = self._tail_log(state.log_path)
        raise RuntimeError(
            f"{name} worker 在 {timeout:.1f} 秒内未通过 /health 探测: {tail}"
        )

    # ------------------------------------------------------------------ reconfiguration

    def update_proxy(self, proxy_mode: str, proxy_url: str = "") -> None:
        """Persist new proxy settings and hot-restart the aistudio-api worker."""
        if proxy_mode not in ("auto", "custom", "direct"):
            raise ValueError(f"不支持的代理模式: {proxy_mode}")
        normalized_url = ""
        if proxy_mode == "custom":
            normalized = normalize_proxy_url(proxy_url)
            if not normalized:
                raise ValueError("自定义代理地址不能为空")
            normalized_url = normalized
        self.settings.proxy_mode = proxy_mode
        self.settings.proxy_url = normalized_url
        save_desktop_settings(self.paths, self.settings)
        ai_state = self._workers.get(WORKER_AISTUDIO)
        if ai_state is not None and ai_state.alive():
            self.restart_aistudio()
        gw_state = self._workers.get(WORKER_GATEWAY)
        if (
            gw_state is not None
            and gw_state.alive()
            and self.resolved_cloudflared_proxy() != self._gateway_cloudflared_proxy
        ):
            self.restart_gateway()

    def update_cloudflared_proxy_mode(self, proxy_mode: str) -> bool:
        """Persist ``cloudflared_proxy_mode`` and restart gateway if env changed."""
        mode = str(proxy_mode or "").strip().lower()
        if mode not in CLOUDFLARED_PROXY_MODES:
            raise ValueError("隧道代理模式必须是 direct 或 follow")
        self.settings.cloudflared_proxy_mode = mode
        save_desktop_settings(self.paths, self.settings)
        gw_state = self._workers.get(WORKER_GATEWAY)
        if (
            gw_state is not None
            and gw_state.alive()
            and self.resolved_cloudflared_proxy() != self._gateway_cloudflared_proxy
        ):
            self.restart_gateway()
            return True
        return False

    def restart_gateway(self) -> None:
        """Stop and restart only the gateway worker with refreshed env."""
        if WORKER_GATEWAY not in self._workers:
            raise RuntimeError("gateway worker 未运行")
        with contextlib.suppress(Exception):
            self.stop_quick_tunnel()
        old_gw_port = self._gateway_port or DEFAULT_GATEWAY_PORT
        self._stop_worker(WORKER_GATEWAY)
        new_gw_port = find_free_port(old_gw_port)
        self._gateway_port = new_gw_port
        self._start_worker(WORKER_GATEWAY, new_gw_port, self.effective_proxy())
        try:
            self._wait_healthy(WORKER_GATEWAY, self.startup_timeout)
        except Exception:
            self._stop_worker(WORKER_GATEWAY)
            raise
        self._log(
            f"restarted gateway on :{new_gw_port} "
            f"cloudflared_proxy={self._redact_proxy(self._gateway_cloudflared_proxy) or 'direct'}"
        )

    def restart_aistudio(self) -> None:
        """Stop and restart only the aistudio-api worker with fresh env."""
        if WORKER_AISTUDIO not in self._workers:
            raise RuntimeError("aistudio-api worker 未运行")
        old_port = self._ai_port or DEFAULT_AI_PORT
        proxy_value = self.effective_proxy()
        self._stop_worker(WORKER_AISTUDIO)
        new_port = find_free_port(old_port)
        self._ai_port = new_port
        self._start_worker(WORKER_AISTUDIO, new_port, proxy_value)
        try:
            self._wait_healthy(WORKER_AISTUDIO, self.startup_timeout)
        except Exception:
            self._stop_worker(WORKER_AISTUDIO)
            raise
        gateway_state = self._workers.get(WORKER_GATEWAY)
        if (
            new_port != old_port
            and gateway_state is not None
            and gateway_state.alive()
        ):
            old_gw_port = self._gateway_port or DEFAULT_GATEWAY_PORT
            self._stop_worker(WORKER_GATEWAY)
            self._gateway_port = find_free_port(old_gw_port)
            self._start_worker(WORKER_GATEWAY, self._gateway_port, proxy_value)
            try:
                self._wait_healthy(WORKER_GATEWAY, self.startup_timeout)
            except Exception:
                self._stop_worker(WORKER_GATEWAY)
                raise
        self._log(
            f"restarted aistudio-api on :{new_port} "
            f"proxy={self._redact_proxy(proxy_value)}"
        )

    # ------------------------------------------------------------------ shutdown

    @staticmethod
    def _request_stop(state: WorkerState) -> None:
        proc = state.proc
        if proc is None or proc.poll() is not None:
            return
        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.write(b"STOP\n")
                proc.stdin.flush()
            with contextlib.suppress(Exception):
                proc.stdin.close()

    @staticmethod
    def _terminate_worker(state: WorkerState) -> None:
        proc = state.proc
        if proc is None or proc.poll() is not None:
            return
        if os.name == "nt":
            with contextlib.suppress(Exception):
                proc.terminate()
            try:
                proc.wait(timeout=3.0)
                return
            except subprocess.TimeoutExpired:
                pass
        else:
            with contextlib.suppress(Exception):
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=3.0)
                return
            except subprocess.TimeoutExpired:
                pass
        with contextlib.suppress(Exception):
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), getattr(signal, "SIGKILL", signal.SIGTERM))
            else:
                proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=3.0)

    @staticmethod
    def _finish_worker(state: WorkerState) -> None:
        proc = state.proc
        if proc is not None:
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            with contextlib.suppress(Exception):
                proc.wait(timeout=1.0)
        if state.reader is not None and state.reader.is_alive():
            state.reader.join(timeout=2.0)
        if proc is not None and proc.stdout is not None:
            with contextlib.suppress(Exception):
                proc.stdout.close()

    def _stop_worker(self, name: str, timeout: float = 12.0) -> None:
        state = self._workers.pop(name, None)
        if state is None:
            return
        self._request_stop(state)
        proc = state.proc
        if proc is not None:
            try:
                proc.wait(timeout=max(0.1, timeout))
            except subprocess.TimeoutExpired:
                self._terminate_worker(state)
        self._finish_worker(state)

    def stop_all(self, timeout: float = 20.0) -> None:
        """Gracefully stop every worker and close the job guard."""
        states = list(self._workers.values())
        self._started = False
        for state in reversed(states):
            self._request_stop(state)
        deadline = time.monotonic() + max(0.1, timeout)
        for state in reversed(states):
            proc = state.proc
            if proc is None or proc.poll() is not None:
                continue
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                self._terminate_worker(state)
        for state in reversed(states):
            if state.proc is not None and state.proc.poll() is None:
                self._terminate_worker(state)
        for state in reversed(states):
            self._finish_worker(state)
        self._workers.clear()
        with contextlib.suppress(Exception):
            self._guard.close()
        if states:
            self._log("stopped all workers")

    def close(self) -> None:
        """Alias for ``stop_all`` for explicit resource cleanup."""
        self.stop_all()

    def __enter__(self) -> RelaySupervisor:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.stop_all()
        return False

    # ------------------------------------------------------------------ admin APIs

    def _admin_cookie_headers(self) -> dict[str, str]:
        secret = self.secrets.admin_secret
        exp = int(time.time() + 3600)
        payload = f"1.{exp}"
        signature = hmac.new(
            secret.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return {"Cookie": f"gw_admin={payload}.{signature}"}

    def _gateway_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        if not self._gateway_port:
            raise RuntimeError("gateway worker 未运行")
        headers = self._admin_cookie_headers()
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        with httpx.Client(
            base_url=self.gateway_base_url,
            headers=headers,
            trust_env=False,
            timeout=timeout,
        ) as client:
            response = client.request(method, path, params=params, json=json_body)
        if response.status_code >= 400:
            raise RuntimeError(
                _format_http_error(f"gateway {method} {path} 失败", response)
            )
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {"data": data}

    def _ai_json(self, path: str, timeout: float = 6.0) -> Any:
        if not self._ai_port:
            raise RuntimeError("aistudio-api worker 未运行")
        headers = {"Authorization": f"Bearer {self.secrets.web_password}"}
        with httpx.Client(
            base_url=self.ai_base_url,
            headers=headers,
            trust_env=False,
            timeout=timeout,
        ) as client:
            response = client.get(path)
        if response.status_code >= 400:
            raise RuntimeError(
                _format_http_error(f"aistudio-api GET {path} 失败", response)
            )
        try:
            return response.json()
        except ValueError:
            return None

    def get_gateway_admin_info(self) -> dict[str, Any]:
        """Fetch gateway admin-side info (access URLs, portal path, quick URL)."""
        return self._gateway_json("GET", "/__gateway/access-info")

    def get_quick_tunnel_url(self) -> str:
        """Return the current quick tunnel URL or an empty string."""
        data = self._gateway_json("GET", "/__gateway/quick-url")
        return str(data.get("url") or data.get("quick_url") or "")

    def get_quick_tunnel_status(self) -> dict[str, Any]:
        """Return normalized quick tunnel status from ``/__gateway/quick-url``.

        New gateways report ``running``/``registered``/``connections``/
        ``protocol``/``last_error``; legacy gateways only return ``url`` and
        ``api_url``, in which case the missing fields are inferred safely.
        """
        data = self._gateway_json("GET", "/__gateway/quick-url")
        url = str(data.get("url") or data.get("quick_url") or "")
        api_url = str(data.get("api_url") or (f"{url}/v1" if url else ""))

        raw_running = data.get("running")
        running = bool(raw_running) if raw_running is not None else bool(url)

        raw_registered = data.get("registered")
        registered = (
            bool(raw_registered) if raw_registered is not None else bool(url)
        )

        raw_connections = data.get("connections")
        if raw_connections is None:
            connections = 1 if registered else 0
        elif isinstance(raw_connections, Mapping):
            connections = len(raw_connections)
        elif isinstance(raw_connections, (list, tuple, set)):
            connections = len(raw_connections)
        else:
            try:
                connections = int(raw_connections)
            except (TypeError, ValueError):
                connections = 1 if registered else 0
        connections = max(0, connections)

        protocol = str(data.get("protocol") or "").strip().lower()
        last_error = str(data.get("last_error") or data.get("error") or "")
        suggested_protocol = ""
        if not last_error or (running and not registered):
            local_info = inspect_quick_tunnel_log(self.paths.cloudflared_dir)
            if not last_error:
                last_error = str(local_info.get("last_error") or "")
            suggested_protocol = str(local_info.get("suggested_protocol") or "")
        status_dict: dict[str, Any] = {
            "url": url,
            "api_url": api_url,
            "running": running,
            "registered": registered,
            "connections": connections,
            "protocol": protocol,
            "last_error": last_error,
        }
        if suggested_protocol:
            status_dict["suggested_protocol"] = suggested_protocol
        return status_dict

    def rotate_quick_tunnel(self, protocol: str | None = None) -> dict[str, Any]:
        """Ask the gateway to rotate the quick tunnel, with auto protocol fallback."""
        payload: dict[str, Any] | None = None
        params: dict[str, Any] | None = None
        normalized: str | None = None
        if protocol is not None:
            normalized = str(protocol).strip().lower()
            if normalized not in CLOUDFLARED_PROTOCOLS:
                raise ValueError("隧道协议必须是 auto / quic / http2")
            payload = {"protocol": normalized}
            # 同时带 query 与 JSON body，兼容新旧网关的不同读取方式。
            params = {"protocol": normalized}
        try:
            return self._gateway_json(
                "POST",
                "/__gateway/quick-url/rotate",
                params=params,
                json_body=payload,
                timeout=50.0,
            )
        except RuntimeError as exc:
            err_text = str(exc)
            local_info = inspect_quick_tunnel_log(self.paths.cloudflared_dir)
            suggested = str(local_info.get("suggested_protocol") or "").strip().lower()
            local_err = str(local_info.get("last_error") or "").strip()
            combined_low = f"{err_text}\n{local_err}".lower()

            if not suggested:
                if "quic" in combined_low or "no recent network activity" in combined_low:
                    suggested = "http2"
                elif "tls handshake with edge error" in combined_low or "eof" in combined_low:
                    suggested = "quic"

            is_rate_limited = any(
                marker in combined_low
                for marker in (
                    "429 too many requests",
                    "error 1015",
                    "rate limit",
                    "too many requests",
                )
            )
            can_fallback = normalized in (None, "auto") and not is_rate_limited
            if can_fallback and suggested in ("http2", "quic"):
                self._log(
                    f"quick tunnel rotate failed under auto; retrying with protocol={suggested} "
                    f"(reason={local_err or err_text[:120]})"
                )
                try:
                    retried = self._gateway_json(
                        "POST",
                        "/__gateway/quick-url/rotate",
                        params={"protocol": suggested},
                        json_body={"protocol": suggested},
                        timeout=35.0,
                    )
                    if isinstance(retried, dict) and not retried.get("protocol"):
                        retried["protocol"] = suggested
                    return retried
                except RuntimeError as retry_exc:
                    exc = retry_exc
                    err_text = str(retry_exc)
                    local_info = inspect_quick_tunnel_log(self.paths.cloudflared_dir)
                    local_err = str(local_info.get("last_error") or "").strip()

            hints: list[str] = []
            if local_err and local_err not in err_text:
                hints.append(f"日志报错：{local_err}")
            if is_rate_limited:
                hints.append("检测到 Cloudflare 429/1015 限流，已跳过自动重试以免加重封禁，请稍后再试")
            elif local_info.get("stalled_at_request"):
                hints.append(
                    "停在请求 trycloudflare.com（cloudflared 不读取 HTTP_PROXY 环境变量，"
                    "请检查是否开启 TUN 并确认分流规则未设置 PROCESS-NAME,cloudflared.exe,DIRECT）"
                )
            elif suggested in ("http2", "quic"):
                proto_label = "HTTP/2" if suggested == "http2" else suggested.upper()
                hints.append(f"建议在协议下拉框手动切为 {proto_label} 重试")
            if hints:
                raise RuntimeError(f"{err_text}（{'；'.join(hints)}）") from exc
            raise

    def stop_quick_tunnel(self) -> dict[str, Any]:
        """Ask the gateway to stop the quick tunnel and clear the URL file."""
        return self._gateway_json(
            "POST", "/__gateway/quick-url/stop", timeout=30.0
        )

    def list_google_accounts(self) -> list[dict[str, Any]]:
        """Return logged-in Google accounts from aistudio-api."""
        data = self._ai_json("/api/accounts")
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def list_known_models(self, *, refresh: bool = False) -> list[str]:
        """Return known model IDs discovered by the gateway."""
        params = {"refresh": "true"} if refresh else None
        data = self._gateway_json("GET", "/__gateway/known-models", params=params)
        raw = data.get("models")
        if not isinstance(raw, list):
            return []
        return [str(m).strip() for m in raw if str(m).strip()]

    def list_api_keys(self) -> list[dict[str, Any]]:
        """Return public API keys managed by the gateway."""
        data = self._gateway_json("GET", "/api/token/")
        payload = data.get("data")
        items = payload.get("items") if isinstance(payload, dict) else []
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]

    def create_api_key(
        self,
        name: str,
        *,
        purpose: str = "",
        ttl_seconds: int | None = None,
        expire_action: str | None = None,
        allow_web_search: bool | None = None,
        error_cooldown: bool | None = None,
        max_concurrency: int | None = None,
        rate_limit_count: int | None = None,
        rate_limit_window: int | None = None,
        model_mode: str = "all",
        allowed_models: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a new gateway API key and return its record."""
        body: dict[str, Any] = {"name": name}
        clean_purpose = str(purpose or "").strip()
        if clean_purpose:
            body["purpose"] = clean_purpose[:120]
        if ttl_seconds is not None:
            body["ttl_seconds"] = int(ttl_seconds)
        if expire_action:
            body["expire_action"] = str(expire_action).strip()
        if allow_web_search is not None:
            body["allow_web_search"] = bool(allow_web_search)
        if error_cooldown is not None:
            body["error_cooldown"] = bool(error_cooldown)
        if max_concurrency is not None:
            body["max_concurrency"] = int(max_concurrency)
        if rate_limit_count is not None:
            body["rate_limit_count"] = int(rate_limit_count)
        if rate_limit_window is not None:
            body["rate_limit_window"] = int(rate_limit_window)
        if model_mode and model_mode != "all":
            body["model_mode"] = model_mode
        if allowed_models is not None:
            body["allowed_models"] = list(allowed_models)
        data = self._gateway_json("POST", "/api/token/", json_body=body)
        item = data.get("data")
        return item if isinstance(item, dict) else {}

    def toggle_api_key(self, token_id: int) -> dict[str, Any]:
        """Enable/disable a gateway API key."""
        data = self._gateway_json("POST", f"/api/token/{int(token_id)}/toggle")
        item = data.get("data")
        return item if isinstance(item, dict) else {}

    def rotate_api_key(
        self,
        token_id: int,
        *,
        reset_timer: bool = True,
        reset_quota: bool = True,
    ) -> dict[str, Any]:
        """Rotate a gateway API key immediately."""
        data = self._gateway_json(
            "POST",
            f"/api/token/{int(token_id)}/rotate",
            json_body={
                "reset_timer": bool(reset_timer),
                "reset_quota": bool(reset_quota),
            },
        )
        item = data.get("data")
        return item if isinstance(item, dict) else {}

    def get_key_quota(self, full_key: str) -> dict[str, Any]:
        """Fetch live per-model quota summary for ``full_key`` from gateway."""
        key_text = str(full_key or "").strip()
        if not key_text:
            return {}
        data = self._gateway_json(
            "GET", "/__gateway/quota", params={"key": key_text}
        )
        return dict(data) if isinstance(data, dict) else {}

    def get_fixed_domain_status(self) -> dict[str, Any]:
        """Return sanitized fixed custom domain status from gateway, or ``{}``."""
        try:
            data = self._gateway_json("GET", "/__gateway/fixed-domain")
        except Exception:  # noqa: BLE001
            return {}
        return dict(data) if isinstance(data, dict) else {}

    def get_slug_urls(self) -> dict[str, str]:
        """Return configured fixed custom domain API URL and legacy slug API URL."""
        try:
            data = self._gateway_json("GET", "/__gateway/slug")
        except Exception:  # noqa: BLE001
            return {"fixed_domain_url": "", "slug_url": ""}
        if not isinstance(data, dict):
            return {"fixed_domain_url": "", "slug_url": ""}
        return {
            "fixed_domain_url": str(data.get("fixed_domain_url") or "").strip(),
            "slug_url": str(data.get("url") or "").strip(),
        }

    def get_fixed_slug_url(self) -> str:
        """Return configured fixed custom domain API URL when set, else ``""``."""
        try:
            data = self._gateway_json("GET", "/__gateway/slug")
        except Exception:  # noqa: BLE001
            return ""
        return str(
            (data or {}).get("fixed_domain_url") or (data or {}).get("url") or ""
        ).strip()

    def update_api_key(
        self,
        token_id: int,
        *,
        name: str | None = None,
        purpose: str | None = None,
        allow_web_search: bool | None = None,
        error_cooldown: bool | None = None,
        status: int | None = None,
        ttl_seconds: Any = _UNSET,
        expire_action: str | None = None,
        reset_timer: bool | None = None,
        max_concurrency: Any = _UNSET,
        rate_limit_count: Any = _UNSET,
        rate_limit_window: Any = _UNSET,
        model_mode: str | None = None,
        allowed_models: list[str] | None = None,
    ) -> dict[str, Any]:
        """Update editable fields on an existing gateway API key."""
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = str(name).strip()
        if purpose is not None:
            payload["purpose"] = str(purpose).strip()[:120]
        if allow_web_search is not None:
            payload["allow_web_search"] = bool(allow_web_search)
        if error_cooldown is not None:
            payload["error_cooldown"] = bool(error_cooldown)
        if status is not None:
            payload["status"] = int(status)
        if ttl_seconds is not _UNSET:
            payload["ttl_seconds"] = (
                None if ttl_seconds is None else int(ttl_seconds)
            )
        if expire_action is not None:
            payload["expire_action"] = str(expire_action).strip()
        if reset_timer is not None:
            payload["reset_timer"] = bool(reset_timer)
        if max_concurrency is not _UNSET:
            payload["max_concurrency"] = (
                None if max_concurrency is None else int(max_concurrency)
            )
        if rate_limit_count is not _UNSET:
            payload["rate_limit_count"] = (
                None if rate_limit_count is None else int(rate_limit_count)
            )
        if rate_limit_window is not _UNSET:
            payload["rate_limit_window"] = (
                None if rate_limit_window is None else int(rate_limit_window)
            )
        if model_mode is not None:
            payload["model_mode"] = str(model_mode).strip().lower() or "all"
        if allowed_models is not None:
            payload["allowed_models"] = [
                str(m).strip() for m in allowed_models if str(m).strip()
            ]
        if not payload:
            raise ValueError("没有需要更新的密钥字段")
        data = self._gateway_json(
            "PUT", f"/api/token/{int(token_id)}", json_body=payload
        )
        item = data.get("data")
        return item if isinstance(item, dict) else {}

    def delete_api_key(self, token_id: int) -> bool:
        """Delete a gateway API key by id."""
        data = self._gateway_json("DELETE", f"/api/token/{int(token_id)}")
        return bool(data.get("success"))

    def get_runtime_status(self) -> dict[str, Any]:
        """Collect a dynamic runtime snapshot from both live workers."""
        errors: dict[str, str] = {}
        gateway_admin: dict[str, Any] = {}
        quick_url = ""
        protocol_setting = str(
            getattr(self.settings, "cloudflared_protocol", "auto") or "auto"
        )
        quick_tunnel: dict[str, Any] = {
            "url": "",
            "api_url": "",
            "running": False,
            "registered": False,
            "connections": 0,
            "protocol": protocol_setting,
            "last_error": "",
        }
        accounts: list[dict[str, Any]] = []
        api_keys: list[dict[str, Any]] = []
        effective_proxy: str | None = None
        try:
            effective_proxy = self.effective_proxy()
        except Exception as exc:  # noqa: BLE001
            errors["proxy"] = str(exc)
        try:
            gateway_admin = self.get_gateway_admin_info()
            quick_url = str(gateway_admin.get("quick_url") or "")
        except Exception as exc:  # noqa: BLE001
            errors["gateway_admin"] = str(exc)
        try:
            quick_tunnel = self.get_quick_tunnel_status()
            quick_url = quick_url or str(quick_tunnel.get("url") or "")
        except Exception as exc:  # noqa: BLE001
            errors["quick_tunnel"] = str(exc)
            if not quick_url:
                try:
                    quick_url = self.get_quick_tunnel_url()
                except Exception:  # noqa: BLE001
                    quick_url = ""
        if not quick_tunnel.get("url") and quick_url:
            quick_tunnel.update(
                {
                    "url": quick_url,
                    "api_url": f"{quick_url}/v1",
                    "running": True,
                    "registered": True,
                    "connections": 1,
                }
            )
        if not quick_tunnel.get("protocol"):
            quick_tunnel["protocol"] = protocol_setting
        quick_api_url = str(
            quick_tunnel.get("api_url") or (f"{quick_url}/v1" if quick_url else "")
        )
        try:
            accounts = self.list_google_accounts()
        except Exception as exc:  # noqa: BLE001
            errors["google_accounts"] = str(exc)
        try:
            api_keys = self.list_api_keys()
        except Exception as exc:  # noqa: BLE001
            errors["api_keys"] = str(exc)
        try:
            fixed_domain = self.get_fixed_domain_status()
        except Exception:  # noqa: BLE001
            fixed_domain = {}
        ai_pid = self._workers.get(WORKER_AISTUDIO).pid if WORKER_AISTUDIO in self._workers else None
        gw_pid = self._workers.get(WORKER_GATEWAY).pid if WORKER_GATEWAY in self._workers else None
        return {
            "running": self.is_running,
            "ai_port": self._ai_port,
            "gateway_port": self._gateway_port,
            "ai_base_url": self.ai_base_url,
            "gateway_base_url": self.gateway_base_url,
            "api_base_url": (
                f"{self.gateway_base_url}/v1" if self.gateway_base_url else ""
            ),
            "ai_pid": ai_pid,
            "gateway_pid": gw_pid,
            "ai_healthy": self._health_ok(self._ai_port) if self._ai_port else False,
            "gateway_healthy": (
                self._health_ok(self._gateway_port) if self._gateway_port else False
            ),
            "proxy_mode": self.settings.proxy_mode,
            "proxy_url": self.settings.proxy_url,
            "effective_proxy": effective_proxy,
            "public_info": {
                "gateway_url": self.gateway_base_url,
                "api_base_url": (
                    f"{self.gateway_base_url}/v1" if self.gateway_base_url else ""
                ),
                "admin_url": (
                    f"{self.gateway_base_url}/admin" if self.gateway_base_url else ""
                ),
                "quick_tunnel_url": quick_url,
            },
            "gateway_admin": gateway_admin,
            "google_accounts": accounts,
            "quick_tunnel_url": quick_url,
            "quick_url": quick_url,
            "quick_api_url": quick_api_url,
            "quick_tunnel": quick_tunnel,
            "fixed_domain": fixed_domain,
            "api_keys": api_keys,
            "errors": errors,
        }

    def get_credentials(self) -> dict[str, str]:
        """Return locally generated credentials for display in the GUI."""
        bundle = self.secrets
        return {
            "web_password": bundle.web_password,
            "admin_password": bundle.admin_password,
            "upstream_api_key": bundle.upstream_api_key,
            "admin_secret": bundle.admin_secret,
            "admin_portal_token": bundle.admin_portal_token,
        }
