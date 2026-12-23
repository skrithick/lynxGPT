"""A child process that can be killed with everything below it.

On Windows it is held in a kernel object (`CreateJobObjectW`) that ends its processes when
closed, which the system does itself if this process dies; `taskkill /T` is what is left if that
fails. Elsewhere the child leads a session of its own, and its process group is killed.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from pathlib import Path

from lynxlib.core.log import get_logger

log = get_logger("scripts")

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _CREATE_SUSPENDED = 0x4
    _KILL_ON_JOB_CLOSE = 0x2000
    _EXTENDED_LIMITS = 9
    # to put the process in the container, to terminate it, to resume it
    _ACCESS = 0x0100 | 0x0001 | 0x0800

    class _BasicLimits(ctypes.Structure):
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

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _kernel.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel.OpenProcess.restype = wintypes.HANDLE
    _kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

    def _new_container(process: int) -> int | None:
        """A kill-on-close container holding the process, or None if it cannot be had."""
        held: int | None = _kernel.CreateJobObjectW(None, None)
        if not held:
            return None
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        size = ctypes.sizeof(limits)
        if _kernel.SetInformationJobObject(
            held, _EXTENDED_LIMITS, ctypes.byref(limits), size
        ) and _kernel.AssignProcessToJobObject(held, process):
            return held
        _kernel.CloseHandle(held)
        return None


class ProcessTree:
    """`child` started with stdin and stderr piped and stdout discarded."""

    def __init__(self, cmd: list[str], *, env: dict[str, str], cwd: str) -> None:
        self._container: int | None = None
        flags = 0
        if sys.platform == "win32":
            flags = _CREATE_SUSPENDED  # so that nothing it starts can be outside the container
        self.child = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,  # its end tells the child that the parent is gone
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
            start_new_session=True,
            creationflags=flags,
        )
        if sys.platform == "win32":
            self._contain()

    if sys.platform == "win32":

        def _contain(self) -> None:
            process = _kernel.OpenProcess(_ACCESS, False, self.child.pid)
            try:
                if process:
                    self._container = _new_container(process)
                if not self._container:
                    log.warning(
                        "scripts.no_container", "Processes are not contained; taskkill stays"
                    )
                if not process or _ntdll.NtResumeProcess(process):
                    self.kill()
                    raise OSError("the script process could not be resumed")
            finally:
                if process:
                    _kernel.CloseHandle(process)

    def kill(self) -> None:
        """Kill the child and everything below it, and reap it."""
        if sys.platform == "win32":
            if self._container:
                _kernel.CloseHandle(self._container)
                self._container = None
            elif self.child.poll() is None:  # once it is gone, its id finds nothing
                taskkill = Path(
                    os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32/taskkill.exe"
                )
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(
                        [str(taskkill), "/T", "/F", "/PID", str(self.child.pid)],
                        capture_output=True,
                        check=False,
                        timeout=30,
                    )
        else:  # the child leads the group, which outlives it
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.child.pid, signal.SIGKILL)
        self.child.kill()
        self.child.wait()
