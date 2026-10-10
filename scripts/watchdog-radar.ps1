# watchdog-radar.ps1 - 5-minute crash guard for the collector stack.
#
# 2026-09-24 incident: the scheduler (and the workers with it) died and
# nothing restarted them - discovery froze ~21h until a manual restart. This
# script runs from Task Scheduler (register-watchdog.ps1) every 5 minutes:
# when the collector scheduler or the maintenance worker is missing, it
# invokes the matching restart script (which drains via the stop-file
# protocol first, so a graceful restart never orphans run rows).
#
# Self-kill safety: process matching filters on python.exe only; this script
# is powershell.exe and never matches its own query. The restart scripts it
# invokes use the same python-only matching.
#
# Restart-storm safety: a per-component 10-minute cooldown stamp prevents a
# crash loop from restarting every 5 minutes forever.
#
# Unregister: Unregister-ScheduledTask -TaskName RadarWatchdog -Confirm:$false
$ErrorActionPreference = "Continue"
$root = Split-Path $PSScriptRoot -Parent
$logFile = Join-Path $root "logs\watchdog.log"
$cooldownMinutes = 10

function Write-WatchdogLog([string]$message) {
    try {
        $logDir = Split-Path $logFile -Parent
        if (-not (Test-Path $logDir)) {
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
        }
        if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 1MB)) {
            Remove-Item $logFile -Force  # rotate: watchdog chatter stays small
        }
        Add-Content -Path $logFile -Value ("[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $message)
    }
    catch { }
}

function Test-PythonRunning([string]$pattern) {
    $procs = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
        Where-Object { $_.CommandLine -match $pattern })
    return ($procs.Count -gt 0)
}

function Test-RestartCooldown([string]$component) {
    # Touch-style stamp: returns $true (and records now) only when the last
    # restart attempt for this component is older than the cooldown window.
    $stamp = Join-Path $root ("logs\watchdog.{0}.last" -f $component)
    if (Test-Path $stamp) {
        $last = (Get-Item $stamp).LastWriteTime
        if (((Get-Date) - $last).TotalMinutes -lt $cooldownMinutes) {
            Write-WatchdogLog ("{0} restart skipped: cooldown active (last attempt {1:HH:mm:ss})" -f $component, $last)
            return $false
        }
    }
    Set-Content -Path $stamp -Value (Get-Date -Format o)
    return $true
}

if (-not (Test-PythonRunning 'app\.scheduler')) {
    if (Test-RestartCooldown "scheduler") {
        Write-WatchdogLog "scheduler process missing; invoking restart-scheduler.ps1"
        & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "restart-scheduler.ps1") | Out-Null
        Write-WatchdogLog "scheduler restart attempted"
    }
}
else {
    # 审计 D14：进程在但可能挂死——调度器日志（httpx 访问流水）连续
    # 90 分钟无写入即视为 hang，走冷却重启。正常全量爬取的日志间隔
    # 远小于 1 分钟，90 分钟阈值不会误伤慢轮次。
    $schedLog = Join-Path $root "logs\collector_scheduler.err.log"
    # PS 5.1 不支持 && 分隔符（计划任务跑的是 Windows PowerShell），改用 -and。
    $logStale = (Test-Path $schedLog) -and (((Get-Date) - (Get-Item $schedLog).LastWriteTime).TotalMinutes -gt 90)
    if ($logStale) {
        if (Test-RestartCooldown "scheduler") {
            Write-WatchdogLog "scheduler alive but log stale >90min; invoking restart-scheduler.ps1"
            & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "restart-scheduler.ps1") | Out-Null
            Write-WatchdogLog "scheduler stale-log restart attempted"
        }
    }
}

if (-not (Test-PythonRunning 'app\.workers\.maintenance')) {
    if (Test-RestartCooldown "maintenance") {
        Write-WatchdogLog "maintenance worker missing; invoking restart-maintenance.ps1"
        & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "restart-maintenance.ps1") | Out-Null
        Write-WatchdogLog "maintenance restart attempted"
    }
}

$schedulerAlive = Test-PythonRunning 'app\.scheduler'
$maintenanceAlive = Test-PythonRunning 'app\.workers\.maintenance'
Write-WatchdogLog ("status: scheduler={0} maintenance={1}" -f $schedulerAlive, $maintenanceAlive)
