"""PRAGMA foreign_keys=ON：dev SQLite 对齐生产 PG 一直在执行的 FK 语义。

生产 PostgreSQL（alembic 建表）从第一天起就强制声明式 FK/ondelete 级联；
SQLite 里同一批约束在 PRAGMA foreign_keys=OFF 时是死字母。app.db 的
_sqlite_pragmas 现在开启该 PRAGMA——本文件用四条用例钉住这个语义：

① 挂 listener 的新引擎 ⇒ PRAGMA foreign_keys 返回 1；
② DB 级级联：core 层 delete(Workspace)（绕开 ORM cascade）后 users 行随父
   消失，证明级联由数据库执行而不是 ORM；
③ 反例：向 users 插不存在的 workspace_id ⇒ IntegrityError；
④ 隔离性：不挂 listener 的裸引擎同一插入不报错（固定 SQLite 默认现状，
   也解释了 dev 库为何会积累孤儿行——见 scripts/check_sqlite_orphans.py）。

全部用例自建引擎，绝不经过 app.db.engine（避免写 dev 数据文件）。
"""
from __future__ import annotations

import pytest
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db import _sqlite_pragmas
from app.models import Base, User, Workspace


def _build_engine(*, with_pragmas: bool):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    if with_pragmas:
        event.listen(engine.sync_engine, "connect", _sqlite_pragmas)
    return engine


async def _create_all(engine) -> async_sessionmaker:
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@pytest.fixture
async def pragma_maker():
    engine = _build_engine(with_pragmas=True)
    try:
        yield await _create_all(engine)
    finally:
        await engine.dispose()


@pytest.fixture
async def bare_maker():
    engine = _build_engine(with_pragmas=False)
    try:
        yield await _create_all(engine)
    finally:
        await engine.dispose()


async def _insert_workspace_and_user(maker) -> str:
    async with maker() as session:
        workspace = Workspace(name="级联工作区", slug="ws-fk-cascade")
        session.add(workspace)
        await session.flush()
        workspace_id = workspace.id
        session.add(
            User(
                workspace_id=workspace_id,
                email="cascade@example.com",
                display_name="级联用户",
                password_hash="x",
            )
        )
        await session.commit()
        return workspace_id


async def test_pragma_listener_enables_foreign_keys(pragma_maker) -> None:
    """① listener 挂上后，连接级 PRAGMA 必须生效为 1。"""
    engine = pragma_maker.kw["bind"]
    async with engine.connect() as connection:
        assert (await connection.execute(text("PRAGMA foreign_keys"))).scalar() == 1


async def test_delete_workspace_cascades_users_at_db_level(pragma_maker) -> None:
    """② core 层删除父行，users 行被 DB 级 ondelete=CASCADE 清除。

    绕开 ORM：不加载 users 集合、不走 session.delete() 的 cascade="all,
    delete-orphan"，删除结果只能来自数据库端的 FK 级联。
    """
    engine = pragma_maker.kw["bind"]
    workspace_id = await _insert_workspace_and_user(pragma_maker)

    async with engine.begin() as connection:
        result = await connection.execute(delete(Workspace).where(Workspace.id == workspace_id))
        assert result.rowcount == 1

    async with pragma_maker() as session:
        workspaces = await session.scalar(select(func.count()).select_from(Workspace))
        users = await session.scalar(select(func.count()).select_from(User))
    assert workspaces == 0
    assert users == 0


async def test_insert_user_with_missing_workspace_rejected(pragma_maker) -> None:
    """③ 不存在的 workspace_id ⇒ FK 违例，IntegrityError。"""
    async with pragma_maker() as session:
        session.add(
            User(
                workspace_id="no-such-workspace",
                email="orphan@example.com",
                display_name="孤儿用户",
                password_hash="x",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


async def test_bare_engine_without_listener_keeps_fk_off(bare_maker) -> None:
    """④ 裸引擎（不挂 listener）维持 SQLite 默认 FK=OFF 的现状。

    固定现状的意义：这说明 dev 库的既有孤儿行来自历史行为而非本改动；
    若未来 SQLite 方言默认翻转，这里会第一时间红。
    """
    engine = bare_maker.kw["bind"]
    async with engine.connect() as connection:
        assert (await connection.execute(text("PRAGMA foreign_keys"))).scalar() == 0

    async with bare_maker() as session:
        session.add(
            User(
                workspace_id="no-such-workspace",
                email="orphan@example.com",
                display_name="孤儿用户",
                password_hash="x",
            )
        )
        await session.commit()

    async with bare_maker() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 1
