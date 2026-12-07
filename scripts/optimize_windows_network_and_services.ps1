# Windows Network & Background Service Optimizer for Crypto-Bot / Antigravity Stability
# Must be run in an Administrator PowerShell window.
# Supports `-Revert` to restore Windows defaults cleanly.
#
# What this script configures (default mode):
#   1. Expand TCP/UDP dynamic (ephemeral) port range (IPv4 & IPv6): 10000..65535 (55,536 ports, ~3.4x default)
#   2. Shorten TCP TIME_WAIT release delay (`TcpTimedWaitDelay`): 30s (default 120s)
#   3. Set Ethernet DNS to Cloudflare (1.1.1.1) + Google (8.8.8.8) (avoids slow router DNS)
#   4. Disable Realtek Ethernet Energy-Efficient Ethernet (EEE) & Power Saving Mode
#   5. Set unused heavy background services to Manual startup and stop them (opt-out via flags):
#      - ProtonVPN Service (when VPN is not in active use)
#      - postgresql-x64-18 (when local Postgres is not in use)
#      - WSLService (when WSL is unused)
#      - Razer Chroma SDK / Game Manager services (keeps Razer Synapse usable on demand)

param(
    [switch]$Revert,
    [string]$InterfaceAlias = "",
    [switch]$KeepPostgres,
    [switch]$KeepWSL,
    [switch]$KeepProtonService,
    [switch]$KeepRazerServices
)

$ErrorActionPreference = "Stop"

function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $pr = New-Object Security.Principal.WindowsPrincipal($id)
    return $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-IsAdmin)) {
    Write-Host "[ERROR] Administrator privileges are required." -ForegroundColor Red
    Write-Host "Right-click PowerShell -> 'Run as administrator', then run:" -ForegroundColor Yellow
    Write-Host "  powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`"" -ForegroundColor Cyan
    exit 1
}

function Resolve-PrimaryEthernetAlias {
    param([string]$Requested)
    if ($Requested) {
        $exact = Get-NetAdapter -Name $Requested -ErrorAction SilentlyContinue
        if ($exact) { return $exact.Name }
    }
    $up = Get-NetAdapter -ErrorAction SilentlyContinue |
        Where-Object { $_.Status -eq "Up" -and $_.InterfaceDescription -notmatch "Bluetooth|Loopback|Virtual|Hyper-V|WSL|Proton|WireGuard|TAP|TUN" } |
        Select-Object -First 1
    if ($up) { return $up.Name }
    return ""
}

$nicName = Resolve-PrimaryEthernetAlias -Requested $InterfaceAlias
$tcpParamKey = "HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters"

$targetServices = @()
if (-not $KeepProtonService) {
    $targetServices += @{ Name = "ProtonVPN Service"; DefaultStart = "Manual" }
}
if (-not $KeepPostgres) {
    $targetServices += @{ Name = "postgresql-x64-18"; DefaultStart = "Automatic" }
}
if (-not $KeepWSL) {
    $targetServices += @{ Name = "WSLService"; DefaultStart = "Automatic" }
}
if (-not $KeepRazerServices) {
    $targetServices += @(
        @{ Name = "Razer Chroma SDK Diagnostic Service"; DefaultStart = "Automatic" },
        @{ Name = "Razer Chroma SDK Server"; DefaultStart = "Automatic" },
        @{ Name = "Razer Chroma SDK Service"; DefaultStart = "Automatic" },
        @{ Name = "Razer Chroma Stream Server"; DefaultStart = "AutomaticDelayedStart" },
        @{ Name = "Razer Game Manager Service 3"; DefaultStart = "Automatic" }
    )
}

function Invoke-NetshDynamicPort {
    param(
        [string]$Family,
        [string]$Protocol,
        [int]$StartPort,
        [int]$NumPorts
    )
    $out = & netsh int $Family set dynamicport $Protocol "start=$StartPort" "num=$NumPorts" 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "netsh failed ($Family/$Protocol exit=$LASTEXITCODE): $($out -join ' ')"
    }
}

if ($Revert) {
    Write-Host "=== Reverting Windows Network & Service Settings to Defaults ===" -ForegroundColor Yellow

    Invoke-NetshDynamicPort -Family "ipv4" -Protocol "tcp" -StartPort 49152 -NumPorts 16384
    Invoke-NetshDynamicPort -Family "ipv4" -Protocol "udp" -StartPort 49152 -NumPorts 16384
    Invoke-NetshDynamicPort -Family "ipv6" -Protocol "tcp" -StartPort 49152 -NumPorts 16384
    Invoke-NetshDynamicPort -Family "ipv6" -Protocol "udp" -StartPort 49152 -NumPorts 16384
    Write-Host "[OK] Dynamic port range restored to 49152..65535 (16,384 ports)."

    if (Get-ItemProperty -Path $tcpParamKey -Name "TcpTimedWaitDelay" -ErrorAction SilentlyContinue) {
        Remove-ItemProperty -Path $tcpParamKey -Name "TcpTimedWaitDelay" -ErrorAction Stop
    }
    Write-Host "[OK] TcpTimedWaitDelay removed (Windows default 120s restored; takes full effect after reboot)."

    if ($nicName) {
        try {
            Set-DnsClientServerAddress -InterfaceAlias $nicName -ResetServerAddresses -ErrorAction Stop
            Write-Host "[OK] DNS on '$nicName' restored to DHCP automatic."
        } catch {
            Write-Host "[WARN] Failed to reset DNS on '$nicName': $_" -ForegroundColor Yellow
        }
        $advProps = Get-NetAdapterAdvancedProperty -Name $nicName -ErrorAction SilentlyContinue |
            Where-Object { $_.DisplayName -match "Energy-Efficient|省電力型イーサネット|Power Saving Mode" }
        foreach ($prop in $advProps) {
            try {
                $enableVal = ($prop.ValidDisplayValues | Where-Object { $_ -match "^(Enabled|有効)$" } | Select-Object -First 1)
                if ($enableVal) {
                    Set-NetAdapterAdvancedProperty -Name $nicName -DisplayName $prop.DisplayName -DisplayValue $enableVal -NoRestart -ErrorAction Stop
                    Write-Host "[OK] Restored NIC '$($prop.DisplayName)' -> $enableVal"
                }
            } catch {
                Write-Host "[WARN] Failed to restore NIC '$($prop.DisplayName)': $_" -ForegroundColor Yellow
            }
        }
    }

    foreach ($svcSpec in $targetServices) {
        $svc = Get-Service -Name $svcSpec.Name -ErrorAction SilentlyContinue
        if ($svc) {
            try {
                if ($svcSpec.DefaultStart -eq "AutomaticDelayedStart") {
                    $scOut = & sc.exe config "$($svcSpec.Name)" start= delayed-auto 2>&1
                    if ($LASTEXITCODE -ne 0) {
                        throw "sc.exe failed (exit=$LASTEXITCODE): $($scOut -join ' ')"
                    }
                } else {
                    Set-Service -Name $svcSpec.Name -StartupType $svcSpec.DefaultStart -ErrorAction Stop
                }
                Write-Host "[OK] Service '$($svcSpec.Name)' StartupType -> $($svcSpec.DefaultStart)"
            } catch {
                Write-Host "[WARN] Failed to restore service '$($svcSpec.Name)': $_" -ForegroundColor Yellow
            }
        }
    }

    Write-Host "=== Revert Complete ===" -ForegroundColor Green
    exit 0
}

Write-Host "=== Applying Windows Network & Service Optimizations ===" -ForegroundColor Cyan

# 1) Expand ephemeral port range (TCP & UDP, IPv4 & IPv6) to 10000..65535 (55,536 ports)
Invoke-NetshDynamicPort -Family "ipv4" -Protocol "tcp" -StartPort 10000 -NumPorts 55536
Invoke-NetshDynamicPort -Family "ipv4" -Protocol "udp" -StartPort 10000 -NumPorts 55536
Invoke-NetshDynamicPort -Family "ipv6" -Protocol "tcp" -StartPort 10000 -NumPorts 55536
Invoke-NetshDynamicPort -Family "ipv6" -Protocol "udp" -StartPort 10000 -NumPorts 55536
Write-Host "[OK] Dynamic port range expanded to 10000..65535 (55,536 ports) for TCP/UDP IPv4/IPv6."

# 2) Shorten TcpTimedWaitDelay to 30 seconds (takes full effect after next reboot)
if (-not (Test-Path $tcpParamKey)) {
    New-Item -Path $tcpParamKey -Force | Out-Null
}
New-ItemProperty -Path $tcpParamKey -Name "TcpTimedWaitDelay" -Value 30 -PropertyType DWord -Force -ErrorAction Stop | Out-Null
Write-Host "[OK] TcpTimedWaitDelay set to 30s (effective fully after next reboot)."

# 3) Fast reliable DNS (Cloudflare 1.1.1.1 + Google 8.8.8.8) & disable NIC power saving (EEE)
if ($nicName) {
    try {
        Set-DnsClientServerAddress -InterfaceAlias $nicName -ServerAddresses @("1.1.1.1", "8.8.8.8") -ErrorAction Stop
        Clear-DnsClientCache -ErrorAction SilentlyContinue
        Write-Host "[OK] DNS on '$nicName' set to 1.1.1.1, 8.8.8.8 and DNS cache flushed."
    } catch {
        Write-Host "[WARN] Failed to update DNS on '$nicName': $_" -ForegroundColor Yellow
    }

    $advProps = Get-NetAdapterAdvancedProperty -Name $nicName -ErrorAction SilentlyContinue |
        Where-Object { $_.DisplayName -match "Energy-Efficient|省電力型イーサネット|Power Saving Mode" }
    foreach ($prop in $advProps) {
        try {
            $disableVal = ($prop.ValidDisplayValues | Where-Object { $_ -match "^(Disabled|無効)$" } | Select-Object -First 1)
            if ($disableVal) {
                Set-NetAdapterAdvancedProperty -Name $nicName -DisplayName $prop.DisplayName -DisplayValue $disableVal -NoRestart -ErrorAction Stop
                Write-Host "[OK] Disabled NIC '$($prop.DisplayName)' -> $disableVal (no immediate link drop; applies on next adapter/PC restart)"
            }
        } catch {
            Write-Host "[WARN] Could not change '$($prop.DisplayName)': $_" -ForegroundColor Yellow
        }
    }
} else {
    Write-Host "[WARN] Primary Ethernet adapter not detected; skipped DNS & NIC power-saving changes." -ForegroundColor Yellow
}

# 4) Set unused heavy services to Manual and stop them safely
foreach ($svcSpec in $targetServices) {
    $svc = Get-Service -Name $svcSpec.Name -ErrorAction SilentlyContinue
    if ($svc) {
        try {
            if ($svc.Status -eq "Running") {
                Stop-Service -Name $svcSpec.Name -Force -ErrorAction Stop
            }
            Set-Service -Name $svcSpec.Name -StartupType Manual -ErrorAction Stop
            Write-Host "[OK] Service '$($svcSpec.Name)' stopped & set to Manual."
        } catch {
            Write-Host "[WARN] Service '$($svcSpec.Name)' skipped: $_" -ForegroundColor Yellow
        }
    }
}

Write-Host ""
Write-Host "=== Verification Summary ===" -ForegroundColor Cyan
netsh int ipv4 show dynamicport tcp
if ($nicName) {
    Get-DnsClientServerAddress -InterfaceAlias $nicName -AddressFamily IPv4 | Format-Table InterfaceAlias, ServerAddresses -AutoSize
}
Write-Host "[DONE] Optimization applied. Run with '-Revert' anytime to restore Windows defaults." -ForegroundColor Green
exit 0
