<#
.SYNOPSIS
  Register or remove a Windows Task Scheduler job running `obsidian-owl-v2` on Hyperliquid Testnet
  2 minutes after every 4H UTC candle close (JST 01:02, 05:02, 09:02, 13:02, 17:02, 21:02).
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\install_task_scheduler.ps1
  powershell -ExecutionPolicy Bypass -File .\scripts\install_task_scheduler.ps1 -Uninstall
#>
param(
    [switch]$Uninstall,
    [string]$TaskName = "CryptoBot_HL_Testnet_4H"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Runner = Join-Path $RepoRoot "scripts\run_hl_testnet_4h.ps1"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "[OK] Unregistered scheduled task: $TaskName"
    exit 0
}

if (-not (Test-Path $Runner)) {
    throw "Runner script not found: $Runner"
}

$PyW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
$HiddenWrapper = Join-Path $RepoRoot "scripts\run_hidden.pyw"
$Action = New-ScheduledTaskAction `
    -Execute $PyW `
    -Argument "`"$HiddenWrapper`" `"$Runner`"" `
    -WorkingDirectory $RepoRoot

# 6 daily triggers aligned to 4H UTC candle closes + 2 min buffer (JST = UTC+9)
$TriggerTimes = @("01:02", "05:02", "09:02", "13:02", "17:02", "21:02")
$Triggers = foreach ($t in $TriggerTimes) {
    New-ScheduledTaskTrigger -Daily -At $t
}

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Triggers `
    -Settings $Settings `
    -Description "obsidian-owl-v2 Hyperliquid Testnet 4H automated cycle (Testnet ONLY)" `
    -Force | Out-Null

Write-Host "[OK] Registered Windows Task Scheduler job: $TaskName"
Write-Host "     Schedule (JST): $($TriggerTimes -join ', ')"
Write-Host "     Logs folder   : $(Join-Path $RepoRoot 'logs')"
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State | Format-Table -AutoSize
