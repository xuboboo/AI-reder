"""Sample high-range tencent ids: do detail pages exist beyond the 562-page list?
Also compare zero-padded page URLs."""
import asyncio
import random
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        # zero-padded variants
        for pg in [1, 2, 99]:
            r = await c.get(f"https://pc.qq.com/category/c0-{pg:02d}.html")
            n = len({m.group(2) for m in re.finditer(r"/detail/(\d+)/detail_(\d+)\.html", r.text)})
            print(f"c0-{pg:02d}: {r.status_code} items={n}")
        # sample random ids across the 0..36438 range and check detail availability
        random.seed(7)
        ids = random.sample(range(20000, 36439), 25)
        alive = 0
        dead = 0
        for i in ids:
            r = await c.get(f"https://pc.qq.com/detail/c0/detail_{i}.html")
            title = re.search(r"<title>(.*?)</title>", r.text, re.S)
            t = (title.group(1) if title else "")[:15]
            if "404" in t or len(r.text) < 2000:
                dead += 1
            else:
                alive += 1
                print(f"  ALIVE id={i} title={t}")
        print(f"random 20000-36438: alive={alive} dead404={dead}")


if __name__ == "__main__":
    asyncio.run(main())