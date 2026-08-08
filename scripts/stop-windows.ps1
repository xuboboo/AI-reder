# Stop all services listed in logs\pids.json; silently skip PIDs that are already gone.
$ErrorActionPreference = "Continue"
Set-Location (Split-Path $PSScriptRoot -Parent)
$pidsFile = Join-Path (Get-Location) "logs\pids.json"
if (!(Test-Path $pidsFile)) { throw "Missing logs\pids.json, run scripts\start-windows.ps1 first" }
$pids = Get-Content $pidsFile -Raw | ConvertFrom-Json
foreach ($prop in $pids.PSObject.Properties) {
  $proc = Get-Process -Id $prop.Value -ErrorAction SilentlyContinue
  if ($proc) {
    Stop-Process -Id $prop.Value -Force
    Write-Host "stopped $($prop.Name) pid=$($prop.Value)"
  } else {
    Write-Host "skip    $($prop.Name) pid=$($prop.Value) (not running)"
  }
}
Remove-Item $pidsFile -Force