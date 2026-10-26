param([switch]$PlanOnly)
. (Join-Path $PSScriptRoot "_stack_lock.ps1")
$stackMutex = Enter-RadarStackLock
if ($null -eq $stackMutex) { Write-Output "stack startup/recovery already in progress; skipped"; return }
try {
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (!(Test-Path .venv\Scripts\python.exe)) { throw "Run scripts\setup-windows.ps1 first" }
if (!(Test-Path .env)) { throw "Missing .env, copy .env.example and configure it" }
$python = (Resolve-Path .venv\Scripts\python.exe).Path
$root = (Get-Location).Path
$logsDir = Join-Path $root "logs"
New-Item -ItemType Directory -Path $logsDir -Force | Out-Null

# Guard against double-launch without terminating unrelated tools that use
# conventional Python module names (for example another app's app.workers).
# A service belongs to this stack only when its interpreter is inside this
# project venv, or its process ancestry includes our own launcher scripts.
$allProcesses = @(Get-CimInstance Win32_Process)
$processById = @{}
foreach ($process in $allProcesses) {
  $processById[[int]$process.ProcessId] = $process
}
$pythonRoot = [IO.Path]::GetFullPath((Join-Path $root ".venv")).TrimEnd([IO.Path]::DirectorySeparatorChar, [IO.Path]::AltDirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
$ownedLauncherMarkers = @(
  [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "start-windows.ps1")),
  [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "_run_service.ps1"))
)
function Test-ProjectServiceProcess($process) {
  $servicePattern = 'app\.workers\.|app\.scheduler|app\.notifier|app\.main:app|uvicorn app\.main'
  $command = [string]$process.CommandLine
  if ($command -notmatch $servicePattern) { return $false }
  $executable = [string]$process.ExecutablePath
  if ($executable.StartsWith($pythonRoot, [StringComparison]::OrdinalIgnoreCase)) { return $true }
  if ($command.IndexOf($pythonRoot, [StringComparison]::OrdinalIgnoreCase) -ge 0) { return $true }

  $ancestorId = [int]$process.ParentProcessId
  for ($depth = 0; $depth -lt 5 -and $ancestorId -gt 0; $depth++) {
    $ancestor = $processById[$ancestorId]
    if (-not $ancestor) { break }
    $ancestorExecutable = [string]$ancestor.ExecutablePath
    if ($ancestorExecutable.StartsWith($pythonRoot, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    $ancestorCommand = [string]$ancestor.CommandLine
    foreach ($marker in $ownedLauncherMarkers) {
      if ($ancestorCommand.IndexOf($marker, [StringComparison]::OrdinalIgnoreCase) -ge 0) { return $true }
    }
    $ancestorId = [int]$ancestor.ParentProcessId
  }
  return $false
}
$projectServices = @($allProcesses | Where-Object { Test-ProjectServiceProcess $_ })
if ($PlanOnly) {
  $projectServices | ForEach-Object { Write-Host "would stop project service pid=$($_.ProcessId) ($($_.Name))" }
  Write-Host "Project service processes selected: $($projectServices.Count); no processes or data changed."
  return
}
$projectServices | ForEach-Object {
  Write-Host "killing project service pid=$($_.ProcessId) ($($_.Name))"
  Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 1

# The killed scheduler's process object can stay visible through a Windows
# zombie window ("another scheduler instance pid=... running"), so a fresh
# scheduler exits forever. The lock owner was just killed above: drop the
# lock so the new instance can acquire it immediately.
Remove-Item (Join-Path $root "data\scheduler.lock") -Force -ErrorAction SilentlyContinue

& $python -m alembic upgrade head
# PowerShell 5.1 never throws on native command failures even with
# $ErrorActionPreference=Stop: without this check a broken migration chain
# would be ignored and the whole stack would boot onto a half-migrated schema.
if ($LASTEXITCODE -ne 0) { throw "alembic upgrade head failed (exit $LASTEXITCODE) - refusing to start the stack" }
& $python -m app.cli bootstrap

# Service name -> python module. "api" is handled specially (uvicorn CLI).
$services = [ordered]@{
  "api"                 = $null
  "dispatcher"          = "app.workers.dispatcher"
  "import_worker"       = "app.workers.import_worker"
  "bulk_worker"         = "app.workers.bulk_worker"
  "resolver_worker"     = "app.workers.resolver_worker"
  "search_worker"       = "app.workers.search_worker"
  "windows_worker"      = "app.workers.windows_worker"
  "artifact_worker"     = "app.workers.artifact_worker"
  "monitor_scheduler"   = "app.workers.monitor_scheduler"
  "collector_scheduler" = "app.scheduler"
  "notifier"            = "app.notifier"
  "report_worker"       = "app.workers.report_worker"
  "heat_worker"         = "app.workers.heat_worker"
  "maintenance"         = "app.workers.maintenance"
  "source_health"       = "app.workers.source_health_worker"
}

$launcher = Join-Path $PSScriptRoot "_run_service.ps1"
# NATS is a separate binary and does not restart with this stack; make sure
# the message bus is up before starting workers that consume it. Idempotent:
# start-nats.ps1 exits immediately when port 4222 is already listening.
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "start-nats.ps1") | Out-Host
$pids = [ordered]@{}
foreach ($name in $services.Keys) {
  # Detached background processes; stdout/stderr go to logs\, so closing this window will not kill them.
  if ($name -eq "api") {
    # Loopback only: public traffic must go through the Caddy reverse proxy
    # (TLS termination); the app itself is never exposed directly.
    # Only the local Cloudflare quick-tunnel (start-tunnel.ps1) fronts the app,
    # so trusting 127.0.0.1 lets uvicorn read the real client IP from
    # X-Forwarded-For. Without --proxy-headers every tunneled request shows as
    # 127.0.0.1 and the login throttle collapses into one global counter.
    $proc = Start-Process -FilePath $python -ArgumentList "-m", "app.service_launcher", "--module", "uvicorn", "--log-name", "api", "--", "app.main:app", "--host", "127.0.0.1", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=127.0.0.1" -WorkingDirectory $root -PassThru -WindowStyle Hidden
  } else {
    # Stagger launches: 13 services writing to one SQLite file in the same
    # second turns every BEGIN IMMEDIATE into a 12-writer queue.
    Start-Sleep -Milliseconds (Get-Random -Minimum 800 -Maximum 2200)
    $proc = Start-Process -FilePath "powershell.exe" -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $launcher, "-Python", $python, "-Module", $services[$name], "-LogName", $name -WorkingDirectory $root -PassThru -WindowStyle Hidden
  }
  $pids[$name] = $proc.Id
}

# pids.json records every service PID for stop-windows.ps1 and ops triage.
$pids | ConvertTo-Json | Set-Content (Join-Path $logsDir "pids.json") -Encoding utf8
Write-Host "Full Windows stack started: http://127.0.0.1:8000 ($($pids.Count) services, PIDs in logs\pids.json)"
Write-Host "Stop everything: scripts\stop-windows.ps1"

} finally {
    $stackMutex.ReleaseMutex()
    $stackMutex.Dispose()
}
