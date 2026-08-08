"""Retry the remaining tencent items without version: try alternative detail URLs."""
import asyncio
import logging
import re
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select, update

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("retry_versions")

from app.db import SessionLocal, init_db
from app.models import StoreListing

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
CATS = ["c0", "c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8", "c9",
        "c10", "c11", "c12", "c13", "c14", "c15", "c16", "c17", "c18", "c99"]


def _labeled(text: str, labels: list[str], pattern: str) -> str | None:
    for label in labels:
        for p in [rf"(?:{label})\s*[:：]?\s*(?P<v>{pattern})", rf"(?P<v>{pattern})\s*(?:{label})"]:
            m = re.search(p, text, re.I)
            if m:
                v = (m.group("v") or "").strip()
                if v:
                    # Drop pure dates like 2026-06-24, but keep dotted versions
                    # such as 2013.03.13 (dot separators are version-style).
                    if any("版本" in lb for lb in labels) and re.fullmatch(r"20\d{2}[-/]\d{1,2}[-/]\d{1,2}", v):
                        continue
                    return v
    return None


async def main() -> None:
    await init_db()
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(StoreListing.store_item_id)
            .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None))
        )).scalars().all()
    ids = [str(x) for x in rows]
    logger.info("retry tencent: %d", len(ids))

    sem = asyncio.Semaphore(10)
    found: dict[str, tuple[str, str | None]] = {}
    done = 0

    async def try_one(client: httpx.AsyncClient, sid: str) -> None:
        nonlocal done
        async with sem:
            for cat in CATS:
                url = f"https://pc.qq.com/detail/{cat}/detail_{sid}.html"
                try:
                    r = await client.get(url, timeout=15)
                    if r.status_code != 200:
                        continue
                    soup = BeautifulSoup(r.text, "lxml")
                    full = soup.get_text("\n", strip=True)
                    version = _labeled(full, [r"版本(?:号)?", r"软件版本"], r"[vV]?\d[\w.+_-]{0,80}")
                    date_str = _labeled(full, [r"更新时间", r"更新日期", r"发布日期"], r"20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}")
                    if version:
                        found[sid] = (version, date_str)
                        return
                except Exception:
                    continue
            done += 1
            if done % 50 == 0:
                logger.info("  retry %d/%d found=%d", done, len(ids), len(found))

    async with httpx.AsyncClient(
        timeout=20, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        limits=httpx.Limits(max_connections=10, max_keepalive_connections=10),
    ) as client:
        await asyncio.gather(*(try_one(client, sid) for sid in ids))

    logger.info("found versions: %d", len(found))
    updated = 0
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
        updated += 1

    async with SessionLocal() as s:
        t_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None)))
        q_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "qihoo360", StoreListing.version_claimed.is_(None)))
    logger.info("RESULT tencent missing=%d qihoo360 missing=%d (updated %d)", t_no, q_no, updated)


if __name__ == "__main__":
    asyncio.run(main())