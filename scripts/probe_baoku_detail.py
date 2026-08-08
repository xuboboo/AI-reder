"""Probe baoku detail page for version info + count missing versions."""
import asyncio
import re

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import StoreListing

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with SessionLocal() as s:
        q_no = await s.scalar(
            select(func.count()).select_from(StoreListing)
            .where(StoreListing.source == "qihoo360", StoreListing.version_claimed.is_(None))
        )
        t_no = await s.scalar(
            select(func.count()).select_from(StoreListing)
            .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None))
        )
        q_total = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360"))
        t_total = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent"))
        print(f"360: {q_no}/{q_total} missing version")
        print(f"tencent: {t_no}/{t_total} missing version")
        # sample a missing-version 360 item to probe its detail page
        row = (await s.execute(
            select(StoreListing).where(StoreListing.source == "qihoo360", StoreListing.version_claimed.is_(None)).limit(1)
        )).scalar_one()
        print("sample 360 item:", row.store_item_id, row.name)

    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        for url in [
            f"https://baoku.360.cn/soft/show/appid/{row.store_item_id}",
            f"https://baoku.360.cn/soft/detail/{row.store_item_id}",
        ]:
            try:
                r = await c.get(url)
                text = r.text
                print(f"=== {url} status={r.status_code} len={len(text)}")
                soup = BeautifulSoup(text, "lxml")
                # look for version-ish text
                for m in re.finditer(r"[vV]?(\d+\.\d+(?:\.\d+){0,3}(?:[-.][a-zA-Z0-9]+)?)", soup.get_text(" ", strip=True)):
                    print("  version-like:", m.group(0))
                for sel in ['[class*="version"]', '[class*="Version"]', "li", "td"]:
                    for node in soup.select(sel)[:5]:
                        t = node.get_text(" ", strip=True)[:60]
                        if "版本" in t or re.search(r"\d+\.\d+", t):
                            print("  node:", t)
            except Exception as e:
                print(url, "ERR", e)


if __name__ == "__main__":
    asyncio.run(main())