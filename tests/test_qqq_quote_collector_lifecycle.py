from __future__ import annotations

import json
from pathlib import Path

from api import main
from api import runtime_bridge


def _worker_cmd(*args: str) -> str:
    return "python api/qqq_0dte_quote_collector_worker.py " + " ".join(args)


def test_quote_collector_scope_matcher_separates_owner_and_legacy(monkeypatch, tmp_path: Path):
    local_cfg = str(tmp_path / "data" / "owners" / "local" / "qqq_0dte_quote_collector" / "collector_config.json")
    local_state = str(tmp_path / "data" / "owners" / "local" / "qqq_0dte_quote_collector" / "runtime")
    other_cfg = str(tmp_path / "data" / "owners" / "other" / "qqq_0dte_quote_collector" / "collector_config.json")
    other_state = str(tmp_path / "data" / "owners" / "other" / "qqq_0dte_quote_collector" / "runtime")
    commands = {
        101: _worker_cmd(
            "--config",
            local_cfg,
            "--owner-id",
            "local",
            "--state-dir",
            local_state,
        ),
        102: _worker_cmd(
            "--config",
            other_cfg,
            "--owner-id",
            "other",
            "--state-dir",
            other_state,
        ),
        103: _worker_cmd(),
    }
    monkeypatch.setattr(main, "_pid_commandline", lambda pid: commands.get(pid, ""))

    assert main._qqq_0dte_quote_collector_script_matches_scope(
        101, owner_id="local", config_path=local_cfg, state_dir=local_state
    )
    assert not main._qqq_0dte_quote_collector_script_matches_scope(
        102, owner_id="local", config_path=local_cfg, state_dir=local_state
    )
    assert not main._qqq_0dte_quote_collector_script_matches_scope(
        101, owner_id="local", config_path=local_cfg, state_dir=local_state + "-other"
    )
    assert not main._qqq_0dte_quote_collector_script_matches_scope(
        101, owner_id=None, config_path=None, state_dir=None
    )
    assert main._qqq_0dte_quote_collector_script_matches_scope(
        103, owner_id=None, config_path=None, state_dir=None
    )


def test_api_boot_cleanup_does_not_terminate_owner_scoped_collector(monkeypatch, tmp_path: Path):
    local_cfg = str(tmp_path / "data" / "owners" / "local" / "qqq_0dte_quote_collector" / "collector_config.json")
    local_state = str(tmp_path / "data" / "owners" / "local" / "qqq_0dte_quote_collector" / "runtime")
    commands = {
        201: _worker_cmd(),
        202: _worker_cmd(
            "--config",
            local_cfg,
            "--owner-id",
            "local",
            "--state-dir",
            local_state,
        ),
    }
    monkeypatch.setattr(main, "_list_python_pids_by_script", lambda _script: [201, 202])
    monkeypatch.setattr(main, "_pid_commandline", lambda pid: commands.get(pid, ""))
    terminated: list[int] = []
    monkeypatch.setattr(main, "_terminate_pid", lambda pid, *args: terminated.append(pid) or True)

    cleaned = main._cleanup_orphan_qqq_0dte_quote_collector_processes()

    assert cleaned == 1
    assert terminated == [201]


def test_quote_collector_runtime_status_reads_owner_scoped_runtime_and_pid(monkeypatch, tmp_path: Path):
    runtime_path = tmp_path / "owner" / "runtime.json"
    runtime_path.parent.mkdir(parents=True)
    runtime_path.write_text(json.dumps({"owner_id": "local", "status": "ok"}), encoding="utf-8")
    paths = {
        "owner_id": "local",
        "config": str(tmp_path / "collector_config.json"),
        "state_dir": str(runtime_path.parent),
        "pid": str(tmp_path / "pid"),
        "stop": str(tmp_path / "stop"),
        "runtime": str(runtime_path),
    }
    Path(paths["pid"]).write_text("2345", encoding="utf-8")
    monkeypatch.setattr(main, "_qqq_0dte_quote_collector_paths", lambda _owner=None: paths)
    monkeypatch.setattr(main, "_qqq_0dte_quote_collector_script_matches_scope", lambda *args, **kwargs: True)
    monkeypatch.setattr(main, "is_pid_alive", lambda pid: pid == 2345)

    result = main._qqq_0dte_quote_collector_runtime_status(owner_id="local")

    assert result["worker_running"] is True
    assert result["state"] == "running_ok"
    assert result["runtime"]["owner_id"] == "local"


def test_owner_start_uses_scoped_cli_arguments_and_environment(monkeypatch, tmp_path: Path):
    cfg_path = tmp_path / "collector_config.json"
    state_dir = tmp_path / "runtime"
    paths = {
        "owner_id": "local",
        "config": str(cfg_path),
        "state_dir": str(state_dir),
        "pid": str(state_dir / ".qqq_0dte_quote_collector.pid"),
        "stop": str(state_dir / ".qqq_0dte_quote_collector.stop"),
        "runtime": str(state_dir / ".qqq_0dte_quote_collector.runtime.json"),
    }
    cfg_path.write_text(json.dumps({"account_id": "paper"}), encoding="utf-8")
    monkeypatch.setattr(main, "_qqq_0dte_quote_collector_paths", lambda _owner=None: dict(paths))
    monkeypatch.setattr("api.runtime_bridge.qqq_0dte_quote_collector_config_path", lambda _owner=None: str(cfg_path))
    monkeypatch.setattr(main, "_current_qqq_0dte_quote_collector_pid", lambda owner_id=None: None)
    monkeypatch.setattr(main, "_resolve_worker_account_context", lambda owner, account: {})
    monkeypatch.setattr(main, "_worker_launch_cmd", lambda worker, *args: [worker, *args])
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(main, "_win_subprocess_silent_kwargs", lambda: {})
    monkeypatch.setattr(main, "_read_json_file", lambda path: {"account_id": "paper"})
    captured: dict[str, object] = {}

    class _Child:
        pid = 3456

        @staticmethod
        def poll():
            return None

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        return _Child()

    monkeypatch.setattr(main.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(main, "_managed_processes", {})

    assert main._start_qqq_0dte_quote_collector(owner_id="local") == "started"
    assert captured["cmd"] == [
        "qqq_0dte_quote_collector",
        "--config",
        str(cfg_path),
        "--owner-id",
        "local",
        "--state-dir",
        str(state_dir),
    ]
    assert captured["env"]["QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR"] == str(state_dir)


def test_runtime_bridge_stop_forwards_owner_scope(monkeypatch):
    captured: dict[str, object] = {}

    class _Main:
        @staticmethod
        def _stop_qqq_0dte_quote_collector(**kwargs):
            captured.update(kwargs)
            return "stopped"

    monkeypatch.setattr(runtime_bridge, "_m", lambda: _Main())
    monkeypatch.setattr(
        runtime_bridge,
        "qqq_0dte_quote_collector_process_status",
        lambda owner_id=None: {"runtime": {"owner_id": owner_id}},
    )

    result = runtime_bridge.qqq_0dte_quote_collector_stop(owner_id="local")

    assert captured == {"owner_id": "local"}
    assert result["runtime"]["owner_id"] == "local"


def test_runtime_bridge_start_allows_route_resolved_market_data_account(monkeypatch):
    class _Main:
        ACCOUNT_REGISTRY = None

        @staticmethod
        def _start_qqq_0dte_quote_collector(**kwargs):
            assert kwargs == {"owner_id": "local"}
            return "started"

        HTTPException = RuntimeError

    monkeypatch.setattr(runtime_bridge, "_m", lambda: _Main())
    monkeypatch.setattr(runtime_bridge, "qqq_0dte_quote_collector_config_get", lambda owner_id=None: {"account_id": None})
    monkeypatch.setattr(
        runtime_bridge,
        "qqq_0dte_quote_collector_process_status",
        lambda owner_id=None: {"runtime": {"owner_id": owner_id, "worker_running": True}},
    )

    result = runtime_bridge.qqq_0dte_quote_collector_start(owner_id="local")

    assert result["action"] == "start"
    assert result["runtime"]["worker_running"] is True
