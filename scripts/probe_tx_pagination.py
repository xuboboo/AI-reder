"""Verify Tencent pagination URL pattern c0-2.html vs c0-p2.html."""
import asyncio
import re

import httpx

RE = re.compile(r"/detail/(\d+)/detail_(\d+)\.html", re.I)


async def main() -> None:
    async with httpx.AsyncClient(
        timeout=20,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-CN,zh;q=0.9"},
    ) as c:
        for url in [
            "https://pc.qq.com/category/c0.html",
            "https://pc.qq.com/category/c0-2.html",
            "https://pc.qq.com/category/c0-3.html",
            "https://pc.qq.com/category/c0-100.html",
            "https://pc.qq.com/category/c1-2.html",
        ]:
            try:
                r = await c.get(url)
                ids = sorted({m.group(2) for m in RE.finditer(r.text)})
                print(f"{url} status={r.status_code} items={len(ids)} sample={ids[:5]}")
            except Exception as e:
                print(url, "ERR", e)


if __name__ == "__main__":
    asyncio.run(main())