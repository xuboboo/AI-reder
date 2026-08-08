"""Classify the final missing-version items: live-but-versionless vs 404."""
import asyncio
import re

import httpx
from sqlalchemy import select

from app.db import SessionLocal
from app.models import StoreListing

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with SessionLocal() as s:
        t_rows = (await s.execute(
            select(StoreListing.store_item_id, StoreListing.name, StoreListing.detail_url)
            .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None))
            .limit(20)
        )).all()
        q_rows = (await s.execute(
            select(StoreListing.store_item_id, StoreListing.name)
            .where(StoreListing.source == "qihoo360", StoreListing.version_claimed.is_(None))
            .limit(20)
        )).all()
    print(f"sample tencent missing: {len(t_rows)}, qihoo360 missing: {len(q_rows)}")

    async with httpx.AsyncClient(timeout=12, follow_redirects=True, headers={"User-Agent": UA}) as c:
        live = 0
        dead = 0
        for sid, name, url in t_rows:
            try:
                r = await c.get(url)
                title = re.search(r"<title>(.*?)</title>", r.text, re.S)
                t = (title.group(1) if title else "")[:20]
                if "404" in t or len(r.text) < 1000:
                    dead += 1
                else:
                    live += 1
                    print(f"  TX live: sid={sid} {name!r} title={t}")
            except Exception:
                dead += 1
        print(f"tencent sample: live={live} dead404={dead}")

        live = 0
        dead = 0
        for sid, name in q_rows:
            try:
                r = await c.get("https://bapi.safe.360.cn/soft/info", params={"softid": sid},
                                headers={"Referer": "https://baoku.360.cn/"})
                info = ((r.json() or {}).get("data") or {}).get("info") or {}
                if info:
                    live += 1
                    print(f"  QH live-no-version: sid={sid} {name!r} keys={list(info.keys())[:8]}")
                else:
                    dead += 1
            except Exception:
                dead += 1
        print(f"qihoo360 sample: live={live} empty={dead}")


if __name__ == "__main__":
    asyncio.run(main())