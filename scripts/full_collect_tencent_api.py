"""Full tencent catalog via luban getSoftList API (covers all 36438 items).

API returns softid, name, version, size, desc, logo, detailUrl per item —
no detail-page crawling needed. Walks offset in limit steps until total.
Also cross-checks sort=2 to catch items missing from the default ranking.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import httpx
from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("tencent_luban")

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint

API = "https://luban.m.qq.com/api/public/softReportApi/getSoftList"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
LIMIT = 100  # bigger pages = fewer requests
CONCURRENCY = 8


async def fetch_page(client: httpx.AsyncClient, offset: int, sort: int) -> tuple[int, list[dict]]:
    r = await client.get(API, params={"c": 0, "sort": sort, "offset": offset, "limit": LIMIT, "noplugin": 0},
                         headers={"Referer": "https://pc.qq.com/"})
    data = r.json()
    return data.get("total") or 0, data.get("list") or []


async def walk_sort(client: httpx.AsyncClient, sort: int, items: dict[str, dict]) -> int:
    offset = 0
    total = 0
    while True:
        total, lst = await fetch_page(client, offset, sort)
        if not lst:
            break
        for it in lst:
            sid = str(it.get("s") or "")
            if not sid:
                continue
            items.setdefault(sid, it)
        offset += len(lst)
        if offset >= total or offset % (LIMIT * 20) < LIMIT:
            logger.info("  sort=%d offset=%d/%d unique=%d", sort, offset, total, len(items))
        if offset >= total:
            break
    return total


async def main() -> None:
    settings = get_settings()
    await init_db()

    async with SessionLocal() as s:
        before = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent"))
    logger.info("tencent before: %d", before)

    items: dict[str, dict] = {}
    async with httpx.AsyncClient(
        timeout=25, follow_redirects=True,
        headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        limits=httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY),
    ) as client:
        for sort in [0, 2, 3]:
            await walk_sort(client, sort, items)
    logger.info("discovery done: %d unique items", len(items))

    now = datetime.now(timezone.utc)
    new_count = 0
    upd_count = 0
    skip_count = 0

    async with SessionLocal() as s:
        existing_sids: set[str] = set()
        for row in (await s.execute(select(StoreListing.store_item_id).where(StoreListing.source == "tencent"))):
            existing_sids.add(row[0])

    batch = 200
    for i in range(0, len(items), batch):
        chunk = list(items.values())[i : i + batch]
        async with SessionLocal() as s:
            for it in chunk:
                sid = str(it.get("s") or "")
                name = clean_text(str(it.get("sn") or "")) or ""
                if not sid or not name:
                    skip_count += 1
                    continue
                detail_url = str(it.get("detailUrl") or "")
                if detail_url and not detail_url.startswith("http"):
                    detail_url = "https://pc.qq.com" + detail_url
                ver = clean_text(str(it.get("ver") or "")) or None
                if ver and ver.casefold() in {"unknown", "未知", "n/a", "-", "--"}:
                    ver = None
                fp = stable_fingerprint({"source": "tencent", "store_item_id": sid, "name": name})
                row = await s.scalar(
                    select(StoreListing).where(StoreListing.source == "tencent", StoreListing.store_item_id == sid)
                )
                if row:
                    row.last_seen_at = now
                    row.is_active = True
                    if row.name != name:
                        row.name = name
                        row.normalized_name = normalize_name(name)
                    if ver and row.version_claimed != ver:
                        row.version_claimed = ver
                    if not row.version_claimed and ver:
                        row.version_claimed = ver
                    if it.get("fe"):
                        row.description = clean_text(str(it["fe"])) or row.description
                    if detail_url:
                        row.detail_url = detail_url
                    if it.get("lg"):
                        logo = str(it["lg"])
                        if logo.startswith("//"):
                            logo = "https:" + logo
                        row.icon_url = logo
                    row.content_fingerprint = fp
                    upd_count += 1
                else:
                    s.add(StoreListing(
                        source="tencent",
                        store_item_id=sid,
                        name=name,
                        normalized_name=normalize_name(name),
                        version_claimed=ver,
                        description=clean_text(str(it.get("fe") or "")),
                        icon_url=("https:" + str(it["lg"])) if str(it.get("lg") or "").startswith("//") else (str(it.get("lg")) or None),
                        detail_url=detail_url,
                        content_fingerprint=fp,
                        is_active=True,
                        first_seen_at=now,
                        last_seen_at=now,
                        raw_metadata={"batch": "luban_api_full", "cat": it.get("c")},
                    ))
                    new_count += 1
            await s.commit()
        if (i // batch + 1) % 5 == 0:
            logger.info("  upsert %d/%d new=%d upd=%d", i + len(chunk), len(items), new_count, upd_count)

    async with SessionLocal() as s:
        tx = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent"))
        t_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None)))
        total = await s.scalar(select(func.count()).select_from(StoreListing))
    logger.info("RESULT tencent=%d (+%d new, %d upd, %d skip) no_version=%d catalog_total=%d",
                tx, new_count, upd_count, skip_count, t_no, total)


if __name__ == "__main__":
    asyncio.run(main())