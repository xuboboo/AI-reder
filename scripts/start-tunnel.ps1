# start-tunnel.ps1 - 启动（或复用）Cloudflare 临时隧道，并把公网地址写入 logs\tunnel-url.txt
# 复用判据是"边缘已注册"，不是"进程还活着"。创建失败会重试，且绝不把
# api.trycloudflare.com 之类的失败链接当成隧道地址写进 url 文件。
param([switch]$Restart, [int]$Attempts = 3)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

$cloudflared = "C:\Program Files (x86)\cloudflared\cloudflared.exe"
if (-not (Test-Path $cloudflared)) { throw "未找到 cloudflared: $cloudflared，请先安装" }

$logsDir = Join-Path (Get-Location) "logs"
$urlFile = Join-Path $logsDir "tunnel-url.txt"
$tunnelLog = Join-Path $logsDir "tunnel.out.log"
$tunnelErrLog = Join-Path $logsDir "tunnel.err.log"
New-Item -ItemType Directory -Path $logsDir -Force | Out-Null

# 1) 复用判据是"隧道在 Cloudflare 边缘已注册"，不是进程还活着。
#    quick tunnel 可能被边缘回收（Unauthorized: Tunnel not found）而进程仍在，
#    只看进程会一直复用一个永远打不开的地址。
. (Join-Path $PSScriptRoot "tunnel-health.ps1")
$tunnelRunning = @(Get-RadarTunnelProcesses)
if (-not $Restart) {
    $state = Get-RadarTunnelState (Get-Location).Path
    if ($state.Healthy) {
        Write-Output "REUSE $($state.Url)"
        exit 0
    }
}

# 2) 清理残留 quick-tunnel 进程（避免端口/文件占用）
foreach ($p in $tunnelRunning) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
Remove-Item $urlFile -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1

# 3) 启动新隧道并轮询日志。cloudflared 只把"已创建"的地址放在框线行里；
#    失败时日志会出现 api.trycloudflare.com 等链接，必须用严格正则排除。
$urlPattern = '(?m)^\d{4}-\d{2}-\d{2}T[^|]*\|\s+(https://[a-z0-9-]+\.trycloudflare\.com)\s+\|'
$url = $null
for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
    Remove-Item $tunnelLog, $tunnelErrLog -Force -ErrorAction SilentlyContinue
    $proc = Start-Process -FilePath $cloudflared `
        -ArgumentList "tunnel", "--url", "http://127.0.0.1:8000", "--no-autoupdate", "--protocol", "http2" `
        -WindowStyle Hidden -RedirectStandardOutput $tunnelLog -RedirectStandardError $tunnelErrLog `
        -PassThru
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Seconds 1
        if (Test-Path $tunnelErrLog) {
            $content = Get-Content $tunnelErrLog -Raw -ErrorAction SilentlyContinue
            if ($content -match $urlPattern) { $url = $Matches[1]; break }
        }
        if ($proc.HasExited) { break }
    }
    if ($url) { break }
    # ASCII-only, no localized warning prefix: this line can land in watchdog.log
    Write-Output ("quick tunnel attempt {0}/{1} failed, retrying in 5s" -f $attempt, $Attempts)
    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 5
}
if (-not $url) { throw "tunnel creation failed after $Attempts attempt(s); see logs\tunnel.err.log" }

# 4) 等到边缘注册成功后再发布地址：未注册的地址对用户没有意义。
$deadline = (Get-Date).AddSeconds(45)
do {
    Start-Sleep -Seconds 2
    if (Test-RadarTunnelEdgeRegistered (Get-Location).Path) { break }
} while ((Get-Date) -lt $deadline)

Set-Content -Path $urlFile -Value $url -Encoding ascii
Write-Output "NEW $url"
