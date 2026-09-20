"""One-shot re-assessment of monitoring items scored by evidence-fusion v1.2.

v1.3 修复了两类系统性偏差：
- `or scored` 兜底架空可信底线（无可信证据时全量参与选优、基线静默采纳）；
- consensus/confidence 按观测条数计分，同源回声簇可把 confidence 推满。

存量 v1.2 check 的 confidence 因此普遍虚高。本脚本对每个 item 取其最新一条
v1.2 SUCCEEDED check，从持久化的 VersionObservation 行离线重跑 v1.3
fuse_observations：

- **永不改写 current_version**：重评只"诚实化" item.confidence；版本是否
  变化交给重新调度后的在线管线按正常审核门裁决。
- 弱证据条目（credible_evidence=False 或 confidence < --confidence-floor）
  把 next_check_at 拨到当下并入队 monitor.check（trigger=manual），复用
  在线管线重评。
- --create-reviews：对"垃圾版本已被基线收养"的条目（重算选中版本 ==
  current_version，在线重评会因 changed=False 永不触发审核门）直接创建
  确认型 UpdateReviewCase（proposed==current，approve 端已放行该形态），
  交人工确认基线。
- 顺带把 version_channel 统一 casefold：v11 修复前 PATCH 可写入 "Stable"，
  而 stable_only 判定是精确相等，会静默关闭预发布过滤。

默认 dry-run：只打印汇总并写 CSV 报告，不做任何写操作；--apply 打开写入；
--create-reviews 隐含 --apply。可重复执行：item 的最新 check 一旦已是
v1.3（在线重评已发生）即自动跳过；确认型 case 按 item+PENDING 与
check_id 唯一约束双重去重。

Usage:
  .venv/Scripts/python scripts/reassess_evidence_v11.py                      # dry-run
  .venv/Scripts/python scripts/reassess_evidence_v11.py --apply
  .venv/Scripts/python scripts/reassess_evidence_v11.py --apply --create-reviews
  可选：--confidence-floor 0.72  --report data/reports/reassess_evidence_v11.csv
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.algorithms.evidence import CandidateObservation, fuse_observations
from app.config import get_settings
from app.db import SessionLocal
from app.models import (
    MonitoringCheck,
    ReviewSeverity,
    ReviewStatus,
    SoftwareLibraryItem,
    TaskStatus,
    UpdateReviewCase,
    VersionObservation,
)
from app.routing import monitor_subject
from app.services.runtime_monitoring import ensure_utc, utcnow
from app.tasks import create_task

OLD_ALGORITHM = "evidence-fusion-v1.2"


@dataclass
class Row:
    item_id: str
    workspace_id: str
    name: str
    current_version: str | None
    stored_selected: str | None
    recomputed_selected: str | None
    stored_confidence: float
    new_confidence: float
    credible: bool
    weak: bool
    channel_fixed: bool
    queued_check: bool
    review_case: bool
    action: str


async def _targets(session: AsyncSession) -> list[tuple[SoftwareLibraryItem, MonitoringCheck]]:
    """最新一条 v1.2 SUCCEEDED check，且该 item 的整体最新 check 仍是 v1.2
    （在线管线还没用 v1.3 重评过——重评过的条目自动跳过，保证可重复执行）。"""
    v12_checks = (
        await session.scalars(
            select(MonitoringCheck)
            .where(
                MonitoringCheck.algorithm_version == OLD_ALGORITHM,
                MonitoringCheck.status == TaskStatus.SUCCEEDED,
            )
            .order_by(MonitoringCheck.created_at.desc())
        )
    ).all()
    latest_v12: dict[str, MonitoringCheck] = {}
    for check in v12_checks:
        latest_v12.setdefault(check.library_item_id, check)

    pairs: list[tuple[SoftwareLibraryItem, MonitoringCheck]] = []
    for item_id, check in latest_v12.items():
        newest = await session.scalar(
            select(MonitoringCheck)
            .where(MonitoringCheck.library_item_id == item_id)
            .order_by(MonitoringCheck.created_at.desc())
            .limit(1)
        )
        if newest is not None and newest.algorithm_version == OLD_ALGORITHM:
            item = await session.get(SoftwareLibraryItem, item_id)
            if item is not None:
                pairs.append((item, check))
    return pairs


async def _queue_manual_check(session: AsyncSession, item: SoftwareLibraryItem) -> None:
    bucket = int(utcnow().timestamp() // 3600)
    await create_task(
        session,
        task_type="monitor.check",
        subject=monitor_subject(item.source_type),
        dedupe_key=f"manual:{item.id}:{bucket}",
        payload={"library_item_id": item.id, "trigger": "manual"},
        workspace_id=item.workspace_id,
        priority=item.priority,
    )
    item.next_check_at = utcnow()


async def _create_confirm_review(
    session: AsyncSession, item: SoftwareLibraryItem, check: MonitoringCheck, confidence: float, credible: bool
) -> bool:
    duplicate = await session.scalar(
        select(UpdateReviewCase.id)
        .where(
            UpdateReviewCase.library_item_id == item.id,
            UpdateReviewCase.status == ReviewStatus.PENDING,
        )
        .limit(1)
    )
    if duplicate is not None:
        return False
    check_taken = await session.scalar(
        select(UpdateReviewCase.id).where(UpdateReviewCase.check_id == check.id).limit(1)
    )
    if check_taken is not None:
        return False
    settings = get_settings()
    session.add(
        UpdateReviewCase(
            workspace_id=item.workspace_id,
            library_item_id=item.id,
            check_id=check.id,
            status=ReviewStatus.PENDING,
            severity=ReviewSeverity.HIGH,
            risk_score=max(settings.review_risk_threshold, 45.0),
            current_version=item.current_version,
            proposed_version=item.current_version,
            confidence=confidence,
            reasons_json=[
                {
                    "code": "no_credible_evidence",
                    "points": 45,
                    "message": "存量 v1.2 评估未达可信底线（evidence-fusion-v1.3 离线重评），建议人工确认基线版本",
                }
            ],
            evidence_json={
                "resassess": True,
                "source_algorithm": OLD_ALGORITHM,
                "recomputed_confidence": confidence,
                "credible_evidence": credible,
            },
            expires_at=utcnow() + timedelta(days=settings.review_expiry_days),
        )
    )
    return True


async def run(args: argparse.Namespace) -> int:
    apply = args.apply or args.create_reviews
    settings = get_settings()
    now = utcnow()
    rows: list[Row] = []

    async with SessionLocal() as session:
        pairs = await _targets(session)
        for item, check in pairs:
            observations = (
                await session.scalars(
                    select(VersionObservation).where(VersionObservation.check_id == check.id)
                )
            ).all()
            candidates = [
                CandidateObservation(
                    source_type=o.source_type,
                    source_name=o.source_name,
                    version=o.observed_version,
                    source_url=o.source_url,
                    published_at=ensure_utc(o.published_at) if o.published_at else None,
                    fetched_at=ensure_utc(o.fetched_at),
                    identity_score=o.identity_score,
                    channel=o.channel,
                    content_sha256=o.content_sha256,
                )
                for o in observations
            ]
            stable_only = item.version_channel == "stable"
            fusion = fuse_observations(candidates, stable_only=stable_only)
            selected = fusion.selected.normalized_version if fusion.selected else None
            credible = bool((fusion.explanation or {}).get("credible_evidence", True))
            weak = (not credible) or (fusion.confidence < args.confidence_floor)
            channel_fixed = item.version_channel != item.version_channel.casefold()
            queued = False
            reviewed = False
            action = "dry-run"

            if fusion.selected is None or not candidates:
                action = "no-evidence"
            elif apply:
                item.confidence = fusion.confidence
                if channel_fixed:
                    item.version_channel = item.version_channel.casefold()
                if weak and item.is_enabled:
                    await _queue_manual_check(session, item)
                    queued = True
                if (
                    args.create_reviews
                    and weak
                    and selected is not None
                    and item.current_version is not None
                    and selected == item.normalized_version
                ):
                    reviewed = await _create_confirm_review(
                        session, item, check, fusion.confidence, credible
                    )
                action = "applied"
            else:
                item_next = "reschedule+review" if weak else "-"
                action = f"dry-run:{item_next}"

            rows.append(
                Row(
                    item_id=item.id,
                    workspace_id=item.workspace_id,
                    name=item.name,
                    current_version=item.current_version,
                    stored_selected=check.selected_version,
                    recomputed_selected=selected,
                    stored_confidence=round(check.confidence, 4),
                    new_confidence=fusion.confidence,
                    credible=credible,
                    weak=weak,
                    channel_fixed=channel_fixed,
                    queued_check=queued,
                    review_case=reviewed,
                    action=action,
                )
            )

        if apply:
            await session.commit()

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "item_id", "workspace_id", "name", "current_version",
                "stored_selected", "recomputed_selected", "stored_confidence",
                "new_confidence", "credible", "weak", "channel_fixed",
                "queued_check", "review_case", "action",
            ]
        )
        for row in rows:
            writer.writerow(
                [
                    row.item_id, row.workspace_id, row.name, row.current_version or "",
                    row.stored_selected or "", row.recomputed_selected or "",
                    row.stored_confidence, row.new_confidence, row.credible, row.weak,
                    row.channel_fixed, row.queued_check, row.review_case, row.action,
                ]
            )

    weak_count = sum(1 for row in rows if row.weak)
    print(f"扫描 v1.2 条目: {len(rows)}")
    print(f"弱证据条目 (credible=False 或 confidence < {args.confidence_floor}): {weak_count}")
    print(f"已入队在线重评: {sum(1 for r in rows if r.queued_check)}")
    print(f"已建确认型复核: {sum(1 for r in rows if r.review_case)}")
    print(f"version_channel 归一: {sum(1 for r in rows if r.channel_fixed)}")
    print(f"模式: {'APPLY' if apply else 'DRY-RUN（--apply 打开写入）'}")
    print(f"报告: {report_path}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="离线重评 evidence-fusion v1.2 的监控条目（详见文件头）")
    parser.add_argument("--apply", action="store_true", help="执行写操作（缺省为 dry-run）")
    parser.add_argument(
        "--create-reviews",
        action="store_true",
        help="为已收养弱基线的条目创建确认型复核（隐含 --apply）",
    )
    parser.add_argument("--confidence-floor", type=float, default=0.72)
    parser.add_argument("--report", default="data/reports/reassess_evidence_v11.csv")
    args = parser.parse_args()

    if args.create_reviews:
        args.apply = True

    exit_code = asyncio.run(run(args))
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
