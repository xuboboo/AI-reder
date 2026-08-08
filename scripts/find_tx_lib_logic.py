"""Search lib JS for category list loading logic."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc1.gtimg.com/finance/softweb/dist/js/lib-23be167eca.js")
        text = r.text
        for kw in ["J_cat", "offset", "limit", "softList", "getSoft", "category", "listMore", "loadList"]:
            idxs = [m.start() for m in re.finditer(kw, text)][:4]
            print(f"--- {kw}: {len(idxs)} occurrences ---")
            for i in idxs:
                s = max(0, i - 200)
                print("   ", text[s : i + 300].replace("\n", " ")[:500])
            print()


if __name__ == "__main__":
    asyncio.run(main())