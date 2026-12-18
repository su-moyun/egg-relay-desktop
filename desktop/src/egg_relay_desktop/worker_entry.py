"""Unified subprocess entry point for Egg Relay desktop workers.

Supports:
    --worker aistudio-api   Start the local Gemini-compatible API server.
    --worker gateway        Start the keep-alive relay gateway.
    --login-window          Run the embedded WebView2 login window subprocess
                            (secrets passed via --params-file JSON).
    (default)               Start the desktop main GUI.

Each worker runs ``uvicorn.Server`` in-process and spawns a daemon thread that
watches ``sys.stdin`` for ``STOP`` lines or EOF, immediately setting
``server.should_exit = True`` so uvicorn executes the FastAPI lifespan shutdown
(flushing request logs/caches and stopping waa-signer/cloudflared) on Windows.
"""

from __future__ import annotations

import argparse
import multiprocessing
import sys
import threading

from .constants import (
    DEFAULT_AI_PORT,
    DEFAULT_GATEWAY_PORT,
    WORKER_AISTUDIO,
    WORKER_GATEWAY,
)
from .paths import (
    find_aistudio_src_dir,
    find_gateway_source_dir,
    resolve_app_paths,
)


def _ensure_import_paths(worker: str) -> None:
    """Add source-mode import roots for the requested worker."""
    if worker == WORKER_AISTUDIO:
        src_dir = find_aistudio_src_dir()
        if src_dir is not None and str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))
        return
    if worker == WORKER_GATEWAY:
        gateway_dir = find_gateway_source_dir()
        if gateway_dir is not None and str(gateway_dir) not in sys.path:
            sys.path.insert(0, str(gateway_dir))


def start_stdin_stop_watcher(server: object) -> threading.Thread | None:
    """Watch stdin for ``STOP`` or EOF and request a graceful uvicorn shutdown."""

    stream = getattr(sys, "stdin", None)
    if stream is None:
        return None

    def _watch() -> None:
        try:
            while True:
                line = stream.readline()
                if line == "":
                    break
                if line.strip().upper() == "STOP":
                    break
        except Exception:  # noqa: BLE001 - watcher failures must not kill server
            pass
        setattr(server, "should_exit", True)

    thread = threading.Thread(
        target=_watch,
        name="egg-relay-stdin-stop",
        daemon=True,
    )
    thread.start()
    return thread


def run_uvicorn(
    app: object,
    *,
    host: str,
    port: int,
    log_level: str = "info",
) -> None:
    """Run a FastAPI app with graceful stdin-triggered shutdown."""
    import uvicorn

    config = uvicorn.Config(
        app,  # type: ignore[arg-type]
        host=host,
        port=int(port),
        log_level=log_level,
        log_config=None,
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    start_stdin_stop_watcher(server)
    print(
        f"[egg-relay-desktop] worker ready: host={host} port={int(port)}",
        flush=True,
    )
    try:
        server.run()
    except KeyboardInterrupt:
        pass


def run_aistudio_worker() -> None:
    """Start the ``aistudio-api`` worker in the current process."""
    import os

    _ensure_import_paths(WORKER_AISTUDIO)
    host = (os.getenv("AISTUDIO_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("AISTUDIO_PORT") or DEFAULT_AI_PORT)

    from aistudio_api.api.app import app as ai_app

    run_uvicorn(ai_app, host=host, port=port, log_level="info")


def run_gateway_worker() -> None:
    """Start the ``gateway`` worker in the current process."""
    import os

    _ensure_import_paths(WORKER_GATEWAY)
    host = (os.getenv("GATEWAY_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("GATEWAY_PORT") or DEFAULT_GATEWAY_PORT)
    log_level = (os.getenv("GATEWAY_LOG_LEVEL") or "info").strip().lower() or "info"

    import gateway as gateway_module

    run_uvicorn(
        gateway_module.app,
        host=host,
        port=port,
        log_level=log_level,
    )


def run_login_window(params_file: str | None = None) -> int:
    """Run the embedded WebView2 login window subprocess."""
    ensure_std_streams()
    try:
        from .login_window import run_login_window as _run
    except ImportError as exc:
        print(
            f"[egg-relay-desktop] 登录窗口模块不可用: {exc}",
            file=sys.stderr,
        )
        return 1
    return int(_run(params_file) or 0)


def run_gui() -> int:
    """Dispatch to the main GUI module when available."""
    ensure_std_streams()
    try:
        from .app import run_app as _run  # type: ignore[attr-defined]
    except ImportError:
        print(
            "[egg-relay-desktop] GUI 模块尚未安装；可使用 --worker aistudio-api / gateway",
            file=sys.stderr,
        )
        return 1
    return int(_run() or 0)


def build_parser() -> argparse.ArgumentParser:
    """Build the worker entry argument parser."""
    parser = argparse.ArgumentParser(
        prog="egg-relay-desktop",
        description="Egg Relay desktop backend entry point",
    )
    parser.add_argument(
        "--worker",
        choices=(WORKER_AISTUDIO, WORKER_GATEWAY),
        default=None,
        help="Run a backend worker process instead of the GUI.",
    )
    parser.add_argument(
        "--login-window",
        action="store_true",
        help="Open the embedded WebView2 login window subprocess.",
    )
    parser.add_argument(
        "--params-file",
        default=None,
        help="Path to the protected JSON login parameter file (with --login-window).",
    )
    return parser


def ensure_std_streams() -> None:
    """Redirect missing stdout/stderr to ``os.devnull``.

    PyInstaller GUI builds (``console=False``) have ``sys.stdout`` and
    ``sys.stderr`` set to ``None`` on Windows. ``uvicorn`` and any
    ``print(..., flush=True)`` would raise ``AttributeError`` when touching
    them, so hook them up to a writable null device before doing any work.
    """
    import os

    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            try:
                stream = open(os.devnull, "w", encoding="utf-8")
            except OSError:
                continue
            setattr(sys, name, stream)


def main(argv: list[str] | None = None) -> int:
    """Entry point returned as a process exit code."""
    multiprocessing.freeze_support()
    ensure_std_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    # Make sure AppPaths is initialisable (also warms resource discovery).
    resolve_app_paths()
    if args.worker == WORKER_AISTUDIO:
        run_aistudio_worker()
        return 0
    if args.worker == WORKER_GATEWAY:
        run_gateway_worker()
        return 0
    if args.login_window:
        return run_login_window(args.params_file)
    return run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
