"""Parse baoku.360.cn/soft/list?catId=N: categories, pagination, item pattern."""
import asyncio
import re

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 1})
        text = r.text
        print("len:", len(text))

        # category links
        catids = sorted(set(re.findall(r"catId=(\d+)", text)), key=int)
        print("catIds:", catids)

        soup = BeautifulSoup(text, "lxml")
        # find category labels
        for a in soup.find_all("a", href=True)[:0]:
            pass
        nav = soup.select_one('a[href*="catId"]')
        for a in soup.find_all("a", href=True):
            href = a.get("href", "")
            if "catId" in href:
                label = a.get_text(" ", strip=True)
                if label:
                    print("  nav:", label, href)
            if len(a.get_text(" ", strip=True)) > 2 and "/soft/" in href and "detail" in href.lower():
                print("  item link sample:", href, "|", a.get_text(" ", strip=True)[:40])

        # pagination links
        pages = sorted(set(re.findall(r'href="([^"]*page[^"]*)"', text)))
        print("pagination links:", pages[:10])

        # total count hint
        m = re.search(r"共\s*([\d,]+)\s*[款条个]|总数[：:]?\s*([\d,]+)", text)
        print("total hint:", m.group(0) if m else None)


if __name__ == "__main__":
    asyncio.run(main())