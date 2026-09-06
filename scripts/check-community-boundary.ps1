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

$proOnlyPaths = @(
    @{ Path = "api/brokers"; Category = "broker adapters" },
    @{ Path = "api/services/account_registry.py"; Category = "account registry" },
    @{ Path = "api/services/broker_context.py"; Category = "broker context" },
    @{ Path = "api/services/broker_client_service.py"; Category = "broker client" },
    @{ Path = "api/services/credential_vault.py"; Category = "credential vault" },
    @{ Path = "api/services/trade_permissions.py"; Category = "live permissions" },
    @{ Path = "api/routers/options_trade.py"; Category = "live trade route" },
    @{ Path = "api/routers/setup.py"; Category = "broker setup route" },
    @{ Path = "api/routers/license.py"; Category = "Pro license route" },
    @{ Path = "mcp_server/broker_mcp_server.py"; Category = "broker MCP" },
    @{ Path = "mcp_server/longport_mcp_server.py"; Category = "broker MCP" },
    @{ Path = "mcp_server/options_service.py"; Category = "options order service" },
    @{ Path = "frontend/app/setup"; Category = "broker credential UI" },
    @{ Path = "frontend/app/trade"; Category = "live trade UI" },
    @{ Path = "frontend/app/options"; Category = "options trade UI" },
    @{ Path = "frontend/app/billing"; Category = "billing UI" },
    @{ Path = "frontend/app/admin"; Category = "Pro admin UI" },
    @{ Path = "frontend/convex"; Category = "commercial service" },
    @{ Path = "launcher_customer_go"; Category = "Pro launcher" },
    @{ Path = "launcher_customer_native"; Category = "Pro launcher" },
    @{ Path = "installer_customer_go"; Category = "Pro installer" },
    @{ Path = "scripts/build_customer_installer.ps1"; Category = "customer build" },
    @{ Path = "build_customer_installer.bat"; Category = "customer build" },
    @{ Path = "data/accounts"; Category = "local account data"; FilesOnly = $true },
    @{ Path = "data/owners"; Category = "local owner data"; FilesOnly = $true },
    @{ Path = "data/auth"; Category = "local auth data"; FilesOnly = $true },
    @{ Path = "data/user_env"; Category = "local user config"; FilesOnly = $true },
    @{ Path = "Backend.spec"; Category = "closed backend build" },
    @{ Path = "CustomerLauncher.spec"; Category = "closed launcher build" },
    @{ Path = "MultiTradingLauncher.spec"; Category = "closed launcher build" }
)

$forbiddenMarkers = @(
    "submit_stock_order",
    "TradeContext(",
    "LONGPORT_APP_SECRET",
    "LONGPORT_ACCESS_TOKEN",
    "LONGBRIDGE_APP_SECRET",
    "LONGBRIDGE_ACCESS_TOKEN",
    "FUTU_OPEND_",
    "TIGER_PRIVATE_KEY",
    "FSOPENAPI_CLIENT_PRIVATE_KEY",
    "USMART_CLIENT_PRIVATE_KEY",
    "LOCAL_LICENSE_SIGNING_SECRET",
    "STRIPE_SECRET_KEY",
    "MultiTradingSetup",
    "PyInstaller",
    "Inno Setup"
)

$skipSegments = @(".git", "node_modules", ".next", ".venv", "venv", "dist", "build", "__pycache__")
$sourceExtensions = @(".py", ".pyi", ".ts", ".tsx", ".js", ".cjs", ".mjs", ".go", ".cs", ".ps1", ".bat", ".cmd", ".md", ".json", ".yml", ".yaml", ".toml")
$selfExclusions = @(
    "scripts/check-community-boundary.ps1",
    "docs/community-hardening-checklist.md"
)

function Get-RelativePath([string]$Path) {
    return $Path.Substring($Root.Length).TrimStart([char[]]"\\/")
}

function Is-ScannableFile($File) {
    $relative = Get-RelativePath $File.FullName
    if ($selfExclusions -contains $relative.Replace("\", "/")) {
        return $false
    }
    foreach ($segment in $skipSegments) {
        if ($relative -split "[\\/]" -contains $segment) {
            return $false
        }
    }
    return $sourceExtensions -contains $File.Extension.ToLowerInvariant() -or $File.Name -like ".env.example"
}

$pathFindings = @()
foreach ($rule in $proOnlyPaths) {
    $candidate = Join-Path $Root $rule.Path
    $exists = Test-Path -LiteralPath $candidate
    if ($exists -and $rule.FilesOnly -and (Test-Path -LiteralPath $candidate -PathType Container)) {
        $exists = @(Get-ChildItem -LiteralPath $candidate -Recurse -File -Force -ErrorAction SilentlyContinue).Count -gt 0
    }
    if ($exists) {
        $pathFindings += [PSCustomObject]@{
            Category = $rule.Category
            Path = $rule.Path
        }
    }
}

$files = Get-ChildItem -LiteralPath $Root -Recurse -File -Force | Where-Object { Is-ScannableFile $_ }
$markerFindings = @()
foreach ($marker in $forbiddenMarkers) {
    $matches = @()
    foreach ($file in $files) {
        try {
            if (Select-String -LiteralPath $file.FullName -Pattern $marker -SimpleMatch -Quiet -ErrorAction Stop) {
                $matches += (Get-RelativePath $file.FullName)
            }
        } catch {
            # A non-text or inaccessible file is ignored; it is outside the source scan set.
        }
    }
    if ($matches.Count -gt 0) {
        $markerFindings += [PSCustomObject]@{
            Marker = $marker
            Files = $matches
        }
    }
}

Write-Host "Community boundary report: $Root"
Write-Host ""
Write-Host "Pro-only paths found: $($pathFindings.Count)"
if ($pathFindings.Count -gt 0) {
    $pathFindings | Sort-Object Category, Path | Format-Table -AutoSize
}

Write-Host "Forbidden markers found: $($markerFindings.Count)"
foreach ($finding in $markerFindings) {
    Write-Host "  $($finding.Marker): $($finding.Files.Count) file(s)"
    foreach ($path in $finding.Files | Sort-Object) {
        Write-Host "    $path"
    }
}

$blockerCount = $pathFindings.Count + $markerFindings.Count
if ($blockerCount -eq 0) {
    Write-Host "PASS: no configured Pro paths or real-execution markers were found."
    exit 0
}

Write-Host "BLOCKED: $blockerCount configured Community boundary finding(s)."
Write-Host "See docs/community-hardening-checklist.md for the migration plan."
if ($Strict) {
    exit 1
}
