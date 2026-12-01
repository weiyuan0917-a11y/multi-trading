from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WATCHDOG = ROOT / "scripts" / "qqq_0dte_quote_collector_watchdog.ps1"
REGISTER = ROOT / "scripts" / "register_qqq_0dte_quote_collector_task.ps1"
UNREGISTER = ROOT / "scripts" / "unregister_qqq_0dte_quote_collector_task.ps1"
SILENT_RUN = ROOT / "scripts" / "silent-run.ps1"
HIDDEN_POWERSHELL_RUNNER = ROOT / "scripts" / "run_qqq_0dte_quote_collector_watchdog_hidden.vbs"


def _run_pwsh(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "pwsh",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *args,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_scheduler_scripts_keep_explicit_eastern_window_and_idempotency_contract() -> None:
    watchdog = WATCHDOG.read_text(encoding="utf-8")
    register = REGISTER.read_text(encoding="utf-8")
    unregister = UNREGISTER.read_text(encoding="utf-8")
    hidden_runner = HIDDEN_POWERSHELL_RUNNER.read_text(encoding="utf-8")
    assert "America/New_York" in watchdog
    assert '"09:25:00"' in watchdog
    assert '"16:15:00"' in watchdog
    assert "Get-CollectorProcess" in watchdog
    assert "--worker=qqq_0dte_quote_collector" in watchdog
    assert "SINGLETON" not in watchdog  # worker owns the OS-level mutex
    assert "RepetitionInterval" in register
    assert "MultipleInstances IgnoreNew" in register
    assert "Get-Command wscript.exe" in register
    assert HIDDEN_POWERSHELL_RUNNER.name in register
    assert '"//B"' in register
    assert '"//NoLogo"' in register
    assert "-LogonType Interactive" in register
    assert "InteractiveToken `" not in register
    assert "minutesToBoundary" in register
    assert "is already registered; no changes made" in register
    assert "-Force" in register
    assert "Unregister-ScheduledTask" in unregister
    assert "QQQ_0DTE_QUOTE_COLLECTOR_CONFIG" in watchdog
    assert "QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR" in watchdog
    assert "--config" in watchdog
    assert "--owner-id" in watchdog
    assert "--state-dir" in watchdog
    assert "Test-CollectorArgument" in watchdog
    assert "Start-Process" in watchdog
    # `$PID` is a read-only PowerShell automatic variable; using `$Pid` as a
    # parameter makes the watchdog fail before it can inspect the worker.
    assert "function Get-ProcessCommandLine([int]$ProcessId)" in watchdog
    assert "function Get-ProcessCommandLine([int]$Pid)" not in watchdog
    assert "function Test-CollectorPidFromRuntime([int]$ProcessId)" in watchdog
    assert "pid_file_runtime" in watchdog
    assert "RuntimeMaxAgeSeconds" in watchdog
    assert "WScript.Shell" in hidden_runner
    assert "WScript.Arguments" in hidden_runner
    assert re.search(r"\.Run\s*\(.*?,\s*0\s*,", hidden_runner) is not None
    assert "powershell" in hidden_runner.lower()


def test_silent_launcher_cleanup_preserves_owner_scoped_watchdog_collector() -> None:
    silent_run = SILENT_RUN.read_text(encoding="utf-8")
    assert "function Test-OwnerScopedQqqQuoteCollector" in silent_run
    assert 'Get-CommandLineArgument $CommandLine "--owner-id"' in silent_run
    assert 'Get-CommandLineArgument $CommandLine "--state-dir"' in silent_run
    assert 'data\\owners\\{0}\\qqq_0dte_quote_collector\\runtime' in silent_run
    assert "if (Test-OwnerScopedQqqQuoteCollector $cmd) { return $false }" in silent_run


def test_silent_launcher_owner_scope_predicate_matches_watchdog_arguments(tmp_path: Path) -> None:
    source = SILENT_RUN.read_text(encoding="utf-8")
    function_prefix = source.split("$manageFrontend = $true", 1)[0]
    probe = tmp_path / "silent-run-owner-scope-probe.ps1"
    probe.write_text(
        function_prefix
        + r'''
$owner = "local"
$worker = Join-Path $Root "api\qqq_0dte_quote_collector_worker.py"
$config = Join-Path $Root "data\owners\local\qqq_0dte_quote_collector\collector_config.json"
$state = Join-Path $Root "data\owners\local\qqq_0dte_quote_collector\runtime"
$good = 'python.exe -u "' + $worker + '" --config "' + $config + '" --owner-id "' + $owner + '" --state-dir "' + $state + '"'
$bad = 'python.exe -u "' + $worker + '" --config "' + $config + '" --owner-id "' + $owner + '" --state-dir "C:\other\runtime"'
[pscustomobject]@{
    good = [bool](Test-OwnerScopedQqqQuoteCollector $good)
    bad = [bool](Test-OwnerScopedQqqQuoteCollector $bad)
    missing = [bool](Test-OwnerScopedQqqQuoteCollector ('python.exe -u "' + $worker + '"'))
} | ConvertTo-Json -Compress
''',
        encoding="utf-8",
    )
    result = _run_pwsh(probe)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload == {"good": True, "bad": False, "missing": False}


def test_watchdog_dry_run_uses_eastern_time_and_does_not_spawn_worker() -> None:
    # 13:30 UTC is 09:30 ET during daylight saving time.
    result = _run_pwsh(
        WATCHDOG,
        "-Mode",
        "enforce",
        "-Root",
        str(ROOT),
        "-OwnerId",
        "local",
        "-NowUtc",
        "2026-09-18T13:30:00Z",
        "-DryRun",
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["action"] == "dry_run_start"
    assert payload["schedule"]["timezone"] == "America/New_York"
    assert payload["schedule"]["eastern_now"].endswith("-04:00")
    assert payload["schedule"]["inside_window"] is True


def test_watchdog_dry_run_stops_outside_eastern_window() -> None:
    # 20:30 UTC is 16:30 ET during daylight saving time.
    result = _run_pwsh(
        WATCHDOG,
        "-Mode",
        "enforce",
        "-Root",
        str(ROOT),
        "-OwnerId",
        "local",
        "-NowUtc",
        "2026-09-18T20:30:00Z",
        "-DryRun",
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["action"] == "stopped"
    assert payload["schedule"]["inside_window"] is False


def test_watchdog_stop_reports_actual_worker_state() -> None:
    result = _run_pwsh(
        WATCHDOG,
        "-Mode",
        "stop",
        "-Root",
        str(ROOT),
        "-OwnerId",
        "test-owner",
        "-NowUtc",
        "2026-09-18T20:30:00Z",
        "-DryRun",
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["worker_running"] is False
    assert payload["stop_pending"] is False
    assert payload["pid"] is None


def test_worker_state_paths_are_owner_scoped_only_when_state_env_is_set() -> None:
    import os
    import sys

    code = (
        "import json; "
        "import api.qqq_0dte_quote_collector_worker as m; "
        "print(json.dumps({'state': m.STATE_DIR, 'pid': m.PID_FILE, 'stop': m.STOP_FILE, 'mutex': m.SINGLETON_MUTEX_NAME}))"
    )
    env = os.environ.copy()
    env["MULTITRADING_ROOT"] = str(ROOT)
    scoped_dir = ROOT / ".tmp_scheduler_worker_state" / "runtime"
    env["QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR"] = str(scoped_dir)
    scoped = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert scoped.returncode == 0, scoped.stderr
    scoped_payload = json.loads(scoped.stdout)
    assert Path(scoped_payload["state"]) == scoped_dir.resolve()
    assert Path(scoped_payload["pid"]).parent == Path(scoped_payload["state"])
    assert Path(scoped_payload["stop"]).parent == Path(scoped_payload["state"])
    assert scoped_payload["mutex"].startswith("Local\\MultiTradingQqq0dteQuoteCollector-")

    env.pop("QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR", None)
    global_scope = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert global_scope.returncode == 0, global_scope.stderr
    global_payload = json.loads(global_scope.stdout)
    assert Path(global_payload["state"]) == ROOT.resolve()
    assert global_payload["mutex"] == "Local\\MultiTradingQqq0dteQuoteCollector"


def test_registration_what_if_exposes_quoted_action_without_registering() -> None:
    result = _run_pwsh(
        REGISTER,
        "-Root",
        str(ROOT),
        "-OwnerId",
        "local",
        "-WhatIf",
    )
    assert result.returncode == 0, result.stderr
    assert "would register" in result.stdout
    assert "Executable:" in result.stdout
    assert "wscript.exe" in result.stdout.lower()
    assert "//B" in result.stdout
    assert "//NoLogo" in result.stdout
    assert f'"{HIDDEN_POWERSHELL_RUNNER}"' in result.stdout
    assert f'"{WATCHDOG}"' in result.stdout
    assert "-Mode" in result.stdout
    assert "enforce" in result.stdout
    assert f'-Root "{ROOT}"' in result.stdout
    assert '-OwnerId "local"' in result.stdout
