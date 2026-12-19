<#
.SYNOPSIS
    Refresh Ticket Tool cookies locally and upload them atomically to a Linux VPS via SSH/SCP.

.DESCRIPTION
    Runs `bot.auth_login` on your local Windows PC (unless -SkipLogin is passed), validates
    that `secrets/tickettool-auth.json` contains active `tickettool.xyz` cookies, and uploads
    the file securely over SCP (keeping session cookies completely off Discord CDN).
    The running Docker bot detects the updated file within 30 seconds and automatically
    resumes any `auth_blocked` jobs.

.EXAMPLE
    .\scripts\push-auth.ps1 -VpsHost ubuntu@203.0.113.10
.EXAMPLE
    .\scripts\push-auth.ps1 -VpsHost ubuntu@203.0.113.10 -KeyPath ~\.ssh\oracle_key -SkipLogin
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$VpsHost,

    [string]$RemoteDir = "~/giveaway-ticket-auditor",

    [string]$KeyPath = "",

    [int]$Port = 22,

    [switch]$SkipLogin
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$AuthFile = Join-Path $ProjectRoot "secrets\tickettool-auth.json"
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "py" }

if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    throw "OpenSSH client (`ssh`) not found in PATH. Enable the Windows OpenSSH Client feature first."
}
if (-not (Get-Command scp -ErrorAction SilentlyContinue)) {
    throw "OpenSSH client (`scp`) not found in PATH. Enable the Windows OpenSSH Client feature first."
}

$SshArgs = @("-p", "$Port")
$ScpArgs = @("-P", "$Port")
if ($KeyPath -and $KeyPath.Trim()) {
    $ResolvedKey = (Resolve-Path $KeyPath).Path
    $SshArgs += @("-i", $ResolvedKey)
    $ScpArgs += @("-i", $ResolvedKey)
}

Push-Location $ProjectRoot
try {
    if (-not $SkipLogin) {
        Write-Host "[1/3] Launching local Ticket Tool login helper..." -ForegroundColor Cyan
        & $PythonExe -m bot.auth_login
        if ($LASTEXITCODE -ne 0) {
            throw "bot.auth_login exited with code $LASTEXITCODE."
        }
    } else {
        Write-Host "[1/3] Skipping interactive login (-SkipLogin)." -ForegroundColor Yellow
    }

    if (-not (Test-Path $AuthFile)) {
        throw "Auth state file not found at $AuthFile"
    }

    Write-Host "[2/3] Validating local secrets/tickettool-auth.json..." -ForegroundColor Cyan
    $CheckCode = "import json, pathlib, sys; from bot.auth_login import inspect_auth_state; info = inspect_auth_state(pathlib.Path(sys.argv[1])); print(json.dumps(info)); sys.exit(0 if info.get('exists') and info.get('tickettool_cookies', 0) > 0 and not info.get('is_expired') else 1)"
    $CheckJson = & $PythonExe -c $CheckCode $AuthFile
    if ($LASTEXITCODE -ne 0) {
        throw "Auth file validation failed ($CheckJson). Make sure you completed Discord OAuth login on tickettool.xyz."
    }
    $Info = $CheckJson | ConvertFrom-Json
    Write-Host "      Verified $($Info.tickettool_cookies) tickettool.xyz cookie(s) (earliest expiry: $($Info.earliest_expiry_at))." -ForegroundColor Green

    Write-Host "[3/3] Uploading cookies atomically to ${VpsHost}:${RemoteDir}/secrets/tickettool-auth.json..." -ForegroundColor Cyan
    $RemoteSecretsDir = "$RemoteDir/secrets"
    $RemoteTmpFile = "$RemoteSecretsDir/.tickettool-auth.json.tmp"
    $RemoteFinalFile = "$RemoteSecretsDir/tickettool-auth.json"

    & ssh @SshArgs $VpsHost "mkdir -p $RemoteSecretsDir"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create remote directory $RemoteSecretsDir."
    }

    & scp @ScpArgs $AuthFile "${VpsHost}:${RemoteTmpFile}"
    if ($LASTEXITCODE -ne 0) {
        throw "SCP upload failed."
    }

    $FinalizeCmd = "chmod 600 $RemoteTmpFile && (if [ `"`$(id -u)`" -eq 0 ]; then chown 1000:1000 $RemoteTmpFile; fi) && mv -f $RemoteTmpFile $RemoteFinalFile"
    & ssh @SshArgs $VpsHost $FinalizeCmd
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to finalize remote auth file permissions/rename."
    }

    Write-Host ""
    Write-Host "Done! Ticket Tool cookies uploaded securely." -ForegroundColor Green
    Write-Host "The VPS bot will auto-detect the new file within ~30s and resume any paused jobs (no container restart needed)." -ForegroundColor Green
} finally {
    Pop-Location
}
