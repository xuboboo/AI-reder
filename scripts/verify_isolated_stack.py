"""Verify a built image, PostgreSQL migrations and NATS roles in isolation.

Usage: python scripts/verify_isolated_stack.py --image pc-software-radar:audit-6.0.2
Requires Docker and a pre-built image. Creates uniquely named containers and an
internal network, with no production ports, bind-mounted data or real .env.
Credentials are generated in memory, passed by environment name and never
printed. All containers/network are removed in finally, even after a failure.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


class VerificationError(RuntimeError):
    pass


def docker(*args: str, env: dict[str, str] | None = None, code: str | None = None,
           timeout: int = 180, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["docker", *args], cwd=ROOT, env={**os.environ, **(env or {})},
        input=code, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, check=False,
    )
    if check and result.returncode:
        # Only isolated, generated credentials are passed to these containers.
        # Redact them and connection URLs before reporting a bounded diagnostic.
        diagnostic = (result.stderr or result.stdout)[-3500:]
        for key, value in (env or {}).items():
            if value and (any(word in key for word in ("PASSWORD", "SECRET", "KEY", "URL"))):
                diagnostic = diagnostic.replace(value, "<redacted>")
        import re
        diagnostic = re.sub(r"(?:postgresql[^\s]*|nats)://[^\s]+", "<redacted-url>", diagnostic)
        raise VerificationError(f"Docker {args[0]} failed (exit {result.returncode}): {diagnostic.strip()}")
    return result


def env_args(values: dict[str, str]) -> list[str]:
    return [argument for name in values for argument in ("--env", name)]


def wait_ready(name: str, command: list[str]) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        result = docker("exec", name, *command, check=False)
        if result.returncode == 0:
            return
        time.sleep(0.5)
    raise VerificationError(f"Isolated container {name} did not become ready")


def verify_compose(credentials: dict[str, str], temporary: Path) -> dict:
    environment = temporary / "compose.env"
    environment.write_text("\n".join(f"{key}={value}" for key, value in credentials.items()) + "\n", encoding="utf-8")
    # --no-env-resolution prevents service env_file: .env from being opened.
    result = docker("compose", "--env-file", str(environment), "--profile", "*", "config", "--no-env-resolution", "--format", "json", env=credentials)
    config = json.loads(result.stdout)
    services = config["services"]
    default_services = [name for name, service in services.items() if not service.get("profiles")]
    app_services = [name for name, service in services.items() if service.get("build")]
    for name in app_services:
        values = services[name]["environment"]
        if not values["NATS_WORKER_URL"].startswith("nats://radar_worker:") or values["NATS_MONITOR_URL"] != "http://nats:8222":
            raise VerificationError(f"Compose environment inheritance broken for {name}")
    return {"all_services": len(services), "default_services": len(default_services), "application_services": app_services}


IMAGE_CHECK = r'''
import importlib.util, json, os
from pathlib import Path
from app.models import Base
from app.source_registry import ACTIVE_SOURCE_KEYS, RETIRED_SOURCE_KEYS
from app.version import __version__
import app.main, app.scheduler, app.workers.runtime, uvloop
root=Path('/app')
forbidden=[]
for p in root.rglob('*'):
    parts=p.relative_to(root).parts
    if any(part in {'.env','.git','.claude','.cursor','.mimosa','.zcode','archives','logs','tools','tests','docs','.venv','__pycache__'} for part in parts):
        forbidden.append(str(p))
    if p.is_file() and (p.suffix.lower() in {'.exe','.db','.sqlite','.sqlite3','.pyc'} or p.name.startswith('.env')):
        forbidden.append(str(p))
assert os.getuid()==10001
assert not forbidden, forbidden
assert importlib.util.find_spec('pytest') is None
print(json.dumps({'uid':os.getuid(),'version':__version__,'orm_tables':len(Base.metadata.tables),'active_sources':list(ACTIVE_SOURCE_KEYS),'retired_sources':list(RETIRED_SOURCE_KEYS),'forbidden_files':len(forbidden),'pytest_installed':False,'runtime_imports':'passed','uvloop_import':'passed'}))
'''

SCHEMA_CHECK = r'''
import asyncio,json
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect,text
from sqlalchemy.ext.asyncio import create_async_engine
from app.config import get_settings
from app.models import Base
async def main():
    engine=create_async_engine(get_settings().database_url)
    async with engine.connect() as conn:
        head=(await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one()
        expected=ScriptDirectory.from_config(Config('alembic.ini')).get_current_head()
        diffs=await conn.run_sync(lambda c:compare_metadata(MigrationContext.configure(c,opts={'compare_type':True}),Base.metadata))
        names=await conn.run_sync(lambda c:inspect(c).get_table_names())
        assert head==expected,(head,expected)
        assert diffs==[],repr(diffs)
        print(json.dumps({'head':head,'orm_tables':len(Base.metadata.tables),'database_tables_without_version':len(names)-1,'schema_differences':len(diffs)}))
    await engine.dispose()
asyncio.run(main())
'''

NATS_CHECK = r'''
import asyncio,json
import nats
from app.config import get_settings
from app.messaging import ensure_streams,publish_json
from nats.js.api import ConsumerConfig,AckPolicy
from nats.js.errors import NotFoundError
async def main():
    settings=get_settings()
    denied=asyncio.Queue()
    async def on_error(error):
        await denied.put(str(error))
    system=await nats.connect(settings.nats_url,allow_reconnect=False,connect_timeout=3)
    worker=await nats.connect(settings.nats_worker_url,allow_reconnect=False,connect_timeout=3,error_cb=on_error)
    try:
        await ensure_streams(system,settings)
        js=worker.jetstream()
        await js.stream_info(settings.nats_task_stream)
        subscription=await js.pull_subscribe('radar.task.audit',durable='audit_consumer',stream=settings.nats_task_stream,config=ConsumerConfig(ack_policy=AckPolicy.EXPLICIT,filter_subject='radar.task.audit'))
        await publish_json(system,'radar.task.audit',{'audit':True},message_id='audit_unique')
        message=(await subscription.fetch(1,timeout=5))[0]
        assert json.loads(message.data)=={'audit':True}
        await message.in_progress()
        await message.ack_sync(timeout=3)
        info=await js.consumer_info(settings.nats_task_stream,'audit_consumer')
        assert info.num_ack_pending==0,info.num_ack_pending
        subjects=['radar.task.audit','radar.event.audit']
        for subject in subjects:
            while not denied.empty():
                denied.get_nowait()
            await worker.publish(subject,b'forbidden')
            await worker.flush(timeout=3)
            error=await asyncio.wait_for(denied.get(),timeout=3)
            assert 'permissions violation' in error.lower() and subject in error,error
        await system.flush()
        stream=await system.jetstream().stream_info(settings.nats_task_stream)
        assert stream.state.messages==0,stream.state.messages
        print(json.dumps({'system_publish':'passed','worker_pull':'passed','worker_in_progress':'passed','worker_ack':'passed','worker_task_publish_denied':'passed','worker_event_publish_denied':'passed','pending_messages':stream.state.messages}))
    finally:
        await worker.close()
        await system.close()
asyncio.run(main())
'''

HTTP_CHECK = r'''
import asyncio,json,os
import httpx
from app.entrypoint import app
async def main():
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://audit') as client:
            ready=await client.get('/soft/api/v1/ready')
            assert ready.status_code==200,ready.status_code
            login=await client.post('/soft/api/v1/auth/login',json={'email':os.environ['BOOTSTRAP_ADMIN_EMAIL'],'password':os.environ['BOOTSTRAP_ADMIN_PASSWORD']})
            assert login.status_code==200,login.status_code
            sources=await client.get('/soft/api/v1/sources')
            assert {row['key'] for row in sources.json()['store']}=={'tencent','qihoo360','lenovo'}
            states=await client.get('/soft/api/v1/source-states')
            assert {row['source'] for row in states.json()}=={'tencent','qihoo360','lenovo'}
            csrf=client.cookies.get('radar_csrf')
            retired=await client.post('/soft/api/v1/crawl/microsoft',headers={'X-CSRF-Token':csrf})
            assert retired.status_code==404,retired.status_code
            export=await client.get('/soft/api/v1/listings/export?limit=5')
            assert export.status_code==200,export.status_code
            print(json.dumps({'readiness':ready.status_code,'login':login.status_code,'active_source_states':len(states.json()),'retired_crawl':retired.status_code,'csv_export':export.status_code}))
asyncio.run(main())
'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="pc-software-radar:audit-6.0.2")
    args = parser.parse_args()
    prefix = f"radar-audit-{uuid4().hex[:10]}"
    network, database, nats_server = f"{prefix}-net", f"{prefix}-db", f"{prefix}-nats"
    credentials = {
        "POSTGRES_USER": "audit", "POSTGRES_DB": "audit",
        "POSTGRES_PASSWORD": secrets.token_urlsafe(32), "NATS_USER": "radar_system",
        "NATS_PASSWORD": secrets.token_urlsafe(32), "NATS_WORKER_PASSWORD": secrets.token_urlsafe(32),
    }
    application = {
        "DATABASE_URL": f"postgresql+asyncpg://audit:{credentials['POSTGRES_PASSWORD']}@{database}:5432/audit",
        "NATS_URL": f"nats://radar_system:{credentials['NATS_PASSWORD']}@{nats_server}:4222",
        "NATS_WORKER_URL": f"nats://radar_worker:{credentials['NATS_WORKER_PASSWORD']}@{nats_server}:4222",
        "APP_SECRET_KEY": secrets.token_urlsafe(48), "FIELD_ENCRYPTION_KEY": secrets.token_urlsafe(48),
        "BOOTSTRAP_ADMIN_EMAIL": "audit@example.com", "BOOTSTRAP_ADMIN_PASSWORD": secrets.token_urlsafe(32),
        "ENVIRONMENT": "development", "NOTIFICATIONS_ENABLED": "false",
        "TENCENT_ENABLED": "false", "QIHOO360_ENABLED": "false", "LENOVO_ENABLED": "false",
    }
    containers: list[str] = []
    network_created = False
    facts: dict = {}
    phase = "startup"

    def run_image(name: str, command: list[str], *, code: str | None = None) -> subprocess.CompletedProcess[str]:
        containers.append(name)
        return docker("run", "--rm", "--name", name, "--network", network,
                      *(["--interactive"] if code is not None else []), *env_args(application),
                      args.image, *command, env=application, code=code)

    try:
        phase = "docker-info"
        docker("info", "--format", "{{.ServerVersion}}")
        phase = "compose-config"
        with tempfile.TemporaryDirectory(prefix="radar-compose-audit-") as temporary:
            facts["compose"] = verify_compose(credentials, Path(temporary))
        phase = "image-runtime"
        facts["image"] = json.loads(docker("run", "--rm", "--network", "none", "--interactive", args.image,
                                          "python", "-B", "-", code=IMAGE_CHECK).stdout.strip().splitlines()[-1])
        phase = "preflight"
        mount = f"type=bind,source={ROOT / 'scripts' / 'validate_deployment.py'},target=/checks/validate_deployment.py,readonly"
        preflight = ["run", "--rm", "--network", "none", "--read-only", "--user", "10001:10001", "--mount", mount, *env_args(credentials), args.image, "python", "-B", "/checks/validate_deployment.py"]
        docker(*preflight, env=credentials)
        bad = {**credentials, "NATS_WORKER_PASSWORD": credentials["NATS_PASSWORD"]}
        if docker(*preflight, env=bad, check=False).returncode == 0:
            raise VerificationError("Shared NATS credentials passed the container preflight")
        facts["preflight"] = {"strong_independent_credentials": "passed", "shared_credentials_rejected": "passed"}
        phase = "network-and-infrastructure"
        docker("network", "create", "--internal", network)
        network_created = True
        containers.append(database)
        docker("run", "--detach", "--name", database, "--network", network,
               "--tmpfs", "/var/lib/postgresql/data", *env_args({key: value for key, value in credentials.items() if key.startswith("POSTGRES_")}),
               "postgres:16-alpine", env=credentials)
        wait_ready(database, ["pg_isready", "-U", "audit", "-d", "audit"])
        containers.append(nats_server)
        nats_env = {**credentials, "NATS_LISTEN_ADDRESS": "0.0.0.0:4222", "NATS_HTTP_ADDRESS": "0.0.0.0:8222"}
        docker("run", "--detach", "--name", nats_server, "--network", network,
               "--tmpfs", "/data", "--mount", f"type=bind,source={ROOT / 'deploy' / 'nats.conf'},target=/etc/nats/nats.conf,readonly",
               *env_args(nats_env), "nats:2.11-alpine", "-c", "/etc/nats/nats.conf", env=nats_env)
        wait_ready(nats_server, ["wget", "-q", "-O", "-", "http://127.0.0.1:8222/healthz"])
        phase = "postgres-migration"
        run_image(f"{prefix}-migrate", ["alembic", "upgrade", "head"])
        phase = "postgres-schema"
        facts["postgresql"] = json.loads(run_image(f"{prefix}-schema", ["python", "-B", "-"], code=SCHEMA_CHECK).stdout.strip().splitlines()[-1])
        # A second upgrade must be a no-op at the existing head.
        phase = "postgres-second-upgrade"
        run_image(f"{prefix}-migrate-again", ["alembic", "upgrade", "head"])
        facts["postgresql"]["second_upgrade"] = "passed"
        phase = "nats-permissions"
        facts["nats"] = json.loads(run_image(f"{prefix}-roles", ["python", "-B", "-"], code=NATS_CHECK).stdout.strip().splitlines()[-1])
        phase = "http-smoke"
        facts["http"] = json.loads(run_image(f"{prefix}-http", ["python", "-B", "-"], code=HTTP_CHECK).stdout.strip().splitlines()[-1])
    except (VerificationError, subprocess.TimeoutExpired, ValueError) as error:
        print(f"Isolated verification failed at {phase} ({type(error).__name__}): {error if isinstance(error, VerificationError) else 'diagnostic withheld'}")
        return 1
    finally:
        cleanup_ok = True
        for container in reversed(containers):
            docker("rm", "--force", container, check=False)
            if docker("inspect", "--type", "container", container, check=False).returncode == 0:
                cleanup_ok = False
        if network_created:
            docker("network", "rm", network, check=False)
            if docker("network", "inspect", network, check=False).returncode == 0:
                cleanup_ok = False
        if not cleanup_ok:
            print(f"Isolated resource cleanup failed; inspect resources with prefix {prefix}")
    if not cleanup_ok:
        return 1
    facts["cleanup"] = "passed"
    print(json.dumps(facts, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
