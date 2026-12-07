<#
.SYNOPSIS
  Register or remove the silent Windows Task Scheduler jobs for Colab G4 + GLM-5.3-Flash:
  1) `CryptoBot_Colab_GLM_Autopilot` (twice daily at 03:30 / 15:30 JST, 90 min limit)
  2) `CryptoBot_Colab_GLM_Continuous` (on-demand continuous runner with unlimited Windows task time, bounded internally by CU reserve floor)
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\install_colab_glm_scheduler.ps1
  powershell -ExecutionPolicy Bypass -File .\scripts\install_colab_glm_scheduler.ps1 -Uninstall
#>
param(
    [switch]$Uninstall,
    [string]$TaskName = "CryptoBot_Colab_GLM_Autopilot",
    [string]$ContinuousTaskName = "CryptoBot_Colab_GLM_Continuous"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Runner = Join-Path $RepoRoot "scripts\run_colab_glm_cycle.ps1"
$ContinuousRunner = Join-Path $RepoRoot "scripts\run_colab_glm_continuous.ps1"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $ContinuousTaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "[OK] Unregistered scheduled tasks: $TaskName, $ContinuousTaskName"
    exit 0
}

if (-not (Test-Path $Runner)) {
    throw "Runner script not found: $Runner"
}
if (-not (Test-Path $ContinuousRunner)) {
    throw "Continuous runner script not found: $ContinuousRunner"
}

$PyW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
$HiddenWrapper = Join-Path $RepoRoot "scripts\run_hidden.pyw"

# 1) Twice-daily scheduled burst task
$Action = New-ScheduledTaskAction `
    -Execute $PyW `
    -Argument "`"$HiddenWrapper`" `"$Runner`"" `
    -WorkingDirectory $RepoRoot

$TriggerTimes = @("03:30", "15:30")
$Triggers = foreach ($t in $TriggerTimes) {
    New-ScheduledTaskTrigger -Daily -At $t
}

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -Hidden `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 90) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Triggers `
    -Settings $Settings `
    -Description "Colab G4 + GLM-5.3-Flash autonomous burst research & self-improvement (dual-gate protected)" `
    -Force | Out-Null

# 2) On-demand continuous runner (bounded internally by monthly_cu_cap & min_remaining_cu_reserve)
$ContAction = New-ScheduledTaskAction `
    -Execute $PyW `
    -Argument "`"$HiddenWrapper`" `"$ContinuousRunner`"" `
    -WorkingDirectory $RepoRoot

$ContSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -Hidden `
    -ExecutionTimeLimit (New-TimeSpan -Days 0) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $ContinuousTaskName `
    -Action $ContAction `
    -Settings $ContSettings `
    -Description "Colab G4 + GLM-5.3-Flash continuous autonomous research & self-improvement until CU reserve floor" `
    -Force | Out-Null

Write-Host "[OK] Registered silent scheduled tasks: $TaskName, $ContinuousTaskName"
Write-Host "     Autopilot Schedule (JST): $($TriggerTimes -join ', ')"
Write-Host "     Settings.Hidden: True (zero-popup pythonw.exe)"
Get-ScheduledTask -TaskName $TaskName, $ContinuousTaskName | Select-Object TaskName, State | Format-Table -AutoSize
