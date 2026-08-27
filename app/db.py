from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.models import Base

from app.config import get_settings

settings = get_settings()

engine_options = {"echo": False, "pool_pre_ping": True}
if not settings.database_url.startswith("sqlite"):
    engine_options.update(
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=settings.db_pool_recycle_seconds,
    )
engine: AsyncEngine = create_async_engine(settings.database_url, **engine_options)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        # WAL lets readers proceed while a writer is active; busy_timeout makes
        # writers queue instead of failing instantly. A previous experiment
        # started EVERY transaction with BEGIN IMMEDIATE; that made pure API
        # reads queue behind the writers and the frontend timed out, so
        # transactions stay DEFERRED. The rare read-to-write upgrade conflict
        # (SQLITE_BUSY at COMMIT) is instead absorbed by the retry guards
        # around each worker's loop body.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


async def init_db() -> None:
    # SQLite development mode is self-initializing. PostgreSQL schema changes are
    # owned by the dedicated Alembic migration service to avoid concurrent DDL.
    if settings.database_url.startswith("sqlite"):
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        return
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
