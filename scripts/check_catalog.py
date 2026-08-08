import asyncio
from sqlalchemy import select, func
from app.db import SessionLocal
from app.models import StoreListing
async def m():
    async with SessionLocal() as s:
        c = await s.scalar(select(func.count()).select_from(StoreListing))
        print(f"catalog total: {c}")
        for row in (await s.execute(select(StoreListing.source, func.count()).group_by(StoreListing.source))).all():
            print(f"  {row[0]}: {row[1]}")
asyncio.run(m())