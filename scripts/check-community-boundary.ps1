[CmdletBinding()]
param(
    [string]$Root = "",
    [switch]$Strict
)

$ErrorActionPreference = "Stop"
if ([string]::IsNullOrWhiteSpace($Root)) {
    $Root = if ([string]::IsNullOrWhiteSpace($PSScriptRoot)) {
        (Get-Location).Path
    } else {
        Split-Path -Parent $PSScriptRoot
    }
}
$Root = (Resolve-Path -LiteralPath $Root).Path
$ignoredPaths = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
foreach ($path in @(& git -C $Root ls-files --others --ignored --exclude-standard --directory 2>$null)) {
    if (-not [string]::IsNullOrWhiteSpace($path)) {
        [void]$ignoredPaths.Add(([string]$path).Replace([char]92, [char]47))
    }
}

# The public source intentionally includes broker connections and live-trading code.
# Keep only end-user identity/commercial modules and local/private artifacts out.
$excludedPaths = @(
    @{ Path = "api/schemas_auth.py"; Category = "identity code" },
    @{ Path = "api/routers/auth.py"; Category = "identity route" },
    @{ Path = "api/routers/device_auth.py"; Category = "device-session route" },
    @{ Path = "api/routers/license.py"; Category = "licensing route" },
    @{ Path = "api/routers/local_owner.py"; Category = "identity helper" },
    @{ Path = "api/services/user_auth_service.py"; Category = "identity service" },
    @{ Path = "api/services/device_session_service.py"; Category = "device-session service" },
    @{ Path = "api/services/local_license_service.py"; Category = "licensing service" },
    @{ Path = "api/services/convex_dev_control_service.py"; Category = "private identity dev control" },
    @{ Path = "frontend/app/auth"; Category = "identity UI" },
    @{ Path = "frontend/app/device-auth"; Category = "device-session UI" },
    @{ Path = "frontend/app/billing"; Category = "commercial UI" },
    @{ Path = "frontend/app/profile"; Category = "identity UI" },
    @{ Path = "frontend/app/admin/licenses"; Category = "licensing UI" },
    @{ Path = "frontend/app/admin/orders"; Category = "commercial UI" },
    @{ Path = "frontend/app/api/device-session"; Category = "device-session API" },
    @{ Path = "frontend/app/api/billing"; Category = "commercial API" },
    @{ Path = "frontend/app/api/admin/license-deliveries"; Category = "licensing API" },
    @{ Path = "frontend/app/api/admin/manual-orders"; Category = "commercial API" },
    @{ Path = "frontend/convex/auth.config.ts"; Category = "identity provider config" },
    @{ Path = "frontend/convex/billing.ts"; Category = "commercial service" },
    @{ Path = "frontend/convex/users.ts"; Category = "identity service" },
    @{ Path = "frontend/convex/devices.ts"; Category = "device-session service" },
    @{ Path = "frontend/convex/lib/license.ts"; Category = "licensing service" },
    @{ Path = "frontend/convex/lib/billingPricing.ts"; Category = "commercial service" },
    @{ Path = "frontend/convex/lib/authIdentity.ts"; Category = "identity service" },
    @{ Path = "frontend/convex/lib/paymentProviders.ts"; Category = "payment service" },
    @{ Path = "frontend/docker-compose.cloud.yml"; Category = "private cloud deployment" },
    @{ Path = "cloud/multitrading-cloud/DEPLOY.md"; Category = "private cloud deployment" },
    @{ Path = "frontend/components/app-auth-shell.tsx"; Category = "identity UI" },
    @{ Path = "frontend/components/clerk-auth-shell.tsx"; Category = "identity UI" },
    @{ Path = "frontend/components/clerk-top-bar.tsx"; Category = "identity UI" },
    @{ Path = "frontend/components/device-auth-shell.tsx"; Category = "device-session UI" },
    @{ Path = "frontend/components/local-auth-shell.tsx"; Category = "identity UI" },
    @{ Path = "frontend/components/local-device-session-bridge.tsx"; Category = "device-session UI" },
    @{ Path = "frontend/components/convex-user-sync.tsx"; Category = "identity UI" },
    @{ Path = "frontend/components/entitlement-guard.tsx"; Category = "commercial UI" },
    @{ Path = "frontend/lib/admin-auth.ts"; Category = "identity service" },
    @{ Path = "frontend/lib/auth.ts"; Category = "identity service" },
    @{ Path = "frontend/lib/clerk-mode.ts"; Category = "identity service" },
    @{ Path = "frontend/lib/device-auth-handoff.ts"; Category = "device-session service" },
    @{ Path = "frontend/lib/entitlements.ts"; Category = "commercial service" },
    @{ Path = "frontend/lib/local-license.ts"; Category = "licensing service" },
    @{ Path = "frontend/lib/local-owner-binding.ts"; Category = "identity service" },
    @{ Path = "frontend/lib/use-entitlements.ts"; Category = "commercial service" },
    @{ Path = "frontend/lib/payment-providers.ts"; Category = "payment service" },
    @{ Path = "tests/test_auth_local_state.py"; Category = "identity tests" },
    @{ Path = "tests/test_cloud_collector_auth.py"; Category = "identity tests" },
    @{ Path = "tests/test_device_session_security.py"; Category = "device-session tests" },
    @{ Path = "tests/test_local_license_security.py"; Category = "licensing tests" },
    @{ Path = "tests/test_feishu_billing_commands.py"; Category = "commercial tests" },
    @{ Path = "frontend/public/payments"; Category = "payment assets" },
    @{ Path = "installer_customer_go"; Category = "customer installer" },
    @{ Path = "launcher_customer_go"; Category = "customer launcher" },
    @{ Path = "launcher_customer_native"; Category = "customer launcher" },
    @{ Path = "build_customer_installer.bat"; Category = "customer build" },
    @{ Path = "scripts/build_customer_installer.ps1"; Category = "customer build" },
    @{ Path = "customer_launcher.py"; Category = "customer launcher" },
    @{ Path = "CustomerLauncher.spec"; Category = "customer build" },
    @{ Path = "mcp_server/mcp_config.json"; Category = "machine-local MCP config" },
    @{ Path = ".secrets"; Category = "local secrets" },
    @{ Path = ".env"; Category = "local environment" },
    @{ Path = "data/accounts"; Category = "local account data"; FilesOnly = $true },
    @{ Path = "data/auth"; Category = "local identity data"; FilesOnly = $true },
    @{ Path = "data/owners"; Category = "local owner data"; FilesOnly = $true },
    @{ Path = "data/user_env"; Category = "local user config"; FilesOnly = $true },
    @{ Path = "api/auto_trader_config.json"; Category = "local trading config" },
    @{ Path = "api/auto_trader_config.backups.json"; Category = "local trading config" },
    @{ Path = "config/fee_schedule.json"; Category = "local fee config" },
    @{ Path = "mcp_server/notification_config.json"; Category = "local notification config" },
    @{ Path = "mcp_server/risk_config.json"; Category = "local risk config" },
    @{ Path = "dist"; Category = "generated binary output" },
    @{ Path = "build"; Category = "generated build output" }
)

$skipSegments = @(".git", "node_modules", ".next", ".venv", "venv", "__pycache__", ".pytest_cache", ".convex")
$sourceExtensions = @(".py", ".pyi", ".ts", ".tsx", ".js", ".cjs", ".mjs", ".go", ".cs", ".ps1", ".bat", ".cmd", ".sh", ".md", ".json", ".yml", ".yaml", ".toml", ".txt", ".ini", ".cfg", ".env.example")
$secretPatterns = @(
    '(?i:(?:api[_-]?key|app[_-]?secret|access[_-]?token|webhook[_-]?secret|private[_-]?key|password)[A-Za-z0-9_"''-]*)\s*[:=]\s*["''](?=[A-Za-z0-9_./+=-]{24,}["''])(?=[A-Za-z0-9_./+=-]*[a-z])(?=[A-Za-z0-9_./+=-]*[0-9])[A-Za-z0-9_./+=-]{24,}["'']',
    '(?i)\b(?:sk_live_|ghp_|github_pat_|xox[baprs]-|AKIA)[A-Za-z0-9_-]{16,}\b',
    '(?s)-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\r\n]+(?:[A-Za-z0-9+/=]{40,}[\r\n]+){2,}'
)

function Get-RelativePath([string]$Path) {
    return $Path.Substring($Root.Length).TrimStart([char[]]@([char]92, [char]47)).Replace([char]92, [char]47)
}

function Test-GitIgnored([string]$RelativePath) {
    $normalized = $RelativePath.Replace([char]92, [char]47)
    if ($ignoredPaths.Contains($normalized)) { return $true }
    $separator = $normalized.LastIndexOf("/")
    while ($separator -ge 0) {
        if ($ignoredPaths.Contains($normalized.Substring(0, $separator + 1))) { return $true }
        $separator = $normalized.LastIndexOf("/", $separator - 1)
    }
    return $false
}

$pathFindings = @()
foreach ($rule in $excludedPaths) {
    $candidate = Join-Path $Root $rule.Path
    $exists = Test-Path -LiteralPath $candidate
    if ($exists -and $rule.FilesOnly -and (Test-Path -LiteralPath $candidate -PathType Container)) {
        $candidateFiles = @(Get-ChildItem -LiteralPath $candidate -Recurse -File -Force -ErrorAction SilentlyContinue)
        $publishableFiles = @($candidateFiles | Where-Object {
            -not (Test-GitIgnored (Get-RelativePath $_.FullName))
        })
        $exists = $publishableFiles.Count -gt 0
    } elseif ($exists -and $rule.Category -like "local *") {
        $exists = -not (Test-GitIgnored (Get-RelativePath $candidate))
    }
    if ($exists) {
        $pathFindings += [PSCustomObject]@{ Category = $rule.Category; Path = $rule.Path }
    }
}

# Flag unignored secret-like files anywhere in the source tree.
$artifactFindings = @()
$allFiles = @()
$pendingDirs = [System.Collections.Generic.Stack[string]]::new()
$pendingDirs.Push($Root)
while ($pendingDirs.Count -gt 0) {
    $currentDir = $pendingDirs.Pop()
    foreach ($item in Get-ChildItem -LiteralPath $currentDir -Force -ErrorAction SilentlyContinue) {
        if ($item.PSIsContainer) {
            if ($item.Name -in $skipSegments -or $item.Name -like ".next*" -or $item.Name -like ".convex*") { continue }
            $pendingDirs.Push($item.FullName)
        } else {
            $allFiles += $item
        }
    }
}
foreach ($file in $allFiles) {
    $relative = Get-RelativePath $file.FullName
    if (Test-GitIgnored $relative) { continue }
    $segments = $relative -split "/"
    if ($segments | Where-Object { $_ -in $skipSegments }) { continue }
    if ($file.Name -match '^\.env($|\.)' -and $file.Name -ne ".env.example") {
        $artifactFindings += [PSCustomObject]@{ Category = "local environment file"; Path = $relative }
    } elseif ($file.Extension.ToLowerInvariant() -in @(".pem", ".key", ".p12", ".pfx", ".token", ".exe", ".msi", ".iss")) {
        $artifactFindings += [PSCustomObject]@{ Category = "secret or installer artifact"; Path = $relative }
    } elseif ($relative -match '(?i)(^|/)(installer_customer_go|launcher_customer_go|launcher_customer_native|dist_customer|build_customer)(/|$)|customer.*installer|installer.*customer') {
        $artifactFindings += [PSCustomObject]@{ Category = "customer installer"; Path = $relative }
    } elseif ($relative -match '(?i)(^|/)frontend/public/payments/|(?:payment|wechat|alipay|wise)[-_ ]?qr') {
        $artifactFindings += [PSCustomObject]@{ Category = "payment asset"; Path = $relative }
    }
}

$secretFindings = @()
foreach ($file in $allFiles) {
    $relative = Get-RelativePath $file.FullName
    if (Test-GitIgnored $relative) { continue }
    $segments = $relative -split "/"
    if ($segments | Where-Object { $_ -in $skipSegments }) { continue }
    if ($file.Extension.ToLowerInvariant() -notin $sourceExtensions -and $file.Name -ne ".env.example") { continue }
    try {
        $matches = Select-String -LiteralPath $file.FullName -Pattern $secretPatterns -AllMatches -ErrorAction Stop
        foreach ($match in $matches) {
            $secretFindings += [PSCustomObject]@{ Path = $relative; Line = $match.LineNumber }
        }
    } catch {
        # Ignore inaccessible or non-text files; path and artifact checks still apply.
    }
}

Write-Host "Public repository release scan: $Root"
Write-Host "Excluded service/artifact paths found: $($pathFindings.Count)"
if ($pathFindings.Count) { $pathFindings | Sort-Object Category, Path | Format-Table -AutoSize }
Write-Host "Local secret/installer artifacts found: $($artifactFindings.Count)"
if ($artifactFindings.Count) { $artifactFindings | Sort-Object Category, Path | Format-Table -AutoSize }
Write-Host "Credential-like literals found: $($secretFindings.Count)"
if ($secretFindings.Count) { $secretFindings | Sort-Object Path, Line | Format-Table -AutoSize }

$blockerCount = $pathFindings.Count + $artifactFindings.Count + $secretFindings.Count
if ($blockerCount -eq 0) {
    Write-Host "PASS: no configured excluded paths or credential artifacts were found."
    exit 0
}
Write-Host "BLOCKED: $blockerCount public-release finding(s)."
Write-Host "Review docs/community-hardening-checklist.md and resolve each finding before publishing."
if ($Strict) { exit 1 }
