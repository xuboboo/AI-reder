# start-nats.ps1 - 检查并启动本地 NATS Server（消息总线）
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

$natsExe = Join-Path (Get-Location) "tools\nats-server\nats-server.exe"
if (-not (Test-Path $natsExe)) {
    throw "未找到 nats-server: $natsExe，请先运行安装步骤下载 NATS Server"
}

# 已监听则直接复用
$listening = netstat -ano | Select-String "4222 .*LISTENING"
if ($listening) {
    Write-Output "NATS 已在运行"
    exit 0
}

# 生成本地配置（覆盖 JetStream 数据目录到项目内，避免写入 C:\data）
$conf = Get-Content (Join-Path (Get-Location) "data\nats\nats.conf") -Raw
$conf = $conf -replace "store_dir: /data", "store_dir: data/nats/js"
Set-Content (Join-Path (Get-Location) "logs\nats-local.conf") $conf -Encoding ascii

Start-Process -FilePath $natsExe `
    -ArgumentList "-c", "logs\nats-local.conf" `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path (Get-Location) "logs\nats.out.log") `
    -RedirectStandardError (Join-Path (Get-Location) "logs\nats.err.log")

for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Seconds 1
    if (netstat -ano | Select-String "4222 .*LISTENING") {
        Write-Output "NATS 已启动"
        exit 0
    }
}
throw "NATS 启动失败，请查看 logs\nats.err.log"