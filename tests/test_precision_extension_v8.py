"""Precision-extension guard for store version-change events (v8).

Detail pages reveal full builds of releases the list API abbreviates:
1.8 -> 1.8.85.127 (WeChat mini-game runtime flooded the feed with thousands
of these). Same release, longer spelling — precision housekeeping, never an
update announcement. Real bumps keep the segment count and still announce.
"""
from __future__ import annotations

from app.services.collector_runner import _precision_extended


def test_precision_reveals_are_flagged() -> None:
    assert _precision_extended("1.8", "1.8.85.127")
    assert _precision_extended("4.34", "4.34.0.8979")
    assert _precision_extended("11.178", "11.178.5334.0")
    assert _precision_extended("6.5", "6.5.5.22")


def test_real_updates_pass_through() -> None:
    assert not _precision_extended("7.0.0.764", "7.0.6.771")  # same length bump
    assert not _precision_extended("5.6.4.1014", "5.6.4.1015")
    assert not _precision_extended("1.8", "1.9")              # real minor bump
    assert not _precision_extended("45", "46")
    assert not _precision_extended("2.3", "3.0")              # different prefix


def test_reversed_or_malformed_never_match() -> None:
    assert not _precision_extended("1.8.85.127", "1.8")       # shrink, not extend
    assert not _precision_extended("1.8", "2.8.1")            # diverges at seg 1
    assert not _precision_extended("1.8 beta", "banana")      # unparseable
    assert not _precision_extended(None, "1.0")
    assert not _precision_extended("1.0", None)
    assert not _precision_extended("1.0", "")                 # empty new side
