from __future__ import annotations

import argparse
import asyncio
import json
from app.timeutil import utcnow
from pathlib import Path

from sqlalchemy import delete, select, update

from app.collectors import COLLECTOR_TYPES
from app.source_registry import ACTIVE_SOURCE_KEYS, active_source_short_names
from app.db import SessionLocal, init_db
from app.models import SourceExclusion, SourceState, StoreListing, WatchedItem
from app.scheduler import scheduler_loop
from app.services.audit import write_audit
from app.services.collector_runner import run_collector
from app.services.notifications import process_pending_once, send_test_notifications
from app.services.bootstrap import bootstrap_default_workspace
from app.services.demo import seed_demo_data
from app.services.watchlist import ListingHit, match_names


async def _main() -> None:
    parser = argparse.ArgumentParser(description="PC Software Radar CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("init-db", help="Create database tables")
    subparsers.add_parser("bootstrap", help="Create the initial workspace and owner")
    seed = subparsers.add_parser(
        "seed-demo",
        help="【仅 UI 联调】写入假数据；生产/真实采集不要使用",
    )
    seed.add_argument(
        "--i-know-this-is-fake",
        action="store_true",
        help="必须显式确认：写入的是 example.com 演示数据，不是真实商店采集",
    )

    crawl = subparsers.add_parser("crawl", help="Run a collector once")
    crawl.add_argument("source", choices=["all", *ACTIVE_SOURCE_KEYS])

    subparsers.add_parser("scheduler", help="Run the recurring collector scheduler")
    subparsers.add_parser("notify-once", help="Deliver due notification outbox rows once")
    subparsers.add_parser("test-notifications", help="Send one test message to every configured channel")

    baseline = subparsers.add_parser("baseline", help="Inspect or reset source baselines")
    baseline.add_argument("action", choices=["status", "reset"])
    baseline.add_argument("source", nargs="?", choices=[*ACTIVE_SOURCE_KEYS])

    exclusions = subparsers.add_parser(
        "exclusions",
        help="Manage the collector exclusion list (items that must never re-enter the catalog)",
    )
    ex_sub = exclusions.add_subparsers(dest="ex_action", required=True)
    ex_sub.add_parser("list", help="Show all exclusions")
    ex_add = ex_sub.add_parser("add", help="Exclude a store item from collection")
    ex_add.add_argument("source", choices=[*ACTIVE_SOURCE_KEYS])
    ex_add.add_argument("store_item_id")
    ex_add.add_argument("--reason", default=None)
    ex_rm = ex_sub.add_parser("remove", help="Stop excluding a store item")
    ex_rm.add_argument("source", choices=[*ACTIVE_SOURCE_KEYS])
    ex_rm.add_argument("store_item_id")
    ex_import = ex_sub.add_parser(
        "import-backup",
        help="Import store_item_ids from a backup JSON (e.g. data/backups/dead_listings.json)",
    )
    ex_import.add_argument("source", choices=[*ACTIVE_SOURCE_KEYS])
    ex_import.add_argument("backup_file")
    ex_import.add_argument("--reason", default="imported from bulk cleanup")

    watch = subparsers.add_parser(
        "watch-import",
        help="Import a curated name list (one per line) into the watch list; writes an unmatched report to the Desktop",
    )
    watch.add_argument("txt_path", nargs="?", default=r"C:\Users\YDSD\Downloads\当前严格热门PC软件_去重完整版.txt")
    watch.add_argument("--dry-run", action="store_true", help="Match and report only; do not write the database")
    watch.add_argument("--clear", action="store_true", help="Deactivate existing watch rows before importing")

    args = parser.parse_args()
    await init_db()

    if args.command == "init-db":
        print("database initialized")
        return
    if args.command == "bootstrap":
        await bootstrap_default_workspace()
        print("bootstrap workspace initialized")
        return
    if args.command == "seed-demo":
        if not args.i_know_this_is_fake:
            raise SystemExit(
                "拒绝执行：seed-demo 会写入假数据（example.com）。\n"
                "若仅用于 UI 联调，请加参数：python -m app.cli seed-demo --i-know-this-is-fake\n"
                "真实数据请用：python -m app.cli crawl tencent|qihoo360|lenovo 或后台「采集」按钮。"
            )
        await bootstrap_default_workspace()
        print(json.dumps(await seed_demo_data(), ensure_ascii=False, indent=2))
        print("警告：以上为演示假数据，detail_url 指向 example.com，可被真实采集覆盖。", flush=True)
        return
    if args.command == "scheduler":
        # Same single-instance contract as `python -m app.scheduler`: without
        # the lock a CLI-launched scheduler survives stack restarts (the
        # kill list only matches app.scheduler) and then runs concurrently
        # with the service scheduler — duplicate crawls racing for leases.
        from app.scheduler import acquire_instance_lock, release_instance_lock

        if not acquire_instance_lock():
            raise SystemExit("另一个采集调度器实例正在运行（scheduler.lock 被占用）。")
        try:
            await scheduler_loop()
        finally:
            release_instance_lock()
        return
    if args.command == "notify-once":
        print(json.dumps(await process_pending_once(), ensure_ascii=False))
        return
    if args.command == "test-notifications":
        print(json.dumps(await send_test_notifications(), ensure_ascii=False, indent=2))
        return
    if args.command == "baseline":
        async with SessionLocal() as session:
            if args.action == "status":
                rows = list((await session.scalars(select(SourceState).order_by(SourceState.source))).all())
                print(
                    json.dumps(
                        [
                            {
                                "source": row.source,
                                "baseline_completed_at": row.baseline_completed_at.isoformat()
                                if row.baseline_completed_at
                                else None,
                                "last_success_at": row.last_success_at.isoformat() if row.last_success_at else None,
                                "last_run_id": row.last_run_id,
                            }
                            for row in rows
                        ],
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return
            if not args.source:
                parser.error("baseline reset requires a source")
            row = await session.get(SourceState, args.source)
            if row is None:
                row = SourceState(source=args.source)
                session.add(row)
            row.baseline_completed_at = None
            await session.commit()
            print(f"baseline reset: {args.source}")
            return
    if args.command == "exclusions":
        async with SessionLocal() as session:
            if args.ex_action == "list":
                rows = list((await session.scalars(select(SourceExclusion).order_by(SourceExclusion.source, SourceExclusion.store_item_id))).all())
                print(
                    json.dumps(
                        [
                            {
                                "source": row.source,
                                "store_item_id": row.store_item_id,
                                "reason": row.reason,
                                "created_at": row.created_at.isoformat() if row.created_at else None,
                            }
                            for row in rows
                        ],
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return
            if args.ex_action == "add":
                existing = (
                    await session.execute(
                        select(SourceExclusion).where(
                            SourceExclusion.source == args.source,
                            SourceExclusion.store_item_id == args.store_item_id,
                        )
                    )
                ).scalar_one_or_none()
                if existing:
                    print(f"already excluded: {args.source}:{args.store_item_id}")
                    return
                session.add(SourceExclusion(source=args.source, store_item_id=args.store_item_id, reason=args.reason))
                await session.commit()
                print(f"excluded {args.source}:{args.store_item_id}")
                return
            if args.ex_action == "remove":
                deleted = await session.execute(
                    delete(SourceExclusion).where(
                        SourceExclusion.source == args.source,
                        SourceExclusion.store_item_id == args.store_item_id,
                    )
                )
                await session.commit()
                print(f"removed {deleted.rowcount} exclusion(s) for {args.source}:{args.store_item_id}")
                return
            if args.ex_action == "import-backup":
                with open(args.backup_file, encoding="utf-8") as f:
                    data = json.load(f)
                sids = [item["store_item_id"] for item in data.get("listings", [])]
                existing = {
                    row.store_item_id
                    for row in (
                        await session.execute(
                            select(SourceExclusion.store_item_id).where(SourceExclusion.source == args.source)
                        )
                    ).all()
                }
                added = 0
                for sid in sids:
                    if sid in existing:
                        continue
                    session.add(SourceExclusion(source=args.source, store_item_id=sid, reason=args.reason))
                    existing.add(sid)
                    added += 1
                await session.commit()
                print(f"imported {added} exclusions (skipped {len(sids) - added} already present) for {args.source}")
                return
    if args.command == "watch-import":
        names = [
            line.strip()
            for line in Path(args.txt_path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        async with SessionLocal() as session:
            rows_all = (
                await session.execute(
                    select(
                        StoreListing.source,
                        StoreListing.store_item_id,
                        StoreListing.id,
                        StoreListing.name,
                        StoreListing.is_active,
                        StoreListing.detail_url,
                    )
                )
            ).all()
            listings = [
                ListingHit(
                    source=r.source,
                    store_item_id=r.store_item_id,
                    listing_id=r.id,
                    name=r.name,
                    is_active=r.is_active,
                    has_detail_url=bool(r.detail_url),
                )
                for r in rows_all
            ]
            matches, unmatched = match_names(names, listings)

            by_source: dict[str, int] = {source: 0 for source in ACTIVE_SOURCE_KEYS}
            matched_entries: dict[str, list[dict]] = {}
            for m in matches:
                for h in m.hits:
                    by_source[h.source] = by_source.get(h.source, 0) + 1
                    matched_entries.setdefault(m.name, []).append(
                        {"source": h.source, "sid": h.store_item_id, "name": h.name}
                    )

            now = utcnow().strftime("%Y%m%d_%H%M")
            report = Path(r"C:\Users\YDSD\Desktop") / f"watch-import报告_{now}.txt"
            report_lines = [
                "PC Software Radar — 关注名单导入报告",
                f"名单文件: {args.txt_path}",
                f"总行数: {len(names)}",
                f"去重后唯一名字: {len(matches) + len(unmatched)}",
                f"匹配成功: {len(matches)} 个名字",
                "  " + " / ".join(
                    f"{active_source_short_names().get(source, source)}命中: {by_source.get(source, 0)} 条"
                    for source in ACTIVE_SOURCE_KEYS
                ),
                f"未匹配: {len(unmatched)} 个名字",
                "",
                "【匹配明细】",
            ]
            for m in matches:
                detail = ", ".join(f"{e['source']}:{e['sid']}({e['name']})" for e in matched_entries[m.name])
                report_lines.append(f"  {m.name} -> {detail}")
            report_lines.append("")
            report_lines.append("【未匹配名单】")
            for u in unmatched:
                report_lines.append(f"  {u['name']}  <- {u['reason']}")
            report_text = "\n".join(report_lines)
            report.write_text("\ufeff" + report_text, encoding="utf-8")
            print(f"报告已写入: {report}")
            print(f"匹配 {len(matches)} 个名字, 未匹配 {len(unmatched)} 个")

            if args.dry_run:
                print("--dry-run: 未写入数据库")
                return

            if args.clear:
                await session.execute(
                    update(WatchedItem).where(WatchedItem.is_active.is_(True)).values(is_active=False)
                )

            # 查全部已有 watch 行(含被 --clear 停用的), 导入时重新激活而非重复插入
            existing_rows = (
                await session.execute(
                    select(WatchedItem).where(WatchedItem.is_active.is_(False))
                )
            ).scalars().all()
            existing_map = {(r.source, r.store_item_id): r for r in existing_rows}
            active_keys = {
                (row.source, row.store_item_id)
                for row in (
                    await session.execute(
                        select(WatchedItem.source, WatchedItem.store_item_id)
                        .where(WatchedItem.is_active.is_(True))
                    )
                ).all()
            }
            added = 0
            reactivated = 0
            for m in matches:
                for h in m.hits:
                    key = (h.source, h.store_item_id)
                    if key in active_keys:
                        continue
                    row = existing_map.get(key)
                    if row is not None:
                        row.is_active = True
                        row.name = h.name
                        if row.listing_id != h.listing_id:
                            row.listing_id = h.listing_id
                        reactivated += 1
                        active_keys.add(key)
                        continue
                    session.add(
                        WatchedItem(
                            source=h.source,
                            store_item_id=h.store_item_id,
                            name=h.name,
                            listing_id=h.listing_id,
                        )
                    )
                    active_keys.add(key)
                    added += 1
            await session.commit()
            await write_audit(
                session,
                action="watch.import",
                resource_type="watched_items",
                metadata={"names": len(matches), "added": added, "reactivated": reactivated, "file": args.txt_path},
            )
            await session.commit()
            print(f"已写入 {added} 条新关注条目，重新激活 {reactivated} 条（合并导入，已存在的自动跳过）")
            return

    if args.command == "crawl":
        sources = list(ACTIVE_SOURCE_KEYS) if args.source == "all" else [args.source]
        for source in sources:
            run = await run_collector(source)
            print(
                json.dumps(
                    {
                        "id": run.id,
                        "source": run.source,
                        "status": run.status.value,
                        "fetched": run.fetched_count,
                        "new": run.new_count,
                        "changed": run.changed_count,
                        "errors": run.error_count,
                        "message": run.message,
                        "metadata": run.metadata_json,
                    },
                    ensure_ascii=False,
                )
            )


if __name__ == "__main__":
    asyncio.run(_main())
