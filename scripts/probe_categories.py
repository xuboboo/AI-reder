"""Explore Tencent and 360 store category coverage and page depth."""
from __future__ import annotations

import re
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"


def main() -> None:
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}) as client:
        # Tencent categories: extract from homepage
        home = client.get("https://pc.qq.com/")
        home.encoding = "utf-8"
        soup = BeautifulSoup(home.text, "lxml")
        cats = set()
        for a in soup.find_all("a", href=True):
            href = a.get("href") or ""
            m = re.search(r"/category/(c\d+)", href)
            if m:
                cats.add(m.group(1))
            # also nav/ links
            m = re.search(r"cat=(\w+)", href)
            if m:
                cats.add(m.group(1))
        print("tencent categories from home:", sorted(cats))

        # also check recent popular
        cats2 = set()
        for a in soup.find_all("a", href=True):
            href = a.get("href") or ""
            txt = a.get_text(" ", strip=True)[:40]
            m = re.search(r"/(?:category/)?(c\d+)", href)
            if m:
                cats2.add(m.group(1))
        print("tencent category paths:", sorted(cats2))

        # Check home page JS bundles for hidden API / categories
        scripts = soup.find_all("script", src=True)
        for s in scripts:
            src = s.get("src") or ""
            if "config" in src or "init" in src or "category" in src:
                js_url = "https://pc.qq.com" + src if src.startswith("/") else src
                try:
                    js = client.get(js_url).text
                    found = re.findall(r"(c\d{1,3})", js)
                    if found:
                        print("js categories", js_url, sorted(set(found)))
                except Exception:
                    pass
        Path("tmp/captures/_pcqq_home.html").write_text(home.text, encoding="utf-8")

        # 360 categories: also check homepage
        home360 = client.get("https://baoku.360.cn/")
        soup360 = BeautifulSoup(home360.text, "lxml")
        Path("tmp/captures/_baoku_home.html").write_text(home360.text, encoding="utf-8")
        cats360 = set()
        for a in soup360.find_all("a", href=True):
            href = a.get("href") or ""
            txt = a.get_text(" ", strip=True)[:60]
            if "category" in href or "soft" in href:
                if "/soft/" in href or "/category" in href:
                    cats360.add((href[:80], txt[:40]))
        print("360 categories:")
        for h, t in sorted(cats360):
            print(" ", h, t)
        # try category list pages
        # try known endpoints
        for url in [
            "https://open.soft.360.cn/newest.php",
            "https://open.soft.360.cn/rank.php",
            "https://open.soft.360.cn/cat.php",
            "https://open.soft.360.cn/softlist.php",
            "https://open.soft.360.cn/listsoft.php",
        ]:
            try:
                r = client.get(url)
                soup_c = BeautifulSoup(r.text, "lxml")
                t = (r.text or "")[:200].replace("\n", " ")
                print("360 endpoint", url, r.status_code, t[:100])
                for a in soup_c.find_all("a", href=True):
                    href = a.get("href") or ""
                    txt = a.get_text(" ", strip=True)[:30]
                    if "page" in href or "list" in href or "cat" in href or "type" in href:
                        if href[:80] not in ["/"]:
                            pass  # print(" sub", href[:100], txt)
            except Exception as e:
                print("360 fail", url, e)


if __name__ == "__main__":
    main()