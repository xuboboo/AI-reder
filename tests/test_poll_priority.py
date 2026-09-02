"""Detail-poll rotation priority must survive the collector's budget trim.

The runner ranks the known-id poll batch (manual hot list, then auto hot list,
then frequently-updating, then coarse-version, then longest-unverified) and
hands it over in that order. The collectors then trim the batch to their own
enrichment budget — a trim that used to sort by store_item_id, throwing the
ranking away and polling whichever sids happened to sort first.
"""
from __future__ import annotations

from app.collectors.qihoo360 import Qihoo360Collector
from app.collectors.tencent import TencentCollector
from app.config import Settings


def test_poll_rank_follows_runner_order() -> None:
    # Deliberately reverse-lexical so a sid sort would invert the ranking.
    ordered = ["900", "80", "7", "600003261"]
    collector = TencentCollector(settings=Settings(), poll_ids=ordered)
    assert collector.poll_ids == set(ordered)
    assert [sid for sid in sorted(ordered, key=lambda s: collector.poll_rank[s])] == ordered
    # Unknown ids sort last, never ahead of a ranked one.
    assert collector.poll_rank.get("missing", 1 << 30) > max(collector.poll_rank.values())


def test_budget_trim_keeps_highest_priority_ids() -> None:
    ordered = [str(sid) for sid in range(900, 890, -1)]  # 900, 899, ... 891
    collector = Qihoo360Collector(settings=Settings(), poll_ids=ordered)
    budget = 3
    trimmed = sorted(ordered, key=lambda sid: collector.poll_rank.get(sid, 1 << 30))[:budget]
    assert trimmed == ordered[:budget]
    # The old lexical trim would have picked the numerically smallest sids.
    assert trimmed != sorted(ordered)[:budget]


def test_set_poll_ids_still_accepted() -> None:
    """Callers passing an unordered set (scripts, older code paths) keep working."""
    collector = TencentCollector(settings=Settings(), poll_ids={"1", "2"})
    assert collector.poll_ids == {"1", "2"}
    assert set(collector.poll_rank) == {"1", "2"}
