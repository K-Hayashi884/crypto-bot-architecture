# Auto-Boot & 5-Minute Self-Healing Watchdog for Antigravity Remote Control Daemon (`home-pc`)
# Triggered at Windows Logon AND every 5 minutes by `CryptoBot_Antigravity_Remote_Watchdog`
# via `.venv\Scripts\pythonw.exe scripts\run_hidden.pyw` (zero console window).
#
# Behavior:
# 1. If `agy.EXE remote-control serve` is already running -> exit 0 immediately (zero overhead).
# 2. Otherwise try starting official `\AntigravityCliDaemon` scheduled task first.
# 3. If `\AntigravityCliDaemon` exits immediately (e.g. S4U logon-session credential issue),
#    attempt silent hidden launch in the active interactive user session.
# 4. If `agy.EXE` reports `not signed in`, log a rate-limited AUTH_REQUIRED notice and exit 0
#    cleanly so the watchdog auto-recovers within 5 minutes as soon as the user signs in.

param(
    [string]$InstanceName = "home-pc",
    [string]$Reason = "WATCHDOG",
    [int]$AuthWarnCooldownMinutes = 60
)

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$LogDir = Join-Path $RepoRoot "logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }
$WatchLog = Join-Path $LogDir "antigravity_remote_watchdog.log"
$AuthWarnStamp = Join-Path $LogDir "antigravity_remote_auth_warn.ts"
$ServeErrLog = Join-Path $LogDir "antigravity_remote_serve.err.log"

# Guard against overlapping Logon + 5-min trigger races via named Windows Mutex
$mutexCreated = $false
$mutex = New-Object System.Threading.Mutex($false, "Global\CryptoBot_Antigravity_Remote_Watchdog", [ref]$mutexCreated)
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

    function Get-AgyRemoteProcs {
        Get-CimInstance Win32_Process -Filter "Name='agy.EXE' OR Name='agy.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -match "remote-control\s+serve" }
    }

    function Resolve-AgyExe {
        $cand = Join-Path $env:LOCALAPPDATA "agy\bin\agy.EXE"
        if (Test-Path $cand) { return $cand }
        $cmd = Get-Command agy -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -and (Test-Path $cmd.Source)) { return $cmd.Source }
        return ""
    }

    function Should-LogAuthNotice([int]$CooldownMin) {
        if (-not (Test-Path $AuthWarnStamp)) { return $true }
        try {
            $raw = (Get-Content -Path $AuthWarnStamp -Raw -ErrorAction SilentlyContinue).Trim()
            if (-not $raw) { return $true }
            $lastDt = [DateTimeOffset]::Parse($raw)
            return ((Get-Date) - $lastDt.LocalDateTime).TotalMinutes -ge $CooldownMin
        } catch {
            return $true
        }
    }

    function Mark-AuthNoticeLogged {
        try {
            $nowIso = (Get-Date).ToString("o")
            [System.IO.File]::WriteAllText($AuthWarnStamp, $nowIso, [System.Text.UTF8Encoding]::new($false))
        } catch {}
    }

    function Clear-AuthNoticeStamp {
        if (Test-Path $AuthWarnStamp) {
            try { Remove-Item -Path $AuthWarnStamp -Force -ErrorAction SilentlyContinue } catch {}
        }
    }

    # 1) Fast path: already running -> do nothing silently
    $running = @(Get-AgyRemoteProcs)
    if ($running.Count -gt 0) {
        Clear-AuthNoticeStamp
        exit 0
    }

    $agyExe = Resolve-AgyExe
    if (-not $agyExe) {
        Write-WatchLog "ERROR ($Reason): agy.EXE not found under LOCALAPPDATA\agy\bin or PATH."
        exit 1
    }

    # 2) Attempt official scheduled task first (`\AntigravityCliDaemon`)
    $officialTask = Get-ScheduledTask -TaskName "AntigravityCliDaemon" -ErrorAction SilentlyContinue
    if ($officialTask) {
        try {
            Start-ScheduledTask -TaskName "AntigravityCliDaemon" -ErrorAction SilentlyContinue
            for ($i = 0; $i -lt 8; $i++) {
                Start-Sleep -Milliseconds 500
                $running = @(Get-AgyRemoteProcs)
                if ($running.Count -gt 0) { break }
            }
            if ($running.Count -gt 0) {
                Clear-AuthNoticeStamp
                $pids = ($running | ForEach-Object { $_.ProcessId }) -join ","
                Write-WatchLog "RECOVERED ($Reason): AntigravityCliDaemon ($InstanceName) started via official task (PID=$pids)."
                exit 0
            }
        } catch {}
    }

    # 3) Fallback: launch silently in the active interactive user session
    if (Test-Path $ServeErrLog) {
        try { Remove-Item -Path $ServeErrLog -Force -ErrorAction SilentlyContinue } catch {}
    }

    $proc = Start-Process -FilePath $agyExe `
        -ArgumentList "remote-control", "serve" `
        -WorkingDirectory $RepoRoot `
        -WindowStyle Hidden `
        -RedirectStandardError $ServeErrLog `
        -PassThru

    $exitedEarly = $false
    try {
        $exitedEarly = $proc.WaitForExit(4000)
    } catch {
        $exitedEarly = $false
    }

    if (-not $exitedEarly) {
        $running = @(Get-AgyRemoteProcs)
        if ($running.Count -gt 0) {
            Clear-AuthNoticeStamp
            $pids = ($running | ForEach-Object { $_.ProcessId }) -join ","
            Write-WatchLog "RECOVERED ($Reason): agy remote-control serve ($InstanceName) running silently in user session (PID=$pids)."
            exit 0
        }
    }

    # 4) Exited early -> inspect safe error summary (never log tokens/secrets)
    $errLine = ""
    if (Test-Path $ServeErrLog) {
        try {
            $rawErr = Get-Content -Path $ServeErrLog -ErrorAction SilentlyContinue |
                Where-Object { $_ -and ($_ -notmatch "token|bearer|secret|password|cookie|authorization") } |
                Select-Object -First 1
            if ($rawErr) {
                $errLine = $rawErr.Trim()
                if ($errLine.Length -gt 180) { $errLine = $errLine.Substring(0, 180) }
            }
        } catch {}
        try { Remove-Item -Path $ServeErrLog -Force -ErrorAction SilentlyContinue } catch {}
    }

    if ($errLine -match "not signed in") {
        if (Should-LogAuthNotice -CooldownMin $AuthWarnCooldownMinutes) {
            Write-WatchLog "AUTH_REQUIRED ($Reason): agy.EXE is not signed in ($errLine). Sign in once via 'agy' in terminal; watchdog will auto-recover within 5 minutes."
            Mark-AuthNoticeLogged
        }
        exit 0
    }

    $exitCode = if ($exitedEarly) { $proc.ExitCode } else { -1 }
    Write-WatchLog "ERROR ($Reason): agy remote-control serve exited early (code=$exitCode, detail='$errLine')."
    exit 1
} finally {
    if ($hasLock) { try { $mutex.ReleaseMutex() } catch {} }
    try { $mutex.Dispose() } catch {}
}
