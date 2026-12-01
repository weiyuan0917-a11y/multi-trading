import os
from pathlib import Path

import pytest

from api import runtime_bridge as rt
from api import system_restart_helper as restart_helper
from api.services import setup_process_control_service as svc


class _FakeProcess:
    pid = 12345


def test_system_launcher_command_prefers_installed_launcher(tmp_path, monkeypatch):
    launcher = tmp_path / "MultiTradingLauncher.exe"
    launcher.write_bytes(b"")
    (tmp_path / "launcher.py").write_text("", encoding="utf-8")

    assert svc._system_launcher_command(str(tmp_path)) == [str(launcher)]


def test_system_launcher_command_supports_source_checkout(tmp_path, monkeypatch):
    launcher = tmp_path / "launcher.py"
    launcher.write_text("", encoding="utf-8")
    monkeypatch.delattr(svc.sys, "frozen", raising=False)

    assert svc._system_launcher_command(str(tmp_path)) == [svc.sys.executable, str(launcher)]


def test_schedule_system_restart_uses_detached_python_helper(tmp_path, monkeypatch):
    launcher = tmp_path / "launcher.py"
    launcher.write_text("", encoding="utf-8")
    calls = []

    def fake_popen(command, **kwargs):
        calls.append((command, kwargs))
        return _FakeProcess()

    monkeypatch.setattr(svc.subprocess, "Popen", fake_popen)
    monkeypatch.delattr(svc.sys, "frozen", raising=False)

    result = svc.schedule_system_restart(root=str(tmp_path), delay_seconds=2.5, parent_pid=2468, backend_pid=7788)

    assert result["scheduled"] is True
    assert result["delay_seconds"] == 2.5
    assert result["helper_pid"] == 12345
    assert result["launcher"] == "launcher.py"
    command, kwargs = calls[0]
    assert command[:3] == [svc.sys.executable, "-m", "api.system_restart_helper"]
    assert f"--root={tmp_path.resolve()}" in command
    assert "--delay-seconds=2.5" in command
    assert "--launcher-parent-pid=2468" in command
    assert "--backend-pid=7788" in command
    assert kwargs["cwd"] == str(Path(tmp_path).resolve())
    assert str(Path(svc.__file__).resolve().parents[2]) in kwargs["env"]["PYTHONPATH"]
    assert kwargs["stdin"] is svc.subprocess.DEVNULL


def test_schedule_system_restart_uses_backend_exe_helper_when_frozen(tmp_path, monkeypatch):
    launcher = tmp_path / "MultiTradingLauncher.exe"
    launcher.write_bytes(b"")
    backend = tmp_path / "Backend.exe"
    backend.write_bytes(b"")
    calls = []

    def fake_popen(command, **kwargs):
        calls.append((command, kwargs))
        return _FakeProcess()

    monkeypatch.setattr(svc.sys, "frozen", True, raising=False)
    monkeypatch.setattr(svc.sys, "executable", str(backend))
    monkeypatch.setattr(svc.subprocess, "Popen", fake_popen)

    svc.schedule_system_restart(root=str(tmp_path), delay_seconds=3)

    command, _ = calls[0]
    assert command[:2] == [str(backend), "--system-restart-helper"]
    assert f"--root={tmp_path.resolve()}" in command


def test_restart_helper_starts_launcher_and_writes_audit_log(tmp_path, monkeypatch):
    launcher = tmp_path / "launcher.py"
    launcher.write_text("", encoding="utf-8")
    calls = []

    def fake_popen(command, **kwargs):
        calls.append((command, kwargs))
        return _FakeProcess()

    monkeypatch.delattr(svc.sys, "frozen", raising=False)
    monkeypatch.setattr(restart_helper.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(restart_helper.subprocess, "Popen", fake_popen)

    exit_code = restart_helper.run_system_restart_helper(root=str(tmp_path), delay_seconds=0)

    assert exit_code == 0
    assert calls[0][0] == [svc.sys.executable, str(launcher)]
    log_text = (tmp_path / "logs" / "system_restart.log").read_text(encoding="utf-8")
    assert "helper started" in log_text
    assert "launcher started pid=12345" in log_text


def test_schedule_system_restart_fails_before_shutdown_without_launcher(tmp_path):
    with pytest.raises(RuntimeError, match="system_launcher_not_found"):
        svc.schedule_system_restart(root=str(tmp_path))


def test_restart_all_schedules_relaunch_before_stopping_services(tmp_path, monkeypatch):
    events = []

    class _Runtime:
        ROOT = str(tmp_path)
        WATCHDOG_PAUSE_FILE = str(tmp_path / ".backend_watchdog.pause")
        WATCHDOG_PID_FILE = str(tmp_path / ".backend_watchdog.pid")
        _stop_auto_trader_worker = staticmethod(lambda: "stopped")
        _stop_qqq_0dte_live_worker = staticmethod(lambda: "stopped")
        _stop_qqq_1dte_live_worker = staticmethod(lambda: "stopped")
        _stop_stock_options_swing_worker = staticmethod(lambda: "stopped")
        _stop_feishu_bot_managed_or_pidfile = staticmethod(lambda: "stopped")
        _win_subprocess_silent_kwargs = staticmethod(lambda: {})

        @staticmethod
        def _auto_trader_service_for_owner(owner_id):
            return object()

    def fake_schedule(**kwargs):
        events.append(("schedule", kwargs))
        return {"scheduled": True, "delay_seconds": 3.0, "helper_pid": 12345, "launcher": "launcher.py"}

    def fake_stop(**kwargs):
        events.append(("stop", kwargs))
        return {"ok": True, "stopped": {"backend": "scheduled_shutdown"}}

    monkeypatch.delenv("MULTITRADING_LAUNCHER_SHUTDOWN_TOKEN", raising=False)
    monkeypatch.setattr(rt, "_m", lambda: _Runtime())
    monkeypatch.setattr(svc, "schedule_system_restart", fake_schedule)
    monkeypatch.setattr(rt, "stop_all_services", fake_stop)

    result = rt.setup_restart_all_services({}, owner_id="alice")

    assert [event[0] for event in events] == ["schedule", "stop"]
    assert events[0][1] == {"root": str(tmp_path), "parent_pid": None, "backend_pid": os.getpid()}
    assert events[1][1]["owner_id"] == "alice"
    assert result["restart"]["scheduled"] is True
    assert result["message"] == "重启命令已发送"


def test_restart_all_does_not_stop_when_relaunch_cannot_be_scheduled(tmp_path, monkeypatch):
    class _Runtime:
        ROOT = str(tmp_path)

    stop_calls = []
    monkeypatch.setattr(rt, "_m", lambda: _Runtime())
    monkeypatch.setattr(
        svc,
        "schedule_system_restart",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("system_launcher_not_found")),
    )
    monkeypatch.setattr(rt, "stop_all_services", lambda **kwargs: stop_calls.append(kwargs))

    with pytest.raises(RuntimeError, match="system_launcher_not_found"):
        rt.setup_restart_all_services({}, owner_id="alice")

    assert stop_calls == []


@pytest.mark.parametrize('exited', [False, True])
def test_restart_waits_for_old_api_before_spawning(tmp_path, monkeypatch, exited):
    (tmp_path / 'launcher.py').touch()
    calls = []
    monkeypatch.setattr(restart_helper, '_wait_for_backend_exit', lambda pid: calls.append(('wait', pid)) or exited)
    monkeypatch.setattr(restart_helper.subprocess, 'Popen', lambda *a, **kw: calls.append('spawn') or _FakeProcess())
    result = restart_helper.run_system_restart_helper(root=str(tmp_path), delay_seconds=0, backend_pid=77)
    assert result == (0 if exited else 1)
    assert calls == ([('wait', 77), 'spawn'] if exited else [('wait', 77)])
