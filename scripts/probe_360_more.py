"""Probe 360 for more catalog channels: bapi category/list APIs, AI tab, game site."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        # 1) bapi search: does it have total beyond page 1? try pn deep
        for params in [{"keyword": "QQ", "size": 100, "pn": 1}, {"keyword": "QQ", "size": 100, "pn": 2},
                       {"keyword": "QQ", "size": 100, "pn": 5}]:
            r = await c.get("https://bapi.safe.360.cn/soft/search", params=params,
                            headers={"Referer": "https://baoku.360.cn/"})
            d = r.json()
            data = d.get("data") or {}
            print(f"search QQ pn={params['pn']}: total={data.get('total')} list={len(data.get('list') or [])}")

        # 2) bapi category/list endpoints?
        for path in ["soft/list", "soft/category", "soft/catlist", "soft/hot", "soft/top"]:
            r = await c.get(f"https://bapi.safe.360.cn/{path}", params={"catId": 0, "page": 1, "size": 50},
                            headers={"Referer": "https://baoku.360.cn/"})
            ct = r.headers.get("content-type", "")
            print(f"bapi {path}: {r.status_code} {ct[:25]} len={len(r.text)} body={r.text[:120]}")

        # 3) baoku AI zone tab
        r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 0, "page": 1, "tab": "AI专区"})
        sids = re.findall(r'<li sid="(\d+)"', r.text)
        print(f"tab=AI专区: items={len(sids)} first={sids[:3]}")

        # 4) game site 360game
        r = await c.get("https://360game.360.cn/")
        print(f"360game home: {r.status_code} len={len(r.text)}")


if __name__ == "__main__":
    asyncio.run(main())