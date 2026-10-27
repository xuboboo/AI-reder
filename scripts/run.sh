#!/usr/bin/env sh
set -eu
[ -f .env ] || { cp .env.example .env; echo 'Created .env. Replace every CHANGE_ME value before continuing.'; exit 1; }
alembic upgrade head
python -m app.cli bootstrap
# Loopback only, matching start-windows.ps1: direct LAN/public exposure must
# go through a reverse proxy, never this dev server.
exec uvicorn app.entrypoint:app --host 127.0.0.1 --port "${APP_PORT:-8000}"
