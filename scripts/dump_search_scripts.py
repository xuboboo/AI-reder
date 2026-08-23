"""Fully dump search.html inline scripts to find the search AJAX endpoint."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc.qq.com/search.html?kw=QQ")
        text = r.text
        with open("tmp/captures/_tx_search_full.html", "w", encoding="utf-8") as f:
            f.write(text)
        print("saved", len(text))
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", text)
        for i, s in enumerate(scripts):
            s = s.strip()
            if not s:
                continue
            print(f"=== SCRIPT {i} len={len(s)} ===")
            # print scripts that contain function/url/data logic, skip pure templates
            if any(k in s for k in ("url", "ajax", "get", "search", "jsonp", "callback", "data", "list")):
                print(s[:4500])
                print("..." if len(s) > 4500 else "")


if __name__ == "__main__":
    asyncio.run(main())