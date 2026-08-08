"""Probe pc.qq.com JS assets to locate the category list API."""
import asyncio
import re

import httpx

ASSETS = [
    ("lib", "https://pc1.gtimg.com/finance/softweb/dist/js/lib-23be167eca.js"),
    ("search", "https://pc.qq.com/softmgr_detail/js/search-9879a4e0ee.js"),
]


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as c:
        for name, url in ASSETS:
            try:
                r = await c.get(url)
                print("===", name, r.status_code, len(r.text))
                text = r.text
                patterns = [
                    r"[\"'](/[^\"']*(?:cgi|api|list|soft|cat)[^\"']*)[\"']",
                    r"url\s*[:=]\s*[\"']([^\"']+)[\"']",
                    r"getJSON\([\"']([^\"']+)[\"']",
                    r"\$\.get\([\"']([^\"']+)[\"']",
                    r"ajax\(\{[\s\S]{0,80}?url\s*:\s*[\"']([^\"']+)[\"']",
                ]
                seen = set()
                for pat in patterns:
                    for m in re.finditer(pat, text):
                        u = m.group(1)
                        if u not in seen and not u.endswith((".png", ".svg", ".css", ".gif", ".jpg")):
                            seen.add(u)
                            print("  API:", u)
                # also look for 'page' or 'cpage' params near J_cat_list_more handler
                for m in re.finditer(r"(J_cat_list_more[\s\S]{0,1500}?)(?:function|})", text):
                    snippet = m.group(1)
                    for u in re.findall(r"[\"']([^\"']{10,120})[\"']", snippet):
                        if any(k in u for k in ("http", "cgi", "list", "cat", "soft", "/")):
                            print("  CTX:", u[:120])
            except Exception as e:
                print(name, "ERR", e)


if __name__ == "__main__":
    asyncio.run(main())