"""Single-instance lock and window-activation IPC for Egg Relay desktop.

Uses a kernel named mutex on Windows (scoped to ``user_data_dir``) paired with
an exclusive non-blocking file lock on ``desktop_instance.lock`` so repeated
launches never spawn duplicate tray icons or conflicting backend workers.

When a second GUI process starts, it locates the active ``HubServer`` port and
loopback token from the owner-only ``desktop_instance.json`` file and sends an
authenticated ``POST /api/desktop/activate`` request to restore the existing
window before exiting cleanly.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

from .paths import AppPaths, resolve_app_paths
from .secrets_mgr import write_private_text

_LOGGER = logging.getLogger(__name__)

INSTANCE_LOCK_FILE_NAME = "desktop_instance.lock"
INSTANCE_INFO_FILE_NAME = "desktop_instance.json"
_ERROR_ALREADY_EXISTS = 183


def instance_scope_key(user_data_dir: Path | str) -> str:
    """Return a stable 16-hex-char identifier for a desktop data directory."""
    normalized = os.path.normcase(os.path.realpath(str(user_data_dir)))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _acquire_file_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_file_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class SingleInstanceGuard:
    """Per-data-directory single-instance guard with loopback wake-up."""

    def __init__(
        self,
        paths: AppPaths | None = None,
        *,
        use_windows_mutex: bool = True,
    ) -> None:
        self.paths = paths or resolve_app_paths()
        self.scope_key = instance_scope_key(self.paths.user_data_dir)
        self.mutex_name = f"Local\\EggRelay-{self.scope_key}"
        self.lock_path = self.paths.user_data_dir / INSTANCE_LOCK_FILE_NAME
        self.info_path = self.paths.user_data_dir / INSTANCE_INFO_FILE_NAME
        self._use_windows_mutex = bool(use_windows_mutex) and os.name == "nt"

        self._mutex_handle: int | None = None
        self._lock_fd: int | None = None
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    # ------------------------------------------------------------------ lock

    def _acquire_mutex(self) -> bool:
        if not self._use_windows_mutex:
            return True
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, self.mutex_name)
        last_error = ctypes.get_last_error()
        if not handle:
            _LOGGER.warning("CreateMutexW 调用失败: err=%s", last_error)
            return True  # Fall back to the file lock cleanly.
        if last_error == _ERROR_ALREADY_EXISTS:
            with contextlib.suppress(Exception):
                kernel32.CloseHandle(handle)
            return False
        self._mutex_handle = int(handle)
        return True

    def _release_mutex(self) -> None:
        handle = self._mutex_handle
        self._mutex_handle = None
        if not handle or os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        with contextlib.suppress(Exception):
            kernel32.CloseHandle(wintypes.HANDLE(handle))

    def acquire(self) -> bool:
        """Try to claim the single-instance lock without blocking."""
        if self._held:
            return True
        self.paths.ensure_user_dirs()

        if not self._acquire_mutex():
            return False

        fd: int | None = None
        try:
            fd = os.open(
                str(self.lock_path),
                os.O_RDWR | os.O_CREAT,
                0o600,
            )
            _acquire_file_lock(fd)
        except OSError:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            self._release_mutex()
            return False

        self._lock_fd = fd
        self._held = True
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        # Clear any stale Hub endpoint from a prior crashed session before
        # a competing second launch reads it.
        with contextlib.suppress(OSError):
            self.info_path.unlink(missing_ok=True)
        return True

    def publish_hub(self, hub_port: int, hub_token: str) -> Path:
        """Record the active loopback Hub endpoint for second-instance wakeups."""
        if not self._held:
            raise RuntimeError("未持有单实例锁时不能写入实例信息")
        payload = {
            "pid": os.getpid(),
            "hub_port": int(hub_port),
            "hub_token": str(hub_token),
        }
        return write_private_text(
            self.info_path,
            json.dumps(payload, ensure_ascii=False),
        )

    def read_hub_info(self) -> dict[str, Any] | None:
        """Load the recorded Hub endpoint if present and structurally valid."""
        try:
            raw = self.info_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(data, dict):
            return None
        try:
            port = int(data.get("hub_port") or 0)
        except (TypeError, ValueError):
            return None
        token = str(data.get("hub_token") or "").strip()
        if not (0 < port < 65536) or not token:
            return None
        return {
            "pid": int(data.get("pid") or 0),
            "hub_port": port,
            "hub_token": token,
        }

    def notify_existing_instance(self, timeout: float = 4.0) -> bool:
        """Ask the running instance's HubServer to bring its window forward."""
        if os.name == "nt":
            with contextlib.suppress(Exception):
                import ctypes

                ctypes.WinDLL("user32", use_last_error=False).AllowSetForegroundWindow(
                    -1
                )
        deadline = time.monotonic() + max(0.2, float(timeout))
        while True:
            info = self.read_hub_info()
            if info is not None:
                url = f"http://127.0.0.1:{info['hub_port']}/api/desktop/activate"
                try:
                    with httpx.Client(
                        trust_env=False,
                        timeout=1.5,
                        follow_redirects=False,
                    ) as client:
                        resp = client.post(
                            url,
                            headers={"X-Egg-Desktop-Token": info["hub_token"]},
                            json={},
                        )
                    if resp.status_code == 200:
                        return True
                except httpx.HTTPError:
                    pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    def release(self) -> None:
        """Release file lock, remove our instance info, and close the mutex."""
        was_held = self._held
        self._held = False
        if was_held:
            info = self.read_hub_info()
            if info is None or info.get("pid") == os.getpid():
                with contextlib.suppress(OSError):
                    self.info_path.unlink(missing_ok=True)
        fd = self._lock_fd
        self._lock_fd = None
        if fd is not None:
            with contextlib.suppress(OSError):
                _release_file_lock(fd)
            with contextlib.suppress(OSError):
                os.close(fd)
        self._release_mutex()

    def __enter__(self) -> SingleInstanceGuard:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.release()
        return False
