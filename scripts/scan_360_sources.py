"""Probe 360 software listing sites for all available category/list pages."""
from __future__ import annotations

import re
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "tmp" / "captures"
HERE.mkdir(parents=True, exist_ok=True)


def main() -> None:
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}) as c:
        # 1) baoku.360.cn - categories
        print("=== Baoku 360 categories ===")
        r = c.get("https://baoku.360.cn/")
        H = HERE / "_baoku_home.html"
        H.write_text(r.text, encoding="utf-8")
        s = BeautifulSoup(r.text, "lxml")
        # Find all category links
        cats = set()
        for a in s.find_all("a", href=True):
            href = a["href"]
            text = a.get_text(strip=True)[:30]
            if re.search(r"(category|class|fenlei|cat|type|topic|tag)", href, re.I):
                cats.add(href.partition("?")[0])
                print(f"  {text:20s} {href[:120]}")
        print(f"  {len(cats)} unique cats")

        # Find soft list pages
        for a in s.find_all("a", href=True):
            href = a["href"]
            if re.search(r"/(soft|app|detail|show|info)/", href, re.I):
                print(f"  soft link: {href[:120]}")

        # 2) Baoku search by letter
        print("\n=== Baoku 360 by letter ===")
        found_items = 0
        for letter in "abcdefghijklmnopqrstuvwxyz":
            try:
                r = c.get(f"https://baoku.360.cn/soft/searchbyinitial/{letter}")
                if r.status_code == 200 and len(r.text) > 500:
                    count = r.text.count("softid") if "softid" in r.text else len(r.text)
                    found_items += 1
                    print(f"  {letter}: ok, len={len(r.text)}")
                    s2 = BeautifulSoup(r.text, "lxml")
                    # Find number of soft items
                    for cls in ["soft-item", "soft-item-box", "item", "list-item", "software-item"]:
                        items = s2.select(f".{cls}")
                        if items:
                            print(f"    {cls}: {len(items)} items")
                            break
                else:
                    print(f"  {letter}: {r.status_code}")
            except Exception as exc:
                print(f"  {letter}: fail {exc}")

        # 3) Try 360 category by ID (like baoku.360.cn/soft/category/XX)
        print("\n=== Baoku category IDs ===")
        for cat_id in range(1, 30):
            try:
                r = c.get(f"https://baoku.360.cn/soft/category/{cat_id}")
                if r.status_code == 200:
                    print(f"  cat {cat_id}: ok, len={len(r.text)}")
                    if "404" not in r.text[:500] and "没有找到" not in r.text:
                        H2 = HERE / f"_baoku_cat_{cat_id}.html"
                        H2.write_text(r.text, encoding="utf-8")
            except Exception as exc:
                print(f"  cat {cat_id}: {exc}")

        # 4) open.soft.360.cn has more pages?
        print("\n=== Open 360 pages ===")
        for page in ["newest.php?page=1", "newest.php?page=2", "newest.php?page=3", "newest.php?cl=1", "newest.php?cl=2", "newest.php?cl=3", "newest.php?cl=4", "newest.php?page=1&cl=1"]:
            url = f"https://open.soft.360.cn/{page}"
            try:
                r = c.get(url)
                print(f"  {page}: {r.status_code}, len={len(r.text)}")
            except Exception as exc:
                print(f"  {page}: {exc}")

        # 5) Direct parse of baoku categories
        print("\n=== Baoku nav categories ===")
        for nav in s.select("a[class*='nav']"):
            text = nav.get_text(strip=True)
            href = nav.get("href", "")
            if text:
                print(f"  {text[:20]:20s} {href[:100]}")
        for nav in s.select("[class*='category'] a, [class*='fenlei'] a"):
            text = nav.get_text(strip=True)
            href = nav.get("href", "")
            if text:
                print(f"  cat-nav: {text[:20]:20s} {href[:100]}")


if __name__ == "__main__":
    main()