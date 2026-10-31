"""Auth dependency teardown must return connections before it completes."""
import asyncio
from contextlib import aclosing

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import db, security


@pytest.fixture
async def auth_pool(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'auth.sqlite').as_posix()}",
                                 pool_size=1, max_overflow=0)
    monkeypatch.setattr(db, "SessionLocal", async_sessionmaker(engine))
    original = db.get_session
    inner_generators = []

    def tracked_session():
        generator = original()
        # Retain it so garbage collection cannot hide missing explicit cleanup.
        inner_generators.append(generator)
        return generator

    monkeypatch.setattr(db, "get_session", tracked_session)
    try:
        yield engine
    finally:
        for generator in inner_generators:
            await generator.aclose()
        await engine.dispose()


@pytest.mark.parametrize("exit_kind", ["normal", "error", "cancel"])
async def test_auth_dependency_releases_connection_on_exit(auth_pool, exit_kind):
    dependency = security._get_session_dependency()
    session = await anext(dependency)
    await session.execute(text("SELECT 1"))
    assert auth_pool.pool.checkedout() == 1
    try:
        if exit_kind == "normal":
            await dependency.aclose()
        else:
            error = ValueError("request failed") if exit_kind == "error" else asyncio.CancelledError()
            with pytest.raises(type(error)):
                await dependency.athrow(error)
        assert auth_pool.pool.checkedout() == 0
    finally:
        await dependency.aclose()


async def test_cancelled_request_waits_for_auth_connection_release(auth_pool):
    ready = asyncio.Event()

    async def request():
        async with aclosing(security._get_session_dependency()) as dependency:
            session = await anext(dependency)
            await session.execute(text("SELECT 1"))
            ready.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(request())
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert auth_pool.pool.checkedout() == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
