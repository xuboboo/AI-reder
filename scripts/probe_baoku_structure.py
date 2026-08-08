"""Map baoku.360.cn homepage structure: nav links + embedded software ids."""
from __future__ import annotations

import asyncio
import re
import urllib.parse

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
H = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}

DL_RE = re.compile(r"softdl[^\"']*?/pcrj/setup(.+?)_(\d{4,})_\d+\.exe", re.I)
SOFTURL_RE = re.compile(r"href=\"(https?://baoku\.360\.cn/[^\"]*)\"", re.I)


def decode_name(raw: str) -> str:
    return urllib.parse.unquote(raw)


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers=H) as c:
        r = await c.get("https://baoku.360.cn/")
        items = {m.group(2): decode_name(m.group(1)) for m in DL_RE.finditer(r.text)}
        print("home dl items:", len(items))
        navs = sorted(set(SOFTURL_RE.findall(r.text)))
        print("baoku links:", len(navs))
        for u in navs[:40]:
            print("  ", u)

        # Visit a few nav pages and count server-rendered download items
        for url in navs[:12]:
            if "softdl" in url:
                continue
            try:
                rr = await c.get(url)
                got = {m.group(2) for m in DL_RE.finditer(rr.text)}
                print(f"NAV {url} -> {rr.status_code} len={len(rr.text)} items={len(got)}")
            except Exception as exc:
                print("NAV", url, "ERR", type(exc).__name__, str(exc)[:50])


if __name__ == "__main__":
    asyncio.run(main())