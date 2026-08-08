"""Probe baoku.360.cn soft/list pagination for a real category."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

CATS = [149, 150, 151, 153, 100000409, 157, 154, 155, 156, 152,
        158, 159, 100000186, 161, 162, 163, 165, 167, 168, 100000376, 169]


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 149})
        text = r.text
        sids = re.findall(r'<li sid="(\d+)"', text)
        print("catId=149 items on page:", len(sids), "sample:", sids[:5])

        # find total count / page info
        for m in re.finditer(r"(共|总数|页|page|total|count)[^<>]{0,60}", text):
            pass
        hints = re.findall(r"(?i)(?:total|count|page|pages|共\s*\d+)[^\"<]{0,40}", text)
        print("hints:", hints[:10])

        # try pagination params
        for params in [{"catId": 149, "page": 2}, {"catId": 149, "pn": 2},
                       {"catId": 149, "pageNo": 2}, {"catId": 149, "offset": 30},
                       {"catId": 149, "page": 2, "tab": "热门排行"}]:
            rr = await c.get("https://baoku.360.cn/soft/list", params=params)
            ss = re.findall(r'<li sid="(\d+)"', rr.text)
            print(f"params={params} -> {rr.status_code} len={len(rr.text)} items={len(ss)} first={ss[:3]}")


if __name__ == "__main__":
    asyncio.run(main())