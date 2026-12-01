from __future__ import annotations

from typing import Any, Callable, Optional

from runtime_process_utils import is_pid_alive, managed_subprocess_status, read_pid_file


PidValidator = Callable[[Optional[int]], bool]


def _worker_pid_alive(pid: Optional[int], validator: PidValidator | None = None) -> bool:
    if not pid:
        return False
    if validator is not None:
        try:
            return bool(validator(pid))
        except Exception:
            return False
    return is_pid_alive(pid)


def _runtime_with_display_state(
    runtime: dict[str, Any],
    *,
    running: bool,
    pid: Optional[int],
    tracking: str,
    fallback_running_label: str = "进程存活",
) -> dict[str, Any]:
    out = dict(runtime) if isinstance(runtime, dict) else {}
    if not running:
        out["worker_running"] = False
        out["pid"] = None
        return out
    status = str(out.get("runtime_status") or out.get("status") or "").strip().lower()
    if not status:
        status = None
    out["worker_running"] = True
    if pid:
        out["pid"] = int(pid)
    out["tracking"] = tracking
    out["runtime_status"] = status
    if not out.get("state") or str(out.get("state")) == "stopped":
        if status == "ok":
            out["state"] = "running_ok"
            out["state_label"] = "运行正常"
            out["state_severity"] = "good"
        elif status == "noop_no_new_bars":
            out["state"] = "running_waiting_bar"
            out["state_label"] = "等待新K线"
            out["state_severity"] = "good"
        elif status == "idle_no_intraday_bars":
            out["state"] = "running_no_intraday_bars"
            out["state_label"] = "无当日分时"
            out["state_severity"] = "warn"
        elif status == "error":
            out["state"] = "running_error"
            out["state_label"] = "运行异常"
            out["state_severity"] = "bad"
        else:
            out["state"] = "running_unknown"
            out["state_label"] = fallback_running_label
            out["state_severity"] = "warn"
    return out


def build_setup_services_status(
    *,
    managed_processes: dict[str, Any],
    feishu_pid_file: str,
    auto_trader_supervisor_pid_file: str,
    auto_runtime: dict[str, Any],
    qqq_0dte_live_worker_pid_file: str,
    qqq_0dte_live_runtime: dict[str, Any],
    qqq_0dte_live_pid_validator: PidValidator | None = None,
    qqq_1dte_live_worker_pid_file: str,
    qqq_1dte_live_runtime: dict[str, Any],
    qqq_1dte_live_pid_validator: PidValidator | None = None,
    stock_options_swing_worker_pid_file: str | None = None,
    stock_options_swing_runtime: dict[str, Any] | None = None,
    stock_options_swing_pid_validator: PidValidator | None = None,
) -> dict[str, Any]:
    """
    Build `/setup/services/status` response payload from managed-process handles and worker runtime.
    Keep response schema identical to the existing API contract.
    """
    feishu_running, feishu_tracking, feishu_pid_out = managed_subprocess_status(
        managed_processes.get("feishu_bot"), feishu_pid_file
    )
    sup_running, sup_tracking, sup_pid_out = managed_subprocess_status(
        managed_processes.get("auto_trader_supervisor"), auto_trader_supervisor_pid_file
    )
    qqq_running, qqq_tracking, qqq_pid_out = managed_subprocess_status(
        managed_processes.get("qqq_0dte_live_worker"), qqq_0dte_live_worker_pid_file
    )
    if qqq_tracking == "pid_file" and not _worker_pid_alive(
        qqq_pid_out, qqq_0dte_live_pid_validator
    ):
        qqq_running = False
        qqq_tracking = "none"
        qqq_pid_out = None
    qqq1_running, qqq1_tracking, qqq1_pid_out = managed_subprocess_status(
        managed_processes.get("qqq_1dte_live_worker"), qqq_1dte_live_worker_pid_file
    )
    if qqq1_tracking == "pid_file" and not _worker_pid_alive(
        qqq1_pid_out, qqq_1dte_live_pid_validator
    ):
        qqq1_running = False
        qqq1_tracking = "none"
        qqq1_pid_out = None
    swing_runtime = stock_options_swing_runtime if isinstance(stock_options_swing_runtime, dict) else {}
    swing_running = False
    swing_tracking = "none"
    swing_pid_out: Optional[int] = None
    if stock_options_swing_worker_pid_file:
        swing_running, swing_tracking, swing_pid_out = managed_subprocess_status(
            managed_processes.get("stock_options_swing_worker"), stock_options_swing_worker_pid_file
        )
        if swing_tracking == "pid_file" and not _worker_pid_alive(
            swing_pid_out, stock_options_swing_pid_validator
        ):
            swing_running = False
            swing_tracking = "none"
            swing_pid_out = None

    wr = bool(auto_runtime.get("worker_running"))
    wp_int = auto_runtime.get("worker_pid")
    if not isinstance(wp_int, int):
        wp_int = None
    wp_alive = is_pid_alive(wp_int) if wp_int else False
    wr = bool(wr and wp_alive)
    worker_tracking = "pid_file" if wp_alive else "none"
    worker_pid_out: Optional[int] = wp_int if wp_alive else None

    q_wp = qqq_0dte_live_runtime.get("pid")
    q_wp_int: Optional[int] = None
    if q_wp is not None and str(q_wp).strip().isdigit():
        q_wp_int = int(str(q_wp).strip())
    if q_wp_int is None:
        q_wp_int = read_pid_file(qqq_0dte_live_worker_pid_file)
    q_alive = _worker_pid_alive(q_wp_int, qqq_0dte_live_pid_validator)
    q_display_running = bool(qqq_running or q_alive)
    q_track_out = str(qqq_tracking)
    if q_track_out == "none" and q_alive:
        q_track_out = "pid_file"
    q_pid_disp: Optional[int] = qqq_pid_out if qqq_pid_out else q_wp_int

    q1_wp = qqq_1dte_live_runtime.get("pid")
    q1_wp_int: Optional[int] = None
    if q1_wp is not None and str(q1_wp).strip().isdigit():
        q1_wp_int = int(str(q1_wp).strip())
    if q1_wp_int is None:
        q1_wp_int = read_pid_file(qqq_1dte_live_worker_pid_file)
    q1_alive = _worker_pid_alive(q1_wp_int, qqq_1dte_live_pid_validator)
    q1_display_running = bool(qqq1_running or q1_alive)
    q1_track_out = str(qqq1_tracking)
    if q1_track_out == "none" and q1_alive:
        q1_track_out = "pid_file"
    q1_pid_disp: Optional[int] = qqq1_pid_out if qqq1_pid_out else q1_wp_int

    sw_wr = bool(swing_runtime.get("worker_running"))
    sw_wp = swing_runtime.get("pid")
    sw_wp_int: Optional[int] = None
    if sw_wp is not None and str(sw_wp).strip().isdigit():
        sw_wp_int = int(str(sw_wp).strip())
    if sw_wp_int is None and stock_options_swing_worker_pid_file:
        sw_wp_int = read_pid_file(stock_options_swing_worker_pid_file)
    sw_alive = _worker_pid_alive(sw_wp_int, stock_options_swing_pid_validator)
    sw_display_running = bool(swing_running or sw_alive or sw_wr)
    sw_track_out = str(swing_tracking)
    if sw_track_out == "none" and sw_alive:
        sw_track_out = "pid_file"
    elif sw_track_out == "none" and sw_wr:
        sw_track_out = "runtime"
    sw_pid_disp: Optional[int] = swing_pid_out if swing_pid_out else sw_wp_int
    q_runtime_out = _runtime_with_display_state(
        qqq_0dte_live_runtime,
        running=q_display_running,
        pid=q_pid_disp if q_display_running else None,
        tracking=q_track_out,
    )
    q1_runtime_out = _runtime_with_display_state(
        qqq_1dte_live_runtime,
        running=q1_display_running,
        pid=q1_pid_disp if q1_display_running else None,
        tracking=q1_track_out,
    )
    swing_runtime_out = _runtime_with_display_state(
        swing_runtime,
        running=sw_display_running,
        pid=sw_pid_disp if sw_display_running else None,
        tracking=sw_track_out,
    )

    return {
        "feishu_bot_running": feishu_running,
        "feishu_bot_tracking": feishu_tracking,
        "feishu_bot_pid": feishu_pid_out,
        "auto_trader_scheduler_running": bool(auto_runtime.get("worker_running")),
        "auto_trader_supervisor_running": sup_running,
        "auto_trader_supervisor_tracking": sup_tracking,
        "auto_trader_supervisor_pid": sup_pid_out,
        "auto_trader_worker_tracking": worker_tracking,
        "auto_trader_worker_pid": worker_pid_out,
        "auto_trader_runtime": auto_runtime,
        "qqq_0dte_live_running": q_display_running,
        "qqq_0dte_live_tracking": q_track_out,
        "qqq_0dte_live_pid": q_pid_disp if q_display_running else None,
        "qqq_0dte_live_runtime": q_runtime_out,
        "qqq_1dte_live_running": q1_display_running,
        "qqq_1dte_live_tracking": q1_track_out,
        "qqq_1dte_live_pid": q1_pid_disp if q1_display_running else None,
        "qqq_1dte_live_runtime": q1_runtime_out,
        "stock_options_swing_running": sw_display_running,
        "stock_options_swing_tracking": sw_track_out,
        "stock_options_swing_pid": sw_pid_disp if sw_display_running else None,
        "stock_options_swing_runtime": swing_runtime_out,
    }

