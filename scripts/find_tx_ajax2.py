"""Download lib JS and hunt for the category AJAX endpoint."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc1.gtimg.com/finance/softweb/dist/js/lib-23be167eca.js")
        text = r.text
        print("lib len:", len(text))
        for m in re.finditer(r"J_cat_list_more[\s\S]{0,2000}?(?:url|offset|limit|data|ajax|get)[\s\S]{0,400}?(?:function|;|})", text):
            print("=== MORE-HANDLER ===")
            print(m.group(0)[:2500])
            print()
        # generic url strings
        seen = set()
        for m in re.finditer(r"[\"']([^\"']*(?:cgi|api|soft|cat|list|json)[^\"']*)[\"']", text):
            u = m.group(1)
            if u not in seen and not u.endswith((".png", ".svg", ".gif", ".jpg", ".css", ".ico")):
                seen.add(u)
                print("URL:", u)


if __name__ == "__main__":
    asyncio.run(main())