# start-nats.ps1 - Ensure the local NATS Server (message bus) is running.
# ASCII-only: Windows PowerShell 5.1 reads BOM-less .ps1 files as ANSI.
param([switch]$ValidateOnly)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$root = (Get-Location).Path
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "Run scripts/setup-windows.ps1 first (Python preflight is required)"
}

function Get-DotEnvValue([string]$key, [string]$fallback = "") {
    # Process environment wins, as it does in Compose/app settings. Explicit
    # empty values remain empty so validation cannot silently replace them.
    $current = [Environment]::GetEnvironmentVariable($key, "Process")
    if ($null -ne $current) { return $current }
    $envPath = Join-Path $root ".env"
    if (-not (Test-Path $envPath)) { return $fallback }
    $line = Select-String -Path $envPath -Pattern ("^" + [regex]::Escape($key) + "\s*=\s*(.*)$") |
        Select-Object -First 1
    if (-not $line) { return $fallback }
    return $line.Matches[0].Groups[1].Value.Trim().Trim('"').Trim("'")
}

# Both credentials must be explicitly supplied. Never reuse the system password
# as the worker password. Validate BEFORE the already-listening fast path.
$env:NATS_USER = Get-DotEnvValue "NATS_USER" "radar_system"
$env:NATS_PASSWORD = Get-DotEnvValue "NATS_PASSWORD"
$env:NATS_WORKER_PASSWORD = Get-DotEnvValue "NATS_WORKER_PASSWORD"
& $python -B (Join-Path $PSScriptRoot "validate_deployment.py") --scope nats
if ($LASTEXITCODE -ne 0) {
    throw "NATS credential preflight failed; use two different non-placeholder passwords"
}
# A read-only check mode supports repeatable tests without touching any service,
# local config/data directory or .env when explicit environment values are used.
if ($ValidateOnly) { exit 0 }

$natsExe = Join-Path $root "tools\nats-server\nats-server.exe"
if (-not (Test-Path $natsExe)) {
    throw "nats-server not found: $natsExe - run scripts/setup-windows.ps1 first"
}
$template = Join-Path $root "deploy\nats.conf"
if (-not (Test-Path $template)) {
    throw "NATS config template not found: $template"
}

# NATS config variables greedily absorb trailing colons: use full host:port.
$bindAddress = Get-DotEnvValue "NATS_BIND_ADDRESS" "127.0.0.1"
$clientPort = [int](Get-DotEnvValue "NATS_CLIENT_PORT" "4222")
$monitorPort = [int](Get-DotEnvValue "NATS_MONITOR_PORT" "8222")
if ($clientPort -lt 1 -or $clientPort -gt 65535 -or $monitorPort -lt 1 -or $monitorPort -gt 65535) {
    throw "NATS_CLIENT_PORT/NATS_MONITOR_PORT: expected a port between 1 and 65535"
}
$env:NATS_LISTEN_ADDRESS = "{0}:{1}" -f $bindAddress, $clientPort
$env:NATS_HTTP_ADDRESS = "{0}:{1}" -f (Get-DotEnvValue "NATS_MONITOR_BIND_ADDRESS" "127.0.0.1"), $monitorPort
$probeAddress = $bindAddress
if ($probeAddress -in @("0.0.0.0", "*", "::")) { $probeAddress = "127.0.0.1" }
$probe = Test-NetConnection -ComputerName $probeAddress -Port $clientPort -InformationLevel Quiet -WarningAction SilentlyContinue
if ($probe) {
    Write-Output "NATS already running (credentials checked; existing server auth is not verified)"
    exit 0
}

# Render only the data path; passwords stay as environment references.
New-Item -ItemType Directory -Path (Join-Path $root "logs"), (Join-Path $root "data\nats\js") -Force | Out-Null
$conf = Get-Content $template -Raw
$conf = $conf -replace "store_dir: /data", "store_dir: data/nats/js"
Set-Content (Join-Path $root "logs\nats-local.conf") $conf -Encoding ascii
Start-Process -FilePath $natsExe `
    -ArgumentList "-c", "logs\nats-local.conf" `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $root "logs\nats.out.log") `
    -RedirectStandardError (Join-Path $root "logs\nats.err.log")

for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Seconds 1
    if (Test-NetConnection -ComputerName $probeAddress -Port $clientPort -InformationLevel Quiet -WarningAction SilentlyContinue) {
        Write-Output "NATS started"
        exit 0
    }
}
throw "NATS failed to start - check logs/nats.err.log"
