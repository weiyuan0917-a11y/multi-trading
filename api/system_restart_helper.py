from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Sequence

from api.services.setup_process_control_service import _system_launcher_command


def _append_log(root: Path, message: str) -> None:
    try:
        log_dir = root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "system_restart.log").open("a", encoding="utf-8") as handle:
            handle.write(f"[{datetime.now().isoformat(timespec='seconds')}] {message}\n")
    except Exception:
        pass


def _windows_process_name(pid: int) -> str:
    if os.name != "nt" or pid <= 0:
        return ""
    try:
        result = subprocess.run(  # noqa: S603
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
        )
        rows = list(csv.reader(result.stdout.splitlines()))
        if result.returncode == 0 and rows and len(rows[0]) >= 2 and str(rows[0][1]).strip() == str(pid):
            return str(rows[0][0]).strip()
    except Exception:
        pass
    return ""


def _stop_previous_launcher(pid: int, expected_name: str, root: Path) -> None:
    if os.name != "nt" or pid <= 0:
        return
    actual_name = _windows_process_name(pid)
    if actual_name.lower() != expected_name.lower():
        _append_log(root, f"skip parent stop pid={pid} expected={expected_name} actual={actual_name or 'unknown'}")
        return
    result = subprocess.run(  # noqa: S603
        ["taskkill", "/PID", str(pid), "/F"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    _append_log(root, f"stopped previous launcher pid={pid} exit_code={result.returncode}")
    time.sleep(0.5)


def _wait_for_backend_exit(pid: int, timeout: float = 180.0) -> bool:
    """Wait for this shutdown, not just a free port (shutdown may still be stopping workers)."""
    if os.name == 'nt':
        import _winapi
        try:
            handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only
        except OSError as exc:
            if exc.winerror == 87:  # PID no longer exists
                return True
            raise
        try:
            return _winapi.WaitForSingleObject(handle, int(timeout * 1000)) == 0
        finally:
            _winapi.CloseHandle(handle)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.25)
    return False


def run_system_restart_helper(*, root: str, delay_seconds: float, launcher_parent_pid: int | None = None, backend_pid: int | None = None) -> int:
    root_path = Path(root).resolve()
    _append_log(root_path, f"helper started pid={os.getpid()} delay_seconds={delay_seconds}")
    time.sleep(max(0.0, float(delay_seconds)))

    try:
        if backend_pid:
            if not _wait_for_backend_exit(backend_pid):
                _append_log(root_path, f'backend shutdown timed out pid={backend_pid}; launcher not started')
                return 1
            _append_log(root_path, f'previous backend exited pid={backend_pid}')
        launcher_command = _system_launcher_command(str(root_path))
        if launcher_parent_pid:
            _stop_previous_launcher(
                int(launcher_parent_pid),
                Path(launcher_command[0]).name,
                root_path,
            )
        popen_kwargs: dict[str, object] = {
            "cwd": str(root_path),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True
        log = root_path / 'logs' / 'system_restart_launcher.log'
        with log.open('ab') as output:
            popen_kwargs.update(stdout=output, stderr=subprocess.STDOUT,
                                env=dict(os.environ, PYTHONIOENCODING='utf-8:backslashreplace', PYTHONUNBUFFERED='1'))
            launcher = subprocess.Popen(launcher_command, **popen_kwargs)  # noqa: S603
        _append_log(root_path, f"launcher started pid={launcher.pid} command={launcher_command!r}")
        return 0
    except Exception as exc:
        _append_log(root_path, f"launcher start failed error={type(exc).__name__}: {exc}")
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--system-restart-helper", action="store_true")
    parser.add_argument("--root", required=True)
    parser.add_argument("--delay-seconds", type=float, default=3.0)
    parser.add_argument("--launcher-parent-pid", type=int, default=0)
    parser.add_argument("--backend-pid", type=int, default=0)
    args, _ = parser.parse_known_args(argv)
    return run_system_restart_helper(
        root=args.root,
        delay_seconds=args.delay_seconds,
        launcher_parent_pid=args.launcher_parent_pid or None,
        backend_pid=args.backend_pid or None,
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
