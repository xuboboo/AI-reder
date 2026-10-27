"""Opt-in verification against a NEW disposable PostgreSQL memory_* database."""
import os
import pytest
from sqlalchemy import func, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.mark.asyncio
async def test_streamed_catalog_and_duplicate_updates_postgres(monkeypatch):
    url = os.environ.get("RADAR_TEST_DATABASE_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL required")
    parsed = make_url(url)
    assert parsed.drivername == "postgresql+asyncpg"
    assert parsed.host in {"127.0.0.1", "localhost"} and parsed.database.startswith("memory_")
    monkeypatch.setenv("DATABASE_URL", url)
    from app.config import Settings, get_settings
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})
    get_settings.cache_clear()
    from app.models import Base, StoreListing
    from app.services.targeted_watch import _load_listing_hits
    from app.services.watchlist import match_names
    from app.workers import maintenance
    engine = create_async_engine(url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(maintenance, "SessionLocal", maker)
    try:
        async with engine.begin() as connection:
            assert await connection.scalar(text("select count(*) from pg_tables where schemaname='public'")) == 0
            await connection.run_sync(Base.metadata.create_all)
        async with maker() as session:
            await session.execute(insert(StoreListing), [dict(source="tencent", store_item_id=str(i),
                name="Streaming application", normalized_name="streaming application", version_claimed="1.0.0",
                content_fingerprint="a" * 64, is_active=True) for i in range(2501)])
            await session.commit()
            index = await _load_listing_hits(session)
            assert len(index.by_key) == 2501
            matched, unmatched = match_names(["Streaming application"], index, {})
            assert not unmatched and len(matched[0].hits) == 5
        # Exercises server-side result portals with updates between 500-row batches.
        assert await maintenance.deactivate_duplicate_copies() == 2500
        async with maker() as session:
            assert await session.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.is_active.is_(True))) == 1
        assert await maintenance.deactivate_duplicate_copies() == 2500  # unchanged historical return contract
    finally:
        await engine.dispose()
        get_settings.cache_clear()
