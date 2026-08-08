"""Extract total pages per baoku category + check page=N behavior."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

CATS = [149, 150, 151, 153, 100000409, 157, 154, 155, 156, 152,
        158, 159, 100000186, 161, 162, 163, 165, 167, 168, 100000376, 169]


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 149})
        m = re.search(r"total\s*=\s*parseInt\('([^']+)'\)", r.text)
        print("catId=149 total:", m.group(1) if m else None)
        for cid in CATS[:5]:
            rr = await c.get("https://baoku.360.cn/soft/list", params={"catId": cid})
            mm = re.search(r"total\s*=\s*parseInt\('([^']+)'\)", rr.text)
            print(f"catId={cid} total={mm.group(1) if mm else '?'}")
        # page 999 of catId=149 -> empty?
        r999 = await c.get("https://baoku.360.cn/soft/list", params={"catId": 149, "page": 999})
        sids999 = re.findall(r'<li sid="(\d+)"', r999.text)
        print("page=999 items:", len(sids999))


if __name__ == "__main__":
    asyncio.run(main())