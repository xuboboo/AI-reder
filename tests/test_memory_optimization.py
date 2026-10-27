from __future__ import annotations

import asyncio
import contextlib
import random

import pytest
from rapidfuzz import fuzz

from app.config import Settings
from app.db import service_pool_override
from app.services import watchlist as watch
from app.services.bounded_tasks import bounded_map


@pytest.mark.asyncio
async def test_bounded_map_backpressure_and_close():
    gate = asyncio.Event()
    started, finished = [], []

    async def work(index):
        started.append(index)
        try:
            if index:
                await gate.wait()
            return index
        finally:
            finished.append(index)

    async with contextlib.aclosing(bounded_map(work, range(10000), limit=8)) as stream:
        assert await anext(stream) == 0
        await asyncio.sleep(0)
        assert len(started) == 8  # suspended consumer cannot allocate the tail
    assert sorted(started) == sorted(finished)


@pytest.mark.asyncio
async def test_bounded_map_failure_cancels_siblings():
    finished = []

    async def work(index):
        try:
            if index == 0:
                raise RuntimeError("failed item")
            await asyncio.Event().wait()
        finally:
            finished.append(index)

    with pytest.raises(RuntimeError, match="failed item"):
        async for _ in bounded_map(work, range(100), limit=4):
            pass
    assert sorted(finished) == list(range(4))


@pytest.mark.asyncio
async def test_bounded_map_all_results_and_parallelism():
    active = peak = 0

    async def work(index):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return index

    result = [item async for item in bounded_map(work, range(1000), limit=12)]
    assert sorted(result) == list(range(1000))
    assert peak == 12


def test_matching_scores_ties_variants_and_top_five_equal_original():
    rng = random.Random(391)
    base = "abcdefghijklmnopqrstuvwxyz0123456789"
    hits = []
    for index in range(2500):
        name = list(base)
        name[rng.randrange(len(name))] = rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        suffix = rng.choice(["", "专业版", "手机版", "小游戏"])
        hits.append(watch.ListingHit("tencent", str(index), str(index), "".join(name) + suffix, True, True))
    # Deliberate canonical-length and score ties, including incompatible variants.
    names = [base + "z", base + "专业版", base + "手机版", "not found"]
    prepared = watch.build_listing_index(hits)
    assert not hasattr(hits[0], "__dict__")
    for name in names:
        canonical = watch._canonicalize(name)
        exact = [hit for hit in hits if watch._canonicalize(hit.name) == canonical and watch.variant_compatible(name, hit.name)]
        if exact:
            expected = exact[:5]
        else:
            scored = [(fuzz.ratio(canonical, hn), hit) for length in range(len(canonical)-4, len(canonical)+5)
                      for hn, hit in prepared.by_length.get(length, ())]
            expected = [hit for score, hit in sorted(scored, key=lambda x: -x[0])
                        if score >= 97 and not watch._ARTIFACT_BLACKLIST.search(hit.name) and watch.variant_compatible(name, hit.name)][:5]
        matched, _ = watch.match_names([name], prepared, aliases={})
        assert (matched[0].hits if matched else []) == expected
        assert watch.match_names([name], hits, aliases={}) == (matched, watch.match_names([name], prepared, aliases={})[1])


def test_service_pool_overrides_preserve_defaults_and_detect_containers(monkeypatch):
    import sys
    settings = Settings(_env_file=None, db_pool_overrides={"maintenance": {"pool_size": 2}, "api": {"max_overflow": 8}})
    monkeypatch.setenv("RADAR_SERVICE_NAME", "maintenance")
    assert service_pool_override(settings) == {"pool_size": 2}
    monkeypatch.delenv("RADAR_SERVICE_NAME")
    monkeypatch.setattr(sys, "orig_argv", ["python", "-m", "app.workers.maintenance"])
    assert service_pool_override(settings) == {"pool_size": 2}
    monkeypatch.setattr(sys, "orig_argv", ["uvicorn", "app.main:app"])
    assert service_pool_override(settings) == {"max_overflow": 8}
    monkeypatch.setattr(sys, "orig_argv", ["python", "-m", "app.workers.import_worker"])
    assert service_pool_override(settings) == {}
    assert (settings.db_pool_size, settings.db_max_overflow) == (20, 40)


@pytest.mark.parametrize("override", [{"api": {"pool_size": 0}}, {"api": {"max_overflow": -1}}, {"api": {"unknown": 2}}])
def test_invalid_pool_override_rejected(override):
    with pytest.raises(ValueError):
        Settings(_env_file=None, db_pool_overrides=override)
