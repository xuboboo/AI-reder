from __future__ import annotations

import json

from app.collectors.qihoo360 import Qihoo360Collector
from app.config import Settings


def _write_snapshot(path, *, collected: int, total: int, sids: dict) -> None:
    path.write_text(
        json.dumps(
            {
                "categories": {"xtgj": {"data_total": total, "collected": collected}},
                "sids": sids,
            }
        ),
        encoding="utf-8",
    )


async def test_full_catalog_snapshot_supplies_only_rotated_category_tail(tmp_path, monkeypatch) -> None:
    complete = tmp_path / "q360_snapshot_20260927_1200.json"
    incomplete = tmp_path / "q360_snapshot_20260928_1200.json"
    _write_snapshot(
        complete,
        collected=2,
        total=2,
        sids={
            "100": {"name": "Aggregate app", "slug": "xtgj", "category": "系统工具"},
            "200": {"name": "Category-only app", "slug": "bgrj", "category": "办公软件"},
        },
    )
    _write_snapshot(
        incomplete,
        collected=1,
        total=2,
        sids={"300": {"name": "From partial snapshot", "slug": "xtgj"}},
    )
    monkeypatch.setenv("Q360_AUDIT_DIR", str(tmp_path))

    async with Qihoo360Collector(settings=Settings()) as collector:
        collector.poll_ids = {"100", "200", "300", "400"}
        collector.poll_rank = {"100": 0, "200": 1, "300": 2, "400": 3}
        candidates = collector._snapshot_poll_candidates({"100"})

    assert set(candidates) == {"200"}
    item = candidates["200"]
    assert item.name == "Category-only app"
    assert item.category == "办公软件"
    assert item.detail_url == "https://baoku.360.cn/bgrj/200.html"
    assert item.raw_metadata["full_catalog_snapshot"] is True
