# Restart ONLY the maintenance worker (app.workers.maintenance) with the new
# code. Written as a file per the Git-Bash self-kill trap: inline powershell
# -Command with a CommandLine substring match kills the querying processes
# themselves. Match only python/powershell exe names, exclude $PID.
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root ".venv\Scripts\python.exe"

$targets = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
  Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match "app\.workers\.maintenance" }
foreach ($p in $targets) {
  Write-Output ("killing maintenance pid=" + $p.ProcessId)
  Stop-Process -Id $p.ProcessId -Force
}
Start-Sleep -Seconds 2

$out = Join-Path $root "logs\maintenance.out.log"
$err = Join-Path $root "logs\maintenance.err.log"
Start-Process -WindowStyle Hidden `
  -FilePath "powershell" `
  -ArgumentList @("-NoProfile", "-File", (Join-Path $PSScriptRoot "_run_service.ps1"), "-Python", $python, "-Module", "app.workers.maintenance") `
  -RedirectStandardOutput $out -RedirectStandardError $err
Write-Output "maintenance relaunched"
