# Invoked by start-windows.ps1: run one "-m module" service with the given python.
# Kept as a separate file so Start-Process arguments never need nested quoting.
param(
  [Parameter(Mandatory = $true)][string]$Python,
  [Parameter(Mandatory = $true)][string]$Module,
  [string]$LogName
)
Set-Location (Split-Path $PSScriptRoot -Parent)
if (-not $LogName) {
  $LogName = ($Module -split '\.')[-1]
  if ($Module -eq 'app.scheduler') { $LogName = 'collector_scheduler' }
}
& $Python -m app.service_launcher --module $Module --log-name $LogName
exit $LASTEXITCODE
