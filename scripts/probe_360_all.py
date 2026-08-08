"""Check open.soft.360.cn pagination and Baoku search API."""
from __future__ import annotations

import re
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
    for page in [1, 2, 5, 10, 20, 50]:
        r = c.get(f"https://open.soft.360.cn/newest.php?page={page}")
        s = BeautifulSoup(r.text, "lxml")
        rows = s.select("table tr")
        first_row = ""
        if rows:
            cells = rows[1].find_all(["td", "th"])
            first_row = [c.get_text(" ", strip=True)[:30] for c in cells]
        print(f"page={page}: len={len(r.text)} rows={len(rows)} first={first_row}")

    for cl in range(1, 8):
        r = c.get(f"https://open.soft.360.cn/newest.php?cl={cl}")
        s = BeautifulSoup(r.text, "lxml")
        rows = s.select("table tr")
        first_row = ""
        if rows:
            cells = rows[1].find_all(["td", "th"])
            first_row = [c.get_text(" ", strip=True)[:30] for c in cells]
        print(f"cl={cl}: len={len(r.text)} rows={len(rows)} first={first_row}")

    # Baoku APIs
    print("\n=== Baoku ===")
    r = c.get("https://baoku.360.cn/")
    apis = sorted(set(re.findall(r'https://baoku\.360\.cn/api[^"\'\s]+', r.text)))
    print(f"apis: {apis}")
    links = sorted(set(re.findall(r'"([^"]*soft[^"]*)"', r.text)))
    print(f"soft links: {links[:20]}")
    # check cat pages
    for cid in [1, 20, 30, 50]:
        r = c.get(f"https://baoku.360.cn/soft/category/{cid}")
        print(f"cat/{cid}: {r.status_code} len={len(r.text)} html={len(r.text) > 1000}")
    # Check search API
    for url in [
        "https://bapi.safe.360.cn/soft/search?keyword=QQ&page=1&size=20",
    ]:
        r = c.get(url, headers={"Referer": "https://baoku.360.cn/"})
        print(f"search: {r.status_code} json={r.headers.get('content-type','')[:30]} text={r.text[:200]}")
        data = r.json() if "json" in r.headers.get("content-type", "") else {}
        total = (((data or {}).get("data") or {}).get("total"))
        print(f"  total items: {total}")