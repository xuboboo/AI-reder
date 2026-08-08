"""Inspect why 426 tencent items have no version: fetch one detail URL, print status."""
import asyncio
import re

import httpx
from sqlalchemy import select

from app.db import SessionLocal
from app.models import StoreListing

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(StoreListing.store_item_id, StoreListing.name, StoreListing.detail_url)
            .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None))
            .limit(5)
        )).all()
        for sid, name, url in rows:
            print(f"sid={sid} name={name!r} url={url!r}")

    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        for sid, name, url in rows:
            for cand in [url, f"https://pc.qq.com/detail/c0/detail_{sid}.html"]:
                if not cand:
                    continue
                r = await c.get(cand)
                title = re.search(r"<title>(.*?)</title>", r.text, re.S)
                print(f"  {cand} -> {r.status_code} title={title.group(1)[:60] if title else None} len={len(r.text)}")


if __name__ == "__main__":
    asyncio.run(main())