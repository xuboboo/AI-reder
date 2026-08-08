"""Probe baoku.360.cn: category links + search total count."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://baoku.360.cn/")
        links = sorted(set(re.findall(r'href=["\']([^"\']+)["\']', r.text)))
        cats = [u for u in links if any(k in u for k in ("category", "cate", "soft", "list", "game"))]
        print("category-ish links:")
        for u in cats[:40]:
            print("  ", u)

        r2 = await c.get(
            "https://bapi.safe.360.cn/soft/search",
            params={"keyword": "QQ", "size": 100, "pn": 1},
            headers={"Referer": "https://baoku.360.cn/"},
        )
        try:
            d = r2.json()
            data = d.get("data") or {}
            print("search total:", data.get("total"), "list len:", len(data.get("list") or []))
        except Exception as e:
            print("search err", e, r2.text[:200])


if __name__ == "__main__":
    asyncio.run(main())