"""Verify bapi info returns version for arbitrary softid."""
import asyncio
import json

import httpx
from sqlalchemy import select

from app.db import SessionLocal
from app.models import StoreListing

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(StoreListing.store_item_id, StoreListing.name)
            .where(StoreListing.source == "qihoo360", StoreListing.version_claimed.is_(None))
            .limit(3)
        )).all()
        ids = [r[0] for r in rows]
        print("sample missing-version ids:", ids)

    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        for sid in ids:
            r = await c.get("https://bapi.safe.360.cn/soft/info", params={"softid": sid})
            d = r.json()
            info = (d.get("data") or {}).get("info") or {}
            keys = list(info.keys())
            print(f"sid={sid} keys={keys[:15]}")
            print(f"  version={info.get('version')!r} name={info.get('softname')!r} date={info.get('date')!r}")


if __name__ == "__main__":
    asyncio.run(main())