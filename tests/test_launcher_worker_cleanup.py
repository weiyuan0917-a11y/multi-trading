from __future__ import annotations

import json
from pathlib import Path

import launcher


def _owner_collector_command(root: Path, owner: str = "local") -> str:
    config = root / "data" / "owners" / owner / "qqq_0dte_quote_collector" / "collector_config.json"
    state = root / "data" / "owners" / owner / "qqq_0dte_quote_collector" / "runtime"
    worker = root / "api" / "qqq_0dte_quote_collector_worker.py"
    return (
        f'python.exe -u "{worker}" --config "{config}" '
        f'--owner-id {owner} --state-dir "{state}"'
    )


def test_owner_scoped_quote_collector_is_not_a_launcher_cleanup_candidate(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(launcher, "ROOT", tmp_path)

    command = _owner_collector_command(tmp_path)

    assert launcher._is_owner_scoped_qqq_quote_collector_cmdline(command) is True
    assert launcher._is_auto_trading_worker_cmdline(command) is False


def test_legacy_collector_and_other_owner_workers_remain_cleanup_candidates(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    collector = tmp_path / "api" / "qqq_0dte_quote_collector_worker.py"
    live_worker = tmp_path / "api" / "qqq_0dte_live_worker.py"

    legacy = f'python.exe -u "{collector}"'
    owner_live = f'python.exe -u "{live_worker}" --owner-id local'

    assert launcher._is_auto_trading_worker_cmdline(legacy) is True
    assert launcher._is_auto_trading_worker_cmdline(owner_live) is True


def test_process_enumerator_excludes_owner_scoped_collector(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher.os, "name", "nt")
    protected = _owner_collector_command(tmp_path)
    collector = tmp_path / "api" / "qqq_0dte_quote_collector_worker.py"
    worker = tmp_path / "api" / "auto_trader_worker.py"
    legacy = f'python.exe -u "{collector}"'
    other = f'python.exe -u "{worker}" --owner-id local'
    payload = json.dumps(
        [
            {"ProcessId": 101, "CommandLine": protected},
            {"ProcessId": 102, "CommandLine": legacy},
            {"ProcessId": 103, "CommandLine": other},
        ]
    )

    class Result:
        stdout = payload

    monkeypatch.setattr(launcher.subprocess, "run", lambda *args, **kwargs: Result())

    assert launcher._project_auto_trading_worker_pids() == {102, 103}


def test_cleanup_rechecks_enumerated_pids_before_killing(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setenv("LONGPORT_LAUNCHER_STOP_STALE_WORKERS", "1")
    protected = _owner_collector_command(tmp_path)
    collector = tmp_path / "api" / "qqq_0dte_quote_collector_worker.py"
    legacy = f'python.exe -u "{collector}"'
    commands = {201: protected, 202: legacy}

    for name in (
        "AUTO_TRADER_WORKER_PID_FILE",
        "AUTO_TRADER_SUPERVISOR_PID_FILE",
        "QQQ_0DTE_LIVE_WORKER_PID_FILE",
        "QQQ_1DTE_LIVE_WORKER_PID_FILE",
        "STOCK_OPTIONS_SWING_WORKER_PID_FILE",
        "QQQ_0DTE_QUOTE_COLLECTOR_PID_FILE",
    ):
        path = tmp_path / f"{name}.pid"
        monkeypatch.setattr(launcher, name, path)

    monkeypatch.setattr(launcher, "_read_pid_file", lambda path: None)
    monkeypatch.setattr(launcher, "_remove_pid_file_if_dead", lambda path: None)
    monkeypatch.setattr(launcher, "_project_auto_trading_worker_pids", lambda: {201, 202})
    monkeypatch.setattr(launcher, "_pid_commandline", lambda pid: commands[pid])
    killed: list[list[int]] = []
    monkeypatch.setattr(launcher, "_kill_pid_trees", lambda pids: killed.append(pids))
    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)

    launcher._cleanup_stale_auto_trading_workers_for_launch()

    assert killed == [[202]]


def test_remove_next_dev_lock_cleans_current_and_legacy_dist_dirs(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(launcher, "FRONTEND_DIR", tmp_path / "frontend")
    current_lock = launcher.FRONTEND_DIR / ".next-dev" / "dev" / "lock"
    legacy_lock = launcher.FRONTEND_DIR / ".next" / "dev" / "lock"
    current_lock.parent.mkdir(parents=True)
    legacy_lock.parent.mkdir(parents=True)
    current_lock.write_text("current", encoding="utf-8")
    legacy_lock.write_text("legacy", encoding="utf-8")

    launcher._remove_next_dev_lock()

    assert not current_lock.exists()
    assert not legacy_lock.exists()
