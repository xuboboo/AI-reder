"""Enrich-only backfill: fetch mainList detail pages for qihoo360 catalog
rows without detail_verified_at and upsert build versions through the normal
pipeline (guards, evidence snapshots, poll rotation stamps all apply).

Resumable: rows already detail_verified are skipped, so re-running after an
interruption continues where it stopped. Polite 1 req/s via the collector's
own throttle; safe to run alongside the scheduler (share the 429/403 cooling
path).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
logger = logging.getLogger("enrich_qihoo_backfill")


async def main() -> int:
    from app.collectors.base import CollectedItem
    from app.collectors.qihoo360 import Qihoo360Collector
    from app.config import get_settings
    from app.db import SessionLocal
    from app.services.collector_runner import _upsert_item

    settings = get_settings()
    limit = 0
    for i, a in enumerate(sys.argv):
        if a == "--limit" and i + 1 < len(sys.argv):
            limit = int(sys.argv[i + 1])
    logger.info("backfill start limit=%s", limit or "all")

    processed = 0
    async with Qihoo360Collector(settings=settings) as collector:
        async with SessionLocal() as session:
            from sqlalchemy import or_, select

            from app.models import SourceExclusion, StoreListing

            excluded = (
                select(SourceExclusion.store_item_id).where(SourceExclusion.source == "qihoo360").subquery()
            )

            rows = (
                await session.scalars(
                    select(StoreListing)
                    .where(
                        StoreListing.source == "qihoo360",
                        StoreListing.is_active.is_(True),
                        StoreListing.detail_url.is_not(None),
                        StoreListing.store_item_id.not_in(select(excluded.c.store_item_id)),
                        or_(
                            StoreListing.detail_verified_at.is_(None),
                            StoreListing.icon_url.is_(None),
                            StoreListing.icon_url == "",
                        ),
                    )
                    .order_by(StoreListing.store_item_id)
                    .limit(limit if limit else 200000),
                )
            ).all()
            logger.info("queued rows to enrich: %s", len(rows))
            for idx, row in enumerate(rows, 1):
                sid = row.store_item_id
                page = row.detail_url
                # Human-accessible mainList detail URL when the stored one is
                # the legacy /soft/show/appid form: same SSR template.
                import re

                m = re.search(r"/soft/show/appid/(\d+)", page or "")
                if m:
                    page = f"https://baoku.360.cn/soft/show/appid/{sid}"
                item = CollectedItem(
                    source="qihoo360",
                    store_item_id=sid,
                    name=row.name or "",
                    version_claimed=row.version_claimed,
                    publisher_claimed=row.publisher_claimed,
                    category=row.category,
                    license_type=row.license_type,
                    store_date=row.store_date,
                    detail_url=page,
                    download_reference=row.download_reference,
                    icon_url=row.icon_url,
                    os_claimed=row.os_claimed,
                    description=row.description,
                    raw_metadata=dict(row.raw_metadata or {}),
                    evidence_url=page,
                )
                try:
                    response = await collector.fetch(page)
                    item = collector.parse_detail_page(response.text, str(response.url), item)
                    # Icon recovery: manifest-imported rows carry no icon; the
                    # detail page exposes it at img.soft-icon (protocol-relative).
                    from bs4 import BeautifulSoup

                    icon_node = BeautifulSoup(response.text, "lxml").select_one("img.soft-icon")
                    if icon_node:
                        icon = (icon_node.get("src") or "").strip()
                        if icon.startswith("//"):
                            icon = "https:" + icon
                        if icon:
                            item.icon_url = icon
                    item.evidence_body = response.content
                    item.evidence_status = response.status_code
                    item.evidence_content_type = response.headers.get("content-type")
                    item.evidence_headers = dict(response.headers)
                    item.raw_metadata["detail_verified"] = True
                    outcome = await _upsert_item(session, item, notify=False, collector=collector)
                    await session.commit()
                    processed += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("row %s failed: %s", sid, exc)
                    await session.rollback()
                if processed % 500 == 0:
                    logger.info("progress %d/%d", processed, len(rows))
        logger.info("backfill done processed=%d", processed)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
