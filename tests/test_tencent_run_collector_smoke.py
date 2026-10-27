"""run_collector 冒烟回归（腾讯确认客户端路径）。

背景：2026-10-09 生产事故——collector_runner 顶层漏 `import httpx`，
run_collector 为腾讯创建 confirm_client 时 NameError，腾讯整轮 FAILED 而
其他三源正常。_upsert_item 级测试走不到这条线（不经过 run_collector），
run_collector 又没有任何测试覆盖，NameError 因此逃逸到生产。

本文件钉住：run_collector("tencent") 必须能走完 confirm_client 创建 →
生产者 → 收尾全链路。COLLECTOR_TYPES 被替换成假采集器，绝不触网。
"""
from __future__ import annotations

import contextlib
import hashlib
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.collectors.base import CollectedItem
from app.models import (
    Base,
    CrawlRun,
    CrawlStatus,
    SoftwareEntity,
    SourceHealthStatus,
    SourceState,
    StoreListing,
)
from app.services import collector_runner as runner
from app.services.normalization import normalize_name, stable_fingerprint


@pytest.fixture()
async def db_factory():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


def _stored(source, body, suffix):
    class Stored:
        pass

    stored = Stored()
    stored.sha256 = hashlib.sha256(body).hexdigest()
    stored.path = f"/tmp/{source}/smoke.gz"
    return stored


class _FakeCollector:
    """最小可用采集器：产出一条与库存行完全一致的快路径 item。"""

    source = "tencent"
    last_item = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def collect_iter(self):
        item = CollectedItem(
            source="tencent",
            store_item_id="42",
            name="冒烟软件",
            version_claimed="1.0.0",
            category="1",
            detail_url="https://pc.qq.com/detail/1/detail_42.html",
            raw_metadata={"luban": True, "tencent_list_version": "1.0.0"},
            evidence_url="https://luban.m.qq.com/api/public/softReportApi/getSoftList",
            evidence_body=b'{"list":[]}',
            evidence_status=200,
            evidence_content_type="application/json",
        )
        type(self).last_item = item
        yield item


@pytest.mark.asyncio
async def test_tencent_run_collector_completes_with_confirm_client(db_factory, monkeypatch):
    """腾讯 run_collector 全链路不再因缺失依赖在启动期崩掉。

    历史故障签名：run.message == "name 'httpx' is not defined"。
    """
    monkeypatch.setattr(runner, "store_snapshot", _stored)
    monkeypatch.setattr(runner, "SessionLocal", db_factory)
    monkeypatch.setitem(runner.COLLECTOR_TYPES, "tencent", _FakeCollector)

    async with db_factory() as session:
        session.add(
            SourceState(
                source="tencent",
                health_status=SourceHealthStatus.HEALTHY,
                baseline_completed_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
                base_rpm_limit=60.0,
                current_rpm_limit=60.0,
                base_concurrency=2,
                current_concurrency=2,
            )
        )
        software = SoftwareEntity(
            canonical_name="冒烟软件", normalized_name=normalize_name("冒烟软件")
        )
        session.add(software)
        await session.flush()
        payload = {
            "source": "tencent",
            "store_item_id": "42",
            "name": "冒烟软件",
            "normalized_name": normalize_name("冒烟软件"),
            "publisher_claimed": None,
            "version_claimed": "1.0.0",
            "category": "1",
            "license_type": None,
            "store_date": None,
            "detail_url": "https://pc.qq.com/detail/1/detail_42.html",
            "download_reference": None,
            "icon_url": None,
            "os_claimed": None,
            "description": None,
            "raw_metadata": {},
        }
        session.add(
            StoreListing(
                **payload,
                software_id=software.id,
                content_fingerprint=stable_fingerprint(payload),
                first_seen_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
                last_seen_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
                detail_verified_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
            )
        )
        await session.commit()

    run = await runner.run_collector("tencent")

    assert run.message != "name 'httpx' is not defined"
    assert run.status is CrawlStatus.SUCCEEDED
    assert run.fetched_count == 1
    assert run.error_count == 0
    assert _FakeCollector.last_item.evidence_body is None
    async with db_factory() as session:
        assert await session.scalar(select(func.count()).select_from(StoreListing)) == 1
        from app.models import EvidenceSnapshot
        snapshot = await session.scalar(select(EvidenceSnapshot))
        assert snapshot is not None
        assert snapshot.sha256 == hashlib.sha256(b'{"list":[]}').hexdigest()
