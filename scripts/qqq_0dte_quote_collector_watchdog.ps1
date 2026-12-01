<#!
.SYNOPSIS
  Keep the owner-scoped QQQ 0DTE quote collector inside the US/Eastern window.

.DESCRIPTION
  This script is intentionally short-lived. Windows Task Scheduler invokes it
  periodically (the registration helper uses a five-minute repetition). The
  watchdog converts UTC to Windows' Eastern Standard Time zone, which includes
  the DST rules for the IANA zone America/New_York, and then makes the worker
  state converge:

    09:25 <= America/New_York time <= 16:15 on a weekday: worker is running
    otherwise: worker receives the stop-file signal and is allowed to exit

  The worker itself still performs the final US-market holiday check. This
  keeps the schedule independent of the machine's local time zone while
  avoiding a second copy of the holiday calendar in this wrapper.
#>
[CmdletBinding()]
param(
    [ValidateSet("enforce", "status", "stop")]
    [string]$Mode = "enforce",

    [string]$Root = "",

    [ValidatePattern("^[a-z0-9][a-z0-9_-]{0,63}$")]
    [string]$OwnerId = "local",

    [string]$ConfigPath = "",

    [string]$NowUtc = "",

    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

function Resolve-ProjectRoot {
    param([string]$Candidate)

    if (-not [string]::IsNullOrWhiteSpace($Candidate)) {
        return (Resolve-Path -LiteralPath $Candidate).Path
    }
    return (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
}

$Root = Resolve-ProjectRoot $Root
$OwnerId = $OwnerId.Trim().ToLowerInvariant()

$DataRoot = Join-Path $Root "data"
$DefaultOwnerConfig = Join-Path $DataRoot ("owners\{0}\qqq_0dte_quote_collector\collector_config.json" -f $OwnerId)
$LegacyConfig = Join-Path $DataRoot "qqq_0dte_quote_collector\collector_config.json"
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = if (Test-Path -LiteralPath $DefaultOwnerConfig) { $DefaultOwnerConfig } else { $LegacyConfig }
} else {
    $ConfigPath = (Resolve-Path -LiteralPath $ConfigPath).Path
}

$WorkerScript = Join-Path $Root "api\qqq_0dte_quote_collector_worker.py"
$StateDir = [IO.Path]::GetFullPath((Join-Path $DataRoot ("owners\{0}\qqq_0dte_quote_collector\runtime" -f $OwnerId)))
$PidFile = Join-Path $StateDir ".qqq_0dte_quote_collector.pid"
$StopFile = Join-Path $StateDir ".qqq_0dte_quote_collector.stop"
$RuntimeFile = Join-Path $StateDir ".qqq_0dte_quote_collector.runtime.json"
$LogRoot = Join-Path $Root "logs"
$WatchdogLog = Join-Path $LogRoot "qqq-0dte-collector-watchdog.log"
$WorkerStdout = Join-Path $LogRoot "qqq-0dte-collector-worker.out.log"
$WorkerStderr = Join-Path $LogRoot "qqq-0dte-collector-worker.err.log"
$RuntimeMaxAgeSeconds = 300
$TaskProcessMarkers = @(
    "qqq_0dte_quote_collector_worker.py",
    "--worker=qqq_0dte_quote_collector"
)

New-Item -ItemType Directory -Force -Path $LogRoot, $StateDir | Out-Null

function Write-WatchdogLog {
    param(
        [string]$Event,
        [hashtable]$Fields = @{}
    )

    $record = [ordered]@{
        at = [DateTimeOffset]::UtcNow.ToString("o")
        event = $Event
        owner_id = $OwnerId
        mode = $Mode
        root = $Root
    }
    foreach ($key in $Fields.Keys) {
        $record[$key] = $Fields[$key]
    }
    try {
        ($record | ConvertTo-Json -Compress -Depth 8) | Add-Content -LiteralPath $WatchdogLog -Encoding UTF8
    } catch {
        Write-Warning "Unable to append watchdog log: $($_.Exception.Message)"
    }
}

function Get-UtcNow {
    if ([string]::IsNullOrWhiteSpace($NowUtc)) {
        return [DateTimeOffset]::UtcNow
    }
    $parsed = [DateTimeOffset]::Parse(
        $NowUtc,
        [Globalization.CultureInfo]::InvariantCulture,
        [Globalization.DateTimeStyles]::AssumeUniversal -bor [Globalization.DateTimeStyles]::AdjustToUniversal
    )
    return $parsed
}

function Get-EasternNow([DateTimeOffset]$UtcDateTime) {
    # Windows' Eastern Standard Time carries the US DST rules and is the
    # Windows equivalent of the IANA America/New_York ZoneInfo zone.
    $eastern = [TimeZoneInfo]::FindSystemTimeZoneById("Eastern Standard Time")
    return [TimeZoneInfo]::ConvertTime($UtcDateTime, $eastern)
}

function Get-ScheduleState([DateTimeOffset]$EasternDateTime) {
    $start = [TimeSpan]::Parse("09:25:00")
    $end = [TimeSpan]::Parse("16:15:00")
    $isWeekday = $EasternDateTime.DayOfWeek -notin @([DayOfWeek]::Saturday, [DayOfWeek]::Sunday)
    $time = $EasternDateTime.TimeOfDay
    $insideWindow = $isWeekday -and $time -ge $start -and $time -le $end
    [ordered]@{
        eastern_now = $EasternDateTime.ToString("yyyy-MM-dd HH:mm:ss zzz")
        timezone = "America/New_York"
        weekday = $isWeekday
        window_start_et = "09:25"
        window_end_et = "16:15"
        inside_window = $insideWindow
    }
}

function Get-PythonPath {
    $venvPython = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPython) {
        return $venvPython
    }
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($command) {
        return $command.Source
    }
    $command = Get-Command python -ErrorAction SilentlyContinue
    if ($command) {
        return $command.Source
    }
    throw "Python executable not found under $venvPython or PATH"
}

function Get-ProcessCommandLine([int]$ProcessId) {
    if ($ProcessId -le 0) { return "" }
    try {
        $row = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $ProcessId) -ErrorAction Stop
        return [string]$row.CommandLine
    } catch {
        return ""
    }
}

function Get-CollectorRuntime {
    if (-not (Test-Path -LiteralPath $RuntimeFile)) { return $null }
    try {
        return (Get-Content -Raw -LiteralPath $RuntimeFile -ErrorAction Stop | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Test-CollectorPidFromRuntime([int]$ProcessId) {
    if ($ProcessId -le 0) { return $false }
    try {
        $process = Get-Process -Id $ProcessId -ErrorAction Stop
        $path = [string]$process.Path
        if ([string]::IsNullOrWhiteSpace($path)) { return $false }
        $name = [IO.Path]::GetFileName($path).ToLowerInvariant()
        if ($name -notin @("python.exe", "pythonw.exe")) { return $false }

        $runtime = Get-CollectorRuntime
        if ($null -eq $runtime) { return $false }
        $runtimePid = 0
        if (-not [int]::TryParse([string]$runtime.pid, [ref]$runtimePid) -or $runtimePid -ne $ProcessId) {
            return $false
        }
        if (-not [bool]$runtime.worker_running) { return $false }
        $updated = [DateTimeOffset]::MinValue
        if (-not [DateTimeOffset]::TryParse([string]$runtime.updated_at, [ref]$updated)) {
            return $false
        }
        $age = ([DateTimeOffset]::UtcNow - $updated.ToUniversalTime()).TotalSeconds
        return $age -ge -30 -and $age -le $RuntimeMaxAgeSeconds
    } catch {
        return $false
    }
}

function Test-CollectorArgument([string]$CommandLine, [string]$Name, [string]$Value) {
    $normalized = $CommandLine.ToLowerInvariant().Replace("/", "\")
    $quote = [regex]::Escape([string][char]34)
    $nameMarker = [regex]::Escape($Name.ToLowerInvariant())
    $valueMarker = [regex]::Escape($Value.ToLowerInvariant().Replace("/", "\"))
    $pattern = "(^|\s)" + $nameMarker + "(?:\s+|=)(?:" + $quote + ")?" + $valueMarker + "(?:" + $quote + ")?(?=\s|$)"
    return [regex]::IsMatch($normalized, $pattern)
}

function Test-CollectorCommandLine([string]$CommandLine) {
    if ([string]::IsNullOrWhiteSpace($CommandLine)) { return $false }
    $normalized = $CommandLine.ToLowerInvariant().Replace("/", "\")
    $rootMarker = $Root.ToLowerInvariant().Replace("/", "\")
    $stateMarker = $StateDir.ToLowerInvariant().Replace("/", "\").TrimEnd("\")
    $configMarker = $ConfigPath.ToLowerInvariant().Replace("/", "\")
    $ownerMarker = $OwnerId.ToLowerInvariant()
    if (-not $normalized.Contains($rootMarker)) { return $false }
    if (-not (Test-CollectorArgument $normalized "--state-dir" $stateMarker)) { return $false }
    if (-not (Test-CollectorArgument $normalized "--config" $configMarker)) { return $false }
    if (-not (Test-CollectorArgument $normalized "--owner-id" $ownerMarker)) { return $false }
    foreach ($marker in $TaskProcessMarkers) {
        if ($normalized.Contains($marker.ToLowerInvariant())) { return $true }
    }
    return $false
}

function Get-CollectorProcess {
    if (Test-Path -LiteralPath $PidFile) {
        $rawPid = (Get-Content -LiteralPath $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        $pidValue = 0
        if ([int]::TryParse([string]$rawPid, [ref]$pidValue) -and $pidValue -gt 0) {
            $cmd = Get-ProcessCommandLine $pidValue
            if (Test-CollectorCommandLine $cmd) {
                return [pscustomobject]@{ Id = $pidValue; CommandLine = $cmd; Source = "pid_file" }
            }
            # Process command-line inspection can be denied for a scheduled
            # task even when the worker itself is healthy. Runtime heartbeat
            # plus executable identity is the safe owner-scoped fallback.
            if (Test-CollectorPidFromRuntime $pidValue) {
                return [pscustomobject]@{ Id = $pidValue; CommandLine = $cmd; Source = "pid_file_runtime" }
            }
            Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        }
    }

    # Recover a PID file removed by an earlier command-line access failure.
    $runtime = Get-CollectorRuntime
    $runtimePid = 0
    if (
        $null -ne $runtime -and
        [int]::TryParse([string]$runtime.pid, [ref]$runtimePid) -and
        (Test-CollectorPidFromRuntime $runtimePid)
    ) {
        Set-Content -LiteralPath $PidFile -Value ([string]$runtimePid) -Encoding ASCII
        return [pscustomobject]@{ Id = $runtimePid; CommandLine = (Get-ProcessCommandLine $runtimePid); Source = "runtime_file" }
    }

    try {
        $rows = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            Test-CollectorCommandLine ([string]$_.CommandLine)
        })
        if ($rows.Count -gt 0) {
            $row = $rows | Select-Object -First 1
            return [pscustomobject]@{ Id = [int]$row.ProcessId; CommandLine = [string]$row.CommandLine; Source = "process_scan" }
        }
    } catch {
        Write-WatchdogLog "process_scan_error" @{ error = $_.Exception.Message }
    }
    return $null
}

function Invoke-StartCollector {
    $existing = Get-CollectorProcess
    if ($null -ne $existing) {
        Write-WatchdogLog "collector_already_running" @{ pid = $existing.Id; source = $existing.Source; config_path = $ConfigPath }
        return $existing
    }
    if (-not (Test-Path -LiteralPath $WorkerScript)) {
        throw "Collector worker not found: $WorkerScript"
    }
    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        throw "Collector config not found: $ConfigPath"
    }

    $python = Get-PythonPath
    $oldRoot = $env:MULTITRADING_ROOT
    $oldConfig = $env:QQQ_0DTE_QUOTE_COLLECTOR_CONFIG
    $oldOwner = $env:QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID
    $oldStateDir = $env:QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR
    $oldLocalOwner = $env:X_MT_LOCAL_OWNER
    try {
        $env:MULTITRADING_ROOT = $Root
        $env:QQQ_0DTE_QUOTE_COLLECTOR_CONFIG = $ConfigPath
        $env:QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID = $OwnerId
        $env:QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR = $StateDir
        $env:X_MT_LOCAL_OWNER = $OwnerId
        if ($DryRun) {
            Write-WatchdogLog "dry_run_start" @{ python = $python; worker_script = $WorkerScript; config_path = $ConfigPath }
            return $null
        }
        Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue
        # Start-Process joins ArgumentList into one native command line. Quote
        # the script path explicitly so installations under a directory that
        # contains spaces still pass one argument to Python.
        $workerArgument = '"' + $WorkerScript.Replace('"', '\"') + '"'
        $configArgument = '"' + $ConfigPath.Replace('"', '\"') + '"'
        $ownerArgument = '"' + $OwnerId.Replace('"', '\"') + '"'
        $stateArgument = '"' + $StateDir.Replace('"', '\"') + '"'
        $proc = Start-Process -FilePath $python `
            -ArgumentList @("-u", $workerArgument, "--config", $configArgument, "--owner-id", $ownerArgument, "--state-dir", $stateArgument) `
            -WorkingDirectory $Root `
            -RedirectStandardOutput $WorkerStdout `
            -RedirectStandardError $WorkerStderr `
            -WindowStyle Hidden `
            -PassThru
        Start-Sleep -Milliseconds 250
        if ($proc.HasExited) {
            throw "Collector exited immediately with code $($proc.ExitCode)"
        }
        Write-WatchdogLog "collector_started" @{ pid = $proc.Id; python = $python; worker_script = $WorkerScript; config_path = $ConfigPath }
        return [pscustomobject]@{ Id = $proc.Id; CommandLine = (Get-ProcessCommandLine $proc.Id); Source = "watchdog_start" }
    } finally {
        $env:MULTITRADING_ROOT = $oldRoot
        $env:QQQ_0DTE_QUOTE_COLLECTOR_CONFIG = $oldConfig
        $env:QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID = $oldOwner
        $env:QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR = $oldStateDir
        $env:X_MT_LOCAL_OWNER = $oldLocalOwner
    }
}

function Invoke-StopCollector {
    $existing = Get-CollectorProcess
    if ($null -eq $existing) {
        if (-not $DryRun) {
            Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue
        }
        Write-WatchdogLog "collector_not_running"
        return $null
    }
    if ($DryRun) {
        Write-WatchdogLog "dry_run_stop" @{ pid = $existing.Id }
        return $existing
    }
    Set-Content -LiteralPath $StopFile -Value ([DateTimeOffset]::UtcNow.ToString("o")) -Encoding UTF8
    Write-WatchdogLog "collector_stop_requested" @{ pid = $existing.Id }
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 1
        if ($null -eq (Get-CollectorProcess)) {
            Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue
            Write-WatchdogLog "collector_stopped" @{ pid = $existing.Id; waited_seconds = $i + 1 }
            return $null
        }
    }
    Write-WatchdogLog "collector_stop_pending" @{ pid = $existing.Id; waited_seconds = 30 }
    return $existing
}

$utc = Get-UtcNow
$easternNow = Get-EasternNow $utc
$schedule = Get-ScheduleState $easternNow
$current = Get-CollectorProcess

switch ($Mode) {
    "status" {
        Write-WatchdogLog "status" @{ schedule = $schedule; pid = if ($current) { $current.Id } else { $null }; config_path = $ConfigPath }
        [ordered]@{
            ok = $true
            mode = $Mode
            owner_id = $OwnerId
            root = $Root
            config_path = $ConfigPath
            worker_running = $null -ne $current
            pid = if ($current) { $current.Id } else { $null }
            schedule = $schedule
            dry_run = [bool]$DryRun
        } | ConvertTo-Json -Depth 8
    }
    "stop" {
        $result = Invoke-StopCollector
        $workerRunning = $null -ne $result
        [ordered]@{
            ok = $true
            mode = $Mode
            worker_running = $workerRunning
            stop_pending = $workerRunning -and -not [bool]$DryRun
            pid = if ($result) { $result.Id } else { $null }
            schedule = $schedule
            dry_run = [bool]$DryRun
        } | ConvertTo-Json -Depth 8
    }
    "enforce" {
        if ([bool]$schedule.inside_window) {
            $result = Invoke-StartCollector
            [ordered]@{ ok = $true; mode = $Mode; action = if ($result) { "running" } else { "dry_run_start" }; pid = if ($result) { $result.Id } else { $null }; schedule = $schedule } | ConvertTo-Json -Depth 8
        } else {
            $result = Invoke-StopCollector
            $workerRunning = $null -ne $result
            [ordered]@{
                ok = $true
                mode = $Mode
                action = if ($result) { if ($DryRun) { "dry_run_stop" } else { "stop_pending" } } else { "stopped" }
                worker_running = $workerRunning
                stop_pending = $workerRunning -and -not [bool]$DryRun
                pid = if ($result) { $result.Id } else { $null }
                schedule = $schedule
                dry_run = [bool]$DryRun
            } | ConvertTo-Json -Depth 8
        }
    }
}
