"""Readiness failures must be distinguished from application SQL failures."""
import importlib.util
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location("memory_driver", Path(__file__).resolve().parents[1] / "scripts/run-memory-validation.py")
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)


@pytest.mark.asyncio
async def test_tcp_startup_race_retries_then_queries_and_closes():
    calls = []
    class Connection:
        async def fetchval(self, query):
            calls.append(query)
            return 1
        async def close(self):
            calls.append('closed')
    async def connect(**kwargs):
        calls.append('connect')
        if calls.count('connect') == 1:
            raise ConnectionResetError('initialization restart')
        return Connection()
    async def sleep(seconds):
        calls.append('sleep')
    await driver.wait_postgres_tcp('disposable-url', connector=connect, sleep=sleep)
    assert calls == ['connect', 'sleep', 'connect', 'SELECT 1', 'closed']


@pytest.mark.asyncio
async def test_permanent_connection_failure_stops_after_bound():
    calls = []
    async def connect(**kwargs):
        calls.append('connect')
        raise ConnectionError('not ready')
    async def sleep(seconds):
        pass
    with pytest.raises(RuntimeError, match='host TCP probe'):
        await driver.wait_postgres_tcp('disposable-url', attempts=2, connector=connect, sleep=sleep)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_query_failure_is_closed_and_not_swallowed():
    closed = []
    class Connection:
        async def fetchval(self, query):
            raise ValueError('invalid query result')
        async def close(self):
            closed.append(True)
    async def connect(**kwargs):
        return Connection()
    with pytest.raises(ValueError, match='invalid query result'):
        await driver.wait_postgres_tcp('disposable-url', connector=connect)
    assert closed == [True]


@pytest.mark.asyncio
async def test_auth_or_configuration_error_is_not_retried():
    async def connect(**kwargs):
        raise ValueError('invalid credentials or configuration')
    with pytest.raises(ValueError):
        await driver.wait_postgres_tcp('disposable-url', connector=connect)


@pytest.mark.asyncio
async def test_sqlalchemy_dsn_is_converted_for_native_driver():
    received = []
    class Connection:
        async def fetchval(self, query):
            return 1
        async def close(self):
            pass
    async def connect(**kwargs):
        received.append(kwargs['dsn'])
        return Connection()
    await driver.wait_postgres_tcp('postgresql+asyncpg://user:secret@127.0.0.1:5555/memory_probe', connector=connect)
    assert received == ['postgresql://user:secret@127.0.0.1:5555/memory_probe']
