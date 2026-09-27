# register-qihoo360-weekly.ps1 - idempotent Task Scheduler registration for
# qihoo360-weekly.ps1 (Sundays 03:30, catch-up run when the slot was missed).
#
# Same wiring philosophy as register-watchdog.ps1: current user,
# interactive-only (no password prompts, no SYSTEM elevation). 03:30 sits
# outside the 01:00-02:09 window of the 2026-09-08 baoku incident.
#
# Unregister: Unregister-ScheduledTask -TaskName RadarQihoo360Weekly -Confirm:$false
$ErrorActionPreference = "Stop"
$taskName = "RadarQihoo360Weekly"
$scriptPath = Join-Path $PSScriptRoot "qihoo360-weekly.ps1"

if (-not (Test-Path $scriptPath)) {
    throw "weekly script missing: $scriptPath"
}

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At "03:30"
# 6h ceiling: the 09-26 manual chain (capture + compare over 1,015 new
# candidates + 30k-row import) finished well inside it; Task Scheduler kills
# the whole job at the limit, and the lock file makes an overrun visible.
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 6) -MultipleInstances IgnoreNew

$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    Set-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings | Out-Null
    Write-Output "task '$taskName' updated"
}
else {
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings | Out-Null
    Write-Output "task '$taskName' registered"
}
Get-ScheduledTask -TaskName $taskName | Format-List TaskName, State
