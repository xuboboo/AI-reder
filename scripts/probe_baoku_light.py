"""Probe lightweight baoku/bapi APIs for version by softid."""
import asyncio

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SID = "100923"


async def main() -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        cands = [
            ("bapi search by name", "https://bapi.safe.360.cn/soft/search", {"keyword": "360安全浏览器", "size": 100, "pn": 1}),
            ("bapi detail", "https://bapi.safe.360.cn/soft/detail", {"softid": SID}),
            ("bapi info", "https://bapi.safe.360.cn/soft/info", {"softid": SID}),
            ("baoku api soft", "https://baoku.360.cn/api/soft/info", {"id": SID}),
            ("baoku api detail", "https://baoku.360.cn/api/soft/detail", {"appid": SID}),
        ]
        for name, url, params in cands:
            try:
                r = await c.get(url, params=params, headers={"Referer": "https://baoku.360.cn/"})
                ct = r.headers.get("content-type", "")
                body = r.text[:300] if "json" in ct else f"(html {len(r.text)})"
                print(f"{name}: {r.status_code} {ct[:30]} {body}")
            except Exception as e:
                print(f"{name}: ERR {e}")


if __name__ == "__main__":
    asyncio.run(main())