"""Expand catalog: fix msstore scheduling, add all tencent/360 URLs, force-run collectors."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# 1) Discover Tencent category pages
print("=== Tencent Categories ===")
with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
    home = c.get("https://pc.qq.com/category/c0.html")
    home_soup = BeautifulSoup(home.text, "lxml")
    # category links
    cats = set()
    for a in home_soup.find_all("a", href=True):
        m = re.search(r"/category/(c\d+)\.html", a["href"])
        if m:
            cats.add(m.group(1))
        m = re.search(r"category=(c\d+)", a["href"])
        if m:
            cats.add(m.group(1))
    print("categories:", sorted(cats))
    # sidebar nav items
    for link in home_soup.select("a[href*='category']"):
        href = link.get("href", "")
        text = link.get_text(strip=True)
        m = re.search(r"category[=/]?(c\d+)", href)
        if m:
            print(f"  {m.group(1)}: {text[:30]}")
        elif re.search(r"c\d+", href):
            print(f"  {href[:60]}: {text[:30]}")

    # 2) 360 category pages
    print("\n=== 360 Categories ===")
    for url in ["https://open.soft.360.cn/", "https://baoku.360.cn/"]:
        try:
            resp = c.get(url)
            soup = BeautifulSoup(resp.text, "lxml")
            links = [
                a.get("href")
                for a in soup.find_all("a", href=True)
                if re.search(r"(category|cat|class|fenlei|newest|soft)", str(a.get("href")), re.I)
            ]
            print(f"{url}: {len(links)} links")
            for link in links[:25]:
                print(f"  {link[:100]}")
        except Exception as exc:
            print(f"{url} fail: {exc}")

    # 3) msstore probe to verify winget works
    print("\n=== MS Store winget probe ===")
    import subprocess
    r = subprocess.run(
        ["winget", "search", "--query", "a", "--source", "msstore", "--count", "3",
         "--accept-source-agreements", "--disable-interactivity"],
        capture_output=True, text=True, timeout=30
    )
    print("status:", r.returncode)
    print("stdout:", r.stdout[:300])
    print("stderr:", r.stderr[:200])