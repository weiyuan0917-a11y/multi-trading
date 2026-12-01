<#!
.SYNOPSIS
  Register the Windows Task Scheduler watchdog for the QQQ 0DTE collector.

.DESCRIPTION
  The task fires every five minutes. The watchdog, rather than Task Scheduler,
  owns the America/New_York 09:25-16:15 decision, so DST and a machine running
  in China or another local time zone cannot shift the collection window.
  Registration is idempotent and replaces the named task only with -Force.
  This script only registers the task when explicitly invoked; it is not run
  during application startup.
#>
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = "Medium")]
param(
    [string]$Root = "",

    [ValidatePattern("^[a-z0-9][a-z0-9_-]{0,63}$")]
    [string]$OwnerId = "local",

    [string]$TaskName = "MultiTrading QQQ 0DTE Quote Collector",

    [ValidateRange(1, 60)]
    [int]$IntervalMinutes = 5,

    [switch]$Force
)

$ErrorActionPreference = "Stop"
$Root = if ([string]::IsNullOrWhiteSpace($Root)) {
    (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
} else {
    (Resolve-Path -LiteralPath $Root).Path
}
$OwnerId = $OwnerId.Trim().ToLowerInvariant()
$Watchdog = Join-Path $Root "scripts\qqq_0dte_quote_collector_watchdog.ps1"
$HiddenLauncher = Join-Path $Root "scripts\run_qqq_0dte_quote_collector_watchdog_hidden.vbs"
if (-not (Test-Path -LiteralPath $Watchdog)) {
    throw "Watchdog not found: $Watchdog"
}
if (-not (Test-Path -LiteralPath $HiddenLauncher)) {
    throw "Hidden watchdog launcher not found: $HiddenLauncher"
}

# Prefer the inbox executable because its location is stable across runtime
# upgrades. The scripts are also tested under pwsh, which remains the fallback
# on Windows images where powershell.exe is unavailable.
$powershell = Get-Command powershell.exe -ErrorAction SilentlyContinue
if ($null -eq $powershell) { $powershell = Get-Command pwsh.exe -ErrorAction Stop }
$powershellExe = $powershell.Source
$wscript = Get-Command wscript.exe -ErrorAction SilentlyContinue
if ($null -eq $wscript) { throw "wscript.exe is required to run the watchdog without a visible console window" }
$execute = $wscript.Source
$quote = { param([string]$Value) '"' + $Value.Replace('"', '\"') + '"' }
$arguments = @(
    "//B",
    "//NoLogo",
    (& $quote $HiddenLauncher),
    (& $quote $powershellExe),
    "-NoLogo",
    "-NoProfile",
    "-NonInteractive",
    "-WindowStyle",
    "Hidden",
    "-ExecutionPolicy",
    "Bypass",
    "-File",
    (& $quote $Watchdog),
    "-Mode",
    "enforce",
    "-Root",
    (& $quote $Root),
    "-OwnerId",
    (& $quote $OwnerId)
) -join " "

$description = "Runs the owner-scoped QQQ 0DTE read-only quote collector watchdog every $IntervalMinutes minutes without a visible console. The watchdog enforces 09:25-16:15 America/New_York and keeps the worker single-instance."
if (-not $PSCmdlet.ShouldProcess($TaskName, "Register Windows scheduled task")) {
    Write-Output "WhatIf: would register '$TaskName' for owner '$OwnerId' (every ${IntervalMinutes}m; watchdog window America/New_York 09:25-16:15)."
    Write-Output "Executable: $execute"
    Write-Output "Arguments: $arguments"
    Write-Output "WorkingDirectory: $Root"
    return
}

$action = New-ScheduledTaskAction -Execute $execute -Argument $arguments -WorkingDirectory $Root
$now = Get-Date
$minutesSinceMidnight = ($now.Hour * 60) + $now.Minute
$minutesToBoundary = $IntervalMinutes - ($minutesSinceMidnight % $IntervalMinutes)
$startAt = $now.AddMinutes($minutesToBoundary).AddSeconds(-$now.Second).AddMilliseconds(-$now.Millisecond)
$trigger = New-ScheduledTaskTrigger `
    -Once `
    -At $startAt `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 4)
# Interactive is the ScheduledTasks enum value available in both
# Windows PowerShell 5.1 and PowerShell 7. InteractiveToken is not a
# valid value on those cmdlets.
$principal = New-ScheduledTaskPrincipal `
    -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType Interactive `
    -RunLevel Limited

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing -and -not $Force) {
    Write-Output "Task '$TaskName' is already registered; no changes made. Re-run with -Force to replace it."
    return
}

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description $description `
    -Force:$Force | Out-Null
Write-Output "Registered '$TaskName' for owner '$OwnerId' (every ${IntervalMinutes}m; watchdog window America/New_York 09:25-16:15)."
