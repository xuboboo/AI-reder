# ensure-tunnel.ps1 - self-healing guard for the public Cloudflare quick tunnel.
#
# The quick tunnel has no uptime guarantee. Cloudflare can revoke it at any time
# ("Unauthorized: Tunnel not found") and the cloudflared process keeps running, so
# a process-alive check never notices. This guard probes the edge-registration
# state, tolerates short network flaps, and rebuilds the tunnel when it is really
# dead - writing a fresh URL to logs\tunnel-url.txt.
#
# Called every minute from watchdog-radar.ps1 and from radar-console.ps1.
param(
    [int]$GraceSeconds = 180,   # how long "edge not registered" may last before rebuild
    [int]$CooldownSeconds = 150 # minimum gap between two rebuilds
)
$ErrorActionPreference = 'Continue'
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
. (Join-Path $PSScriptRoot 'tunnel-health.ps1')

$lockPath = Join-Path $root 'logs\tunnel-guard.lock'
$gracePath = Join-Path $root 'logs\tunnel-grace.since'
$stampPath = Join-Path $root 'logs\tunnel-guard.last'
$startTunnel = Join-Path $PSScriptRoot 'start-tunnel.ps1'

# Single instance: a second guard exits instead of racing the first one.
$lock = $null
try { $lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None') }
catch { Write-Output 'BUSY'; exit 0 }

try {
    $state = Get-RadarTunnelState $root
    if ($state.Healthy) {
        if (Test-Path -LiteralPath $gracePath) { Remove-Item -LiteralPath $gracePath -Force -ErrorAction SilentlyContinue }
        Write-RadarTunnelLog $root ("healthy url={0} edge=registered" -f $state.Url)
        Write-Output ("OK {0}" -f $state.Url)
        exit 0
    }

    $fatal = @('process_missing', 'url_missing', 'tunnel_retired') -contains $state.Reason
    if (-not $fatal) {
        # Edge registration can drop for tens of seconds during a network flap and
        # cloudflared retries on its own; only act when the outage persists.
        $age = 0
        if (Test-Path -LiteralPath $gracePath) {
            $since = (Get-Content -LiteralPath $gracePath -Raw -ErrorAction SilentlyContinue).Trim()
            try { $age = ([datetimeoffset]::UtcNow - [datetimeoffset]::Parse($since)).TotalSeconds } catch { $age = 0 }
        } else {
            Set-Content -LiteralPath $gracePath -Value ([datetimeoffset]::UtcNow.ToString('o')) -Encoding ascii
        }
        if ($age -lt $GraceSeconds) {
            Write-RadarTunnelLog $root ("degraded ({0}) for {1:n0}s, waiting for self-recovery" -f $state.Reason, $age)
            Write-Output ("WAIT {0}" -f $state.Reason)
            exit 0
        }
    }

    if ((Test-Path -LiteralPath $stampPath) -and
        ((Get-Date) - (Get-Item -LiteralPath $stampPath).LastWriteTime).TotalSeconds -lt $CooldownSeconds) {
        Write-RadarTunnelLog $root ("rebuild skipped by cooldown (reason={0})" -f $state.Reason)
        Write-Output 'COOLDOWN'
        exit 0
    }
    Set-Content -LiteralPath $stampPath -Value (Get-Date -Format o) -Encoding ascii

    Write-RadarTunnelLog $root ("rebuilding tunnel; reason={0} procs={1} url={2}" -f $state.Reason, $state.ProcessCount, $state.Url)
    # Never pipe the child's output through PowerShell here: cloudflared inherits
    # the stdout handle, the pipe never closes, and this guard - plus the
    # watchdog that called it - would hang forever. Use files and a bounded wait.
    $err = $null
    $startOut = Join-Path $root 'logs\tunnel-start.out.log'
    $startErr = Join-Path $root 'logs\tunnel-start.err.log'
    try {
        $sp = Start-Process -FilePath 'powershell.exe' `
            -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $startTunnel, '-Restart') `
            -WindowStyle Hidden -RedirectStandardOutput $startOut -RedirectStandardError $startErr -PassThru
        if (-not $sp.WaitForExit(300000)) { throw 'start-tunnel did not finish within 300s' }
        $startLines = @()
        foreach ($file in @($startOut, $startErr)) {
            if (Test-Path -LiteralPath $file) {
                $startLines += @(Get-Content -LiteralPath $file -ErrorAction SilentlyContinue | Where-Object { $_.Trim() })
            }
        }
        # Keep only actionable ASCII lines: a localized PowerShell error is
        # multi-line and shows up as mojibake in the shared watchdog log.
        $keep = @($startLines | Where-Object { $_ -match 'failed to request quick Tunnel|NEW https://|tunnel creation failed|quick tunnel attempt|Unable to establish|Registered tunnel connection' })
        if ($keep.Count -eq 0) {
            $keep = @($startLines | Where-Object { $_ -cmatch '^[\x00-\x7F]+$' } | Select-Object -Last 2)
        }
        foreach ($line in $keep) { Write-RadarTunnelLog $root ("start-tunnel: {0}" -f $line) }
    } catch { $err = $_.Exception.Message }
    if ($err) {
        Write-RadarTunnelLog $root ("rebuild command failed: {0}" -f $err)
        Write-Output 'FAIL rebuild-command'
        exit 1
    }

    # Wait for a registered edge connection, not just for a printed URL.
    $deadline = (Get-Date).AddSeconds(90)
    do {
        Start-Sleep -Seconds 3
        $state = Get-RadarTunnelState $root
        if ($state.Healthy) { break }
    } while ((Get-Date) -lt $deadline)

    if ($state.Healthy) {
        Remove-Item -LiteralPath $gracePath -Force -ErrorAction SilentlyContinue
        Write-RadarTunnelLog $root ("recovered; url={0}" -f $state.Url)
        Write-Output ("RECOVERED {0}" -f $state.Url)
        exit 0
    }
    Write-RadarTunnelLog $root ("rebuild did not reach registered state (last reason={0})" -f $state.Reason)
    Write-Output ("FAIL {0}" -f $state.Reason)
    exit 1
} finally {
    if ($lock) { $lock.Dispose() }
}
