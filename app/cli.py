from __future__ import annotations

import argparse
import asyncio
import json

from sqlalchemy import delete, select

from app.collectors import COLLECTOR_TYPES
from app.db import SessionLocal, init_db
from app.models import SourceExclusion, SourceState
from app.scheduler import scheduler_loop
from app.services.collector_runner import run_collector
from app.services.notifications import process_pending_once, send_test_notifications
from app.services.bootstrap import bootstrap_default_workspace
from app.services.demo import seed_demo_data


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
    crawl.add_argument("source", choices=["all", *COLLECTOR_TYPES.keys()])

    subparsers.add_parser("scheduler", help="Run the recurring collector scheduler")
    subparsers.add_parser("notify-once", help="Deliver due notification outbox rows once")
    subparsers.add_parser("test-notifications", help="Send one test message to every configured channel")

    baseline = subparsers.add_parser("baseline", help="Inspect or reset source baselines")
    baseline.add_argument("action", choices=["status", "reset"])
    baseline.add_argument("source", nargs="?", choices=[*COLLECTOR_TYPES.keys()])

    exclusions = subparsers.add_parser(
        "exclusions",
        help="Manage the collector exclusion list (items that must never re-enter the catalog)",
    )
    ex_sub = exclusions.add_subparsers(dest="ex_action", required=True)
    ex_sub.add_parser("list", help="Show all exclusions")
    ex_add = ex_sub.add_parser("add", help="Exclude a store item from collection")
    ex_add.add_argument("source", choices=[*COLLECTOR_TYPES.keys()])
    ex_add.add_argument("store_item_id")
    ex_add.add_argument("--reason", default=None)
    ex_rm = ex_sub.add_parser("remove", help="Stop excluding a store item")
    ex_rm.add_argument("source", choices=[*COLLECTOR_TYPES.keys()])
    ex_rm.add_argument("store_item_id")
    ex_import = ex_sub.add_parser(
        "import-backup",
        help="Import store_item_ids from a backup JSON (e.g. data/backups/dead_listings.json)",
    )
    ex_import.add_argument("source", choices=[*COLLECTOR_TYPES.keys()])
    ex_import.add_argument("backup_file")
    ex_import.add_argument("--reason", default="imported from bulk cleanup")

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
                "真实数据请用：python -m app.cli crawl tencent|qihoo360 或后台「采集」按钮。"
            )
        await bootstrap_default_workspace()
        print(json.dumps(await seed_demo_data(), ensure_ascii=False, indent=2))
        print("警告：以上为演示假数据，detail_url 指向 example.com，可被真实采集覆盖。", flush=True)
        return
    if args.command == "scheduler":
        await scheduler_loop()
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
    if args.command == "crawl":
        sources = list(COLLECTOR_TYPES) if args.source == "all" else [args.source]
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
