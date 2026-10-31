from datetime import timedelta
import pytest
from app.services.source_request_budget import reserve_request, impose_cooldown
from app.timeutil import utcnow


@pytest.mark.asyncio
async def test_spacing_day_cap_and_persistent_cooldown(db_session):
    now = utcnow()
    assert await reserve_request(db_session, "yingyongbao", daily_limit=2, now=now)
    assert not await reserve_request(db_session, "yingyongbao", daily_limit=2, now=now + timedelta(seconds=29))
    assert await reserve_request(db_session, "yingyongbao", daily_limit=2, now=now + timedelta(seconds=31))
    assert not await reserve_request(db_session, "yingyongbao", daily_limit=2, now=now + timedelta(seconds=62))
    await impose_cooldown(db_session, "yingyongbao", 172800, now=now)
    assert not await reserve_request(db_session, "yingyongbao", now=now + timedelta(days=1))
    assert await reserve_request(db_session, "yingyongbao", now=now + timedelta(days=3))
