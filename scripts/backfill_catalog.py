"""
Comprehensive one-shot catalog backfill for Tencent (sitemap) and 360 (extended).
Bypasses the scheduler/lease system to avoid interference. Runs standalone.

Usage:
  .venv\Scripts\python scripts\backfill_catalog.py
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime, timezone

from sqlalchemy import func, select

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("backfill")

from app.collectors.base import CollectedItem
from app.collectors.tencent import TencentCollector
from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.collector_runner import _upsert_item
from app.services.normalization import clean_text, normalize_name, stable_fingerprint


async def upsert_items(items: list[CollectedItem], *, notify: bool = False) -> dict[str, int]:
    """Bulk-insert collected items via the runner's upsert logic."""
    result = {"new": 0, "changed": 0, "errors": 0}
    total = len(items)
    async with SessionLocal() as session:
        for idx, item in enumerate(items, 1):
            try:
                outcome = await _upsert_item(session, item, notify=notify)
                await session.commit()
                if outcome.status == "new":
                    result["new"] += 1
                elif outcome.status == "changed":
                    result["changed"] += 1
            except Exception:
                logger.exception("[%d/%d] failed %s:%s", idx, total, item.source, item.store_item_id)
                await session.rollback()
                result["errors"] += 1
            if idx % 300 == 0:
                logger.info(
                    "  progress %d/%d  new=%d changed=%d errors=%d",
                    idx, total, result["new"], result["changed"], result["errors"],
                )
    return result


async def backfill_tencent() -> int:
    """Full sitemap backfill: discover 3 455 detail-page URLs, fetch and upsert all."""
    logger.info("=== Tencent sitemap backfill ===")

    async with SessionLocal() as s:
        known = {
            r[0]
            for r in (
                await s.execute(
                    select(StoreListing.store_item_id).where(StoreListing.source == "tencent")
                )
            ).all()
        }
    logger.info("Existing tencent catalog: %d  (potential from sitemap: ~3455)", len(known))

    settings = get_settings()
    settings.tencent_sitemap_detail_budget = 4000  # ingest all sitemap items this run

    collector = TencentCollector(settings=settings, known_ids=known)
    try:
        items = await collector.collect()
    finally:
        await collector.client.aclose()

    # Drop any sitemap-only items whose detail page did not yield a usable name.
    valid = [i for i in items if i.name]
    logger.info("Collected %d items (%d had usable names)", len(items), len(valid))

    result = await upsert_items(valid, notify=False)
    logger.info(
        "Tencent backfill result: +%d new, %d changed, %d errors",
        result["new"], result["changed"], result["errors"],
    )

    async with SessionLocal() as s:
        now = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent")
        )
    logger.info("Tencent catalog now: %d  (was %d)", now, len(known))
    return result["new"]


# ── 360 extended search ──────────────────────────────────────────────────────
# Characters *not* covered by the previous 360 keyword sweep.
# Each is a single Chinese character; 360's bapi search returns name-matching
# software.  This sweeps the most common first characters of software names.
EXTRA_CN = (
    "安百版包报备本笔必标病补采测查常厂畅称程驰初触传创纯存达单旦当导登等第点"
    "电定动端短段对多额二发送法烦放非分否服辅付复干感刚告隔各根跟工公共关管光"
    "规贵国过还韩号核和很后护互画话换黄会活火机及级极几计记技加假间检简建健将"
    "讲交教节解今仅进警境旧就据聚开考可空快款来蓝浪老乐类理力利联连练量列烈零"
    "领流龙录路旅率略码买卖满慢每美门密免面名模母目内能年念牛排派判培配套片频"
    "品平评普企启起器巧且青轻清情区取全确热人任日如入润三扫色杀社申深审升声胜"
    "失十时识实食始式事势视试收手首书术数双水顺说丝司速随所他台太淘特提题体天"
    "通同统投图推退外完玩网往危微位文问我无系先线程显现相像校效协写新信行型需"
    "修选学血询压雅要业页一医移已以艺易因音引应影用游有你于舆预原源远院月云运"
    "在早造则增占站张掌真整正政知职只指置中众重主住祝专转资自子总组最左作"
)


async def collect_360_from_keywords(keywords: str) -> list[CollectedItem]:
    """Query 360 bapi search for each character and collect unique items."""
    settings = get_settings()
    import httpx

    headers = {
        "User-Agent": settings.user_agent,
        "Accept": "application/json",
        "Referer": "https://baoku.360.cn/",
    }
    from dateutil import parser as dt_parser

    seen: dict[str, CollectedItem] = {}
    now = datetime.now(timezone.utc)

    async with httpx.AsyncClient(timeout=15, headers=headers) as client:
        for idx, kw in enumerate(keywords):
            try:
                resp = await client.get(
                    "https://bapi.safe.360.cn/soft/search",
                    params={"keyword": kw, "size": 50},
                )
                if resp.status_code != 200:
                    continue
                data = (resp.json() or {}).get("data") or {}
                for row in (data.get("list") or []):
                    name = clean_text(str(row.get("softname") or ""))
                    version = clean_text(str(row.get("version") or ""))
                    sid = str(row.get("softid") or "")
                    if not name or not version or not sid:
                        continue
                    key = f"360_{sid}"
                    if key in seen:
                        continue
                    logo = str(row.get("logo") or "")
                    if logo.startswith("//"):
                        logo = "https:" + logo
                    desc = clean_text(str(row.get("desc") or ""))[:500]
                    pub_date = None
                    try:
                        rd = str(row.get("date") or "")
                        if rd:
                            pub_date = dt_parser.parse(rd)
                            if pub_date.tzinfo is None:
                                pub_date = pub_date.replace(tzinfo=timezone.utc)
                    except (ValueError, OverflowError):
                        pass
                    seen[key] = CollectedItem(
                        source="qihoo360",
                        store_item_id=sid,
                        name=name,
                        version_claimed=version,
                        description=desc,
                        icon_url=logo,
                        store_date=pub_date,
                        raw_metadata={"batch": "backfill_catalog_360"},
                    )
            except Exception:
                pass
            await asyncio.sleep(0.3)  # polite throttle
            if (idx + 1) % 50 == 0:
                logger.info("  360 search: %d/%d chars, %d unique", idx + 1, len(keywords), len(seen))

    logger.info("360 search done: %d unique candidates from %d keywords", len(seen), len(keywords))
    return list(seen.values())


async def backfill_360() -> int:
    """Extended 360 keyword sweep for previously uncaptured software."""
    logger.info("=== 360 extended keyword sweep ===")

    async with SessionLocal() as s:
        before = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360")
        )
    logger.info("360 catalog before: %d", before)

    items = await collect_360_from_keywords(EXTRA_CN)
    if not items:
        logger.warning("No 360 items collected")
        return 0

    result = await upsert_items(items, notify=False)
    logger.info(
        "360 extended result: +%d new, %d changed, %d errors",
        result["new"], result["changed"], result["errors"],
    )

    async with SessionLocal() as s:
        now = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360")
        )
    logger.info("360 catalog now: %d (+%d)", now, now - before)
    return result["new"]


async def main() -> None:
    """Full catalog backfill: Tencent sitemap then 360 extended."""
    await init_db()

    # Phase 1: Tencent sitemap (the biggest gap, ~2900 new items expected)
    tx_gain = await backfill_tencent()

    # Phase 2: 360 extended keywords
    qh_gain = 0
    try:
        qh_gain = await backfill_360()
    except Exception:
        logger.exception("360 backfill failed")

    # Final summary
    async with SessionLocal() as s:
        t = await s.scalar(select(func.count()).select_from(StoreListing))
        rows = (
            await s.execute(
                select(StoreListing.source, func.count()).group_by(StoreListing.source)
            )
        ).all()

    breakdown = {
        (getattr(r[0], "value", None) or r[0]): r[1] for r in rows
    }
    logger.info("=" * 50)
    logger.info("BACKFILL COMPLETE")
    logger.info("  Tencent gain   : %s", tx_gain)
    logger.info("  360 gain       : %s", qh_gain)
    logger.info("  Total catalog  : %s", t)
    logger.info("  Breakdown      : %s", breakdown)
    logger.info("=" * 50)


if __name__ == "__main__":
    asyncio.run(main())