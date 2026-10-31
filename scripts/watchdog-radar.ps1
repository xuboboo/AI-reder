# Local stack recovery. Process ownership + DB heartbeat, never quiet log age.
param([switch]$PlanOnly, [string]$OnlyService)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
. (Join-Path $PSScriptRoot '_stack_lock.ps1')
. (Join-Path $PSScriptRoot '_service_guard.ps1')
$stackMutex = Enter-RadarStackLock
if ($null -eq $stackMutex) { Write-Output 'stack operation in progress; skipped'; return }
try {
    $python = (Resolve-Path '.venv\Scripts\python.exe').Path
    $snapshot = Get-RadarHeartbeatSnapshot $python
    $services = Get-RadarServices
    if ($OnlyService -and -not $services.Contains($OnlyService)) { throw 'Unknown service' }
    $failed = $false
    foreach ($name in $services.Keys) {
        if ($OnlyService -and $name -ne $OnlyService) { continue }
        $module = $services[$name]
        $processes = @(Get-RadarServiceProcesses $root $module)
        $reason = Get-RadarRecoveryReason $processes $snapshot
        if (-not $reason) { continue }
        Write-RadarGuardLog $root "$name needs recovery: $reason (plan_only=$PlanOnly)"
        if ($PlanOnly) { Write-Output "$name : $reason"; continue }
        if (-not (Test-RadarRecoveryCooldown $root $name)) { continue }
        try {
            if ($name -eq 'collector_scheduler') {
                # Preserve its cooperative drain and lease reconciliation.
                & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'restart-scheduler.ps1') | Out-Null
                if ($LASTEXITCODE -ne 0) { throw 'scheduler restart failed' }
            } else {
                # Children first, then launchers; only checked project processes.
                foreach ($process in ($processes | Sort-Object CreationDate -Descending)) {
                    Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
                }
                if ($processes.Count) { Start-Sleep -Seconds 1 }
                $arguments = @('-m', 'app.service_launcher', '--module', $module, '--log-name', $name)
                if ($name -eq 'api') { $arguments += @('--', 'app.entrypoint:app', '--host', '127.0.0.1', '--port', '8000', '--proxy-headers', '--forwarded-allow-ips=127.0.0.1') }
                $newProcess = Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $root -PassThru -WindowStyle Hidden
                Set-RadarServicePid $root $name $newProcess.Id
            }
            $ready = $false
            $deadline = (Get-Date).AddSeconds(40)
            do {
                Start-Sleep -Seconds 2
                $current = @(Get-RadarServiceProcesses $root $module)
                $health = Get-RadarHeartbeatSnapshot $python
                if ($current.Count -gt 0 -and $health.available -and (Test-RadarFreshHeartbeat $current $health)) { $ready = $true; break }
            } while ((Get-Date) -lt $deadline)
            if (-not $ready) { throw 'fresh process heartbeat not confirmed' }
            Write-RadarGuardLog $root "$name recovery verified by fresh heartbeat"
            Write-Output "$name recovered"
        } catch {
            $failed = $true
            Write-RadarGuardLog $root "$name recovery failed: $($_.Exception.Message)"
        }
    }
    # Public quick tunnel: a live cloudflared process is not proof that the URL
    # works - Cloudflare can revoke a quick tunnel while the process keeps
    # running. ensure-tunnel.ps1 probes the edge registration and rebuilds when
    # needed, writing a fresh URL to logs\tunnel-url.txt.
    try {
        $tunnelGuard = Join-Path $PSScriptRoot 'ensure-tunnel.ps1'
        if (Test-Path -LiteralPath $tunnelGuard) {
            # Do not pipe: cloudflared inherits the handle and the pipe never closes.
            $guardProc = Start-Process -FilePath 'powershell.exe' `
                -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $tunnelGuard) `
                -WindowStyle Hidden -PassThru
            if (-not $guardProc.WaitForExit(540000)) { Write-RadarGuardLog $root 'tunnel guard did not finish within 540s' }
        }
    } catch { Write-RadarGuardLog $root "tunnel guard failed: $($_.Exception.Message)" }

    Write-RadarGuardLog $root "guard completed; heartbeat_database=$($snapshot.available) failed=$failed"
    if ($failed) { exit 1 }
} finally {
    $stackMutex.ReleaseMutex()
    $stackMutex.Dispose()
}
