<#!
.SYNOPSIS
  Remove the QQQ 0DTE collector Windows scheduled task.
#>
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = "Medium")]
param(
    [string]$TaskName = "MultiTrading QQQ 0DTE Quote Collector",
    [switch]$StopWorker
)

$ErrorActionPreference = "Stop"

# Do not query or mutate Task Scheduler during a -WhatIf preview. On some
# locked-down Windows hosts even a read-only ScheduledTasks cmdlet is denied,
# and -StopWorker must also remain a preview operation.
if (-not $PSCmdlet.ShouldProcess($TaskName, "Unregister Windows scheduled task")) {
    Write-Output "WhatIf: would unregister '$TaskName'."
    if ($StopWorker) {
        Write-Output "WhatIf: would request the collector worker to stop."
    }
    return
}

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Output "Unregistered '$TaskName'."
} else {
    Write-Output "Task '$TaskName' is not registered."
}

if ($StopWorker) {
    $root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
    $watchdog = Join-Path $PSScriptRoot "qqq_0dte_quote_collector_watchdog.ps1"
    & $watchdog -Mode stop -Root $root
}
