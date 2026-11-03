import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest


from fastapi import FastAPI
from sqlalchemy import func, select

from app.db import get_session
from app.models import DiscoveryEvent, SourceState, StoreListing, YingyongbaoCheck
from app.security import get_open_api_key
from app.services.yingyongbao_daily import DailyWorkbook, import_daily_workbook
from app.yingyongbao_api import router

DAY = datetime(2026, 10, 29, 8, 30, tzinfo=UTC)


def record(hid="1", package="com.example.app", version="2.0", baseline="1.0", status="updated"):
    return {"huajun_id": hid, "huajun_name": "测试应用", "package_name": package,
        "detail_url": f"https://sj.qq.com/appdetail/{package}", "app_name": "测试应用",
        "version": version, "baseline_version": baseline, "upstream_updated_on": "2026.10.29",
        "status": status, "status_text": status, "package_valid": True}


def workbook(rows, day=DAY, salt=""):
    return DailyWorkbook(hashlib.sha256((str(rows)+str(day)+salt).encode()).hexdigest(), day, rows)


async def seed(session):
    session.add(SourceState(source="yingyongbao"))
    await session.commit()


@pytest.mark.asyncio
async def test_daily_import_catalog_events_multiple_ids_and_idempotency(db_session):
    await seed(db_session)
    w = workbook([record(), record("2")])
    batch, duplicate = await import_daily_workbook(db_session, w, "daily.xlsx")
    await db_session.commit()
    assert not duplicate
    assert batch.summary["rows"] == 2 and batch.summary["packages"] == 1
    assert batch.summary["events_created"] == 1
    assert batch.summary["version_events_created"] == 1
    assert batch.summary["metadata_events_created"] == 0
    row = await db_session.scalar(select(StoreListing))
    assert row.version_claimed == "2.0" and row.detail_verified_at is None
    assert len(row.huajun_mappings) == 2
    event = await db_session.scalar(select(DiscoveryEvent))
    assert (event.old_version, event.new_version, event.manual_import_id) == ("1.0", "2.0", batch.id)
    assert await db_session.scalar(select(func.count()).select_from(YingyongbaoCheck)) == 2
    again, duplicate = await import_daily_workbook(db_session, w, "renamed.xlsx")
    assert duplicate and again.id == batch.id
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent)) == 1


@pytest.mark.asyncio
async def test_failure_preserves_version_and_history_old_snapshot_rejected(db_session):
    await seed(db_session)
    first, _ = await import_daily_workbook(db_session, workbook([record()]), "first.xlsx")
    await db_session.commit()
    second, _ = await import_daily_workbook(db_session,
        workbook([record(version=None, baseline="2.0", status="failed")], DAY+timedelta(days=1)), "second.xlsx")
    await db_session.commit()
    listing = await db_session.scalar(select(StoreListing))
    assert listing.version_claimed == "2.0" and listing.is_active
    assert first.id != second.id
    assert await db_session.scalar(select(func.count()).select_from(YingyongbaoCheck)) == 2
    assert await db_session.scalar(select(func.count()).select_from(DiscoveryEvent)) == 1
    with pytest.raises(ValueError, match="早于"):
        await import_daily_workbook(db_session, workbook([record()], salt="changed"), "old.xlsx")
    await db_session.rollback()


@pytest.mark.asyncio
async def test_daily_import_protects_newer_crawler_version(db_session):
    await seed(db_session)
    listing = StoreListing(id=str(uuid4()), source="yingyongbao", store_item_id="com.example.app",
        name="测试", normalized_name="测试", version_claimed="9.0", content_fingerprint="f",
        detail_verified_at=DAY+timedelta(hours=1), raw_metadata={}, is_active=True)
    db_session.add(listing)
    await db_session.commit()
    batch, _ = await import_daily_workbook(db_session, workbook([record()]), "daily.xlsx")
    assert listing.version_claimed == "9.0"
    assert batch.summary["events_created"] == 1
    assert (await db_session.scalar(select(YingyongbaoCheck))).version == "2.0"


@pytest.mark.asyncio
async def test_revised_snapshot_same_time_and_manual_only_apps_do_not_expand_polling(db_session):
    from app.services import collector_runner as runner
    await seed(db_session)
    original, _ = await import_daily_workbook(db_session, workbook([record()]), "original.xlsx")
    await db_session.commit()
    revised, duplicate = await import_daily_workbook(db_session, workbook([record(), record("2")]), "revised.xlsx")
    await db_session.commit()
    assert not duplicate and revised.id != original.id
    assert revised.summary["events_created"] == 0
    counts = select(DiscoveryEvent.listing_id, func.count().label("cnt")).group_by(DiscoveryEvent.listing_id).subquery()
    query = runner._detail_poll_query("yingyongbao", counts,
        hot_names=set(), auto_hot_sids=set(), excluded_ids=set(), limit=60)
    assert list((await db_session.scalars(query)).all()) == []


@pytest.mark.asyncio
async def test_real_poll_preserves_manual_business_ids_and_announces_next_upgrade(db_session, monkeypatch):
    from app.collectors.base import CollectedItem
    from app.services import collector_runner as runner
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record(), record("2")]), "daily.xlsx")
    await db_session.commit()
    async def no_notify(*args, **kwargs):
        return 0
    monkeypatch.setattr(runner, "enqueue_event_notifications", no_notify)
    item = CollectedItem(source="yingyongbao", store_item_id="com.example.app", name="测试应用",
        version_claimed="3.0", detail_url="https://sj.qq.com/appdetail/com.example.app",
        raw_metadata={"detail_verified":True,"huajun_mappings":[{"huajun_id":"1","huajun_name":"测试应用","page_type":"安卓"}]})
    await runner._upsert_item(db_session, item, notify=True)
    await runner._upsert_item(db_session, item, notify=True)
    listing = await db_session.scalar(select(StoreListing))
    assert {r["huajun_id"] for r in listing.huajun_mappings} == {"1","2"}
    events = (await db_session.scalars(select(DiscoveryEvent))).all()
    assert len(events) == 2
    assert any(e.old_version == "2.0" and e.new_version == "3.0" for e in events)


@pytest.mark.asyncio
async def test_round_three_invalid_packages_and_next_day_same_version_refresh(db_session):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record()]), "day1.xlsx")
    await db_session.commit()
    invalid = record("3", package="错误", version=None, status="failed")
    invalid["package_valid"] = False
    invalid["detail_url"] = None
    second, _ = await import_daily_workbook(db_session,
        workbook([record(baseline="2.0"), invalid], DAY+timedelta(days=1)), "day2.xlsx")
    await db_session.commit()
    assert second.summary["invalid_package_rows"] == 1
    assert second.summary["events_created"] == 1
    assert await db_session.scalar(select(func.count()).select_from(StoreListing)) == 1
    event = await db_session.scalar(select(DiscoveryEvent).where(DiscoveryEvent.manual_import_id == second.id))
    assert event.old_version == event.new_version == "2.0"
    assert "upstream_updated_on" in event.changed_fields
    check = await db_session.scalar(select(YingyongbaoCheck).where(YingyongbaoCheck.import_id == second.id,
        YingyongbaoCheck.huajun_id == "3"))
    assert check.listing_id is None and check.detail_url is None and not check.package_valid


@pytest.mark.asyncio
async def test_round_five_manual_custom_suffix_version_is_authoritative(db_session):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record(version="3.6pe", baseline="3.6pd")]), "day1.xlsx")
    await db_session.commit()
    batch, _ = await import_daily_workbook(db_session,
        workbook([record(version="3.6pf", baseline="3.6pe")], DAY+timedelta(days=1)), "day2.xlsx")
    await db_session.commit()
    assert (await db_session.scalar(select(StoreListing))).version_claimed == "3.6pf"
    assert batch.summary["catalog_versions_written"] == 1


@pytest.mark.asyncio
async def test_dedicated_http_api_latest_history_filters_pinned_pagination_and_auth(db_session):
    await seed(db_session)
    first, _ = await import_daily_workbook(db_session, workbook([record(), record("2")]), "first.xlsx")
    await db_session.commit()
    app = FastAPI()
    app.include_router(router)
    async def session_override():
        yield db_session
    app.dependency_overrides[get_session] = session_override
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/v1/open/yingyongbao")).status_code == 401
        app.dependency_overrides[get_open_api_key] = lambda: object()
        response = await client.get("/api/v1/open/yingyongbao", params={"updated_only":True,"limit":1})
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["total"] == 2 and len(page["items"]) == 1 and page["snapshot"]["id"] == first.id
        await import_daily_workbook(db_session, workbook([record(version=None, status="unavailable")], DAY+timedelta(days=1)), "second.xlsx")
        await db_session.commit()
        pinned = (await client.get("/api/v1/open/yingyongbao", params={"import_id":first.id,"offset":1,"limit":1})).json()
        assert pinned["items"][0]["huajun_id"] == "2"
        assert (await client.get("/api/v1/open/yingyongbao", params={"updated_only":True})).json()["total"] == 0
        old = (await client.get("/api/v1/open/yingyongbao", params={"huajun_id":"2","check_date":"2026-10-29"})).json()
        assert old["total"] == 1 and old["items"][0]["version"] == "2.0"
        assert (await client.get("/api/v1/open/yingyongbao", params={"package_name":"missing"})).json()["total"] == 0
        assert (await client.get("/api/v1/open/yingyongbao", params={"status":"wrong"})).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [2**63, 10**30])
async def test_snapshot_api_rejects_offset_beyond_database_range(db_session, offset):
    app = FastAPI()
    app.include_router(router)
    async def session_override():
        yield db_session
    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_open_api_key] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/v1/open/yingyongbao", params={"offset": offset})).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [2**31, 2**63 - 1])
async def test_snapshot_api_accepts_large_database_offsets(db_session, offset):
    app = FastAPI()
    app.include_router(router)
    async def session_override():
        yield db_session
    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_open_api_key] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/open/yingyongbao", params={"offset": offset})
        assert response.status_code == 200
        assert response.json()["offset"] == offset and response.json()["items"] == []


@pytest.fixture(autouse=True)
def enable_legacy_automatic_unit_paths(monkeypatch):
    """Exercise the dormant automatic algorithm explicitly; production defaults to manual only."""
    from app.services import collector_runner
    monkeypatch.setattr(collector_runner, "settings", collector_runner.settings.model_copy(
        update={"yingyongbao_manual_import_only": False}))


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [500, 2000])
async def test_snapshot_api_limit_upper_bound_is_2000(db_session, limit):
    """2026-11-01: 单次拉全上调用量上限从 500 放宽到 2000。"""
    app = FastAPI()
    app.include_router(router)

    async def session_override():
        yield db_session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_open_api_key] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        ok = await client.get("/api/v1/open/yingyongbao", params={"limit": limit})
        assert ok.status_code == 200, ok.text
        assert ok.json()["limit"] == limit
        assert (await client.get("/api/v1/open/yingyongbao", params={"limit": 2001})).status_code == 422
        assert (await client.get("/api/v1/open/yingyongbao", params={"limit": 0})).status_code == 422


@pytest.mark.asyncio
async def test_snapshot_api_cursor_incremental_reads(db_session):
    """同事的通用增量读取器：latest_cursor 未变返回空集，新快照返回新数据。"""
    await seed(db_session)
    first, _ = await import_daily_workbook(db_session, workbook([record(), record("2")]), "first.xlsx")
    await db_session.commit()
    app = FastAPI()
    app.include_router(router)

    async def session_override():
        yield db_session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_open_api_key] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = (await client.get("/api/v1/open/yingyongbao", params={"updated_only": True, "limit": 10})).json()
        assert page["latest_cursor"] == f"yyb:{first.id}"
        assert page["resume_cursor"] == page["latest_cursor"]
        assert page["has_more"] is False and page["next_cursor"] is None
        assert len(page["items"]) == 2
        caught = (await client.get(
            "/api/v1/open/yingyongbao",
            params={"updated_only": True, "cursor": page["latest_cursor"]},
        )).json()
        assert caught["items"] == [] and caught["total"] == 0
        assert caught["latest_cursor"] == page["latest_cursor"]
        second, _ = await import_daily_workbook(
            db_session, workbook([record("3", version="3.0", baseline="2.0")], DAY + timedelta(days=1)), "second.xlsx",
        )
        await db_session.commit()
        fresh = (await client.get(
            "/api/v1/open/yingyongbao",
            params={"updated_only": True, "cursor": page["latest_cursor"]},
        )).json()
        assert fresh["latest_cursor"] == f"yyb:{second.id}"
        assert {row["huajun_id"] for row in fresh["items"]} == {"3"}
        assert (await client.get("/api/v1/open/yingyongbao", params={"cursor": "bogus"})).status_code == 400
        assert (await client.get("/api/v1/open/yingyongbao", params={"cursor": "yyb:not-a-uuid"})).status_code == 400


@pytest.mark.asyncio
async def test_snapshot_api_event_format_for_radar_consumers(db_session):
    """format=events：把更新行映射成软件雷达事件格式，供通用调度台直接消费。"""
    await seed(db_session)
    first, _ = await import_daily_workbook(db_session, workbook([record(), record("2")]), "first.xlsx")
    await db_session.commit()
    app = FastAPI()
    app.include_router(router)

    async def session_override():
        yield db_session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_open_api_key] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = (await client.get(
            "/api/v1/open/yingyongbao", params={"updated_only": True, "format": "events", "limit": 10},
        )).json()
        # 两条记录是同一个包 → 事件格式默认按包名合并
        assert page["total"] == 1
        item = page["items"][0]
        assert item["huajun_ids"] == ["1", "2"]
        assert item["event_type"] == "store_version_changed"
        assert item["old_version"] == "1.0" and item["new_version"] == "2.0"
        assert item["changed_fields"] == ["version_claimed"]
        assert item["listing"]["source"] == "yingyongbao"
        assert item["listing"]["huajun_mappings"][0]["huajun_id"] in {"1", "2"}
        assert item["huajun_id"] in {"1", "2"}
        assert page["latest_cursor"] == f"yyb:{first.id}"
        caught = (await client.get(
            "/api/v1/open/yingyongbao",
            params={"updated_only": True, "format": "events", "cursor": page["latest_cursor"]},
        )).json()
        assert caught["items"] == [] and caught["latest_cursor"] == page["latest_cursor"]
        checks = (await client.get("/api/v1/open/yingyongbao", params={"limit": 1})).json()
        assert "event_type" not in checks["items"][0] and "huajun_id" in checks["items"][0]


@pytest.mark.asyncio
async def test_snapshot_api_exposes_traceable_workbook_evidence(db_session, tmp_path):
    """追溯链：响应带 evidence；可下载归档工作簿并用 X-Checksum-SHA256 校验。"""
    from app.config import get_settings

    await seed(db_session)
    content = b"fake-xlsx-evidence-bytes"
    digest = hashlib.sha256(content).hexdigest()
    wb = DailyWorkbook(digest, DAY, [record()])
    batch, _ = await import_daily_workbook(db_session, wb, "evidence.xlsx")
    await db_session.commit()
    archive = tmp_path / "yingyongbao"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / f"{digest}.xlsx").write_bytes(content)
    settings = get_settings().model_copy(update={"import_dir": tmp_path})

    app = FastAPI()
    app.include_router(router)

    async def session_override():
        yield db_session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_open_api_key] = lambda: object()
    app.dependency_overrides[get_settings] = lambda: settings
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = (await client.get("/api/v1/open/yingyongbao", params={"updated_only": True})).json()
        evidence = page["evidence"]
        assert evidence["type"] == "operator_workbook"
        assert evidence["import_id"] == batch.id and evidence["sha256"] == digest
        assert evidence["content_url"].endswith(f"/imports/{batch.id}/content")
        events = (await client.get("/api/v1/open/yingyongbao", params={"updated_only": True, "format": "events"})).json()
        assert events["items"][0]["manual_import_id"] == batch.id
        downloaded = await client.get(evidence["content_url"])
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.content == content
        assert downloaded.headers["x-checksum-sha256"] == digest
        assert "attachment" in downloaded.headers["content-disposition"]
        missing = await client.get("/api/v1/open/yingyongbao/imports/does-not-exist/content")
        assert missing.status_code == 404
        (archive / f"{digest}.xlsx").write_bytes(b"tampered")
        corrupt = await client.get(evidence["content_url"])
        assert corrupt.status_code == 409


@pytest.mark.asyncio
async def test_snapshot_api_tolerates_suffix_glued_into_format(db_session):
    """第三方工作台把 /targeted/updates 拼进 format 时仍按 events 处理，不 422。"""
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record()]), "first.xlsx")
    await db_session.commit()
    app = FastAPI()
    app.include_router(router)

    async def session_override():
        yield db_session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_open_api_key] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = (await client.get("/api/v1/open/yingyongbao", params={
            "updated_only": True, "limit": 2000, "format": "events/targeted/updates",
            "event_type": "store_version_changed", "offset": 0,
        })).json()
        assert page["total"] == 1
        assert page["items"][0]["event_type"] == "store_version_changed"
        bad = await client.get("/api/v1/open/yingyongbao", params={"format": "xml"})
        assert bad.status_code == 400
        assert bad.json()["detail"]["code"] == "invalid_format"


@pytest.mark.asyncio
async def test_snapshot_api_dedupes_multi_huajun_mappings_per_package(db_session):
    """一个包名映射多个华军ID时，事件格式默认合并，并给出全部华军ID。"""
    await seed(db_session)
    rows = [
        record("1", package="com.same"), record("2", package="com.same"),
        record("3", package="com.same"), record("4", package="com.other"),
    ]
    await import_daily_workbook(db_session, workbook(rows), "first.xlsx")
    await db_session.commit()
    app = FastAPI()
    app.include_router(router)

    async def session_override():
        yield db_session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_open_api_key] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        events = (await client.get("/api/v1/open/yingyongbao", params={"format": "events", "limit": 50})).json()
        assert events["total"] == 2
        same = next(item for item in events["items"] if item["package_name"] == "com.same")
        assert same["huajun_ids"] == ["1", "2", "3"]
        assert {m["huajun_id"] for m in same["listing"]["huajun_mappings"]} == {"1", "2", "3"}
        checks = (await client.get("/api/v1/open/yingyongbao", params={"limit": 50})).json()
        assert checks["total"] == 4
        deduped = (await client.get(
            "/api/v1/open/yingyongbao", params={"dedupe": "package", "limit": 50},
        )).json()
        assert deduped["total"] == 2
        merged = next(item for item in deduped["items"] if item["package_name"] == "com.same")
        assert merged["huajun_ids"] == ["1", "2", "3"]
        raw = (await client.get(
            "/api/v1/open/yingyongbao", params={"dedupe": "none", "limit": 50},
        )).json()
        assert raw["total"] == 4
        p1 = (await client.get(
            "/api/v1/open/yingyongbao", params={"dedupe": "package", "limit": 1, "offset": 0},
        )).json()
        p2 = (await client.get(
            "/api/v1/open/yingyongbao", params={"dedupe": "package", "limit": 1, "offset": 1},
        )).json()
        assert p1["items"][0]["package_name"] != p2["items"][0]["package_name"]


@pytest.mark.asyncio
async def test_yingyongbao_probe_path_alias(db_session):
    """/yingyongbao/targeted/updates 别名与主接口同效（工作台路径拼接兼容）。"""
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record()]), "first.xlsx")
    await db_session.commit()
    app = FastAPI()
    app.include_router(router)

    async def session_override():
        yield db_session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_open_api_key] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        alias = await client.get(
            "/api/v1/open/yingyongbao/targeted/updates", params={"updated_only": True, "limit": 5},
        )
        assert alias.status_code == 200, alias.text
        page = alias.json()
        assert page["total"] == 1 and page["latest_cursor"]
