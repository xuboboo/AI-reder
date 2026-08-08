#!/usr/bin/env sh
set -eu
[ -f .env ] || { cp .env.example .env; echo 'Created .env. Replace every CHANGE_ME value before continuing.'; exit 1; }
alembic upgrade head
python -m app.cli bootstrap
exec uvicorn app.main:app --host 0.0.0.0 --port "${APP_PORT:-8000}"
