$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (!(Test-Path .venv\Scripts\python.exe)) { throw "请先运行 scripts\setup-windows.ps1" }
if (!(Test-Path .env)) { throw "缺少 .env，请复制 .env.example 并配置共享 PostgreSQL 与 NATS_URL" }
$python = (Resolve-Path .venv\Scripts\python.exe).Path
$root = (Get-Location).Path

function Get-DotEnvValue([string]$Name) {
  $line = Get-Content .env | Where-Object { $_ -match "^$Name=" } | Select-Object -Last 1
  if (!$line) { return "" }
  return ($line -split "=", 2)[1].Trim().Trim('"')
}

Write-Host "启动 Windows 专用解析节点。该节点只消费 WinGet / Microsoft Store 任务。"
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; & '$python' -m app.workers.windows_worker"
if ((Get-DotEnvValue "MSSTORE_ENABLED").ToLowerInvariant() -eq "true") {
  Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$root'; & '$python' -m app.scheduler"
  Write-Host "已同时启动 Microsoft Store 目录采集调度器。建议该节点将 TENCENT_ENABLED/QIHOO360_ENABLED 设为 false。"
}
Write-Host "Windows Worker 已启动。请在主服务的系统设置和任务中心查看心跳、重试与结果。"
