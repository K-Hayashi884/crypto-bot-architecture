# Remote HTTPS Tunnel for Mobile Smartphone Access from Anywhere (Cloudflare Quick Tunnel)
# Exposes local authenticated dashboard (`http://127.0.0.1:8787`) over HTTPS with ZERO port forwarding!
# Writes the active HTTPS URL to `logs/remote_tunnel_url.txt`.

param(
    [int]$Port = 8787
)

$RepoRoot = Split-Path -Parent $PSScriptRoot
$LogDir = Join-Path $RepoRoot "logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }
$UrlFile = Join-Path $LogDir "remote_tunnel_url.txt"
$LogFile = Join-Path $LogDir "cloudflared_tunnel.log"

$cf = (Get-Command cloudflared -ErrorAction SilentlyContinue).Source
if (-not $cf) {
    $candidates = @(
        "C:\Program Files (x86)\cloudflared\cloudflared.exe",
        "C:\Program Files\cloudflared\cloudflared.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { $cf = $c; break }
    }
}
if (-not $cf) {
    Write-Error "cloudflared.exe not found. Run: winget install --id Cloudflare.cloudflared"
    exit 1
}

Write-Host "[INFO] Starting Cloudflare HTTPS Quick Tunnel -> https://127.0.0.1:$Port (end-to-end TLS) using $cf"
$ErrorActionPreference = "Continue"
& $cf tunnel --protocol http2 --url "https://127.0.0.1:$Port" --no-tls-verify --no-autoupdate 2>&1 | ForEach-Object {
    $line = $_.ToString()
    $line | Out-File -FilePath $LogFile -Append -Encoding utf8
    if ($line -match "(https://[a-zA-Z0-9\-]+\.trycloudflare\.com)") {
        $url = $Matches[1]
        [System.IO.File]::WriteAllText($UrlFile, $url, [System.Text.UTF8Encoding]::new($false))
        Write-Host "[REMOTE_URL] $url"
    }
}
