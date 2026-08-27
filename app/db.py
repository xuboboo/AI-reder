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
        # writers queue instead of failing instantly. Without these, 13 local
        # workers sharing one SQLite file hit "database is locked" whenever two
        # write transactions overlap.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        # Writers serialize behind one file-wide lock; with BEGIN IMMEDIATE
        # they all queue at BEGIN. The tail of a 13-service startup burst
        # needs well over 30s, otherwise the last writers die waiting.
        cursor.execute("PRAGMA busy_timeout=90000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()
        # Autocommit mode: transactions start via the explicit "begin" event
        # below, not implicitly on the first statement.
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _sqlite_begin_immediate(sqlalchemy_connection) -> None:
        # A read-then-write transaction (SELECT ... then UPDATE on commit)
        # fails INSTANTLY with SQLITE_BUSY under WAL when another writer
        # committed since our snapshot — busy_timeout does NOT retry this
        # case. Starting every transaction with BEGIN IMMEDIATE grabs the
        # write lock up front, so conflicting writers queue here (up to
        # busy_timeout=30s) instead of blowing up later at COMMIT.
        sqlalchemy_connection.exec_driver_sql("BEGIN IMMEDIATE")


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
