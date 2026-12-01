"""
跨 launcher / api.main 共用的进程与 pid 文件工具（避免重复实现）。
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Literal, Optional

Tracking = Literal["subprocess", "pid_file", "none"]
_PID_CACHE_TTL_SECONDS = 0.75
_pid_cache: dict[int, tuple[float, bool]] = {}
_pid_cache_lock = threading.Lock()


def _win_subprocess_no_window_kwargs() -> dict[str, Any]:
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    return {
        "creationflags": subprocess.CREATE_NO_WINDOW,
        "startupinfo": startupinfo,
    }


def read_pid_file(path: str | os.PathLike[str]) -> Optional[int]:
    p = Path(path)
    try:
        if not p.exists():
            return None
        raw = p.read_text(encoding="utf-8").strip()
        if not raw:
            return None
        pid = int(raw)
        return pid if pid > 0 else None
    except Exception:
        return None


def is_pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        pid_int = int(pid)
    except Exception:
        return False
    now = time.monotonic()
    with _pid_cache_lock:
        cached = _pid_cache.get(pid_int)
        if cached and now - cached[0] < _PID_CACHE_TTL_SECONDS:
            return cached[1]
    if os.name == "nt":
        alive = False
        try:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            process = kernel32.OpenProcess(0x1000, False, pid_int)  # PROCESS_QUERY_LIMITED_INFORMATION
            if process:
                exit_code = ctypes.c_ulong()
                alive = bool(kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code)) and exit_code.value == 259)
                kernel32.CloseHandle(process)
        except Exception:
            # Older Windows environments may not expose the API through the
            # embedded Python runtime; retain tasklist as a compatibility path.
            try:
                r = subprocess.run(  # noqa: S603
                    ["tasklist", "/FI", f"PID eq {pid_int}", "/NH"],
                    capture_output=True,
                    text=True,
                    timeout=1,
                    check=False,
                    **_win_subprocess_no_window_kwargs(),
                )
                out = (r.stdout or "").strip().lower()
                alive = bool(out and "no tasks are running" not in out and "没有运行的任务" not in out and str(pid_int) in out)
            except Exception:
                alive = False
        with _pid_cache_lock:
            _pid_cache[pid_int] = (now, alive)
        return alive
    try:
        os.kill(pid_int, 0)
        alive = True
    except PermissionError:
        alive = True
    except Exception:
        alive = False
    with _pid_cache_lock:
        _pid_cache[pid_int] = (now, alive)
    return alive


def managed_subprocess_status(
    proc: Optional[subprocess.Popen[Any]],
    pid_file: str | os.PathLike[str],
) -> tuple[bool, Tracking, Optional[int]]:
    """
    子进程句柄优先，否则用 pid 文件判断存活（与 Setup status 飞书/Supervisor 语义一致）。
    返回 (是否运行中, tracking, 对外展示的 pid)。
    """
    via_sub = bool(proc is not None and proc.poll() is None)
    pid_from_file = read_pid_file(pid_file)
    via_pid = bool(pid_from_file and is_pid_alive(pid_from_file))
    running = via_sub or via_pid
    tracking: Tracking = "subprocess" if via_sub else ("pid_file" if via_pid else "none")
    pid_out: Optional[int] = None
    if running:
        if via_sub and proc is not None:
            pid_out = int(proc.pid)
        else:
            pid_out = pid_from_file
    return running, tracking, pid_out
