"""Dump baoku list page and look for embedded JSON / data structure."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://baoku.360.cn/soft/list", params={"catId": 1})
        text = r.text
        with open("tests/fixtures/raw/baoku_list_cat1.html", "w", encoding="utf-8") as f:
            f.write(text)
        # look for embedded json
        for m in re.finditer(r"window\.\w+\s*=\s*(\{[\s\S]{0,2000}?\});", text):
            print("VAR:", m.group(0)[:300].replace("\n", " "))
        for m in re.finditer(r"var\s+(\w+)\s*=\s*(\[[\s\S]{0,1500}?\]);", text):
            print("ARR:", m.group(0)[:300].replace("\n", " "))
        # look for soft names in the html
        names = re.findall(r"softname[\"':=]\s*[\"']([^\"']{2,40})[\"']", text)
        print("softname fields:", names[:10])
        for m in re.finditer(r"[\"'](?:name|title)[\"']\s*:\s*[\"']([^\"']{2,40})[\"']", text):
            print("name:title:", m.group(1))


if __name__ == "__main__":
    asyncio.run(main())