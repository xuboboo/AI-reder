$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (!(Test-Path .env)) {
  Copy-Item .env.example .env
  Write-Host "已生成 .env，请替换所有 CHANGE_ME 配置。"
}
if (!(Test-Path .venv)) { py -3.12 -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
& .\.venv\Scripts\python.exe -m alembic upgrade head
& .\.venv\Scripts\python.exe -m app.cli bootstrap
Write-Host "安装完成。编辑 .env 后运行 scripts\start-windows.ps1"
