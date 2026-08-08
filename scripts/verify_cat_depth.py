"""Verify: (1) tencent c0 deep pages still have content, (2) baoku categories
are the same list or distinct."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
TXDETAIL = re.compile(r"/detail/(\d+)/detail_(\d+)\.html", re.I)


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        # 1) tencent c0 deep pages
        for pg in [5, 10, 20, 50, 100, 200, 400, 500]:
            url = f"https://pc.qq.com/category/c0-{pg}.html"
            r = await c.get(url)
            n = len({m.group(2) for m in TXDETAIL.finditer(r.text)})
            print(f"tx c0-{pg}: status={r.status_code} items={n}")

        # 2) baoku: same list across categories?
        for cid in [0, 149, 150, 153]:
            r = await c.get("https://baoku.360.cn/soft/list", params={"catId": cid, "page": 1})
            sids = re.findall(r'<li sid="(\d+)"', r.text)[:10]
            print(f"baoku catId={cid} page1 first10: {sids}")


if __name__ == "__main__":
    asyncio.run(main())