"""Windows Job Object guard reaping the full child process tree on exit.

On Windows the supervisor creates a Job Object with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` and assigns every worker process to it.
Grandchildren (``waa-signer.exe``, ``cloudflared.exe``) inherit the job, so if
the parent process dies abnormally the OS closes the handle and terminates the
whole tree. On POSIX this module is a safe no-op; the supervisor uses process
groups as a fallback.
"""

from __future__ import annotations

import contextlib
import os
from typing import Any

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001

if os.name == "nt":  # pragma: no cover - exercised on Windows
    import ctypes
    from ctypes import wintypes

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    def _wrap_handle(value: Any) -> ctypes.c_void_p:
        return ctypes.c_void_p(int(value))


class ProcessGuard:
    """Owns a Win32 Job Object and assigns child processes to it."""

    def __init__(self) -> None:
        self._handle: int | None = None
        self._available = False
        if os.name == "nt":
            self._create_job()

    @property
    def available(self) -> bool:
        """Whether a kill-on-close Job Object is active."""
        return self._available

    @property
    def handle(self) -> int | None:
        """Raw Job Object handle (Windows only)."""
        return self._handle

    def _create_job(self) -> None:
        if os.name != "nt":
            return
        try:
            raw_handle = _kernel32.CreateJobObjectW(None, None)
            if not raw_handle:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = _kernel32.SetInformationJobObject(
                _wrap_handle(raw_handle),
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                _kernel32.CloseHandle(_wrap_handle(raw_handle))
                return
            self._handle = int(raw_handle)
            self._available = True
        except Exception:  # noqa: BLE001 - guard creation must never crash startup
            self._handle = None
            self._available = False

    def assign_process(self, proc: Any) -> bool:
        """Assign a ``subprocess.Popen`` instance (or process handle) to the job."""
        if os.name != "nt" or not self._available or self._handle is None:
            return False
        raw_handle = getattr(proc, "_handle", None)
        if raw_handle is not None:
            try:
                ok = _kernel32.AssignProcessToJobObject(
                    _wrap_handle(self._handle), _wrap_handle(int(raw_handle))
                )
                return bool(ok)
            except Exception:
                pass
        pid = getattr(proc, "pid", None)
        if pid is None:
            return False
        return self.assign_pid(int(pid))

    def assign_pid(self, pid: int) -> bool:
        """Open ``pid`` and assign it to the job, closing the temporary handle."""
        if (
            os.name != "nt"
            or not self._available
            or self._handle is None
            or int(pid) <= 0
        ):
            return False
        process_handle = None
        try:
            process_handle = _kernel32.OpenProcess(
                _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid)
            )
            if not process_handle:
                return False
            ok = _kernel32.AssignProcessToJobObject(
                _wrap_handle(self._handle), _wrap_handle(process_handle)
            )
            return bool(ok)
        except Exception:
            return False
        finally:
            if process_handle:
                with contextlib.suppress(Exception):
                    _kernel32.CloseHandle(_wrap_handle(process_handle))

    def close(self) -> None:
        """Close the job handle (killing any remaining processes in the job)."""
        handle = self._handle
        self._handle = None
        self._available = False
        if handle is not None and os.name == "nt":
            with contextlib.suppress(Exception):
                _kernel32.CloseHandle(_wrap_handle(handle))

    def __enter__(self) -> ProcessGuard:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.close()
        return False
