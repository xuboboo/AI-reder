# qihoo360-weekly.ps1 - weekly full-catalog snapshot chain for baoku.360.cn.
#
# Runs from Task Scheduler (register-qihoo360-weekly.ps1, Sundays 03:30):
#   1. capture   Playwright flips all 20 categories to their data-total
#   2. verify    integrity gate: every category complete + sid floor vs the
#                previous complete snapshot - a partial capture must stop
#                the chain before import/delisting ever see it (exit 2)
#   3. compare   detail-verified ingestion of new sids + snapshot-miss
#                delist scan (dry-run default, storm breakers inside)
#   4. import    --apply refresh of the full snapshot into the catalog
#
# Any failed step aborts the chain with exit code 2. Log: logs/qihoo360-
# weekly.log (1MB rotation, watchdog convention). A 24h lock-file window
# guards against overlap with a manual run (Task Scheduler's IgnoreNew only
# covers task-triggered runs).
#
# Manual run:  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\qihoo360-weekly.ps1
$ErrorActionPreference = "Continue"  # native stderr must not throw; steps are judged by $LASTEXITCODE
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$root = Split-Path $PSScriptRoot -Parent
$py = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path $root "logs\qihoo360-weekly.log"
$lockFile = Join-Path $root "logs\qihoo360-weekly.lock"
$auditDir = if ($env:Q360_AUDIT_DIR) { $env:Q360_AUDIT_DIR } else { "E:\radar-qihoo360\snapshots" }
# 任务计划程序的默认 CWD 是 system32——脚本内全部相对路径（python 参数、
# 快照输出、日志）必须锚定仓库根目录，否则 capture 直接找不到文件（
# 2026-10-11 首跑即因此 exit 2）。
Set-Location $root

function Write-WeeklyLog([string]$message) {
    try {
        $logDir = Split-Path $logFile -Parent
        if (-not (Test-Path $logDir)) {
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
        }
        if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 1MB)) {
            Remove-Item $logFile -Force  # rotate: weekly chatter stays small
        }
        Add-Content -Path $logFile -Encoding utf8 -Value ("[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $message)
    }
    catch { }
}

if (-not (Test-Path $py)) {
    Write-WeeklyLog "ABORT: venv python missing: $py"
    exit 2
}

# Overlap guard: a fresh lock (<24h) means a run is in progress or finished
# less than a day ago on a manual invocation.
if (Test-Path $lockFile) {
    $age = ((Get-Date) - (Get-Item $lockFile).LastWriteTime).TotalHours
    if ($age -lt 24) {
        Write-WeeklyLog ("another run holds the lock (age {0:N1}h); aborting" -f $age)
        exit 0
    }
    Write-WeeklyLog "stale lock (>24h) replaced"
}
Set-Content -Path $lockFile -Value (Get-Date -Format o)

function Invoke-Step([string]$name, [string[]]$pyArgs) {
    Write-WeeklyLog "step $name started"
    & $py @pyArgs 2>&1 | Out-File -FilePath $logFile -Append -Encoding utf8
    $code = $LASTEXITCODE
    Write-WeeklyLog "step $name finished exit=$code"
    return $code
}

try {
    $capture = Invoke-Step "capture" @("scripts\qihoo360_full_audit.py", "--capture")
    if ($capture -ne 0) {
        Write-WeeklyLog "ABORT: capture failed"
        exit 2
    }

    $verify = Invoke-Step "verify" @("scripts\qihoo360_full_audit.py", "--verify")
    if ($verify -ne 0) {
        Write-WeeklyLog "ABORT: snapshot failed the integrity gate (partial capture or catalog collapse) - inspect E:\radar-qihoo360\snapshots before importing"
        exit 2
    }

    $compare = Invoke-Step "compare" @("scripts\qihoo360_full_audit.py", "--compare")
    if ($compare -ne 0) {
        Write-WeeklyLog "ABORT: compare failed"
        exit 2
    }

    $snap = Get-ChildItem -Path (Join-Path $auditDir "q360_snapshot_*.json") |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $snap) {
        Write-WeeklyLog "ABORT: no snapshot found after capture"
        exit 2
    }

    $import = Invoke-Step "import" @("scripts\import_baoku_manifest.py", "--json", $snap.FullName, "--apply")
    if ($import -ne 0) {
        Write-WeeklyLog "ABORT: import failed"
        exit 2
    }

    Write-WeeklyLog ("weekly chain complete: {0} ({1:N0} KB)" -f $snap.Name, ($snap.Length / 1KB))
    exit 0
}
finally {
    Remove-Item $lockFile -ErrorAction SilentlyContinue
}
