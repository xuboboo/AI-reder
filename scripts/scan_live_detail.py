"""Find where version lives on a live tencent detail page that our parser missed."""
import asyncio
import re

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc.qq.com/detail/11/detail_3131.html")
        text = r.text
        soup = BeautifulSoup(text, "lxml")
        full = soup.get_text("\n", strip=True)
        # find version-like strings in full text
        for m in re.finditer(r"[vV]?(\d+\.\d+(?:\.\d+){0,3}(?:[-.][a-zA-Z0-9]+)?)", full):
            print("version-like:", m.group(0))
        # labels
        for pat in [r"版本", r"大小", r"更新"]:
            for m in list(re.finditer(pat, full))[:3]:
                print(f"[{pat}] ...{full[max(0,m.start()-40):m.end()+60]}...".replace("\n", " ")[:150])
            print("---")
        # check meta og:title etc
        for sel in ['meta[property="og:title"]', 'meta[name="description"]', "h1"]:
            node = soup.select_one(sel)
            if node:
                print(sel, "->", (node.get("content") or node.get_text(" ", strip=True))[:120])


if __name__ == "__main__":
    asyncio.run(main())