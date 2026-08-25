"""Precision-loss guard for store version-change events (v7).

Toy catalog entries (mini-games, year-styled templates) flap between display
forms — 1.0 -> 2, 1.8 -> 3, 1.0 -> 2003 — and announcing those as version
updates erodes trust in the feed. All four real incidents lost dotted
precision; all 116 legitimate updates preserved or increased it. The guard
downgrades precision-loss flips to metadata changes.
"""
from __future__ import annotations

from app.services.collector_runner import _precision_reduced


def test_real_incidents_are_flagged() -> None:
    # the four observed junk events
    assert _precision_reduced("1.0", "2")
    assert _precision_reduced("1.8", "3")
    assert _precision_reduced("1.0", "2003")
    assert _precision_reduced("1.0 20090729", "20090729")


def test_legitimate_updates_pass() -> None:
    assert not _precision_reduced("7.0.0.764", "7.0.6.771")
    assert not _precision_reduced("4.34", "4.34.0.8979")   # precision gain
    assert not _precision_reduced("5.6.4.1014", "5.6.4.1015")
    assert not _precision_reduced("45", "46")              # equal segments allowed
    assert not _precision_reduced(None, "1.0")             # baseline has no old side


def test_non_numeric_versions_fall_back_to_dot_count() -> None:
    assert _precision_reduced("1.0 beta", "3")
    assert not _precision_reduced("3", "3.1 unstable")
