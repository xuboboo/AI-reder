from __future__ import annotations

from collections.abc import AsyncIterator
import os
import sys

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.models import Base

from app.config import get_settings

settings = get_settings()


def service_pool_override(settings):
    role = os.environ.get("RADAR_SERVICE_NAME")
    if not role:
        # Containers run modules directly, without the Windows log launcher.
        modules = {
            "app.scheduler": "collector_scheduler", "app.notifier": "notifier",
            "app.main:app": "api", "app.entrypoint:app": "api", "app.workers.source_health_worker": "source_health",
        }
        for argument in sys.orig_argv:
            if argument in modules:
                role = modules[argument]
                break
            if argument.startswith("app.workers."):
                role = argument.rsplit(".", 1)[-1]
                break
    return settings.db_pool_overrides.get(role or "", {})


engine_options = {"echo": False, "pool_pre_ping": True}
if not settings.database_url.startswith("sqlite"):
    override = service_pool_override(settings)
    engine_options.update(
        pool_size=override.get("pool_size", settings.db_pool_size),
        max_overflow=override.get("max_overflow", settings.db_max_overflow),
        pool_recycle=settings.db_pool_recycle_seconds,
    )
engine: AsyncEngine = create_async_engine(settings.database_url, **engine_options)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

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
    # 声明式 FK/ondelete 级联在 SQLite 里默认是死字母（foreign_keys 默认
    # OFF），而生产 PG 从建表起就一直执行同一批约束——不开启的话 dev 会
    # 静默积累孤儿行，属于后端语义分歧。只影响挂了这个 listener 的
    # app.db 引擎：prod 是 PG 不会注册它；alembic env.py 与测试都自建
    # 引擎，同样不经过这里。函数本体无条件定义，仅为可导入/可测试。
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


if settings.database_url.startswith("sqlite"):
    # 仅 SQLite URL 注册（PG 引擎上执行 PRAGMA 会报语法错）；注册语义与
    # 旧版"嵌套在 if 里定义装饰器"完全一致。
    event.listen(engine.sync_engine, "connect", _sqlite_pragmas)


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
