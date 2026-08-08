"""Find the offset-based AJAX endpoint in the c0 page: script srcs + inline data."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc.qq.com/category/c0.html")
        text = r.text
        # all script srcs
        srcs = re.findall(r'<script[^>]+src="([^"]+)"', text)
        print("script srcs:")
        for s in srcs:
            print("  ", s)
        # find JS files referencing category list logic
        for m in re.finditer(r"data-offset|J_cat_list_more|loadmore|loadMore", text):
            s = max(0, m.start() - 150)
            print("CTX:", text[s : m.end() + 150].replace("\n", " ")[:280])


if __name__ == "__main__":
    asyncio.run(main())