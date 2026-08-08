# Invoked by start-windows.ps1: run one "-m module" service with the given python.
# Kept as a separate file so Start-Process arguments never need nested quoting.
param(
  [Parameter(Mandatory = $true)][string]$Python,
  [Parameter(Mandatory = $true)][string]$Module
)
Set-Location (Split-Path $PSScriptRoot -Parent)
& $Python -m $Module