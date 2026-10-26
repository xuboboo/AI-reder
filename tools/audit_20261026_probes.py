"""Bounded audit probes: temporary SQLite and a loopback-only HTTP server.

Run from the repository root with the audit virtual environment. This script
never reads .env, contacts public hosts, or modifies a deployed database.
"""
import asyncio
import json
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.models import ApiKeyRateWindow, Base
from app.security import _consume_rate_window
from app.services.url_safety import PublicNetworkTransport, UnsafeSourceUrl, safe_get
from app.timeutil import utcnow


async def dns_probe(protected=True):
    received = []
    async def handle(reader, writer):
        received.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    lookups = []
    real_lookup = socket.getaddrinfo
    def lookup(host, *args, **kwargs):
        text = host.decode() if isinstance(host, bytes) else host
        if text == "audit-rebind.invalid":
            # Only the actual connect resolves to loopback. Both guard
            # lookups see a public IP; there is no outbound public socket.
            ip = "127.0.0.1" if len(lookups) == 1 else "93.184.216.34"
            lookups.append(ip)
            return real_lookup(ip, *args, **kwargs)
        return real_lookup(host, *args, **kwargs)
    try:
        with patch("socket.getaddrinfo", lookup):
            async with httpx.AsyncClient(trust_env=False, timeout=5, transport=PublicNetworkTransport() if protected else None) as client:
                try:
                    response = await safe_get(client, f"http://audit-rebind.invalid:{port}/probe", allowed_ports={port})
                    status = response.status_code
                    blocked = False
                except UnsafeSourceUrl:
                    status = None
                    blocked = True
        return {"guard_dns_sequence": lookups, "loopback_received_request": bool(received), "status_code": status, "blocked": blocked}
    finally:
        server.close()
        await server.wait_closed()


async def quota_probe():
    with tempfile.TemporaryDirectory(prefix="radar-quota-audit-") as directory:
        engine = create_async_engine(f"sqlite+aiosqlite:///{Path(directory, 'audit.sqlite').as_posix()}")
        maker = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with maker() as session:
                session.add(ApiKeyRateWindow(api_key_id="audit-key", request_count=0, window_started_at=utcnow().replace(minute=0, second=0, microsecond=0)))
                await session.commit()
            async def consume():
                async with maker() as session:
                    result = await _consume_rate_window(session, "audit-key", 1)
                    await session.commit()
                    return result
            one, two = await asyncio.gather(consume(), consume())
            async with maker() as session:
                row = await session.get(ApiKeyRateWindow, "audit-key")
                return {"requests": 2, "allowed": [one[0], two[0]], "stored_count": row.request_count}
        finally:
            await engine.dispose()


async def main():
    print(json.dumps({"dns_without_pinned_transport": await dns_probe(False), "dns_with_pinned_transport": await dns_probe(), "concurrent_quota": await quota_probe()}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
