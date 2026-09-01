# Radar login autostart wrapper.
# - If the API is already healthy -> do nothing (stay quiet on lock-screen wake).
# - Otherwise start the full stack via start-windows.ps1 (hidden window).
$ErrorActionPreference = "Continue"
$root = Split-Path $PSScriptRoot -Parent
try {
    $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8000/api/v1/ready" -UseBasicParsing -TimeoutSec 3
    if ($resp.StatusCode -eq 200) { exit 0 }
} catch { }
Start-Process powershell -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", (Join-Path $root "scripts\start-windows.ps1") -WindowStyle Hidden