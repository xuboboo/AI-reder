"""Backfill missing version fields for tencent (detail pages) and qihoo360 (bapi info).

Tencent: fetch /detail/{cat}/detail_{sid}.html, parse 版本/更新时间.
Qihoo360: bapi.safe.360.cn/soft/info?softid=N returns version/date/desc/logo/size.
Batch UPDATE via direct SQL for speed; WAL mode handles concurrent readers.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select, update

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("version_backfill")

from app.db import SessionLocal, init_db
from app.models import StoreListing

CONCURRENCY = 12
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


def _labeled(text: str, labels: list[str], pattern: str) -> str | None:
    for label in labels:
        for p in [rf"(?:{label})\s*[:：]?\s*(?P<v>{pattern})", rf"(?P<v>{pattern})\s*(?:{label})"]:
            m = re.search(p, text, re.I)
            if m:
                v = (m.group("v") or "").strip()
                if v:
                    if any("版本" in lb for lb in labels) and re.fullmatch(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", v):
                        continue
                    return v
    return None


def parse_tencent_detail(html: str) -> tuple[str | None, str | None]:
    soup = BeautifulSoup(html, "lxml")
    full = soup.get_text("\n", strip=True)
    version = _labeled(full, [r"版本(?:号)?", r"软件版本"], r"[vV]?\d[\w.+_-]{0,80}")
    date_str = _labeled(full, [r"更新时间", r"更新日期", r"发布日期"], r"20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}")
    return version, date_str


async def backfill_tencent(session_ids: list[tuple[str, str]]) -> int:
    """session_ids: [(store_item_id, detail_url)]; returns updated count."""
    sem = asyncio.Semaphore(CONCURRENCY)
    results: list[tuple[str, str | None, str | None]] = []
    done = 0

    async def fetch_one(client: httpx.AsyncClient, sid: str, url: str) -> None:
        nonlocal done
        async with sem:
            try:
                r = await client.get(url, timeout=20)
                if r.status_code == 200:
                    v, d = parse_tencent_detail(r.text)
                    results.append((sid, v, d))
            except Exception:
                pass
            done += 1
            if done % 1000 == 0:
                logger.info("  tencent %d/%d", done, len(session_ids))

    async with httpx.AsyncClient(
        timeout=25, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        limits=httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY),
    ) as client:
        await asyncio.gather(*(fetch_one(client, sid, url) for sid, url in session_ids))

    updated = 0
    for i in range(0, len(results), 200):
        chunk = results[i : i + 200]
        async with SessionLocal() as s:
            for sid, version, date_str in chunk:
                if not version:
                    continue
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
                await s.execute(
                    update(StoreListing)
                    .where(StoreListing.source == "tencent", StoreListing.store_item_id == sid)
                    .values(**values)
                )
            await s.commit()
        updated += sum(1 for _, v, _ in chunk if v)
        if (i // 200 + 1) % 10 == 0:
            logger.info("  tencent upsert %d/%d updated=%d", i + len(chunk), len(results), updated)
    return updated


async def backfill_qihoo360(session_ids: list[str]) -> int:
    sem = asyncio.Semaphore(CONCURRENCY)
    results: dict[str, dict] = {}
    done = 0

    async def fetch_one(client: httpx.AsyncClient, sid: str) -> None:
        nonlocal done
        async with sem:
            try:
                r = await client.get(
                    "https://bapi.safe.360.cn/soft/info", params={"softid": sid},
                    headers={"Referer": "https://baoku.360.cn/"},
                )
                if r.status_code == 200:
                    info = ((r.json() or {}).get("data") or {}).get("info") or {}
                    version = str(info.get("version") or "").strip()
                    if version:
                        results[sid] = info
            except Exception:
                pass
            done += 1
            if done % 1000 == 0:
                logger.info("  360 %d/%d ok=%d", done, len(session_ids), len(results))

    async with httpx.AsyncClient(
        timeout=20, follow_redirects=True, headers={"User-Agent": UA},
        limits=httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY),
    ) as client:
        await asyncio.gather(*(fetch_one(client, sid) for sid in session_ids))

    updated = 0
    items = list(results.items())
    for i in range(0, len(items), 200):
        chunk = items[i : i + 200]
        async with SessionLocal() as s:
            for sid, info in chunk:
                values: dict = {"version_claimed": str(info.get("version") or "")[:120]}
                if info.get("date"):
                    try:
                        from dateutil import parser as dt_parser
                        d = dt_parser.parse(str(info["date"]), fuzzy=True)
                        if d.tzinfo is None:
                            d = d.replace(tzinfo=timezone.utc)
                        values["store_date"] = d
                    except (ValueError, OverflowError):
                        pass
                if info.get("desc"):
                    values["description"] = str(info["desc"])[:4000]
                if info.get("logo"):
                    logo = str(info["logo"])
                    if logo.startswith("//"):
                        logo = "https:" + logo
                    values["icon_url"] = logo
                if info.get("soft_os"):
                    values["os_claimed"] = str(info["soft_os"])[:200]
                await s.execute(
                    update(StoreListing)
                    .where(StoreListing.source == "qihoo360", StoreListing.store_item_id == sid)
                    .values(**values)
                )
            await s.commit()
        updated += len(chunk)
        if (i // 200 + 1) % 10 == 0:
            logger.info("  360 upsert %d/%d", i + len(chunk), len(items))
    return updated


async def main() -> None:
    await init_db()
    async with SessionLocal() as s:
        t_missing = (await s.execute(
            select(StoreListing.store_item_id, StoreListing.detail_url)
            .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None))
        )).all()
        q_missing = (await s.execute(
            select(StoreListing.store_item_id)
            .where(StoreListing.source == "qihoo360", StoreListing.version_claimed.is_(None))
        )).scalars().all()
    logger.info("missing: tencent=%d qihoo360=%d", len(t_missing), len(q_missing))

    tx_ids = [(sid, url) for sid, url in t_missing if url]
    qx_ids = [str(sid) for sid in q_missing]
    logger.info("with detail_url: %d / %d", len(tx_ids), len(t_missing))

    if tx_ids:
        n = await backfill_tencent(tx_ids)
        logger.info("tencent backfilled: %d", n)
    if qx_ids:
        n = await backfill_qihoo360(qx_ids)
        logger.info("qihoo360 backfilled: %d", n)

    async with SessionLocal() as s:
        t_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None)))
        q_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "qihoo360", StoreListing.version_claimed.is_(None)))
        t_all = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent"))
        q_all = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360"))
    logger.info("RESULT tencent %d/%d qihoo360 %d/%d still missing version", t_no, t_all, q_no, q_all)


if __name__ == "__main__":
    asyncio.run(main())