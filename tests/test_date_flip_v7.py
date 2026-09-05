"""Date-format-flip guard for store version-change events (v7).

A slice of the catalog carries its update DATE in the version slot, and the
list vs detail pages render it in different forms. Those flips were 22% of
all version-change events ever emitted (26/120). Cross-format date changes
and compact-pair changes are downgraded to metadata changes; same-format
FORWARD dashed/dotted bumps (v10) announce as real date-versioned releases.
"""
from __future__ import annotations

from app.services.collector_runner import _date_format_flip, _is_dateish


def test_real_incidents_are_flagged() -> None:
    assert _date_format_flip("2012-02-14", "2012.01")      # 电脑算命专家
    assert _date_format_flip("2015-03-02", "2015.5")       # C/C++实验系统
    assert _date_format_flip("2019-07-16", "2019.07")      # Sysinternals Suite
    assert _date_format_flip("20090729", "20120214")       # compact forms


def test_is_dateish_shapes() -> None:
    assert _is_dateish("2012-02-14")
    assert _is_dateish("2012.01")
    assert _is_dateish("20150302")
    assert not _is_dateish("1.0")
    assert not _is_dateish("45")
    assert not _is_dateish("1.0 20090729")   # extra prefix: not a pure date
    assert not _is_dateish(None)


def test_legitimate_version_updates_pass() -> None:
    assert not _date_format_flip("7.0.0.764", "7.0.6.771")
    assert not _date_format_flip("4.34", "4.34.0.8979")
    assert not _date_format_flip("1.0", "2")          # handled by precision guard
    # v10: a same-format FORWARD date-versioned release is real and announces
    # (cross-format flips and backwards moves stay downgraded).
    assert not _date_format_flip("2015.3", "2016.1")
    assert not _date_format_flip("2012-01-01", "2012-03-01")


def test_backward_date_flips_also_blocked() -> None:
    # cross-format re-renderings and backwards moves keep no version semantics
    assert _date_format_flip("2012.01", "2012-02-14")
    assert _date_format_flip("2012-01-14", "2012.01")


def test_slot_switches_between_number_and_date_blocked() -> None:
    # legacy entries switching the version slot between a real number and a
    # date display (real incidents #43/#55/#85/#97/#98)
    assert _date_format_flip("1987-08-01", "1.0")
    assert _date_format_flip("1996-10-25", "1.0")
    assert _date_format_flip("2.0", "2014.11")
    assert _date_format_flip("2.0", "2013.1")
    assert _date_format_flip("2.0", "2011.8")
