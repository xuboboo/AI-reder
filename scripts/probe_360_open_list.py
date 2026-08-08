"""Probe open.soft.360.cn server-rendered listing pagination."""
from __future__ import annotations

import asyncio
import re
import urllib.parse

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
H = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}

# filename pattern: setup<name>_<softid>_<build>.exe (name is URL-encoded UTF-8)
DL_RE = re.compile(r"softdl[^\"']*?/pcrj/setup(.+?)_(\d{4,})_\d+\.exe", re.I)
HREF_RE = re.compile(r"href=\"([^\"]+)\"", re.I)


def decode_name(raw: str) -> str:
    try:
        return urllib.parse.unquote(raw)
    except Exception:
        return raw


async def main() -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers=H) as c:
        urls = [
            "https://open.soft.360.cn/newest.php",
            "https://open.soft.360.cn/newest.php?page=2",
            "https://open.soft.360.cn/newest.php?p=2",
            "https://open.soft.360.cn/newest_2.php",
            "https://open.soft.360.cn/newest_2.html",
            "https://open.soft.360.cn/index.php",
        ]
        seen_by_url = {}
        for url in urls:
            try:
                r = await c.get(url)
                final = str(r.url)
                items = {m.group(2): decode_name(m.group(1)) for m in DL_RE.finditer(r.text)}
                hrefs = [h for h in HREF_RE.findall(r.text) if "soft" in h or "page" in h.lower()]
                seen_by_url[url] = set(items)
                print(f"{url}\n  -> {r.status_code} final={final} len={len(r.text)} dl_items={len(items)}")
                if items:
                    sample = list(items.items())[:3]
                    print("  sample:", [(sid, n[:20]) for sid, n in sample])
                if hrefs:
                    print("  hrefs:", hrefs[:8])
            except Exception as exc:
                print(url, "ERR", type(exc).__name__, str(exc)[:60])
        a = seen_by_url.get("https://open.soft.360.cn/newest.php", set())
        b = seen_by_url.get("https://open.soft.360.cn/newest.php?page=2", set())
        if a and b:
            print("page1 vs page2: overlap", len(a & b), "p2-only", len(b - a))


if __name__ == "__main__":
    asyncio.run(main())