"""Probe 360 softlist.php categories for all-category crawling."""
from __future__ import annotations

import re
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"


def main() -> None:
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}) as client:
        # Try softlist.php 
        r = client.get("https://open.soft.360.cn/softlist.php")
        Path("tmp/captures/_360_softlist.html").write_text(r.text, encoding="utf-8")
        soup = BeautifulSoup(r.text, "lxml")
        print("softlist title", soup.title.string[:80] if soup.title else "none")
        # find links
        cats = set()
        for a in soup.find_all("a", href=True):
            href = a.get("href") or ""
            txt = a.get_text(" ", strip=True)[:40]
            m = re.search(r"cat[=_]?(\d+|newest|all|rank)", href.lower())
            if m:
                cats.add((txt, href[:120]))
        print("360 links from softlist:")
        for t, h in sorted(cats)[:30]:
            print(" ", t.ljust(20), h)
        # Check newest.php for cat links
        r2 = client.get("https://open.soft.360.cn/newest.php")
        soup2 = BeautifulSoup(r2.text, "lxml")
        for a in soup2.find_all("a", href=True):
            href = a.get("href") or ""
            txt = a.get_text(" ", strip=True)[:60]
            m = re.search(r"cat[=_]?(\d+|newest|all|rank)", href.lower())
            if m:
                print("newest link", txt[:20].ljust(20), href[:120] if href else "none")


if __name__ == "__main__":
    main()