# start-tunnel.ps1 - 启动（或复用）Cloudflare 临时隧道，并把公网地址写入 logs\tunnel-url.txt
param([switch]$Restart)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

$cloudflared = "C:\Program Files (x86)\cloudflared\cloudflared.exe"
if (-not (Test-Path $cloudflared)) { throw "未找到 cloudflared: $cloudflared，请先安装" }

$logsDir = Join-Path (Get-Location) "logs"
$urlFile = Join-Path $logsDir "tunnel-url.txt"
$tunnelLog = Join-Path $logsDir "tunnel.out.log"
$tunnelErrLog = Join-Path $logsDir "tunnel.err.log"
New-Item -ItemType Directory -Path $logsDir -Force | Out-Null

# 1) 本地判断复用：cloudflared quick-tunnel 进程活着 且 已有合法地址 -> 直接复用。
#    不做联网检查（国内网络下 DNS/连接阶段不可控，会拖慢启动）。
$tunnelRunning = @(
    Get-CimInstance Win32_Process -Filter "Name like '%cloudflared%'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match "tunnel --url" }
)
if (Test-Path $urlFile) {
    $existing = (Get-Content $urlFile -Raw).Trim()
    if (-not $Restart -and $existing -match "https://[a-z0-9-]+\.trycloudflare\.com" -and $tunnelRunning.Count -gt 0) {
        Write-Output "REUSE $existing"
        exit 0
    }
}

# 2) 清理残留 quick-tunnel 进程（避免端口/文件占用）
foreach ($p in $tunnelRunning) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
Remove-Item $urlFile -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1

# 3) 启动新隧道：后台进程，输出写入日志文件
$proc = Start-Process -FilePath $cloudflared `
    -ArgumentList "tunnel", "--url", "http://127.0.0.1:8000", "--no-autoupdate", "--protocol", "http2" `
    -WindowStyle Hidden -RedirectStandardOutput $tunnelLog -RedirectStandardError $tunnelErrLog `
    -PassThru

# 4) 轮询日志直到拿到 URL（最多 60 秒）。cloudflared 日志走 stderr。
$url = $null
for ($i = 0; $i -lt 60; $i++) {
    Start-Sleep -Seconds 1
    foreach ($logPath in @($tunnelLog, $tunnelErrLog)) {
        if (Test-Path $logPath) {
            $content = Get-Content $logPath -Raw -ErrorAction SilentlyContinue
            if ($content -match "https://[a-z0-9-]+\.trycloudflare\.com") {
                $url = $Matches[0]
                break
            }
        }
    }
    if ($url) { break }
    if ($proc.HasExited) { break }
}
if (-not $url) { throw "隧道启动失败，请查看 logs\tunnel.err.log" }
Set-Content -Path $urlFile -Value $url -Encoding ascii
Write-Output "NEW $url"
