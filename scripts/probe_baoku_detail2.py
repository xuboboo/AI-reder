"""Save baoku detail page sample and locate the canonical version field."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://baoku.360.cn/soft/show/appid/100923")
        text = r.text
        with open("tmp/captures/_baoku_detail_100923.html", "w", encoding="utf-8") as f:
            f.write(text)
        print("saved", len(text))
        # look for structured data: ld+json, __INITIAL_STATE__, window.* assignments
        for m in re.finditer(r'<script type="application/ld\+json">([\s\S]{0,4000}?)</script>', text):
            print("LDJSON:", m.group(1)[:800])
        for m in re.finditer(r"window\.(\w+)\s*=\s*(\{[\s\S]{0,3000}?\});", text):
            print("WINVAR:", m.group(1), m.group(2)[:600])
        # fields named like version near appid=100923
        for m in re.finditer(r'["\'](?:version|versionName|softVersion)["\']\s*[:=]\s*["\']([^"\']+)["\']', text):
            print("VERSION FIELD:", m.group(1))
        # '当前版本' label context
        for m in re.finditer(r"当前版本[\s\S]{0,120}", text):
            print("CTX:", m.group(0)[:130])


if __name__ == "__main__":
    asyncio.run(main())