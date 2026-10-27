"""Execute one import worker task against an isolated audit SQLite database."""
import asyncio, os, sys
from pathlib import Path
from app.config import get_settings
from app.db import SessionLocal
from app.importer import process_import_task
from app.models import TaskRecord, TaskStatus

async def main():
    root=Path(sys.argv[2]).resolve()
    assert root.name.startswith('radar-soft-audit-')
    assert get_settings().database_url == 'sqlite+aiosqlite:///'+(root/'audit.db').as_posix()
    async with SessionLocal() as session:
        task=await session.get(TaskRecord,sys.argv[1])
        assert task and task.task_type=='library.import'
        outcome=await process_import_task(session,task)
        assert outcome['errors']==0,outcome
        task=await session.get(TaskRecord,sys.argv[1])
        task.status=TaskStatus.SUCCEEDED
        await session.commit()
asyncio.run(main())
