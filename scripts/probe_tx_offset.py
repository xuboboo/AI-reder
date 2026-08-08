"""Probe tencent: deep pages vs offset param; find where 36438 items live."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
DETAIL_RE = re.compile(r"/detail/(\d+)/detail_(\d+)\.html", re.I)


async def probe(client: httpx.AsyncClient, url: str, label: str) -> None:
    try:
        r = await client.get(url)
        ids = set(m.group(2) for m in DETAIL_RE.finditer(r.text))
        has_total = "data-total" in r.text
        print(f"{label}: status={r.status_code} items={len(ids)} has_total={has_total} len={len(r.text)}")
    except Exception as e:
        print(f"{label}: ERR {e}")


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        # deep page urls
        for pg in [563, 600, 700, 800, 900, 1000, 1301]:
            await probe(c, f"https://pc.qq.com/category/c0-{pg}.html", f"c0-{pg}")
        # offset-style urls
        await probe(c, "https://pc.qq.com/category/c0.html?offset=28", "c0?offset=28")
        await probe(c, "https://pc.qq.com/category/c0.html?offset=28&limit=28", "c0?offset=28&limit=28")
        await probe(c, "https://pc.qq.com/category/c0.html?page=2", "c0?page=2")
        await probe(c, "https://pc.qq.com/category/c0.html?p=2", "c0?p=2")
        # maybe the -N page max is 562 but there is a different suffix
        await probe(c, "https://pc.qq.com/category/c0-563.html", "c0-563")
        await probe(c, "https://pc.qq.com/category/c0_563.html", "c0_563")


if __name__ == "__main__":
    asyncio.run(main())