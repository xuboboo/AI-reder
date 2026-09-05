# start-nats.ps1 - Ensure the local NATS Server (message bus) is running.
# ASCII-only on purpose: Windows PowerShell 5.1 reads BOM-less .ps1 files as
# ANSI, which corrupts non-ASCII text and can break parsing.
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$root = Get-Location

$natsExe = Join-Path $root "tools\nats-server\nats-server.exe"
if (-not (Test-Path $natsExe)) {
    throw "nats-server not found: $natsExe - run scripts/setup-windows.ps1 first"
}

$template = Join-Path $root "deploy\nats.conf"
if (-not (Test-Path $template)) {
    throw "NATS config template not found: $template (deploy/nats.conf ships with the repo)"
}

function Get-DotEnvValue([string]$key, [string]$fallback = "") {
    # Read KEY=VALUE from .env (first matching line, trimmed of quotes).
    $envPath = Join-Path $root ".env"
    $line = Select-String -Path $envPath -Pattern ("^" + [regex]::Escape($key) + "\s*=\s*(.*)$") |
        Select-Object -First 1
    if (-not $line) { return $fallback }
    return $line.Matches[0].Groups[1].Value.Trim().Trim('"').Trim("'")
}

# Credentials come from .env and are injected through the $VAR expansion in
# deploy/nats.conf. The server refuses to start when one is missing.
$env:NATS_PASSWORD = Get-DotEnvValue "NATS_PASSWORD"
$env:NATS_WORKER_PASSWORD = Get-DotEnvValue "NATS_WORKER_PASSWORD" $env:NATS_PASSWORD
# NATS config variables greedily absorb trailing colons, so pass full
# "host:port" pairs instead of bare addresses.
$env:NATS_LISTEN_ADDRESS = "{0}:{1}" -f (Get-DotEnvValue "NATS_BIND_ADDRESS" "127.0.0.1"), (Get-DotEnvValue "NATS_CLIENT_PORT" "4222")
$env:NATS_HTTP_ADDRESS = "{0}:{1}" -f (Get-DotEnvValue "NATS_MONITOR_BIND_ADDRESS" "127.0.0.1"), (Get-DotEnvValue "NATS_MONITOR_PORT" "8222")
if (-not $env:NATS_PASSWORD) {
    throw ".env is missing NATS_PASSWORD - local NATS now requires the dual-account auth (radar_system/radar_worker), set it in .env"
}

# Already listening? Reuse (TCP probe, more reliable than netstat text match).
$probe = Test-NetConnection -ComputerName 127.0.0.1 -Port 4222 -InformationLevel Quiet -WarningAction SilentlyContinue
if ($probe) {
    Write-Output "NATS already running"
    exit 0
}

# Render the local config: keep JetStream data inside the project directory.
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
    if (Test-NetConnection -ComputerName 127.0.0.1 -Port 4222 -InformationLevel Quiet -WarningAction SilentlyContinue) {
        Write-Output "NATS started"
        exit 0
    }
}
throw "NATS failed to start - check logs/nats.err.log"
