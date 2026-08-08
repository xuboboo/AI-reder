"""Download the real seajs modules and extract AJAX endpoints."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
BASE = "https://pc1.gtimg.com/finance/softweb/dist/js/"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        for name in ["category-20240507.js", "search-9879a4e0ee.js", "common-4e04012e8b.js"]:
            r = await c.get(BASE + name)
            text = r.text
            print(f"=== {name} status={r.status_code} len={len(text)}")
            with open(f"scripts/_{name}", "w", encoding="utf-8") as f:
                f.write(text)
            # URLs and endpoint patterns
            for m in re.finditer(r"[\"']((?:https?:)?//[^\"']{8,200})[\"']", text):
                u = m.group(1)
                if not any(k in u for k in (".png", ".jpg", ".gif", ".css", ".svg", ".ico", "gtimg.com/static", "w3.org")):
                    print("  URL:", u)
            for m in re.finditer(r"[\"'](/[^\"']{4,150})[\"']", text):
                u = m.group(1)
                if any(k in u for k in ("cgi", "api", "soft", "list", "search", "cat", "json", "query", "get")):
                    print("  PATH:", u)
            # search for 'url' assignments / ajax calls
            for m in re.finditer(r"(?:url|api)\s*[:=]\s*[\"']([^\"']{4,150})[\"']", text):
                print("  URLVAR:", m.group(1))


if __name__ == "__main__":
    asyncio.run(main())