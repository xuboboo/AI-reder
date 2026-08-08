"""Probe baoku.360.cn JS assets for the category/list API."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://baoku.360.cn/")
        scripts = sorted(set(re.findall(r'src=["\']([^"\']+\.js[^"\']*)["\']', r.text)))
        print("js files:")
        for s in scripts:
            print("  ", s)

        # try candidate category URLs directly
        cands = [
            "https://baoku.360.cn/soft/category/1",
            "https://baoku.360.cn/soft/category/2",
            "https://baoku.360.cn/soft/list/1",
            "https://baoku.360.cn/soft/list/2",
            "https://baoku.360.cn/soft/index/1",
            "https://baoku.360.cn/soft/1",
            "https://baoku.360.cn/soft/list?catId=1",
        ]
        for u in cands:
            try:
                rr = await c.get(u)
                print(f"{u} -> {rr.status_code} len={len(rr.text)}")
            except Exception as e:
                print(u, "ERR", e)


if __name__ == "__main__":
    asyncio.run(main())