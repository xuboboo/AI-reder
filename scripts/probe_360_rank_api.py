"""Probe baoku.360.cn for category/rank JSON APIs usable for full enumeration."""
from __future__ import annotations

import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
H = {"User-Agent": UA, "Accept": "*/*", "Referer": "https://baoku.360.cn/"}

CANDIDATE_APIS = [
    # plausible list/rank endpoints on bapi
    ("https://bapi.safe.360.cn/soft/list", {"page": 1, "size": 50}),
    ("https://bapi.safe.360.cn/soft/rank", {"page": 1, "size": 50}),
    ("https://bapi.safe.360.cn/soft/hot", {"page": 1, "size": 50}),
    ("https://bapi.safe.360.cn/soft/new", {"page": 1, "size": 50}),
    ("https://bapi.safe.360.cn/soft/category", {"page": 1, "size": 50}),
    ("https://bapi.safe.360.cn/softmgrlist.php", {"page": 1}),
]


async def main() -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers=H) as c:
        # 1) homepage: collect referenced hosts/urls
        r = await c.get("https://baoku.360.cn/")
        print("home:", r.status_code, "len", len(r.text))
        hosts = sorted(set(re.findall(r"https?://([a-z0-9.-]*360[a-z0-9.-]*)", r.text)))
        print("hosts:", hosts)
        inline = re.findall(r"[\"'](https?://[^\"']*(?:list|rank|hot|new|cat|soft)[^\"']*)[\"']", r.text)
        for u in sorted(set(inline))[:25]:
            print("  url-ref:", u)

        # 2) try candidate json endpoints
        for url, params in CANDIDATE_APIS:
            try:
                rr = await c.get(url, params=params)
                body = rr.text[:200].replace("\n", " ")
                print("API", url, "->", rr.status_code, rr.headers.get("content-type"), "|", body[:120])
            except Exception as exc:
                print("API", url, "ERR", type(exc).__name__, str(exc)[:60])

        # 3) known baoku HTML routes (server-rendered?)
        for url in [
            "https://baoku.360.cn/soft",
            "https://baoku.360.cn/soft/cat/1",
            "https://baoku.360.cn/softlist/all",
            "https://baoku.360.cn/rank",
        ]:
            try:
                rr = await c.get(url)
                ids = set(re.findall(r"/soft/id/(\d+)", rr.text))
                print("HTML", url, "->", rr.status_code, "len", len(rr.text), "ids", len(ids))
            except Exception as exc:
                print("HTML", url, "ERR", type(exc).__name__, str(exc)[:60])


if __name__ == "__main__":
    asyncio.run(main())