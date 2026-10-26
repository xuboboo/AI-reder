function Get-RadarServices {
    return [ordered]@{
        api='uvicorn'; dispatcher='app.workers.dispatcher'; import_worker='app.workers.import_worker'
        bulk_worker='app.workers.bulk_worker'; resolver_worker='app.workers.resolver_worker'
        search_worker='app.workers.search_worker'; windows_worker='app.workers.windows_worker'
        artifact_worker='app.workers.artifact_worker'; monitor_scheduler='app.workers.monitor_scheduler'
        collector_scheduler='app.scheduler'; notifier='app.notifier'; report_worker='app.workers.report_worker'
        heat_worker='app.workers.heat_worker'; maintenance='app.workers.maintenance'; source_health='app.workers.source_health_worker'
    }
}
function Get-RadarServiceProcesses([string]$Root, [string]$Module) {
    $all = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'")
    return @(Select-RadarServiceProcesses $all $Root $Module)
}
function Select-RadarServiceProcesses($Processes, [string]$Root, [string]$Module) {
    $venv = [IO.Path]::GetFullPath((Join-Path $Root '.venv')).TrimEnd('\') + '\'
    $modulePattern = '(?:--module\s+|-m\s+)' + [regex]::Escape($Module) + '(?:\s|$)'
    foreach ($process in $Processes) {
        $command = [string]$process.CommandLine
        if ($command -notmatch $modulePattern) { continue }
        # A shared system Python executable alone never proves ownership.
        $candidate = $process
        for ($depth=0; $depth -lt 6 -and $candidate; $depth++) {
            if (([string]$candidate.ExecutablePath).StartsWith($venv, [StringComparison]::OrdinalIgnoreCase) -or
                ([string]$candidate.CommandLine).IndexOf($venv, [StringComparison]::OrdinalIgnoreCase) -ge 0) { $process; break }
            $parentId = $candidate.ParentProcessId
            $candidate = $Processes | Where-Object {$_.ProcessId -eq $parentId} | Select-Object -First 1
        }
    }
}
function Get-RadarHeartbeatSnapshot([string]$Python) {
    try {
        $raw = & $Python -m app.service_health 2>$null
        if ($LASTEXITCODE -ne 0) { throw 'health probe failed' }
        return ($raw | ConvertFrom-Json)
    } catch { return [pscustomobject]@{available=$false;instances=@()} }
}
function Test-RadarFreshHeartbeat($Processes, $Snapshot) {
    foreach ($instance in $Snapshot.instances) {
        foreach ($process in $Processes) {
            # Reused PID must not borrow its previous owner's heartbeat.
            if ($instance.pid -eq $process.ProcessId -and $instance.age_seconds -le 90 -and
                ([datetimeoffset]$instance.started_at).UtcDateTime -ge $process.CreationDate.ToUniversalTime().AddSeconds(-5)) { return $true }
        }
    }
    return $false
}
function Get-RadarRecoveryReason($Processes, $Snapshot) {
    if (@($Processes).Count -eq 0) { return 'process_missing' }
    if (-not $Snapshot.available) { return $null }
    if (Test-RadarFreshHeartbeat $Processes $Snapshot) {
        # A separate heartbeat task can stay healthy while the sender is stuck.
        foreach ($instance in $Snapshot.instances) {
            $matching=@($Processes | Where-Object {$_.ProcessId -eq $instance.pid})
            if ((Test-RadarFreshHeartbeat $matching ([pscustomobject]@{instances=@($instance)})) -and $instance.metadata.batch_deadline_at) {
                if (([datetimeoffset]$instance.metadata.batch_deadline_at).UtcDateTime.AddSeconds(30) -lt [datetime]::UtcNow) { return 'delivery_progress_stalled' }
            }
        }
        foreach ($instance in $Snapshot.instances) {
            $matching=@($Processes | Where-Object {$_.ProcessId -eq $instance.pid})
            if ((Test-RadarFreshHeartbeat $matching ([pscustomobject]@{instances=@($instance)})) -and $instance.metadata.catalog_deadlines) {
                foreach ($deadline in $instance.metadata.catalog_deadlines.PSObject.Properties.Value) {
                    if (([datetimeoffset]$deadline).UtcDateTime.AddSeconds(60) -lt [datetime]::UtcNow) { return 'collector_pass_exceeded_lease' }
                }
            }
        }
        return $null
    }
    $youngest = ($Processes | Sort-Object CreationDate -Descending | Select-Object -First 1).CreationDate
    if (((Get-Date) - $youngest).TotalSeconds -le 120) { return $null }
    return 'heartbeat_stale'
}
function Write-RadarGuardLog([string]$Root, [string]$Message) {
    $path = Join-Path $Root 'logs\watchdog.log'
    if ((Test-Path $path) -and (Get-Item $path).Length -gt 1MB) { Move-Item -LiteralPath $path -Destination ($path + '.1') -Force }
    Add-Content -LiteralPath $path -Value ('[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message)
}
function Test-RadarRecoveryCooldown([string]$Root, [string]$Name) {
    $stamp = Join-Path $Root ("logs\watchdog.$Name.last")
    if ((Test-Path $stamp) -and ((Get-Date) - (Get-Item $stamp).LastWriteTime).TotalSeconds -lt 120) { return $false }
    Set-Content -LiteralPath $stamp -Value (Get-Date -Format o)
    return $true
}
function Set-RadarServicePid([string]$Root, [string]$Name, [int]$ServicePid) {
    $path = Join-Path $Root 'logs\pids.json'
    $rows = if (Test-Path $path) { Get-Content -LiteralPath $path -Raw | ConvertFrom-Json } else { [pscustomobject]@{} }
    $rows | Add-Member -NotePropertyName $Name -NotePropertyValue $ServicePid -Force
    $rows | ConvertTo-Json | Set-Content -LiteralPath $path -Encoding utf8
}
