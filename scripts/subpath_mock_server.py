"""Isolated audit server; only outbound side effects are replaced with fakes."""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

root=Path(sys.argv[2]).resolve()
assert root.name.startswith('radar-soft-audit-')
assert os.environ['DATABASE_URL']=='sqlite+aiosqlite:///'+(root/'audit.db').as_posix()

import app.api as api
import app.external_api as external
import app.heat_api as heat
import app.services.email_report as email_report
from app.timeutil import utcnow

async def fake_delivery(*args,**kwargs): return SimpleNamespace(status_code=200)
async def fake_url_check(*args,**kwargs): return None
async def fake_collector(*args,**kwargs): return None
async def fake_heat_worker(workspace_id):
    from sqlalchemy import update
    from app.db import SessionLocal
    from app.models import SoftwareHeatSettings
    async with SessionLocal() as session:
        await session.execute(update(SoftwareHeatSettings).where(SoftwareHeatSettings.workspace_id==workspace_id).values(running=False))
        await session.commit()
async def fake_probe(source,*args,**kwargs):
    return SimpleNamespace(source=source,success=True,state='healthy',http_status=200,latency_ms=1,
        parsed_records=1,error=None,detail_channel_success=True,detail_channel_error=None,next_probe_at=utcnow())
api.send_channel_config=fake_delivery
external.send_channel_config=fake_delivery
external.ensure_safe_source_url=fake_url_check
api.run_source_probe=fake_probe
api.run_collector=fake_collector
heat._run_background=fake_heat_worker
email_report.send_report_email=fake_delivery

import uvicorn
uvicorn.run('app.entrypoint:app',host='127.0.0.1',port=int(sys.argv[1]),log_level='warning')
