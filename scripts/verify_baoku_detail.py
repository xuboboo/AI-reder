"""Verify baoku detail pages resolve for our sids."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://baoku.360.cn/soft/show/appid/100923")
        t = re.search(r"<title>(.*?)</title>", r.text, re.S)
        print("detail 100923:", r.status_code, len(r.text), "title:", t.group(1)[:50] if t else "?")


if __name__ == "__main__":
    asyncio.run(main())