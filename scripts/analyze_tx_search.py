"""Analyze tencent search result page structure."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc.qq.com/search.html?kw=QQ")
        text = r.text
        with open("tmp/captures/_tx_search_qq.html", "w", encoding="utf-8") as f:
            f.write(text)
        # any detail links at all?
        ids = set(re.findall(r"detail/(?:c\d+)?/?\d+/detail_(\d+)", text))
        print("detail ids:", len(ids), list(ids)[:10])
        # search page structure: forms, ajax, api
        for m in re.finditer(r"(api|cgi|search|list)[^\"'<> ]{0,60}", text):
            s = m.group(0)
            if any(k in s for k in ("http", "//", "=")):
                print("URLISH:", s[:120])
        # does the page contain result rows?
        for pat in [r"class=\"[^\"]*result[^\"]*\"", r"class=\"[^\"]*list[^\"]*\"", r"data-total", r"J_search"]:
            print(f"PAT {pat}: {len(re.findall(pat, text))} matches")
        # inline scripts mentioning ajax
        for m in re.finditer(r"<script[^>]*>([\s\S]{0,3000}?)</script>", text):
            s = m.group(1)
            if "ajax" in s.lower() or "get(" in s or "url" in s.lower():
                print("SCRIPT SNIPPET:", s[:500].replace("\n", " "))


if __name__ == "__main__":
    asyncio.run(main())