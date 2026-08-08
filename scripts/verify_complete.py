"""Verify completeness: tencent extra categories, baoku end page, other tabs."""
import asyncio
import re

import httpx
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import StoreListing

DETAIL_RE = re.compile(r"/detail/(\d+)/detail_(\d+)\.html", re.I)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with SessionLocal() as s:
        rows = (await s.execute(select(StoreListing.source, func.count()).group_by(StoreListing.source))).all()
        print("catalog:", dict((a.value if hasattr(a, "value") else a, b) for a, b in rows))

    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        # Tencent: any categories beyond c18? (seed list only had c0..c18, c99)
        for cat in ["c19", "c20", "c30", "c50", "c100"]:
            r = await c.get(f"https://pc.qq.com/category/{cat}.html")
            n = len({m.group(2) for m in DETAIL_RE.finditer(r.text)})
            print(f"tx {cat}: {r.status_code} items={n}")

        # Baoku: is 453 the true end? deeper pages and other tab params
        for params in [
            {"catId": 0, "page": 500},
            {"catId": 0, "page": 453},
            {"catId": 0, "page": 1, "tab": "装机必备"},
            {"catId": 0, "page": 2, "tab": "装机必备"},
            {"catId": 0, "page": 100, "sort": 2},
        ]:
            rr = await c.get("https://baoku.360.cn/soft/list", params=params)
            sids = re.findall(r'<li sid="(\d+)"', rr.text)
            print(f"baoku {params} -> {len(sids)} first={sids[:2]}")


if __name__ == "__main__":
    asyncio.run(main())