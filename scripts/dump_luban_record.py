"""Dump one full record from luban API to see all available fields."""
import asyncio
import json

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
URL = "https://luban.m.qq.com/api/public/softReportApi/getSoftList"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get(URL, params={"c": 0, "sort": 0, "offset": 0, "limit": 3, "noplugin": 0})
        data = r.json()
        print("top-level keys:", list(data.keys()))
        for item in data.get("list", []):
            print(json.dumps(item, ensure_ascii=False, indent=1)[:800])


if __name__ == "__main__":
    asyncio.run(main())