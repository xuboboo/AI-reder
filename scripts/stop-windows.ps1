# Stop all services listed in logs\pids.json; silently skip PIDs that are already gone.
$ErrorActionPreference = "Continue"
Set-Location (Split-Path $PSScriptRoot -Parent)
$pidsFile = Join-Path (Get-Location) "logs\pids.json"
if (!(Test-Path $pidsFile)) { throw "Missing logs\pids.json, run scripts\start-windows.ps1 first" }
$pids = Get-Content $pidsFile -Raw | ConvertFrom-Json
foreach ($prop in $pids.PSObject.Properties) {
  $proc = Get-Process -Id $prop.Value -ErrorAction SilentlyContinue
  if ($proc) {
    # Tree kill: pids.json records the powershell launcher for most services,
    # and the python worker is its child. Stop-Process only kills the parent,
    # orphaning every worker ("stopped" on screen while the old code keeps
    # running) — taskkill /T walks the whole descendant tree.
    taskkill /PID $prop.Value /T /F | Out-Null
    Write-Host "stopped $($prop.Name) pid=$($prop.Value) (tree)"
  } else {
    Write-Host "skip    $($prop.Name) pid=$($prop.Value) (not running)"
  }
}
Remove-Item $pidsFile -Force