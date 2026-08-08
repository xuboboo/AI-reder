"""Find tencent site-search channel: form action + search result pages."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc.qq.com/category/c0.html")
        text = r.text
        # search form
        for m in re.finditer(r'<form[^>]*J_search_form[^>]*>([\s\S]{0,600}?)</form>', text):
            print("FORM:", m.group(0)[:700].replace("\n", " "))
        for m in re.finditer(r'<form[^>]*action="([^"]+)"[^>]*>', text):
            print("FORM ACTION:", m.group(1))
        for m in re.finditer(r'J_search_input[^>]*', text):
            print("INPUT:", m.group(0)[:200])
        # search endpoint guess probes
        for url in [
            "https://pc.qq.com/search.html?kw=QQ",
            "https://pc.qq.com/search?kw=QQ",
            "https://pc.qq.com/so.html?keyword=QQ",
            "https://pc.qq.com/cgi-bin/softmgr/search?keyword=QQ",
        ]:
            rr = await c.get(url)
            n = len({m.group(2) for m in re.finditer(r"/detail/(\d+)/detail_(\d+)\.html", rr.text)})
            print(f"{url} -> {rr.status_code} items={n} len={len(rr.text)}")


if __name__ == "__main__":
    asyncio.run(main())