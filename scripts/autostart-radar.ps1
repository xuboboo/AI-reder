# Radar login autostart wrapper.
# - If the API is healthy -> check/recover other stack services without a full restart.
# - Otherwise start the full stack via start-windows.ps1 (hidden window).
$ErrorActionPreference = "Continue"
$root = Split-Path $PSScriptRoot -Parent
try {
    $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8000/soft/api/v1/ready" -UseBasicParsing -TimeoutSec 3
    if ($resp.StatusCode -eq 200) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "scripts\watchdog-radar.ps1")
        exit $LASTEXITCODE
    }
} catch { }
Start-Process powershell -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", (Join-Path $root "scripts\start-windows.ps1") -WindowStyle Hidden