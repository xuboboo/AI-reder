# start-nats.ps1 - 检查并启动本地 NATS Server（消息总线）
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$root = Get-Location

$natsExe = Join-Path $root "tools\nats-server\nats-server.exe"
if (-not (Test-Path $natsExe)) {
    throw "未找到 nats-server: $natsExe，请先运行安装步骤下载 NATS Server"
}

$template = Join-Path $root "deploy\nats.conf"
if (-not (Test-Path $template)) {
    throw "未找到 NATS 配置模板: $template（deploy/nats.conf 应随仓库提供）"
}

function Get-DotEnvValue([string]$key, [string]$fallback = "") {
    # 从 .env 读取 KEY=VALUE（首个匹配行，去掉两侧引号）
    $line = Select-String -Path (Join-Path $root ".env") -Pattern ("^" + [regex]::Escape($key) + "\s*=\s*(.*)$") |
        Select-Object -First 1
    if (-not $line) { return $fallback }
    return $line.Matches[0].Groups[1].Value.Trim().Trim('"').Trim("'")
}

# 凭据来自 .env；NATS 服务端配置通过 $VAR 展开注入，缺一即启动失败（fail-fast）。
$env:NATS_PASSWORD = Get-DotEnvValue "NATS_PASSWORD"
$env:NATS_WORKER_PASSWORD = Get-DotEnvValue "NATS_WORKER_PASSWORD" $env:NATS_PASSWORD
$env:NATS_LISTEN_ADDRESS = Get-DotEnvValue "NATS_BIND_ADDRESS" "127.0.0.1"
$env:NATS_HTTP_ADDRESS = Get-DotEnvValue "NATS_MONITOR_BIND_ADDRESS" "127.0.0.1"
if (-not $env:NATS_PASSWORD) {
    throw ".env 缺少 NATS_PASSWORD —— 本地 NATS 已启用双账号鉴权（radar_system/radar_worker），请在 .env 中配置"
}

# 已监听则直接复用（TCP 连接探测，比 netstat 文本匹配可靠）
$probe = Test-NetConnection -ComputerName 127.0.0.1 -Port 4222 -InformationLevel Quiet -WarningAction SilentlyContinue
if ($probe) {
    Write-Output "NATS 已在运行"
    exit 0
}

# 生成本地配置（覆盖 JetStream 数据目录到项目内，避免写入 \data）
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
        Write-Output "NATS 已启动"
        exit 0
    }
}
throw "NATS 启动失败，请查看 logs\nats.err.log"
