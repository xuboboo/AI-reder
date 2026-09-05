"""The two detail-poll knobs must not silently disagree.

`<source>_detail_poll_budget` only sizes the rotation batch the runner picks;
the collector then trims that batch to its own enrichment budget. Raising the
first alone changes nothing, which is exactly how 168a649 came to claim a
6000/run rotation while the collector could only spend 600.
"""
from __future__ import annotations

from app.config import Settings


def test_effective_cap_comes_from_the_collector_budget() -> None:
    # _env_file=None: hermetic — a deployment .env (e.g. LENOVO_DETAIL_BUDGET=2000)
    # must not leak into the unit test's expectations about code defaults.
    settings = Settings(_env_file=None, tencent_sitemap_detail_budget=600, qihoo360_detail_budget=400)
    assert settings.detail_poll_effective_cap("tencent") == 600
    assert settings.detail_poll_effective_cap("qihoo360") == 400
    assert settings.detail_poll_effective_cap("lenovo") == 1200
    # Both collectors apply a floor to their own budget.
    floors = Settings(_env_file=None, tencent_sitemap_detail_budget=10, qihoo360_detail_budget=10, lenovo_detail_budget=10)
    assert floors.detail_poll_effective_cap("tencent") == 200
    assert floors.detail_poll_effective_cap("qihoo360") == 50
    assert floors.detail_poll_effective_cap("lenovo") == 50


def test_mismatched_budgets_warn_and_name_the_knob_to_raise() -> None:
    settings = Settings(
        tencent_detail_poll_budget=6000,
        tencent_sitemap_detail_budget=600,
        qihoo360_detail_poll_budget=2400,
        qihoo360_detail_budget=400,
        lenovo_detail_poll_budget=2000,
        lenovo_detail_budget=700,
    )
    warnings = settings.detail_poll_budget_warnings()
    assert len(warnings) == 3
    tencent, qihoo, lenovo = warnings
    assert "TENCENT_DETAIL_POLL_BUDGET=6000" in tencent
    assert "600" in tencent and "TENCENT_SITEMAP_DETAIL_BUDGET" in tencent
    assert "QIHOO360_DETAIL_POLL_BUDGET=2400" in qihoo
    assert "QIHOO360_DETAIL_BUDGET" in qihoo
    assert "LENOVO_DETAIL_POLL_BUDGET=2000" in lenovo
    assert "LENOVO_DETAIL_BUDGET" in lenovo
    # Surfaced at API boot and in the dashboard's config-warning banner.
    assert set(warnings) <= set(settings.production_warnings())


def test_aligned_budgets_are_silent() -> None:
    settings = Settings(
        tencent_detail_poll_budget=600,
        tencent_sitemap_detail_budget=600,
        qihoo360_detail_poll_budget=400,
        qihoo360_detail_budget=400,
        lenovo_detail_poll_budget=700,
        lenovo_detail_budget=700,
    )
    assert settings.detail_poll_budget_warnings() == []
