"""Check if batch requests get rate-limited: fetch 30 pages rapidly, count 200s."""
import asyncio

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
URLS = [f"https://pc.qq.com/detail/11/detail_{sid}.html" for sid in range(3131, 3161)]


async def main() -> None:
    sem = asyncio.Semaphore(10)
    ok = 0
    fail = 0

    async def one(client: httpx.AsyncClient, url: str) -> None:
        nonlocal ok, fail
        async with sem:
            try:
                r = await client.get(url, timeout=15)
                if r.status_code == 200 and len(r.text) > 5000:
                    ok += 1
                else:
                    fail += 1
            except Exception:
                fail += 1

    async with httpx.AsyncClient(
        timeout=20, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        limits=httpx.Limits(max_connections=10, max_keepalive_connections=10),
    ) as c:
        await asyncio.gather(*(one(c, u) for u in URLS))
    print(f"ok={ok} fail={fail}")


if __name__ == "__main__":
    asyncio.run(main())