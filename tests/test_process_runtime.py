from api.services import process_runtime


def _base_status_kwargs(pid_file: str) -> dict:
    return {
        "managed_processes": {},
        "feishu_pid_file": pid_file,
        "auto_trader_supervisor_pid_file": pid_file,
        "auto_runtime": {"worker_running": False},
        "qqq_0dte_live_worker_pid_file": pid_file,
        "qqq_0dte_live_runtime": {"worker_running": False},
        "qqq_1dte_live_worker_pid_file": pid_file,
        "qqq_1dte_live_runtime": {"worker_running": False},
        "stock_options_swing_worker_pid_file": pid_file,
        "stock_options_swing_runtime": {},
    }


def test_stock_options_swing_ignores_live_pid_when_validator_rejects(tmp_path, monkeypatch):
    pid_file = tmp_path / "stock_options_swing.pid"
    pid_file.write_text("31100", encoding="utf-8")
    monkeypatch.setattr(process_runtime, "is_pid_alive", lambda pid: True)

    out = process_runtime.build_setup_services_status(
        **_base_status_kwargs(str(pid_file)),
        stock_options_swing_pid_validator=lambda pid: False,
    )

    assert out["stock_options_swing_running"] is False
    assert out["stock_options_swing_tracking"] == "none"
    assert out["stock_options_swing_pid"] is None


def test_stock_options_swing_accepts_pid_when_validator_accepts(tmp_path, monkeypatch):
    pid_file = tmp_path / "stock_options_swing.pid"
    pid_file.write_text("31100", encoding="utf-8")
    monkeypatch.setattr(process_runtime, "is_pid_alive", lambda pid: True)

    out = process_runtime.build_setup_services_status(
        **_base_status_kwargs(str(pid_file)),
        stock_options_swing_pid_validator=lambda pid: pid == 31100,
    )

    assert out["stock_options_swing_running"] is True
    assert out["stock_options_swing_tracking"] == "pid_file"
    assert out["stock_options_swing_pid"] == 31100


def test_qqq_runtime_display_state_follows_pid_alive_when_runtime_stale(tmp_path, monkeypatch):
    pid_file = tmp_path / "qqq_0dte.pid"
    pid_file.write_text("32200", encoding="utf-8")
    monkeypatch.setattr(process_runtime, "is_pid_alive", lambda pid: int(pid or 0) == 32200)

    kwargs = _base_status_kwargs(str(pid_file))
    kwargs["qqq_0dte_live_runtime"] = {
        "worker_running": False,
        "pid": None,
        "state": "stopped",
        "state_label": "已停止",
        "state_severity": "muted",
        "runtime_status": "noop_no_new_bars",
        "runtime": {"status": "noop_no_new_bars", "bars_today": 12},
    }
    out = process_runtime.build_setup_services_status(**kwargs)

    assert out["qqq_0dte_live_running"] is True
    assert out["qqq_0dte_live_tracking"] == "pid_file"
    assert out["qqq_0dte_live_pid"] == 32200
    rt = out["qqq_0dte_live_runtime"]
    assert rt["worker_running"] is True
    assert rt["pid"] == 32200
    assert rt["state"] == "running_waiting_bar"
    assert rt["state_label"] == "等待新K线"
    assert rt["state_severity"] == "good"


def test_qqq_0dte_ignores_reused_live_pid_when_validator_rejects(tmp_path, monkeypatch):
    pid_file = tmp_path / "qqq_0dte.pid"
    pid_file.write_text("23304", encoding="utf-8")
    monkeypatch.setattr(process_runtime, "is_pid_alive", lambda pid: True)

    kwargs = _base_status_kwargs(str(pid_file))
    kwargs["qqq_0dte_live_runtime"] = {"worker_running": True, "pid": 23304}
    out = process_runtime.build_setup_services_status(
        **kwargs,
        qqq_0dte_live_pid_validator=lambda pid: False,
    )

    assert out["qqq_0dte_live_running"] is False
    assert out["qqq_0dte_live_tracking"] == "none"
    assert out["qqq_0dte_live_pid"] is None
    assert out["qqq_0dte_live_runtime"]["worker_running"] is False
    assert out["qqq_0dte_live_runtime"]["pid"] is None


def test_qqq_1dte_accepts_live_pid_when_validator_accepts(tmp_path, monkeypatch):
    pid_file = tmp_path / "qqq_1dte.pid"
    pid_file.write_text("24400", encoding="utf-8")
    monkeypatch.setattr(process_runtime, "is_pid_alive", lambda pid: True)

    out = process_runtime.build_setup_services_status(
        **_base_status_kwargs(str(pid_file)),
        qqq_1dte_live_pid_validator=lambda pid: pid == 24400,
    )

    assert out["qqq_1dte_live_running"] is True
    assert out["qqq_1dte_live_tracking"] == "pid_file"
    assert out["qqq_1dte_live_pid"] == 24400
