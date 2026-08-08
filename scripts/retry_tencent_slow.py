"""Slow retry for remaining tencent versions: concurrency 3, only original cat + c0."""
import asyncio
import logging
import re
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select, update

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("retry2")

from app.db import SessionLocal, init_db
from app.models import StoreListing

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
    await init_db()
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(StoreListing.store_item_id, StoreListing.detail_url)
            .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None))
        )).all()
    logger.info("remaining: %d", len(rows))

    sem = asyncio.Semaphore(3)
    found: dict[str, tuple[str, str | None]] = {}
    done = 0

    async def try_one(client: httpx.AsyncClient, sid: str, url: str | None) -> None:
        nonlocal done
        async with sem:
            cands = [url] if url else []
            # always fall back to c0 detail path
            if url:
                alt = re.sub(r"/detail/\w+/", "/detail/c0/", url)
                cands.append(alt)
            else:
                cands.append(f"https://pc.qq.com/detail/c0/detail_{sid}.html")
            for cu in dict.fromkeys(cands):
                try:
                    r = await client.get(cu, timeout=15)
                    if r.status_code == 200 and len(r.text) > 20000:
                        soup = BeautifulSoup(r.text, "lxml")
                        full = soup.get_text("\n", strip=True)
                        version = _labeled(full, [r"版本(?:号)?", r"软件版本"], r"[vV]?\d[\w.+_-]{0,80}")
                        if version:
                            date_str = _labeled(full, [r"更新时间", r"更新日期", r"发布日期"], r"20\d{2}[-/.年]\d{1,2}[月/]\d{1,2}")
                            found[sid] = (version, date_str)
                            break
                except Exception:
                    pass
                await asyncio.sleep(0.35)
            done += 1
            if done % 50 == 0:
                logger.info("  %d/%d found=%d", done, len(rows), len(found))

    async with httpx.AsyncClient(
        timeout=20, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        limits=httpx.Limits(max_connections=3, max_keepalive_connections=3),
    ) as client:
        await asyncio.gather(*(try_one(client, str(sid), url) for sid, url in rows))

    logger.info("found: %d", len(found))
    for sid, (version, date_str) in found.items():
        values: dict = {"version_claimed": version}
        if date_str:
            try:
                from dateutil import parser as dt_parser
                d = dt_parser.parse(date_str.replace("年", "-").replace("月", "-").replace("日", ""), fuzzy=True)
                if d.tzinfo is None:
                    d = d.replace(tzinfo=timezone.utc)
                values["store_date"] = d
            except (ValueError, OverflowError):
                pass
        async with SessionLocal() as s:
            await s.execute(
                update(StoreListing).where(StoreListing.source == "tencent", StoreListing.store_item_id == sid).values(**values)
            )
            await s.commit()

    async with SessionLocal() as s:
        t_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None)))
        q_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "qihoo360", StoreListing.version_claimed.is_(None)))
    logger.info("RESULT tencent missing=%d qihoo360 missing=%d", t_no, q_no)


if __name__ == "__main__":
    asyncio.run(main())