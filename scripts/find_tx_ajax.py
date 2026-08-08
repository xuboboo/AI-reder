"""Find the AJAX endpoint behind J_cat_list_more / data-offset pagination."""
import asyncio
import re

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc.qq.com/category/c0.html")
        text = r.text
        scripts = [m.group(1) for m in re.finditer(r"<script[^>]*>([\s\S]*?)</script>", text) if m.group(1).strip()]

        for i, s in enumerate(scripts):
            if "J_cat_list_more" in s or "data-offset" in s or "offset" in s and "load" in s.lower():
                print(f"=== inline script #{i} len={len(s)} ===")
                print(s[:6000])
                print("...")


if __name__ == "__main__":
    asyncio.run(main())