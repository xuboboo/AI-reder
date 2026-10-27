# Discover checked project interpreters instead of trusting stale PID files.
# This supports both legacy PowerShell-root and direct Python-root launches.
param([switch]$PlanOnly)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
. (Join-Path $PSScriptRoot "_service_guard.ps1")
$services = Get-RadarServices
foreach ($name in $services.Keys) {
  $targets = @(Get-RadarServiceProcesses $root $services[$name])
  foreach ($process in ($targets | Sort-Object CreationDate -Descending)) {
    if ($PlanOnly) { Write-Output "would stop $name pid=$($process.ProcessId)"; continue }
    $current = Get-CimInstance Win32_Process -Filter "ProcessId = $($process.ProcessId)"
    if ($current -and $current.CreationDate -eq $process.CreationDate) {
      taskkill /PID $process.ProcessId /T /F | Out-Null
    }
  }
}
if (-not $PlanOnly) {
  Remove-Item -LiteralPath (Join-Path $root 'logs\pids.json') -Force -ErrorAction SilentlyContinue
}
