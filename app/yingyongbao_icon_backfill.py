"""应用宝手动导入条目的每日图标回填（严格串行、低频、版本更新优先）。

背景：应用宝（sj.qq.com）会封禁高频/并发访问，因此应用宝来源运行在
manual_import_only 模式——手动导入的条目从不自动请求，全部缺图标。
本模块是运营者通过 cron 每天调用一次的显式回填通道：

- **串行**：单进程顺序请求，复用 YingyongbaoCollector 的节流管道
  （>=30s 间隔、robots crawl-delay、每日请求预算 SourceRequestBudget），
  不引入任何并发；
- **低频**：--limit 限制单次数量（默认 600；18k 条目约 30 天补齐一轮），
  每日仅由 cron 触发一次；
- **版本更新优先**：最近 30 天核对为“今日有更新/升级”的条目排最前，
  其余按最久未回填排序；
- 图标与版本来自详情页 __NEXT_DATA__（复用 parse_detail_page 的身份校验
  与 schema 校验）；已入库版本发生变化时按跨实体去重播报
  STORE_VERSION_CHANGED。

不走通知渠道；版本变化时会把本次详情页正文存为证据快照
（evidence_snapshot_id → /open/evidence/{id} 可复核）；schema 解析失败立即停止整个运行
（与主采集器一致——解析器坏了不能继续请求上千个页面）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import uuid
from datetime import timedelta

from sqlalchemy import select
from app.services.yingyongbao_daily import daily_version

from app.algorithms.versions import version_is_newer, versions_equal
from app.collectors.base import CollectorError, SourceHTTPError
from app.collectors.yingyongbao import YingyongbaoCollector
from app.db import SessionLocal
from app.models import (
    DiscoveryEvent,
    EventType,
    EvidenceSnapshot,
    StoreListing,
    YingyongbaoCheck,
    YingyongbaoImport,
)
from app.services.collector_runner import _recent_same_entity_announcement
from app.services.snapshots import store_snapshot
from app.timeutil import utcnow

logger = logging.getLogger(__name__)

MANUAL_MODE = "manual_import"
PRIORITY_WINDOW_DAYS = 30


async def select_targets(session, *, limit: int, settings) -> list[StoreListing]:
    """候选选择：缺图标（或从未回填）的手动导入条目，版本更新优先。

    排序键：
    1) 最近 30 天核对结果为“今日有更新/升级”的条目（版本更新优先）；
    2) 其余按最久未回填（icon_backfilled_at 最早/缺失在前）；
    3) id 稳定排序。
    运营者导入的全部条目均可请求（采集器允许清单 ∪ 已导入包）。
    """
    cutoff = utcnow() - timedelta(days=PRIORITY_WINDOW_DAYS)
    recently_updated = (
        select(YingyongbaoCheck.listing_id)
        .join(YingyongbaoImport, YingyongbaoImport.id == YingyongbaoCheck.import_id)
        .where(
            YingyongbaoCheck.listing_id.is_not(None),
            YingyongbaoCheck.status == "updated",
            YingyongbaoImport.checked_at >= cutoff,
        )
    )
    return list(
        (
            await session.scalars(
                select(StoreListing)
                .where(
                    StoreListing.source == "yingyongbao",
                    StoreListing.is_active.is_(True),
                    StoreListing.detail_url.is_not(None),
                    StoreListing.detail_url != "",
                    StoreListing.raw_metadata["monitor_mode"].as_string() == MANUAL_MODE,
                    StoreListing.icon_url.is_(None)
                    | (StoreListing.icon_url == "")
                    | StoreListing.raw_metadata["icon_backfilled_at"].as_string().is_(None),
                )
                .order_by(
                    StoreListing.id.in_(recently_updated).desc(),
                    StoreListing.raw_metadata["icon_backfilled_at"].as_string().asc().nullsfirst(),
                    StoreListing.id.asc(),
                )
                .limit(limit)
            )
        ).all()
    )


async def run(*, limit: int, dry_run: bool, settings=None) -> dict:
    from app.config import get_settings

    base = settings or get_settings()
    # 运营者显式发起的回填：仅在本进程内解除 manual_import_only 的请求禁令，
    # 不影响生产配置与主管线（主管线依旧绝不请求应用宝）。
    effective = base.model_copy(update={"yingyongbao_manual_import_only": False})
    # 版本升级播报开关：关闭时只核验/写回目录版本，不产生事件（由每日导入核对表负责播报）。
    announce_versions = bool(getattr(base, "yingyongbao_backfill_announce_versions", True))
    collector = YingyongbaoCollector(settings=effective)

    stats: dict = {
        "selected": 0, "fetched": 0, "icons_set": 0, "version_changes": 0, "version_updates_silent": 0,
        "not_found_404": 0, "schema_errors": 0,
        "stopped_reason": None,
    }
    started = utcnow()

    async with SessionLocal() as session:
        targets = await select_targets(session, limit=limit, settings=effective)
        stats["selected"] = len(targets)
        if dry_run:
            return {
                **stats,
                "dry_run": True,
                "first_targets": [
                    {"id": t.store_item_id, "name": t.name, "version": t.version_claimed}
                    for t in targets[:10]
                ],
            }

        for index, listing in enumerate(targets, start=1):
            try:
                response, parsed = await collector.fetch_detail_for_recheck(listing)
            except SourceHTTPError as error:
                if error.status_code == 404:
                    stats["not_found_404"] += 1
                    listing.raw_metadata = {
                        **(listing.raw_metadata or {}),
                        "icon_backfilled_at": utcnow().isoformat(),
                        "icon_backfill_404": True,
                    }
                    await session.commit()
                    continue
                stats["stopped_reason"] = f"http_{error.status_code}"
                break
            except CollectorError as error:
                # 预算耗尽 / 限速门 / 冷却 / schema 解析失败：全部立即停止。
                stats["stopped_reason"] = str(error)
                break
            stats["fetched"] += 1
            now = utcnow()
            evidence_id = None
            body = getattr(response, "content", None)
            if body:
                try:
                    stored = store_snapshot("yingyongbao", body, suffix=".html")
                    snapshot = await session.scalar(
                        select(EvidenceSnapshot).where(EvidenceSnapshot.sha256 == stored.sha256)
                    )
                    if snapshot is None:
                        headers = getattr(response, "headers", None) or {}
                        snapshot = EvidenceSnapshot(
                            listing_id=listing.id,
                            source="yingyongbao",
                            url=str(getattr(response, "url", None) or listing.detail_url or "unknown://"),
                            fetched_at=now,
                            http_status=getattr(response, "status_code", None),
                            content_type=headers.get("content-type") or "text/html",
                            sha256=stored.sha256,
                            storage_path=stored.path,
                            response_headers={
                                key: value
                                for key, value in headers.items()
                                if key.lower() in {"etag", "last-modified", "content-type", "date", "cache-control"}
                            },
                        )
                        session.add(snapshot)
                        await session.flush()
                    elif snapshot.listing_id is None:
                        snapshot.listing_id = listing.id
                    evidence_id = snapshot.id
                except Exception:  # 证据落盘失败不能阻断回填
                    logger.exception(
                        "yingyongbao icon backfill: evidence snapshot failed for %s", listing.store_item_id
                    )
            icon_before = listing.icon_url
            if parsed.icon_url and parsed.icon_url != icon_before:
                listing.icon_url = parsed.icon_url
                stats["icons_set"] += 1
            # 详情页常把版本写成 "V1.4.10"，工作簿是 "1.4.10"：必须归一化后
            # 比较，只有真正更新的版本才写库并播报，否则图标回填会制造假更新
            # （1.4.10 -> V1.4.10），并与每日导入互相翻转、反复播报。
            incoming = (parsed.version_claimed or "").strip()
            old_version = listing.version_claimed
            version_changed = bool(
                incoming
                and old_version
                and not versions_equal(daily_version(incoming), daily_version(old_version))
                and version_is_newer(daily_version(incoming), daily_version(old_version))
            )
            # 注意：clean_version 会剥掉尾部括号（1.2.3(456) -> 1.2.3(456），
            # 只能用于比较，不能用于写回存储的版本号。
            listing.detail_verified_at = now
            listing.raw_metadata = {
                **(listing.raw_metadata or {}),
                "icon_backfilled_at": now.isoformat(),
            }
            if version_changed:
                if announce_versions and not await _recent_same_entity_announcement(session, listing, incoming):
                    session.add(
                        DiscoveryEvent(
                            id=str(uuid.uuid4()),
                            listing_id=listing.id,
                            event_type=EventType.STORE_VERSION_CHANGED,
                            old_version=old_version,
                            new_version=incoming,
                            changed_fields=["version_claimed"],
                            created_at=now,
                            evidence_snapshot_id=evidence_id,
                        )
                    )
                    stats["version_changes"] += 1
                else:
                    stats["version_updates_silent"] += 1
                listing.version_claimed = incoming
            await session.commit()
            if index % 10 == 0:
                print(
                    f"progress {index}/{len(targets)} fetched={stats['fetched']} "
                    f"icons={stats['icons_set']} versions={stats['version_changes']}",
                    flush=True,
                )

    stats["elapsed_seconds"] = round((utcnow() - started).total_seconds(), 1)
    return stats


async def amain() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=600, help="本次最多回填的条目数")
    parser.add_argument("--dry-run", action="store_true", help="只列出候选与排序，不发请求")
    args = parser.parse_args()
    stats = await run(limit=args.limit, dry_run=args.dry_run)
    print(json.dumps(stats, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))
