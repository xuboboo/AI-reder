import sqlite3
import random
import re
import httpx

conn = sqlite3.connect('data/radar.db')
rows = conn.execute(
    "SELECT detail_url FROM store_listings WHERE source='qihoo360' AND detail_url IS NOT NULL AND detail_url != ''"
).fetchall()
conn.close()

random.seed(42)
sample = random.sample(rows, min(30, len(rows)))

async def check():
    async with httpx.AsyncClient(
        timeout=15, follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
    ) as client:
        for (url,) in sample:
            try:
                r = await client.get(url)
                final = str(r.url)
                is404 = "404" in final or r.status_code == 404
                print(f"{r.status_code}  final={final[:80]}  {'<<< 404!' if is404 else ''}")
            except Exception as e:
                print(f"ERR  {url[:80]}  {type(e).__name__}")

import asyncio
asyncio.run(check())