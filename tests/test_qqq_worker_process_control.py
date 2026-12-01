from api import main


def test_stop_qqq_worker_clears_reused_pid_without_terminating_it(tmp_path, monkeypatch):
    pid_file = tmp_path / "qqq_0dte.pid"
    runtime_file = tmp_path / "qqq_0dte.runtime.json"
    stop_file = tmp_path / "qqq_0dte.stop"
    pid_file.write_text("23304", encoding="utf-8")
    runtime_file.write_text('{"worker_running": true, "pid": 23304}', encoding="utf-8")

    monkeypatch.setattr(main, "QQQ_0DTE_LIVE_WORKER_PID_FILE", str(pid_file))
    monkeypatch.setattr(main, "QQQ_0DTE_LIVE_WORKER_RUNTIME_FILE", str(runtime_file))
    monkeypatch.setattr(main, "QQQ_0DTE_LIVE_WORKER_STOP_FILE", str(stop_file))
    monkeypatch.setattr(main, "_managed_processes", {})
    monkeypatch.setattr(main, "_is_qqq_live_worker_pid_for_instance", lambda pid, instance: False)
    monkeypatch.setattr(main, "_cleanup_orphan_qqq_live_worker_processes", lambda instance: 0)
    monkeypatch.setattr(main, "_list_qqq_live_worker_pids_for_instance", lambda instance: [])

    def fail_if_terminated(pid, timeout_seconds=5.0):
        raise AssertionError(f"must not terminate reused pid {pid}")

    monkeypatch.setattr(main, "_terminate_pid", fail_if_terminated)

    assert main._stop_qqq_live_worker("0dte") == "not_running"
    assert not pid_file.exists()
    assert not runtime_file.exists()
    assert not stop_file.exists()


def test_quote_collector_owner_paths_and_process_scope_are_isolated(monkeypatch):
    owner_paths = main._qqq_0dte_quote_collector_paths("Trader_One!")
    assert owner_paths["owner_id"] == "trader_one"
    assert owner_paths["state_dir"].endswith(
        r"data\owners\trader_one\qqq_0dte_quote_collector\runtime"
    )
    assert owner_paths["config"].endswith(
        r"data\owners\trader_one\qqq_0dte_quote_collector\collector_config.json"
    )

    owner_cmd = (
        f'python api\\qqq_0dte_quote_collector_worker.py '
        f'--config "{owner_paths["config"]}" --owner-id trader_one '
        f'--state-dir "{owner_paths["state_dir"]}"'
    ).lower()
    legacy_cmd = "python api\\qqq_0dte_quote_collector_worker.py"
    commands = {101: owner_cmd, 202: legacy_cmd}
    monkeypatch.setattr(main, "_pid_commandline", lambda pid: commands.get(pid, ""))

    assert main._qqq_0dte_quote_collector_script_matches_scope(
        101,
        owner_id="trader_one",
        config_path=owner_paths["config"],
        state_dir=owner_paths["state_dir"],
    )
    assert not main._qqq_0dte_quote_collector_script_matches_scope(101)
    assert main._qqq_0dte_quote_collector_script_matches_scope(202)
    assert not main._qqq_0dte_quote_collector_script_matches_scope(
        202,
        owner_id="trader_one",
        config_path=owner_paths["config"],
        state_dir=owner_paths["state_dir"],
    )


def test_quote_collector_boot_cleanup_only_terminates_legacy_process(monkeypatch):
    owner_paths = main._qqq_0dte_quote_collector_paths("local")
    commands = {
        101: "python api\\qqq_0dte_quote_collector_worker.py",
        202: (
            f'python api\\qqq_0dte_quote_collector_worker.py '
            f'--config "{owner_paths["config"]}" --owner-id local '
            f'--state-dir "{owner_paths["state_dir"]}"'
        ).lower(),
    }
    terminated: list[int] = []
    monkeypatch.setattr(main, "_list_python_pids_by_script", lambda _script: [101, 202])
    monkeypatch.setattr(main, "_pid_commandline", lambda pid: commands.get(pid, ""))
    monkeypatch.setattr(main, "_terminate_pid", lambda pid, timeout_seconds=5.0: terminated.append(pid) or True)

    assert main._cleanup_orphan_qqq_0dte_quote_collector_processes() == 1
    assert terminated == [101]


def test_start_quote_collector_passes_owner_scope_to_worker(tmp_path, monkeypatch):
    owner = "local"
    state_dir = tmp_path / "data" / "owners" / owner / "qqq_0dte_quote_collector" / "runtime"
    config_path = state_dir.parent / "collector_config.json"
    paths = {
        "owner_id": owner,
        "config": str(config_path),
        "state_dir": str(state_dir),
        "pid": str(state_dir / ".qqq_0dte_quote_collector.pid"),
        "stop": str(state_dir / ".qqq_0dte_quote_collector.stop"),
        "runtime": str(state_dir / ".qqq_0dte_quote_collector.runtime.json"),
    }
    config_path.parent.mkdir(parents=True)
    config_path.write_text('{"account_id": "account-1"}', encoding="utf-8")

    class FakeProcess:
        pid = 43210

        @staticmethod
        def poll():
            return None

    captured: dict[str, object] = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        return FakeProcess()

    monkeypatch.setattr(main, "_qqq_0dte_quote_collector_paths", lambda _owner=None: dict(paths))
    monkeypatch.setattr(
        "api.runtime_bridge.qqq_0dte_quote_collector_config_path",
        lambda _owner=None: str(config_path),
    )
    monkeypatch.setattr(main, "_current_qqq_0dte_quote_collector_pid", lambda owner_id=None: None)
    monkeypatch.setattr(main, "_resolve_worker_account_context", lambda _owner, _account: {})
    monkeypatch.setattr(main.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(main, "_managed_processes", {})

    assert main._start_qqq_0dte_quote_collector(owner_id=owner) == "started"
    cmd = captured["cmd"]
    env = captured["env"]
    assert cmd[-6:] == [
        "--config", str(config_path),
        "--owner-id", owner,
        "--state-dir", str(state_dir),
    ]
    assert env["QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR"] == str(state_dir)
    assert env["QQQ_0DTE_QUOTE_COLLECTOR_CONFIG"] == str(config_path)
    assert env["QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID"] == owner
    assert state_dir.is_dir()


def test_stop_quote_collector_uses_only_owner_artifacts(tmp_path, monkeypatch):
    owner = "local"
    state_dir = tmp_path / "runtime"
    state_dir.mkdir()
    paths = {
        "owner_id": owner,
        "config": str(tmp_path / "collector_config.json"),
        "state_dir": str(state_dir),
        "pid": str(state_dir / ".qqq_0dte_quote_collector.pid"),
        "stop": str(state_dir / ".qqq_0dte_quote_collector.stop"),
        "runtime": str(state_dir / ".qqq_0dte_quote_collector.runtime.json"),
    }
    (state_dir / ".qqq_0dte_quote_collector.pid").write_text("9876", encoding="utf-8")
    (state_dir / ".qqq_0dte_quote_collector.runtime.json").write_text("{}", encoding="utf-8")
    terminated: list[int] = []

    monkeypatch.setattr(main, "_qqq_0dte_quote_collector_paths", lambda _owner=None: dict(paths))
    monkeypatch.setattr(main, "_managed_processes", {})
    monkeypatch.setattr(main, "_qqq_0dte_quote_collector_script_matches_scope", lambda pid, **_kwargs: pid == 9876)
    monkeypatch.setattr(main, "_terminate_pid", lambda pid, timeout_seconds=5.0: terminated.append(pid) or True)
    monkeypatch.setattr(main, "_cleanup_orphan_qqq_0dte_quote_collector_processes", lambda owner_id=None: 0)
    monkeypatch.setattr(main, "is_pid_alive", lambda _pid: False)

    assert main._stop_qqq_0dte_quote_collector(owner_id=owner) == "stopped"
    assert terminated == [9876]
    assert not (state_dir / ".qqq_0dte_quote_collector.stop").exists()
    assert not (state_dir / ".qqq_0dte_quote_collector.runtime.json").exists()


def test_runtime_bridge_stop_forwards_normalized_owner(monkeypatch):
    from api import runtime_bridge

    calls: list[str | None] = []

    class FakeMain:
        @staticmethod
        def _stop_qqq_0dte_quote_collector(*, owner_id=None):
            calls.append(owner_id)
            return "not_running"

    monkeypatch.setattr(runtime_bridge, "_m", lambda: FakeMain)
    monkeypatch.setattr(
        runtime_bridge,
        "qqq_0dte_quote_collector_runtime",
        lambda owner_id=None: {"owner_id": owner_id},
    )

    result = runtime_bridge.qqq_0dte_quote_collector_stop("Trader One!")
    assert calls == ["traderone"]
    assert result["result"] == "not_running"
    assert result["runtime"] == {"owner_id": "traderone"}
