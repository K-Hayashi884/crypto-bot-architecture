# Auto-Boot & 5-Minute Self-Healing Watchdog for HTTPS Dashboard Server + Cloudflare Quick Tunnel
# Triggered at Windows Logon (PC reboot) AND every 5 minutes by `CryptoBot_Dashboard_Tunnel_Watchdog`.
# 1. Ensures authenticated HTTPS Dashboard Server (`127.0.0.1:8787`) is running silently (`pythonw.exe`).
# 2. Ensures Cloudflare Quick Tunnel (`cloudflared.exe`) is running silently and extracts its fresh URL.
# 3. Whenever the public `https://*.trycloudflare.com` URL changes (e.g. after PC reboot), sends:
#      - Smartphone push via ntfy.sh (clickable 1-tap open!)
#      - Windows Desktop native notification (Action Center Toast / Tray Balloon)

param(
    [int]$Port = 8787,
    [string]$Reason = "WATCHDOG"
)

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot
$env:PYTHONPATH = "src"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$PyW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
$PyExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$LogDir = Join-Path $RepoRoot "logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }
$WatchLog = Join-Path $LogDir "dashboard_boot_watchdog.log"
$UrlFile = Join-Path $LogDir "remote_tunnel_url.txt"
$CfLog = Join-Path $LogDir "cloudflared_tunnel.log"

# Guard against overlapping Logon + 5-min trigger races via named Windows Mutex
$mutexCreated = $false
$mutex = New-Object System.Threading.Mutex($false, "Global\CryptoBot_Dashboard_Tunnel_Watchdog", [ref]$mutexCreated)
$hasLock = $false
try {
    $hasLock = $mutex.WaitOne(3000)
} catch [System.Threading.AbandonedMutexException] {
    $hasLock = $true
}
if (-not $hasLock) {
    exit 0
}
try {

function Write-WatchLog([string]$Msg) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss zzz"
    "[$ts] $Msg" | Out-File -FilePath $WatchLog -Append -Encoding utf8
}

function Test-PortListening([int]$P) {
    try {
        $conn = Get-NetTCPConnection -LocalPort $P -State Listen -ErrorAction SilentlyContinue
        if ($conn) { return $true }
    } catch {}
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $ar = $client.BeginConnect("127.0.0.1", $P, $null, $null)
        $ok = $ar.AsyncWaitHandle.WaitOne(500, $false)
        if ($ok) { $client.EndConnect($ar); $client.Close(); return $true }
        $client.Close()
    } catch {}
    return $false
}

# 1) Ensure HTTPS Dashboard Server is listening on port $Port
$restartedServer = $false
if (-not (Test-PortListening -P $Port)) {
    Write-WatchLog "Port $Port not listening -> starting HTTPS Dashboard Server silently..."
    Start-Process -FilePath $PyW `
        -ArgumentList "-m", "crypto_bot.reporting.dashboard_server", "--host", "127.0.0.1", "--port", "$Port", "--https" `
        -WorkingDirectory $RepoRoot `
        -WindowStyle Hidden
    $restartedServer = $true
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-PortListening -P $Port) { break }
    }
    if (Test-PortListening -P $Port) {
        Write-WatchLog "HTTPS Dashboard Server is now listening on port $Port."
    } else {
        Write-WatchLog "ERROR: HTTPS Dashboard Server did not bind port $Port within 15s."
        exit 1
    }
}

# 2) Ensure Cloudflare Tunnel (Named Tunnel if configured, else Quick Tunnel) is running
$NamedYml = Join-Path $env:USERPROFILE ".cloudflared\cryptobot-dash.yml"
$useNamed = Test-Path $NamedYml
$fixedUrl = ""
if ($useNamed) {
    $ymlTxt = Get-Content -Path $NamedYml -Raw -ErrorAction SilentlyContinue
    if ($ymlTxt -match "hostname:\s*([a-zA-Z0-9\-\.]+\.[a-zA-Z]{2,})") {
        $fixedUrl = "https://" + $Matches[1].Trim()
    }
}

$cfProcs = Get-CimInstance Win32_Process -Filter "Name='cloudflared.exe'" -ErrorAction SilentlyContinue
if ($useNamed) {
    # Stop any stale Quick Tunnel targeting this port so only the permanent Named Tunnel runs
    $cfProcs | Where-Object { $_.CommandLine -match "127\.0\.0\.1:$Port" -and $_.CommandLine -notmatch "cryptobot-dash" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    $cfProc = $cfProcs | Where-Object { $_.CommandLine -match "cryptobot-dash" }
} else {
    $cfProc = $cfProcs | Where-Object { $_.CommandLine -match "127\.0\.0\.1:$Port" }
}

$restartedTunnel = $false
if (-not $cfProc) {
    $cf = (Get-Command cloudflared -ErrorAction SilentlyContinue).Source
    if (-not $cf) {
        foreach ($cand in @("C:\Program Files (x86)\cloudflared\cloudflared.exe", "C:\Program Files\cloudflared\cloudflared.exe")) {
            if (Test-Path $cand) { $cf = $cand; break }
        }
    }
    if (-not $cf) {
        Write-WatchLog "ERROR: cloudflared.exe not found."
        exit 1
    }

    $cfLiveLog = Join-Path $LogDir "cloudflared_auto.log"
    if (Test-Path $cfLiveLog) {
        try { Remove-Item -Path $cfLiveLog -Force -ErrorAction SilentlyContinue } catch {}
    }

    if ($useNamed) {
        Write-WatchLog "cloudflared Named Tunnel not running -> starting cryptobot-dash ($fixedUrl) via $NamedYml ..."
        Start-Process -FilePath $cf `
            -ArgumentList "tunnel", "--config", $NamedYml, "--protocol", "http2", "--no-autoupdate", "--logfile", $cfLiveLog, "run" `
            -WorkingDirectory $RepoRoot `
            -WindowStyle Hidden
        $restartedTunnel = $true
        Start-Sleep -Seconds 3
        if ($fixedUrl) {
            [System.IO.File]::WriteAllText($UrlFile, $fixedUrl, [System.Text.UTF8Encoding]::new($false))
            Write-WatchLog "Named Tunnel active: $fixedUrl"
        }
    } else {
        Write-WatchLog "cloudflared not running -> starting Quick Tunnel -> https://127.0.0.1:$Port ..."
        Start-Process -FilePath $cf `
            -ArgumentList "tunnel", "--protocol", "http2", "--url", "https://127.0.0.1:$Port", "--no-tls-verify", "--no-autoupdate", "--logfile", $cfLiveLog `
            -WorkingDirectory $RepoRoot `
            -WindowStyle Hidden
        $restartedTunnel = $true

        $newUrl = ""
        for ($i = 0; $i -lt 50; $i++) {
            Start-Sleep -Milliseconds 500
            if (Test-Path $cfLiveLog) {
                $txt = Get-Content -Path $cfLiveLog -Raw -ErrorAction SilentlyContinue
                if ($txt -match "(https://[a-zA-Z0-9\-]+\.trycloudflare\.com)") {
                    $newUrl = $Matches[1]
                    break
                }
            }
        }
        if ($newUrl) {
            [System.IO.File]::WriteAllText($UrlFile, $newUrl, [System.Text.UTF8Encoding]::new($false))
            Write-WatchLog "Acquired new Quick Tunnel URL: $newUrl"
        } else {
            Write-WatchLog "WARNING: Timed out waiting for Quick Tunnel URL in $cfLiveLog"
            exit 0
        }
    }
} elseif ($useNamed -and $fixedUrl) {
    $curSaved = if (Test-Path $UrlFile) { (Get-Content -Path $UrlFile -Raw -ErrorAction SilentlyContinue).Trim() } else { "" }
    if ($curSaved -ne $fixedUrl) {
        [System.IO.File]::WriteAllText($UrlFile, $fixedUrl, [System.Text.UTF8Encoding]::new($false))
    }
}

# 3) Notify Smartphone + Windows Desktop ONLY when URL changed (skip spawning python.exe on routine 5-min ticks!)
if (Test-Path $UrlFile) {
    $curUrl = (Get-Content -Path $UrlFile -Raw -ErrorAction SilentlyContinue).Trim()
    $lastNotifFile = Join-Path $LogDir "last_notified_tunnel_url.txt"
    $lastNotifUrl = if (Test-Path $lastNotifFile) { (Get-Content -Path $lastNotifFile -Raw -ErrorAction SilentlyContinue).Trim() } else { "" }
    if ($curUrl -and ($curUrl -ne $lastNotifUrl)) {
        $effReason = if ($restartedServer -or $restartedTunnel) { "PC_BOOT_OR_RESTART" } else { $Reason }
        $out = & $PyExe -m crypto_bot.reporting.tunnel_notifier --url $curUrl --reason $effReason 2>&1 | Out-String
        if ($out -match '"notified": true') {
            Write-WatchLog "Notification dispatched ($effReason): $curUrl"
        }
    }
}
} finally {
    if ($hasLock) { try { $mutex.ReleaseMutex() } catch {} }
    try { $mutex.Dispose() } catch {}
}
exit 0
