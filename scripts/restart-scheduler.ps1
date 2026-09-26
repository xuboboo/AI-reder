# restart-scheduler.ps1 - graceful scheduler restart on Windows.
# Asks the running scheduler to drain via data\scheduler.stop (leases released,
# owned RUNNING runs closed), waits up to 150s, force-kills only what remains,
# clears the stale lock, removes phantom heartbeat rows for the dead pids,
# starts a fresh instance, updates logs\pids.json and waits for the startup
# log line.
# Usage: powershell -File scripts\restart-scheduler.ps1
$ErrorActionPreference = "Continue"
Set-Location (Split-Path $PSScriptRoot -Parent)

# ---------- 0. request graceful drain and wait for exit ----------
$stopFile = "data\scheduler.stop"
New-Item -ItemType File -Path $stopFile -Force | Out-Null
Write-Output "[step0] stop-file written; waiting up to 150s for graceful drain"
$deadline = (Get-Date).AddSeconds(150)
while ((Get-Date) -lt $deadline) {
    $alive = @(Get-CimInstance Win32_Process -Filter "Name like '%python%'" |
        Where-Object { $_.CommandLine -match 'app\.scheduler' })
    if ($alive.Count -eq 0) {
        Write-Output "[step0] scheduler exited gracefully"
        break
    }
    Start-Sleep -Seconds 5
}

# ---------- 1. find and kill every scheduler process ----------
$schedulers = @(Get-CimInstance Win32_Process -Filter "Name like '%python%'" |
    Where-Object { $_.CommandLine -match 'app\.scheduler' })
$killedPids = @()
if ($schedulers.Count -eq 0) {
    Write-Output "[step1] no scheduler process found"
} else {
    foreach ($s in $schedulers) {
        Write-Output "[step1] kill scheduler pid=$($s.ProcessId) ($($s.ExecutablePath))"
        Stop-Process -Id $s.ProcessId -Force -ErrorAction SilentlyContinue
        $killedPids += $s.ProcessId
    }
}
Start-Sleep -Seconds 3

# ---------- 2. clear stale instance lock ----------
if (Test-Path "data\scheduler.lock") {
    Remove-Item "data\scheduler.lock" -Force
    Write-Output "[step2] stale lock removed"
} else {
    Write-Output "[step2] no lock to remove"
}

# ---------- 3. drop phantom heartbeat rows for the dead pids ----------
if ($killedPids.Count -gt 0) {
    $py = (Resolve-Path ".venv\Scripts\python.exe").Path
    & $py "scripts\cleanup_stale_heartbeats.py" $killedPids
}

# ---------- 3b. remove the stop request before the fresh boot ----------
Remove-Item "data\scheduler.stop" -Force -ErrorAction SilentlyContinue
Write-Output "[step3b] stop-file removed"

# ---------- 4. start a fresh detached scheduler ----------
$python = (Resolve-Path ".venv\Scripts\python.exe").Path
$proc = Start-Process -FilePath $python -ArgumentList "-m", "app.scheduler" `
    -WorkingDirectory (Get-Location).Path `
    -RedirectStandardOutput "logs\collector_scheduler.out.log" `
    -RedirectStandardError "logs\collector_scheduler.err.log" `
    -PassThru -WindowStyle Hidden
Write-Output "[step4] new scheduler pid=$($proc.Id)"

# ---------- 5. update pids.json so ops triage stays correct ----------
$pidsFile = "logs\pids.json"
if (Test-Path $pidsFile) {
    $pids = Get-Content $pidsFile -Raw | ConvertFrom-Json
    $cols = @($pids.PSObject.Properties.Name)
    if ($cols -contains "collector_scheduler") {
        $pids.collector_scheduler = $proc.Id
    } else {
        $pids | Add-Member -NotePropertyName "collector_scheduler" -NotePropertyValue $proc.Id
    }
    $pids | ConvertTo-Json | Set-Content $pidsFile -Encoding utf8
    Write-Output "[step5] pids.json updated"
}

# ---------- 6. health confirmation ----------
$deadline = (Get-Date).AddSeconds(45)
$ok = $false
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 3
    if (-not (Get-Process -Id $proc.Id -ErrorAction SilentlyContinue)) {
        Write-Output "[step6] FATAL: new scheduler exited early"
        exit 1
    }
    # start-windows.ps1 names the scheduler's logs collector_scheduler.*; the
    # old "scheduler.err.log" path never existed, so health check always WARNed.
    $log = Get-Content "logs\collector_scheduler.err.log" -Raw -ErrorAction SilentlyContinue
    if ($log -match "scheduler started") {
        $ok = $true
        break
    }
}
if ($ok) {
    Write-Output "[step6] health OK: scheduler started"
} else {
    Write-Output "[step6] WARN: process alive but startup line not seen yet"
}
