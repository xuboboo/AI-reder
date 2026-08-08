"""Check if baoku sort=2/3 yields different items, and tencent with polite pacing."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        base = await c.get("https://baoku.360.cn/soft/list", params={"catId": 0, "page": 1})
        base_sids = set(re.findall(r'<li sid="(\d+)"', base.text))
        for sort in [2, 3]:
            r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 0, "page": 1, "sort": sort})
            sids = set(re.findall(r'<li sid="(\d+)"', r.text))
            print(f"sort={sort}: page1 new={len(sids - base_sids)} sample={list(sids - base_sids)[:5]}")
        # tencent: polite single request
        r2 = await c.get("https://pc.qq.com/category/c0-11.html")
        n = len({m.group(2) for m in re.finditer(r"/detail/(\d+)/detail_(\d+)\.html", r2.text)})
        print(f"tx c0-11 single: status={r2.status_code} items={n}")


if __name__ == "__main__":
    asyncio.run(main())