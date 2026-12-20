param(
    [switch]$SkipPortal,
    [switch]$SkipImport
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

if (-not (Test-Path "$Root\.env") -and (Test-Path "$Root\.env.example")) {
    Copy-Item "$Root\.env.example" "$Root\.env"
}

New-Item -ItemType Directory -Force -Path "$Root\data", "$Root\dropzone\processed", "$Root\clients" | Out-Null

$portalProc = $null
if (-not $SkipPortal) {
    $portalUp = $false
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8788/api/state" -TimeoutSec 2 -UseBasicParsing
        if ($resp.StatusCode -eq 200) { $portalUp = $true }
    } catch {
        $portalUp = $false
    }
    if (-not $portalUp) {
        Write-Output "[opsguard-portal] Starting Command Center on http://127.0.0.1:8788 ..."
        $portalProc = Start-Process -FilePath "python" -ArgumentList @("$Root\portal\server.py") -WorkingDirectory $Root -PassThru -WindowStyle Hidden
    } else {
        Write-Output "[opsguard-portal] Already running on http://127.0.0.1:8788"
    }
}

$skipFlag = if ($SkipImport) { "1" } else { "0" }
Write-Output "[wsl] Launching OpsGuard n8n workflows inside WSL2 Ubuntu-26.04 (http://localhost:5678) ..."
try {
    wsl -d Ubuntu-26.04 -u hashim -- env "SKIP_IMPORT=$skipFlag" bash "/mnt/c/Users/Admin/.gemini/antigravity/scratch/opsguard-n8n-sql/scripts/start_opsguard_wsl.sh"
} finally {
    if ($portalProc -and -not $portalProc.HasExited) {
        Stop-Process -Id $portalProc.Id -Force -ErrorAction SilentlyContinue
    }
}
