from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.models import (
    Base,
    NotificationOutbox,
    SoftwareEntity,
    SoftwareHeatRun,
    SoftwareHeatSettings,
    SoftwareHeatSnapshot,
    User,
    UserRole,
    Workspace,
)
from app.security import encrypt_secret
from app.services.software_heat import (
    auth_expired,
    build_params,
    collect_keywords,
    maybe_run_due,
    parse_response,
    rank_payload,
    run_heat_query,
    utcnow,
)


def make_settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        dashboard_base_url="http://radar.test",
        app_secret_key="y" * 48,
        field_encryption_key="",
        feishu_webhook_url="",
        notifications_enabled=True,
    )


@pytest.fixture
async def db_engine(tmp_path):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def db_session(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as session:
        yield session


async def add_workspace(session) -> Workspace:
    ws = Workspace(name="测试工作区", slug="test")
    session.add(ws)
    await session.commit()
    await session.refresh(ws)
    return ws


# --------------------------------------------------------------------------
# Request shaping / response parsing (mirrors the colleague's v2.3 script)
# --------------------------------------------------------------------------

def test_build_params_shape() -> None:
    body = build_params(["蛋仔派对", "QQ邮箱"])
    assert '"keywordName": "蛋仔派对"' in body
    assert '"keywordName": "QQ邮箱"' in body
    assert '"averageMonthPv"' in body
    assert '"regions"' in body
    assert '"limit": [0, 1000]' in body


def test_parse_response_found_and_missing() -> None:
    data = {"data": {"data": [{"keywordName": "蛋仔派对", "averageMonthPv": 1234}]}}
    found, missing = parse_response(data, ["蛋仔派对", "未知软件XX"])
    assert found == {"蛋仔派对": 1234}
    assert missing == ["未知软件XX"]


def test_parse_response_zero_value() -> None:
    data = {"data": {"data": [{"keywordName": "考试在线", "averageMonthPv": 0}]}}
    found, missing = parse_response(data, ["考试在线"])
    assert found == {"考试在线": 0}
    assert missing == []


# --------------------------------------------------------------------------
# Auth-expiry heuristics
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "status,text,payload",
    [
        (401, "", None),
        (403, "", None),
        (200, "", {"code": "401"}),
        (200, "", {"errno": "-101", "errmsg": "未登录"}),
        (200, "", {"statusCode": "UNAUTHENTICATED"}),
        (200, "<html><body>请登录百度营销平台</body></html>", None),
        (200, '{"data":{"t":"need login"}}', None),
    ],
)
def test_auth_expired_true(status, text, payload) -> None:
    assert auth_expired(status, text, payload) is True


def test_auth_expired_false_for_normal_emptiness() -> None:
    assert auth_expired(200, "", {"data": {"data": []}}) is False
    assert auth_expired(200, '{"data":{"data":[{"keywordName":"A","averageMonthPv":1}]}}', None) is False
    assert auth_expired(500, "server error", None) is False


# --------------------------------------------------------------------------
# Keyword source: fresh pull, dedupe, invisible-character cleanup
# --------------------------------------------------------------------------

async def test_collect_keywords_fresh_deduped(db_session) -> None:
    await add_workspace(db_session)
    db_session.add_all([
        SoftwareEntity(canonical_name="蛋仔派对", normalized_name="蛋仔派对"),
        SoftwareEntity(canonical_name="蛋仔派对", normalized_name="蛋仔派对"),
        SoftwareEntity(canonical_name="\ufeff考试在线", normalized_name="考试在线"),
        SoftwareEntity(canonical_name="", normalized_name=""),
    ])
    await db_session.commit()
    keywords = await collect_keywords(db_session)
    names = [name for _sid, name in keywords]
    assert names.count("蛋仔派对") == 1
    assert "考试在线" in names
    assert all(name == name.strip() for _sid, name in keywords)


# --------------------------------------------------------------------------
# Full sweep with a mocked Baidu client (success)
# --------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, body):
        self.body = body
        self.status_code = 200
        self.text = body if isinstance(body, str) else "{}"

    def json(self):
        return self.body if isinstance(self.body, dict) else {}


class FakeClient:
    """Shapes like httpx.AsyncClient; echoes keyword PVs from a fixture map.
    不在 responses 中的关键词视为“接口未返回” (missing)。"""
    responses: dict[str, int] | None = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        import json as _json

        body = _json.loads(kwargs["data"]["params"])
        keywords = [entry["keywordName"] for entry in body["keywordList"]]
        items = [{"keywordName": kw, "averageMonthPv": self.responses[kw]} for kw in keywords if kw in self.responses]
        return FakeResponse({"data": {"data": items}})


async def test_run_heat_query_success(db_session) -> None:
    ws = await add_workspace(db_session)
    db_session.add_all([
        SoftwareEntity(canonical_name="蛋仔派对", normalized_name="蛋仔派对"),
        SoftwareEntity(canonical_name="考试在线", normalized_name="考试在线"),
        SoftwareEntity(canonical_name="冷门软件ZZ", normalized_name="冷门软件zz"),
    ])
    await db_session.commit()
    settings = Settings(
        _env_file=None,
        dashboard_base_url="http://radar.test",
        app_secret_key="y" * 48,
        field_encryption_key="",
        notifications_enabled=True,
        feishu_webhook_url="",
    )
    row = SoftwareHeatSettings(
        workspace_id=ws.id,
        is_enabled=True,
        cookie_encrypted=encrypt_secret("a=b; c=d", settings),
        user_id_encrypted=encrypt_secret("31854803", settings),
        token_encrypted=encrypt_secret("431537618", settings),
    )
    db_session.add(row)
    await db_session.commit()
    FakeClient.responses = {"蛋仔派对": 5000, "考试在线": 0, "冷门软件ZZ": 0}
    with patch("app.services.software_heat.httpx.AsyncClient", FakeClient):
        result = await run_heat_query(db_session, row, settings)
    assert result["status"] == "succeeded"
    assert result["total"] == 3
    assert result["with_data"] == 1
    # 每次查询重新拉取软件实体：新入库的软件必须出现在本次快照里
    run = (
        await db_session.scalar(
            select(SoftwareHeatRun).where(SoftwareHeatRun.workspace_id == ws.id)
        )
    )
    assert run is not None and run.status == "succeeded"
    snaps = list(
        (await db_session.scalars(select(SoftwareHeatSnapshot).where(SoftwareHeatSnapshot.run_id == run.id))).all()
    )
    assert len(snaps) == 3
    by_name = {s.keyword: s.monthly_pv for s in snaps}
    assert by_name["蛋仔派对"] == 5000
    assert by_name["考试在线"] == 0
    assert row.last_run_status == "succeeded"
    assert row.last_expiry_notified_at is None


# --------------------------------------------------------------------------
# Auth-expiry sweep: notification enqueued once per cooldown window
# --------------------------------------------------------------------------

class FakeAuthClient(FakeClient):
    responses = None

    async def post(self, url, **kwargs):
        return FakeResponse({"code": "401", "msg": "登录态失效，请重新登录"})


async def test_run_heat_query_auth_expired_notifies_once(db_session) -> None:
    ws = await add_workspace(db_session)
    db_session.add_all([
        SoftwareEntity(canonical_name="蛋仔派对", normalized_name="蛋仔派对"),
        SoftwareEntity(canonical_name="考试在线", normalized_name="考试在线"),
    ])
    await db_session.commit()
    settings = Settings(
        _env_file=None,
        dashboard_base_url="http://radar.test",
        app_secret_key="y" * 48,
        field_encryption_key="",
        notifications_enabled=True,
        feishu_webhook_url="https://open.feishu.cn/open-apis/bot/hook/test",
    )
    row = SoftwareHeatSettings(
        workspace_id=ws.id,
        is_enabled=True,
        cookie_encrypted=encrypt_secret("cookie", settings),
        user_id_encrypted=encrypt_secret("31854803", settings),
        token_encrypted=encrypt_secret("431537618", settings),
    )
    db_session.add(row)
    await db_session.commit()

    with patch("app.services.software_heat.httpx.AsyncClient", FakeAuthClient):
        result = await run_heat_query(db_session, row, settings)
    assert result["status"] == "auth_failed"
    assert result["auth_expired"] is True
    outbox = list((await db_session.scalars(select(NotificationOutbox))).all())
    assert len(outbox) == 1
    assert outbox[0].channel_key == "heat:auth-expired:env:feishu"
    assert outbox[0].payload_json["event_type"] == "heat_auth_expired"
    assert "系统设置" in outbox[0].payload_json["message"]
    assert row.last_expiry_notified_at is not None
    first_notified = row.last_expiry_notified_at

    # 冷却窗口内再次失效：不再重复入队
    with patch("app.services.software_heat.httpx.AsyncClient", FakeAuthClient):
        await run_heat_query(db_session, row, settings)
    outbox = list((await db_session.scalars(select(NotificationOutbox))).all())
    assert len(outbox) == 1
    assert (row.last_expiry_notified_at - first_notified).total_seconds() < 1

    # 冷却期过后仍然失效：允许再次提醒（旧消息已发送则不重复占用通道）
    outbox[0].status = "sent"
    row.last_expiry_notified_at = row.last_expiry_notified_at - timedelta(hours=60)
    await db_session.commit()
    with patch("app.services.software_heat.httpx.AsyncClient", FakeAuthClient):
        await run_heat_query(db_session, row, settings)
    outbox = list((await db_session.scalars(select(NotificationOutbox))).all())
    assert len(outbox) == 2


async def test_run_heat_query_missing_keywords_counted_as_errors(db_session) -> None:
    """统计口径：真实 0 计 zero，接口未返回计 error_count，且成功运行不受影响。"""
    ws = await add_workspace(db_session)
    db_session.add_all([
        SoftwareEntity(canonical_name="蛋仔派对", normalized_name="蛋仔派对"),
        SoftwareEntity(canonical_name="考试在线", normalized_name="考试在线"),
        SoftwareEntity(canonical_name="冷门软件ZZ", normalized_name="冷门软件zz"),
    ])
    await db_session.commit()
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    row = SoftwareHeatSettings(
        workspace_id=ws.id,
        is_enabled=True,
        cookie_encrypted=encrypt_secret("c", settings),
        user_id_encrypted=encrypt_secret("1", settings),
    )
    db_session.add(row)
    await db_session.commit()
    FakeClient.responses = {"蛋仔派对": 5000, "考试在线": 0}  # 冷门软件ZZ 缺失
    with patch("app.services.software_heat.httpx.AsyncClient", FakeClient):
        result = await run_heat_query(db_session, row, settings)
    assert result["status"] == "succeeded"
    assert result["with_data"] == 1
    assert result["zero"] == 1
    assert result["error_count"] == 1
    run = (await db_session.scalar(select(SoftwareHeatRun).where(SoftwareHeatRun.workspace_id == ws.id)))
    assert run.zero == 1
    assert run.error_count == 1


async def test_run_heat_query_incomplete_config(db_session) -> None:
    ws = await add_workspace(db_session)
    db_session.add(SoftwareEntity(canonical_name="蛋仔派对", normalized_name="蛋仔派对"))
    await db_session.commit()
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    row = SoftwareHeatSettings(workspace_id=ws.id, is_enabled=True)
    db_session.add(row)
    await db_session.commit()
    with patch("app.services.software_heat.httpx.AsyncClient", FakeClient):
        result = await run_heat_query(db_session, row, settings)
    assert result["status"] == "failed"
    assert result["reason"] == "incomplete_config"
    # 失败也刷新 last_run_at：避免 worker 每分钟重复尝试
    assert row.last_run_at is not None
    assert row.consecutive_failures == 1


# --------------------------------------------------------------------------
# Rank payload: top-500 ordering + trend series
# --------------------------------------------------------------------------

async def test_rank_payload(db_session, db_engine) -> None:
    ws = await add_workspace(db_session)
    software = SoftwareEntity(canonical_name="蛋仔派对", normalized_name="蛋仔派对")
    db_session.add(software)
    await db_session.commit()
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    now = datetime.now(timezone.utc)
    heat_row = SoftwareHeatSettings(workspace_id=ws.id, is_enabled=True)
    db_session.add(heat_row)
    await db_session.commit()

    async def add_run(offset_hours: int, pv: int):
        run = SoftwareHeatRun(
            workspace_id=ws.id,
            status="succeeded",
            started_at=now - timedelta(hours=offset_hours),
            finished_at=now - timedelta(hours=offset_hours),
            total_keywords=2,
            with_data=1,
            zero=1,
            error_count=0,
        )
        db_session.add(run)
        await db_session.commit()
        db_session.add(
            SoftwareHeatSnapshot(
                run_id=run.id,
                workspace_id=ws.id,
                software_id=software.id,
                keyword="蛋仔派对",
                monthly_pv=pv,
                status="ok" if pv > 0 else "zero",
                batch_no=0,
                created_at=run.finished_at,
            )
        )
        await db_session.commit()
        return run

    await add_run(24, 300)
    await add_run(12, 700)
    await add_run(0, 520)

    payload = await rank_payload(db_session, ws.id, heat_row)
    assert payload["run"]["status"] == "succeeded"
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["monthly_pv"] == 520
    assert item["prev_pv"] == 700
    assert item["sparkline"] == [300, 700, 520]
    assert payload["settings_hint"]["enabled"] is True


async def test_rank_payload_skips_auth_failed_run(db_session) -> None:
    """登录态失效的查询不该污染榜单（全是 0），榜单应保留上一次成功数据。"""
    ws = await add_workspace(db_session)
    software = SoftwareEntity(canonical_name="蛋仔派对", normalized_name="蛋仔派对")
    db_session.add(software)
    await db_session.commit()
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    now = datetime.now(timezone.utc)
    heat_row = SoftwareHeatSettings(workspace_id=ws.id, is_enabled=True)
    db_session.add(heat_row)
    await db_session.commit()

    ok_run = SoftwareHeatRun(
        workspace_id=ws.id, status="succeeded",
        started_at=now - timedelta(hours=24), finished_at=now - timedelta(hours=24),
        total_keywords=1, with_data=1, zero=0, error_count=0,
    )
    db_session.add(ok_run)
    await db_session.commit()
    db_session.add(
        SoftwareHeatSnapshot(
            run_id=ok_run.id, workspace_id=ws.id, software_id=software.id,
            keyword="蛋仔派对", monthly_pv=800, status="ok", batch_no=0, created_at=ok_run.finished_at,
        )
    )
    bad_run = SoftwareHeatRun(
        workspace_id=ws.id, status="auth_failed",
        started_at=now, finished_at=now,
        total_keywords=1, with_data=0, zero=1, error_count=1,
        message="百度凤巢接口登录态失效",
    )
    db_session.add(bad_run)
    await db_session.commit()
    db_session.add(
        SoftwareHeatSnapshot(
            run_id=bad_run.id, workspace_id=ws.id, software_id=software.id,
            keyword="蛋仔派对", monthly_pv=0, status="failed", batch_no=0, created_at=bad_run.finished_at,
        )
    )
    await db_session.commit()

    payload = await rank_payload(db_session, ws.id, heat_row)
    assert payload["run"]["status"] == "succeeded"
    assert payload["items"][0]["monthly_pv"] == 800


async def test_rank_payload_reports_auth_failure_without_data(db_session) -> None:
    """从未成功过但最近一次是登录态失效：返回失效状态 + 空榜单（用于前端提示）。"""
    ws = await add_workspace(db_session)
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    now = datetime.now(timezone.utc)
    heat_row = SoftwareHeatSettings(workspace_id=ws.id, is_enabled=True)
    db_session.add(heat_row)
    await db_session.commit()
    bad_run = SoftwareHeatRun(
        workspace_id=ws.id, status="auth_failed",
        started_at=now, finished_at=now,
        total_keywords=3, with_data=0, zero=3, error_count=3,
        message="百度凤巢接口登录态失效",
    )
    db_session.add(bad_run)
    await db_session.commit()
    payload = await rank_payload(db_session, ws.id, heat_row)
    assert payload["run"]["status"] == "auth_failed"
    assert payload["items"] == []


async def test_maybe_run_due_recovers_stale_claim(db_session, db_engine, tmp_path):
    """崩溃遗留的 running=True + 无时间戳 claim 必须能被接管，而不是永久卡死。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    ws = await add_workspace(db_session)
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    row = SoftwareHeatSettings(workspace_id=ws.id, is_enabled=True, running=True, last_run_at=None)
    db_session.add(row)
    await db_session.commit()

    calls = []

    async def fake_run(session, heat_row, app_settings):
        calls.append(heat_row.id)
        heat_row.last_run_status = "succeeded"
        return {"status": "succeeded", "total": 0}

    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    with patch("app.services.software_heat.run_heat_query", fake_run):
        stats = await maybe_run_due(factory, settings)
    assert stats["started"] == 1
    assert len(calls) == 1
    row_id = row.id
    db_session.expire_all()
    loaded = await db_session.get(SoftwareHeatSettings, row_id)
    assert loaded.running is False


async def test_maybe_run_due_marks_orphan_running_run_failed(db_session, db_engine):
    """接管 stale claim 时，上一进程遗留的 running run 必须被标记为 failed。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    ws = await add_workspace(db_session)
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    row = SoftwareHeatSettings(workspace_id=ws.id, is_enabled=True, running=True, last_run_at=None)
    db_session.add(row)
    orphan = SoftwareHeatRun(
        workspace_id=ws.id, status="running", started_at=datetime.now(timezone.utc),
        total_keywords=0, with_data=0, zero=0, error_count=0,
    )
    db_session.add(orphan)
    await db_session.commit()
    orphan_id = orphan.id

    async def fake_run(session, heat_row, app_settings):
        return {"status": "succeeded", "total": 1}

    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    with patch("app.services.software_heat.run_heat_query", fake_run):
        await maybe_run_due(factory, settings)
    db_session.expire_all()
    orphan_now = await db_session.get(SoftwareHeatRun, orphan_id)
    assert orphan_now.status == "failed"


async def test_trigger_heat_run_is_atomic(db_session, db_engine):
    """并发触发：第二个请求在第一个已占用 running 时必须 409 而不是再起一跑。"""
    from unittest.mock import AsyncMock
    from starlette.requests import Request as StarletteRequest

    from app.heat_api import trigger_heat_run, _get_heat_settings

    ws = await add_workspace(db_session)
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    row = SoftwareHeatSettings(
        workspace_id=ws.id, is_enabled=True,
        cookie_encrypted=encrypt_secret("c", settings),
        user_id_encrypted=encrypt_secret("1", settings),
    )
    db_session.add(row)
    await db_session.commit()

    user = User(email="owner@radar.test", display_name="Owner", role=UserRole.OWNER, password_hash="x", workspace_id=ws.id)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/heat/run",
        "headers": [],
        "client": ("127.0.0.1", 12345),
    }
    request = StarletteRequest(scope)

    with patch("app.heat_api._run_background", AsyncMock()):
        response = await trigger_heat_run(request, user, db_session)
    assert response == {"status": "started"}

    with patch("app.heat_api._run_background", AsyncMock()):
        with pytest.raises(Exception) as exc_info:
            await trigger_heat_run(request, user, db_session)
    assert exc_info.value.status_code == 409


async def test_run_heat_query_duplicate_guard(db_session) -> None:
    """P0 回归：90 分钟内已有 succeeded run 时不得再起第二次无意义全量 sweep。"""
    ws = await add_workspace(db_session)
    db_session.add(SoftwareEntity(canonical_name="蛋仔派对", normalized_name="蛋仔派对"))
    db_session.add(SoftwareHeatRun(workspace_id=ws.id, status="succeeded", started_at=utcnow()))
    await db_session.commit()
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    row = SoftwareHeatSettings(
        workspace_id=ws.id,
        is_enabled=True,
        cookie_encrypted=encrypt_secret("c", settings),
        user_id_encrypted=encrypt_secret("1", settings),
    )
    db_session.add(row)
    await db_session.commit()
    with patch("app.services.software_heat.httpx.AsyncClient", FakeClient):
        result = await run_heat_query(db_session, row, settings)
    assert result["status"] == "failed"
    assert result["reason"] == "duplicate_guard"


async def test_rank_payload_empty(db_session) -> None:
    ws = await add_workspace(db_session)
    settings = Settings(_env_file=None, app_secret_key="y" * 48, field_encryption_key="")
    heat_row = SoftwareHeatSettings(workspace_id=ws.id, is_enabled=False)
    db_session.add(heat_row)
    await db_session.commit()
    payload = await rank_payload(db_session, ws.id, heat_row)
    assert payload["run"] is None
    assert payload["items"] == []
    assert payload["settings_hint"]["enabled"] is False
