"""Analyze tencent c0 page: total count source, item link formats, real items/page."""
import asyncio
import re

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
DETAIL_RE = re.compile(r"/detail/(\d+)/detail_(\d+)\.html", re.I)


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc.qq.com/category/c0.html")
        text = r.text
        print("len:", len(text))

        # 1) find the '36,438' style count
        for pat in [r"共\s*([\d,]{4,})\s*条", r"([\d,]{4,})\s*款", r"全部\s*\(?([\d,]{4,})\)?",
                    r"total\s*[:=]\s*[\"']?([\d,]{4,})", r"count\s*[:=]\s*([\d,]{4,})",
                    r"([\d,]{5,})\s*个软件", r"共([\d,]{5,})"]:
            for m in list(re.finditer(pat, text))[:3]:
                print(f"COUNT[{pat}]: {m.group(0)[:60]}")
        # generic: find 36438 exactly
        for m in list(re.finditer(r"36,?438", text))[:5]:
            s = max(0, m.start() - 100)
            print("36438 CTX:", text[s : m.end() + 100].replace("\n", " ")[:220])
        print("---")

        # 2) count items: all <a> with /detail/, plus li elements with any link
        soup = BeautifulSoup(text, "lxml")
        detail_links = [a for a in soup.find_all("a", href=True) if DETAIL_RE.search(a["href"])]
        print("detail anchors:", len(detail_links))
        # any other item-like links?
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "detail" in href.lower() and not DETAIL_RE.search(href):
                print("OTHER LINK:", href[:120], "| text:", a.get_text(" ", strip=True)[:30])
        # li count in list containers
        for sel in [".J_cat_item", "li", "ul.category-list li", "ul li"]:
            print(f"selector {sel}: {len(soup.select(sel))}")


if __name__ == "__main__":
    asyncio.run(main())