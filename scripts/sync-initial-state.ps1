<#
.SYNOPSIS
    One-time migration script to copy local .env, secrets, SQLite DB, audits, and reports to a new Linux VPS.

.DESCRIPTION
    Safely checkpoints local `data/auditor.db` (flushing SQLite WAL), creates the remote bind-mount
    directories inside `$RemoteDir`, and uploads `.env`, `secrets/tickettool-auth.json`, `data/`,
    `audits/*.json`, and `reports/*.md` via SCP.

.EXAMPLE
    .\scripts\sync-initial-state.ps1 -VpsHost ubuntu@203.0.113.10
.EXAMPLE
    .\scripts\sync-initial-state.ps1 -VpsHost ubuntu@203.0.113.10 -KeyPath ~\.ssh\oracle_key -RemoteDir /opt/giveaway-ticket-auditor
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$VpsHost,

    [string]$RemoteDir = "~/giveaway-ticket-auditor",

    [string]$KeyPath = "",

    [int]$Port = 22,

    [switch]$SkipEnv,

    [switch]$SkipAuth
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "py" }

if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    throw "OpenSSH client (`ssh`) not found in PATH."
}
if (-not (Get-Command scp -ErrorAction SilentlyContinue)) {
    throw "OpenSSH client (`scp`) not found in PATH."
}

$SshArgs = @("-p", "$Port")
$ScpArgs = @("-P", "$Port")
if ($KeyPath -and $KeyPath.Trim()) {
    $ResolvedKey = (Resolve-Path $KeyPath).Path
    $SshArgs += @("-i", $ResolvedKey)
    $ScpArgs += @("-i", $ResolvedKey)
}

Write-Host "[1/5] Preparing remote directories in ${VpsHost}:${RemoteDir}..." -ForegroundColor Cyan
$PrepCmd = "mkdir -p $RemoteDir/data $RemoteDir/audits $RemoteDir/reports $RemoteDir/secrets $RemoteDir/backups"
& ssh @SshArgs $VpsHost $PrepCmd
if ($LASTEXITCODE -ne 0) {
    throw "Failed to create remote directories."
}

# Checkpoint local SQLite DB so WAL frames are flushed into auditor.db before copying
$DbPath = Join-Path $ProjectRoot "data\auditor.db"
if (Test-Path $DbPath) {
    Write-Host "[2/5] Checkpointing local SQLite WAL before upload..." -ForegroundColor Cyan
    & $PythonExe -c "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute('PRAGMA wal_checkpoint(TRUNCATE);'); c.close()" $DbPath
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to checkpoint local SQLite DB. Stop any running local bot first and retry."
    }
} else {
    Write-Host "[2/5] No local data/auditor.db found (will be initialized fresh on VPS)." -ForegroundColor Yellow
}

Write-Host "[3/5] Uploading config & secrets..." -ForegroundColor Cyan
$EnvFile = Join-Path $ProjectRoot ".env"
if (-not $SkipEnv) {
    if (Test-Path $EnvFile) {
        & scp @ScpArgs $EnvFile "${VpsHost}:${RemoteDir}/.env"
        if ($LASTEXITCODE -ne 0) { throw "Failed uploading .env" }
    } else {
        Write-Warning "Local .env not found — create $RemoteDir/.env on the VPS before starting Docker."
    }
}

$AuthFile = Join-Path $ProjectRoot "secrets\tickettool-auth.json"
if (-not $SkipAuth) {
    if (Test-Path $AuthFile) {
        & scp @ScpArgs $AuthFile "${VpsHost}:${RemoteDir}/secrets/tickettool-auth.json"
        if ($LASTEXITCODE -ne 0) { throw "Failed uploading secrets/tickettool-auth.json" }
    } else {
        Write-Warning "Local secrets/tickettool-auth.json not found — run scripts/push-auth.ps1 later."
    }
}

Write-Host "[4/5] Uploading data/, audits/, and reports/..." -ForegroundColor Cyan
foreach ($Name in @("auditor.db", "audit-index.json", "elvebredd-cache.json")) {
    $LocalPath = Join-Path $ProjectRoot "data\$Name"
    if (Test-Path $LocalPath) {
        & scp @ScpArgs $LocalPath "${VpsHost}:${RemoteDir}/data/$Name"
        if ($LASTEXITCODE -ne 0) { throw "Failed uploading data/$Name" }
    }
}

$AuditFiles = Get-ChildItem -Path (Join-Path $ProjectRoot "audits") -Filter "*.json" -File -ErrorAction SilentlyContinue
if ($AuditFiles) {
    & scp @ScpArgs ($AuditFiles | ForEach-Object { $_.FullName }) "${VpsHost}:${RemoteDir}/audits/"
    if ($LASTEXITCODE -ne 0) { throw "Failed uploading audits/*.json" }
    Write-Host "      Uploaded $($AuditFiles.Count) audit JSON file(s)." -ForegroundColor Green
}

$ReportFiles = Get-ChildItem -Path (Join-Path $ProjectRoot "reports") -Filter "*.md" -File -ErrorAction SilentlyContinue
if ($ReportFiles) {
    & scp @ScpArgs ($ReportFiles | ForEach-Object { $_.FullName }) "${VpsHost}:${RemoteDir}/reports/"
    if ($LASTEXITCODE -ne 0) { throw "Failed uploading reports/*.md" }
    Write-Host "      Uploaded $($ReportFiles.Count) batch report(s)." -ForegroundColor Green
}

Write-Host "[5/5] Locking down permissions on VPS..." -ForegroundColor Cyan
$PermCmd = "chmod 600 $RemoteDir/.env 2>/dev/null || true; chmod 600 $RemoteDir/secrets/tickettool-auth.json 2>/dev/null || true; if [ `"`$(id -u)`" -eq 0 ]; then chown -R 1000:1000 $RemoteDir/data $RemoteDir/audits $RemoteDir/reports $RemoteDir/secrets $RemoteDir/backups; fi"
& ssh @SshArgs $VpsHost $PermCmd
if ($LASTEXITCODE -ne 0) {
    throw "Failed setting remote permissions."
}

Write-Host ""
Write-Host "Initial VPS state migration complete!" -ForegroundColor Green
Write-Host "Next on the VPS: cd $RemoteDir && docker compose up -d --build" -ForegroundColor Green
