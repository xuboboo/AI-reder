# tunnel-health.ps1 - shared health probe for the Cloudflare quick tunnel.
# Dot-source this file; it only defines functions and never restarts anything.
# Rationale: a quick tunnel can be revoked by Cloudflare ("Unauthorized: Tunnel
# not found") while cloudflared keeps running, so "process alive" alone is not
# evidence that the public URL works.

function Get-RadarTunnelProcesses {
    return @(
        Get-CimInstance Win32_Process -Filter "Name like '%cloudflared%'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -match 'tunnel\s+--url' }
    )
}

function Get-RadarTunnelUrlFile([string]$Root) {
    return (Join-Path $Root 'logs\tunnel-url.txt')
}

function Get-RadarTunnelUrl([string]$Root) {
    $file = Get-RadarTunnelUrlFile $Root
    if (-not (Test-Path -LiteralPath $file)) { return $null }
    $url = (Get-Content -LiteralPath $file -Raw -ErrorAction SilentlyContinue)
    if (-not $url) { return $null }
    $url = $url.Trim()
    if ($url -match '^https://[a-z0-9-]+\.trycloudflare\.com$') { return $url }
    return $null
}

function Get-RadarTunnelErrLog([string]$Root) {
    return (Join-Path $Root 'logs\tunnel.err.log')
}

function Get-RadarTunnelMetricsPort([string]$Root) {
    $log = Get-RadarTunnelErrLog $Root
    if (-not (Test-Path -LiteralPath $log)) { return $null }
    $hit = Select-String -LiteralPath $log -Pattern 'Starting metrics server on 127\.0\.0\.1:(\d+)/metrics' -ErrorAction SilentlyContinue |
        Select-Object -Last 1
    if ($hit -and $hit.Line -match '127\.0\.0\.1:(\d+)/metrics') { return [int]$Matches[1] }
    return $null
}

function Test-RadarTunnelEdgeRegistered([string]$Root) {
    # cloudflared exposes /ready on its metrics port; it answers 200 only while at
    # least one connection to the Cloudflare edge is registered.
    $port = Get-RadarTunnelMetricsPort $Root
    if (-not $port) { return $false }
    try {
        $resp = Invoke-WebRequest -Uri ("http://127.0.0.1:{0}/ready" -f $port) -UseBasicParsing -TimeoutSec 5
        return ($resp.StatusCode -eq 200)
    } catch { return $false }
}

function Test-RadarTunnelRetired([string]$Root) {
    # Once the edge answers "Tunnel not found", this quick tunnel is gone for good:
    # cloudflared keeps retrying but can never register the same hostname again.
    $log = Get-RadarTunnelErrLog $Root
    if (-not (Test-Path -LiteralPath $log)) { return $false }
    $hit = Select-String -LiteralPath $log -Pattern 'Unauthorized: Tunnel not found' -ErrorAction SilentlyContinue | Select-Object -Last 1
    return [bool]$hit
}

function Get-RadarTunnelState([string]$Root) {
    $procs = @(Get-RadarTunnelProcesses)
    $state = [pscustomobject]@{
        Healthy        = $false
        Reason         = $null
        Url            = (Get-RadarTunnelUrl $Root)
        ProcessCount   = $procs.Count
        EdgeRegistered = $false
        MetricsPort    = $null
    }
    if ($procs.Count -eq 0) { $state.Reason = 'process_missing'; return $state }
    if (-not $state.Url) { $state.Reason = 'url_missing'; return $state }
    if (Test-RadarTunnelRetired $Root) { $state.Reason = 'tunnel_retired'; return $state }
    $state.MetricsPort = Get-RadarTunnelMetricsPort $Root
    if (-not (Test-RadarTunnelEdgeRegistered $Root)) { $state.Reason = 'edge_not_registered'; return $state }
    $state.EdgeRegistered = $true
    $state.Healthy = $true
    return $state
}

function Write-RadarTunnelLog([string]$Root, [string]$Message) {
    $path = Join-Path $Root 'logs\watchdog.log'
    if ((Test-Path -LiteralPath $path) -and (Get-Item -LiteralPath $path).Length -gt 1MB) {
        Move-Item -LiteralPath $path -Destination ($path + '.1') -Force
    }
    Add-Content -LiteralPath $path -Value ('[{0}] tunnel {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message)
}
