"""Check baoku sort=2 / other tabs: depth and how many ids are new vs catalog."""
import asyncio
import re

import httpx
from sqlalchemy import select

from app.db import SessionLocal
from app.models import StoreListing

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with SessionLocal() as s:
        rows = (await s.execute(select(StoreListing.store_item_id).where(StoreListing.source == "qihoo360"))).scalars().all()
        known = set(rows)
    print("known 360 ids:", len(known))

    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        # binary search depth of sort=2
        lo, hi = 1, 2000
        while lo < hi:
            mid = (lo + hi) // 2
            r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 0, "page": mid, "sort": 2})
            n = len(re.findall(r'<li sid="(\d+)"', r.text))
            if n == 0:
                hi = mid
            else:
                lo = mid + 1
        print(f"sort=2 max pages ~= {lo - 1}")

        # sample ids across sort=2
        new_ids: set[str] = set()
        sample_pages = [1, 50, 100, 200, 300, lo - 1 if lo > 1 else 1]
        for pg in set(sample_pages):
            r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 0, "page": pg, "sort": 2})
            sids = set(re.findall(r'<li sid="(\d+)"', r.text))
            new_ids |= sids - known
        print(f"sort=2 sampled new ids: {len(new_ids)} sample={list(new_ids)[:5]}")

        # tab=装机必备 depth + new ids
        lo2, hi2 = 1, 2000
        while lo2 < hi2:
            mid = (lo2 + hi2) // 2
            r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 0, "page": mid, "tab": "装机必备"})
            n = len(re.findall(r'<li sid="(\d+)"', r.text))
            if n == 0:
                hi2 = mid
            else:
                lo2 = mid + 1
        print(f"tab=装机必备 max pages ~= {lo2 - 1}")
        new2: set[str] = set()
        for pg in set([1, 50, 100, lo2 - 1 if lo2 > 1 else 1]):
            r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 0, "page": pg, "tab": "装机必备"})
            new2 |= set(re.findall(r'<li sid="(\d+)"', r.text)) - known
        print(f"tab=装机必备 sampled new ids: {len(new2)} sample={list(new2)[:5]}")


if __name__ == "__main__":
    asyncio.run(main())