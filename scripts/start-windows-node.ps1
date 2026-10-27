$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (!(Test-Path .venv\Scripts\python.exe)) { throw "请先运行 scripts\setup-windows.ps1" }
if (!(Test-Path .env)) { throw "缺少 .env，请复制 .env.example 并配置共享 PostgreSQL 与 NATS_URL" }
$python = (Resolve-Path .venv\Scripts\python.exe).Path
$root = (Get-Location).Path

Write-Host "启动 Windows 专用解析节点。该节点只消费 WinGet 任务。"
Start-Process -FilePath $python -ArgumentList '-m', 'app.service_launcher', '--module', 'app.workers.windows_worker', '--log-name', 'windows_worker' -WorkingDirectory $root -WindowStyle Hidden
Write-Host "Windows Worker 已启动。请在主服务的系统设置和任务中心查看心跳、重试与结果。"
