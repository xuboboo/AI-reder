"""Unit-test _labeled against the known-live detail page text."""
import asyncio
import re

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


def _labeled(text: str, labels: list[str], pattern: str) -> str | None:
    for label in labels:
        for p in [rf"(?:{label})\s*[:：]?\s*(?P<v>{pattern})", rf"(?P<v>{pattern})\s*(?:{label})"]:
            m = re.search(p, text, re.I)
            if m:
                v = (m.group("v") or "").strip()
                if v:
                    if any("版本" in lb for lb in labels) and re.fullmatch(r"20\d{2}[-/]\d{1,2}[-/]\d{1,2}", v):
                        continue
                    return v
    return None


async def main() -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get("https://pc.qq.com/detail/11/detail_3131.html")
        soup = BeautifulSoup(r.text, "lxml")
        full = soup.get_text("\n", strip=True)
        print("text len:", len(full))
        v = _labeled(full, [r"版本(?:号)?", r"软件版本"], r"[vV]?\d[\w.+_-]{0,80}")
        print("version:", repr(v))
        d = _labeled(full, [r"更新时间", r"更新日期", r"发布日期"], r"20\d{2}[-/.年]\d{1,2}[月/]\d{1,2}")
        print("date:", repr(d))
        # where does 2013.03.13 appear relative to 版本?
        for m in re.finditer(r"2013\.03\.13", full):
            ctx = full[max(0, m.start() - 60) : m.end() + 60].replace("\n", " ")
            print("CTX:", ctx)


if __name__ == "__main__":
    asyncio.run(main())