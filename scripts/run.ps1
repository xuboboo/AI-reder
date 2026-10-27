$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (!(Test-Path .env)) {
  Copy-Item .env.example .env
  throw "已生成 .env。请先替换所有 CHANGE_ME 配置后重新运行。"
}
if (!(Test-Path .venv\Scripts\python.exe)) { throw "请先运行 scripts\setup-windows.ps1" }
& .\.venv\Scripts\python.exe -m alembic upgrade head
& .\.venv\Scripts\python.exe -m app.cli bootstrap
# Loopback only, matching start-windows.ps1: direct LAN/public exposure must
# go through a reverse proxy (or start-tunnel.ps1), never this dev server.
& .\.venv\Scripts\python.exe -m uvicorn app.entrypoint:app --host 127.0.0.1 --port 8000
