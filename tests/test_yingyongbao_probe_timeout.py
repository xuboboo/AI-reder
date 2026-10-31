import pytest
from app.config import Settings
from app.services.source_health import probe_total_timeout


def test_total_deadline_includes_two_paced_requests_without_changing_network_timeout():
    settings = Settings(_env_file=None, source_health_probe_timeout_seconds=20, request_timeout_seconds=25)
    assert probe_total_timeout("yingyongbao", settings, {"rpm_limit":2}) == 130
    assert settings.request_timeout_seconds == 25
    assert settings.yingyongbao_request_delay_seconds == 30
    assert probe_total_timeout("tencent", settings) == 20


def test_degraded_policy_and_operator_longer_deadline_are_respected():
    settings = Settings(_env_file=None, source_health_probe_timeout_seconds=20)
    assert probe_total_timeout("yingyongbao", settings, {"rpm_limit":0.2}) >= 670
    assert probe_total_timeout("yingyongbao", settings.model_copy(update={"source_health_probe_timeout_seconds":900})) == 900


@pytest.mark.asyncio
async def test_probe_can_finish_after_the_old_deadline_and_releases_lease(db_session, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from app import db
    from app.models import SourceState
    from app.services import source_health
    settings = Settings(_env_file=None, yingyongbao_enabled=True, yingyongbao_manual_import_only=False, notifications_enabled=False,
                        source_health_probe_timeout_seconds=0.01)
    @asynccontextmanager
    async def sessions():
        yield db_session
    async def paced_probe(*args):
        await asyncio.sleep(0.03)
        return 200, 1, 1.0, {}
    monkeypatch.setattr(db, "SessionLocal", sessions)
    monkeypatch.setattr(source_health, "get_settings", lambda: settings)
    monkeypatch.setattr(source_health, "_probe_once", paced_probe)
    result = await source_health.run_source_probe("yingyongbao", manual=True)
    assert result.success
    assert result.http_status == 200
    state = await db_session.get(SourceState, "yingyongbao")
    assert state.probe_lease_owner is None
    assert state.probe_lease_expires_at is None
    assert state.last_error is None
