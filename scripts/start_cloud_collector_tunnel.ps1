$ErrorActionPreference = "Stop"

$KeyPath = "D:\AWS\multitrading-qqq-collector.pem"
$Remote = "ubuntu@54.179.41.238"
$LocalPort = 8011
$RemoteHost = "127.0.0.1"
$RemotePort = 8011
$LogDir = Join-Path $env:LOCALAPPDATA "MultiTrading\logs"
$LogFile = Join-Path $LogDir "cloud_collector_tunnel.log"

New-Item -ItemType Directory -Path $LogDir -Force | Out-Null

function Write-TunnelLog {
    param([string]$Message)
    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    "[$stamp] $Message" | Add-Content -Path $LogFile -Encoding UTF8
}

if (-not (Test-Path -LiteralPath $KeyPath)) {
    Write-TunnelLog "SSH key not found: $KeyPath"
    exit 1
}

$ssh = (Get-Command ssh.exe -ErrorAction Stop).Source
Write-TunnelLog "tunnel supervisor started"

while ($true) {
    $listener = Get-NetTCPConnection -LocalPort $LocalPort -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1

    if ($listener) {
        Write-TunnelLog "local port $LocalPort already listening; wait"
        Start-Sleep -Seconds 300
        continue
    }

    Write-TunnelLog "starting tunnel localhost:${LocalPort} -> ${RemoteHost}:${RemotePort} via $Remote"
    try {
        $sshOutput = & $ssh `
            -i $KeyPath `
            -N `
            -L "${LocalPort}:${RemoteHost}:${RemotePort}" `
            -o BatchMode=yes `
            -o ConnectTimeout=20 `
            -o ExitOnForwardFailure=yes `
            -o ServerAliveInterval=30 `
            -o ServerAliveCountMax=3 `
            -o StrictHostKeyChecking=accept-new `
            $Remote 2>&1
        $sshExitCode = $LASTEXITCODE
    }
    catch {
        $sshOutput = @($_.Exception.Message)
        $sshExitCode = 1
    }

    if ($sshOutput) {
        $sshOutput | ForEach-Object { Write-TunnelLog "ssh: $_" }
    }

    Write-TunnelLog "ssh exited with code $sshExitCode; retry in 30s"
    Start-Sleep -Seconds 30
}
