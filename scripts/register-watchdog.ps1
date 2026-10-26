# register-watchdog.ps1 - idempotent Task Scheduler registration for
# watchdog-radar.ps1 (runs every minute).
#
# Runs as the current user, interactive-only (no password prompts, no SYSTEM
# elevation) - matching how start-windows.ps1 / autostart-radar.ps1 are wired
# today. The watchdog recovers owned stack processes using process and heartbeat evidence; it never logs the
# user off and never reboots.
$ErrorActionPreference = "Stop"
$taskName = "RadarWatchdog"
$scriptPath = Join-Path $PSScriptRoot "watchdog-radar.ps1"

if (-not (Test-Path $scriptPath)) {
    throw "watchdog script missing: $scriptPath"
}

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 1)
# PS 5.1 gotcha: omitting RepetitionDuration defaults it to 1 day, and
# [TimeSpan]::MaxValue is rejected by the Task Scheduler XML schema
# (HRESULT 0x80041318, "P99999999DT23H59M59S" out of range). 10 years is the
# practical "forever" inside the schema limit.
$trigger.Repetition.Duration = "P3650D"
$logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew

$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    Set-ScheduledTask -TaskName $taskName -Action $action -Trigger @($trigger, $logonTrigger) -Settings $settings | Out-Null
    Write-Output "task '$taskName' updated"
}
else {
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($trigger, $logonTrigger) -Settings $settings | Out-Null
    Write-Output "task '$taskName' registered"
}
Get-ScheduledTask -TaskName $taskName | Format-List TaskName, State
