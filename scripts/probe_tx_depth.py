"""Probe Tencent category page depth: find where each category ends."""
import asyncio
import re

import httpx

RE = re.compile(r"/detail/(\d+)/detail_(\d+)\.html", re.I)
CATS = [f"c{i}" for i in range(19)] + ["c99"]


async def main() -> None:
    async with httpx.AsyncClient(
        timeout=20,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-CN,zh;q=0.9"},
    ) as c:
        # find the total-count hint on page 1 of a category
        r = await c.get("https://pc.qq.com/category/c0.html")
        m = re.search(r"共\s*([\d,]+)\s*条|总数[：:]\s*([\d,]+)\s*条|(\d+)\s*款", r.text)
        print("c0 count hint:", m.group(0) if m else None)
        # binary-search the depth of a few categories
        for cat in ["c0", "c1", "c18", "c99"]:
            lo, hi = 1, 2048
            # find first empty page
            while lo < hi:
                mid = (lo + hi) // 2
                url = f"https://pc.qq.com/category/{cat}-{mid}.html" if mid > 1 else f"https://pc.qq.com/category/{cat}.html"
                try:
                    rr = await c.get(url)
                    n = len({m.group(2) for m in RE.finditer(rr.text)})
                except Exception:
                    n = 0
                if n == 0:
                    hi = mid
                else:
                    lo = mid + 1
            print(f"{cat} max pages ~= {lo - 1} (approx {28 * (lo - 1)} items if unique)")


if __name__ == "__main__":
    asyncio.run(main())