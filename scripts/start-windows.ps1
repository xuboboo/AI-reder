$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (!(Test-Path .venv\Scripts\python.exe)) { throw "Run scripts\setup-windows.ps1 first" }
if (!(Test-Path .env)) { throw "Missing .env, copy .env.example and configure it" }
$python = (Resolve-Path .venv\Scripts\python.exe).Path
$root = (Get-Location).Path
$logsDir = Join-Path $root "logs"
New-Item -ItemType Directory -Path $logsDir -Force | Out-Null

# Guard against double-launch: kill any leftover service processes from a previous
# stack (any Python interpreter), otherwise two scheduler/dispatcher generations
# fight over NATS subjects, SQLite and source leases.
Get-CimInstance Win32_Process -Filter "Name like '%python%'" | Where-Object {
  $_.CommandLine -match 'app\.workers\.|app\.scheduler|app\.notifier|app\.main:app|uvicorn app\.main'
} | ForEach-Object {
  Write-Host "killing leftover service pid=$($_.ProcessId) ($($_.CommandLine.Substring(0, [Math]::Min(90, $_.CommandLine.Length))))"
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
    $proc = Start-Process -FilePath $python -ArgumentList "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=127.0.0.1" -WorkingDirectory $root -RedirectStandardOutput (Join-Path $logsDir "api.out.log") -RedirectStandardError (Join-Path $logsDir "api.err.log") -PassThru -WindowStyle Hidden
  } else {
    # Stagger launches: 13 services writing to one SQLite file in the same
    # second turns every BEGIN IMMEDIATE into a 12-writer queue.
    Start-Sleep -Milliseconds (Get-Random -Minimum 800 -Maximum 2200)
    $proc = Start-Process -FilePath "powershell.exe" -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $launcher, "-Python", $python, "-Module", $services[$name] -WorkingDirectory $root -RedirectStandardOutput (Join-Path $logsDir "$name.out.log") -RedirectStandardError (Join-Path $logsDir "$name.err.log") -PassThru -WindowStyle Hidden
  }
  $pids[$name] = $proc.Id
}

# pids.json records every service PID for stop-windows.ps1 and ops triage.
$pids | ConvertTo-Json | Set-Content (Join-Path $logsDir "pids.json") -Encoding utf8
Write-Host "Full Windows stack started: http://127.0.0.1:8000 ($($pids.Count) services, PIDs in logs\pids.json)"
Write-Host "Stop everything: scripts\stop-windows.ps1"