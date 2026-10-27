# Launch disposable offline tests only. Does not start/stop production services.
param([int]$Seconds = 86400, [int]$BaselineSeconds = 1800)
$ErrorActionPreference = 'Stop'
if ($Seconds -lt 1 -or $BaselineSeconds -lt 1) { throw 'Durations must be positive' }
$root = Split-Path $PSScriptRoot -Parent
$reports = Join-Path $root 'tmp\memory-optimization'
$python = Join-Path $root '.venv\Scripts\python.exe'
$runs = @(
  @{Name='windows-long-after'; Snapshot='candidate'; Duration=$Seconds; PidFile='windows-long.pid'},
  @{Name='windows-fixed-before'; Snapshot='baseline'; Duration=$BaselineSeconds; PidFile='windows-fixed-before.pid'}
)
foreach ($run in $runs) {
  $snapshot = Join-Path $reports $run.Snapshot
  if (-not (Test-Path -LiteralPath (Join-Path $snapshot 'validation\test_memory_soak.py'))) { throw "Missing sanitized snapshot: $snapshot" }
  if (Test-Path -LiteralPath (Join-Path $reports ($run.Name + '.jsonl'))) { throw "Archive the previous $($run.Name) evidence before starting a new observation" }
  $record = Join-Path $reports $run.PidFile
  if (Test-Path -LiteralPath $record) {
    $oldId = [int](Get-Content -LiteralPath $record)
    $old = Get-CimInstance Win32_Process -Filter "ProcessId = $oldId"
    if ($old -and ([string]$old.CommandLine).Contains('pytest validation/test_memory_soak.py')) { throw 'An observation is already running' }
  }
}
$previousSeconds = $env:RADAR_MEMORY_SOAK_SECONDS
$previousReport = $env:RADAR_MEMORY_SOAK_REPORT
$state = [ordered]@{started_at=[datetime]::UtcNow.ToString('o'); windows=@{}}
try {
  foreach ($run in $runs) {
    $env:RADAR_MEMORY_SOAK_SECONDS = [string]$run.Duration
    $env:RADAR_MEMORY_SOAK_REPORT = Join-Path $reports ($run.Name + '.jsonl')
    $process = Start-Process -FilePath $python -ArgumentList '-m','pytest','validation/test_memory_soak.py','-q','-o','addopts=',("--junitxml=../" + $run.Name + '.xml') -WorkingDirectory (Join-Path $reports $run.Snapshot) -RedirectStandardOutput (Join-Path $reports ($run.Name + '.out.log')) -RedirectStandardError (Join-Path $reports ($run.Name + '.err.log')) -PassThru -WindowStyle Hidden
    $process.Id | Set-Content -LiteralPath (Join-Path $reports $run.PidFile)
    $state.windows[$run.Name] = @{pid=$process.Id;duration_seconds=$run.Duration}
  }
} finally {
  $env:RADAR_MEMORY_SOAK_SECONDS = $previousSeconds
  $env:RADAR_MEMORY_SOAK_REPORT = $previousReport
}
$state | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $reports 'observation-state.json') -Encoding utf8
$state | ConvertTo-Json -Depth 4
