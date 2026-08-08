"""Download pcmgrhttp JS and extract API endpoints."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        for name, url in [
            ("pcmgrhttp", "https://pc1.gtimg.com/softmgr/js/pcmgrhttp-1.19.min.js"),
            ("protocolcheck", "https://pc.qq.com/js/protocolcheck.js"),
        ]:
            r = await c.get(url)
            text = r.text
            print(f"=== {name} len={len(text)}")
            for m in re.finditer(r"[\"']((?:https?:)?//[^\"']{10,200})[\"']", text):
                u = m.group(1)
                if any(k in u for k in ("soft", "cat", "list", "search", "cgi", "api", "detail", "query")):
                    print("  URL:", u)
            # ajax/get calls with relative paths
            for m in re.finditer(r"(?:get|post|ajax)\([\"']([^\"']{5,150})[\"']", text):
                print("  CALL:", m.group(1))


if __name__ == "__main__":
    asyncio.run(main())