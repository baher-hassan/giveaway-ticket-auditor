<#
.SYNOPSIS
    Open a secure local SSH port-forward to the VPS Elvebredd Price Bridge.

.DESCRIPTION
    Forwards http://127.0.0.1:8765 on your Windows PC directly to 127.0.0.1:8765 on your
    Linux VPS over encrypted SSH (zero public firewall ports required). Keep this window open
    while using the Firefox `Elvebredd Price Bridge` extension against your VPS bot
    (optional fallback if you prefer SSH port-forwarding over Tailscale).

.EXAMPLE
    .\scripts\start-price-tunnel.ps1
.EXAMPLE
    .\scripts\start-price-tunnel.ps1 -VpsHost ubuntu@79.72.15.228 -KeyPath ~\.ssh\oracle_key
#>
[CmdletBinding()]
param(
    [string]$VpsHost = "ubuntu@79.72.15.228",

    [string]$KeyPath = "",

    [int]$SshPort = 22,

    [int]$LocalPort = 8765,

    [int]$RemotePort = 8765
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    throw "OpenSSH client (`ssh`) not found in PATH. Enable the Windows OpenSSH Client feature first."
}

$SshArgs = @(
    "-N",
    "-p", "$SshPort",
    "-L", "127.0.0.1:${LocalPort}:127.0.0.1:${RemotePort}",
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=3"
)

if ($KeyPath -and $KeyPath.Trim()) {
    $ResolvedKey = (Resolve-Path $KeyPath).Path
    $SshArgs += @("-i", $ResolvedKey)
}

Write-Host "Opening SSH tunnel: http://127.0.0.1:${LocalPort} -> ${VpsHost} (127.0.0.1:${RemotePort})" -ForegroundColor Cyan
Write-Host "Point the Firefox extension to: http://127.0.0.1:${LocalPort}" -ForegroundColor Green
Write-Host "Press Ctrl+C to close the tunnel." -ForegroundColor Yellow

& ssh @SshArgs $VpsHost
