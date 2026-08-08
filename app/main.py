from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import json

from fastapi import FastAPI, Header, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from typing import Annotated
import secrets

from app.api import router
from app.library_api import router as library_router
from app.monitoring_api import router as monitoring_router
from app.quality_api import router as quality_router
from app.config import get_settings
from app.db import SessionLocal, init_db
from app.security import COOKIE_NAME
from app.metrics import HTTP_LATENCY, HTTP_REQUESTS
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from app.services.bootstrap import bootstrap_default_workspace
from app.services.heartbeat import heartbeat_context
from app.services.prometheus_snapshot import render_database_metrics, render_database_metrics_error
from app.timeutil import json_safe


class UTCJSONResponse(JSONResponse):
    """Serialize all datetimes as UTC with trailing Z for browser-safe parsing."""

    def render(self, content) -> bytes:
        return json.dumps(
            json_safe(content),
            ensure_ascii=False,
            allow_nan=False,
            indent=None,
            separators=(",", ":"),
        ).encode("utf-8")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)
settings = get_settings()
BASE_DIR = Path(__file__).resolve().parent


def asset_version(name: str) -> str:
    """Cache-busting suffix for a static asset, derived from its mtime."""
    path = BASE_DIR / "static" / name
    try:
        return str(int(path.stat().st_mtime))
    except OSError:
        return settings.app_version


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    await bootstrap_default_workspace()
    if settings.environment.lower() == "production":
        errors = settings.production_errors()
        if errors:
            raise RuntimeError("生产环境配置不通过，拒绝启动: " + "; ".join(errors))
    warnings = settings.production_warnings()
    for warning in warnings:
        logger.warning("configuration warning: %s", warning)
    async with heartbeat_context("api", lane="http", metadata={"version": settings.app_version}):
        yield


is_production = settings.environment.lower() == "production"

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
    docs_url=None if is_production else "/docs",
    redoc_url=None,
    default_response_class=UTCJSONResponse,
)
app.add_middleware(GZipMiddleware, minimum_size=800)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts or ["*"])
app.include_router(router)
app.include_router(library_router)
app.include_router(monitoring_router)
app.include_router(quality_router)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


@app.middleware("http")
async def security_and_observability(request: Request, call_next):
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    # Dynamic pages and API responses must revalidate on every load, so CSS/JS
    # updates (versioned via ?v=) are picked up without hard-refreshing.
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    elapsed = time.perf_counter() - started
    response.headers["Server-Timing"] = f"app;dur={elapsed * 1000:.1f}"
    route = request.scope.get("route")
    path_template = getattr(route, "path", request.url.path)
    HTTP_REQUESTS.labels(request.method, path_template, str(response.status_code)).inc()
    HTTP_LATENCY.labels(request.method, path_template).observe(elapsed)
    return response


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    if not request.cookies.get(COOKIE_NAME):
        return RedirectResponse("/login", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "app_name": settings.app_name,
            "app_version": settings.app_version,
            # Cache-busting key derived from file mtime so browsers pick up
            # CSS/JS changes even when APP_VERSION is pinned by the runtime env.
            "css_version": asset_version("styles.css"),
            "js_version": asset_version("app.js"),
        },
    )


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if request.cookies.get(COOKIE_NAME):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"app_name": settings.app_name, "default_email": settings.bootstrap_admin_email},
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    # Browsers often request /favicon.ico directly; serve the same brand mark.
    return Response(
        content=(BASE_DIR / "static" / "favicon.svg").read_bytes(),
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/metrics", include_in_schema=False)
async def metrics(authorization: Annotated[str | None, Header()] = None):
    if not settings.metrics_enabled:
        return Response(status_code=404)
    # When an admin API key is configured, require it so internal metrics
    # (DB sizes, service health) are not exposed to unauthenticated clients.
    if settings.admin_api_key:
        expected = f"Bearer {settings.admin_api_key}"
        if not authorization or not secrets.compare_digest(authorization.strip(), expected):
            return Response(status_code=401)
    payload = bytearray(generate_latest())
    try:
        async with SessionLocal() as session:
            payload.extend((await render_database_metrics(session)).encode("utf-8"))
    except Exception as exc:
        logger.exception("database metrics snapshot failed")
        payload.extend(render_database_metrics_error(exc).encode("utf-8"))
    return Response(bytes(payload), media_type=CONTENT_TYPE_LATEST)
