from __future__ import annotations

from starlette._utils import get_route_path

import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import json

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from typing import Annotated
import secrets

from app.api import router
from app.external_api import setup_external_api
from app.heat_api import router as heat_router
from app.library_api import router as library_router
from app.monitoring_api import router as monitoring_router
from app.open_api import router as open_router
from app.yingyongbao_api import router as yingyongbao_router
from app.yingyongbao_discovery_api import router as yingyongbao_discovery_router
from app.quality_api import router as quality_router
from app.config import get_settings
from app.db import SessionLocal, init_db
from app.security import COOKIE_NAME, _user_from_token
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
    # The JWT/Fernet signing key is the root of trust: never boot with the
    # public default, a short key, or a template placeholder in ANY
    # environment (.env.example ships CHANGE_ME_* values that are long
    # enough to pass a bare length check). Without this, a mislabelled dev
    # .env silently exposes a forgeable session secret.
    guard_errors = settings.bootstrap_secret_errors()
    if guard_errors:
        raise RuntimeError("启动自检失败，拒绝启动: " + "; ".join(guard_errors))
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
    # OpenAPI schema exposes only route and schema structure (no data); the
    # paths list itself is trimmed to the open surface by app.external_api so
    # the internal API map is never published. FastAPI's built-in docs stay
    # off (their CDN assets would violate the global CSP); /docs is served by
    # app.external_api from the vendored Swagger UI under app/static/vendor.
    docs_url=None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.api_docs_enabled else None,
    default_response_class=UTCJSONResponse,
)
app.add_middleware(GZipMiddleware, minimum_size=800)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts or ["*"])
app.include_router(router)
app.include_router(heat_router)
app.include_router(library_router)
app.include_router(monitoring_router)
app.include_router(quality_router)
app.include_router(open_router)
app.include_router(yingyongbao_router)
app.include_router(yingyongbao_discovery_router)
from app.business_api import build_business_router
app.include_router(build_business_router())
setup_external_api(app)  # /api/v1/ping, subscriptions, evidence, error envelope, schema trim
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def _brand_context() -> dict:
    name = settings.app_name if settings.app_name != "PC Software Radar" else "软件雷达"
    return {
        "product_name": name,
        "copyright_year": datetime.now(timezone(timedelta(hours=8))).year,
        "brand_version": asset_version("huajun.ico"),
        "css_version": asset_version("styles.css"),
        "theme_version": asset_version("theme-init.js"),
    }


@app.middleware("http")
async def security_and_observability(request: Request, call_next):
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    started = time.perf_counter()
    response = await call_next(request)
    if "X-Request-ID" not in response.headers:
        response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    # Dynamic pages and API responses must revalidate on every load, so CSS/JS
    # updates (versioned via ?v=) are picked up without hard-refreshing.
    # setdefault (not overwrite): routes that set their own policy keep it —
    # the evidence snapshot body needs `public, immutable` + `sandbox` and the
    # favicon its day-long cache (EXTERNAL_API_DESIGN.md §2 item 4 / §6.9).
    private_api = get_route_path(request.scope).startswith("/api/v1/") and (
        not get_route_path(request.scope).startswith("/api/v1/open/")
        or get_route_path(request.scope).startswith('/api/v1/open/business/')
        or get_route_path(request.scope)=='/api/v1/open/capabilities')
    response.headers.setdefault("Cache-Control", "no-store" if private_api else "no-cache")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    elapsed = time.perf_counter() - started
    response.headers["Server-Timing"] = f"app;dur={elapsed * 1000:.1f}"
    route = request.scope.get("route")
    path_template = getattr(route, "path", "__unmatched__")
    method = request.method if request.method in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"} else "__other__"
    HTTP_REQUESTS.labels(method, path_template, str(response.status_code)).inc()
    HTTP_LATENCY.labels(method, path_template).observe(elapsed)
    return response


async def _has_valid_login_cookie(request: Request) -> bool:
    """Validate the cookie against the same revocation state as API requests.

    A stale/forged cookie (e.g. issued before a password change) must not
    redirect /login -> / -> /login forever: the frontend reloads on a 401
    /auth/me, so an only-presence check would spin the browser forever.
    """
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        return False
    try:
        async with SessionLocal() as session:
            await _user_from_token(raw, session, settings)
    except HTTPException:
        return False
    return True


@app.get("/", response_class=HTMLResponse)
@app.head("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard(request: Request):
    if not await _has_valid_login_cookie(request):
        return RedirectResponse(request.scope.get("root_path", "") + "/login", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "app_name": settings.app_name,
            "app_version": settings.app_version,
            # Cache-busting key derived from file mtime so browsers pick up
            # CSS/JS changes even when APP_VERSION is pinned by the runtime env.
            **_brand_context(),
            "js_version": asset_version("app.js"),
        },
    )


@app.get("/login", response_class=HTMLResponse)
@app.head("/login", response_class=HTMLResponse, include_in_schema=False)
async def login_page(request: Request):
    if await _has_valid_login_cookie(request):
        return RedirectResponse(request.scope.get("root_path", "") + "/", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={**_brand_context(), "app_name": settings.app_name, "default_email": settings.bootstrap_admin_email},
    )


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
async def favicon():
    # Browsers often request /favicon.ico directly; serve the same brand mark.
    return Response(
        content=(BASE_DIR / "static" / "huajun.ico").read_bytes(),
        media_type="image/x-icon",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/metrics", include_in_schema=False)
async def metrics(authorization: Annotated[str | None, Header()] = None):
    if not settings.metrics_enabled:
        return Response(status_code=404)
    # Fail-closed: without an explicitly configured admin key there is NO
    # authentication path, so the endpoint must not serve at all — a bare
    # `if settings.admin_api_key:` left the metrics surface (service topology,
    # DB sizes) unauthenticated on every default deployment (EXTERNAL_API_
    # DESIGN.md §2 上线门第 1 条: 未带凭据 GET /metrics 不得 200).
    if not settings.admin_api_key:
        return Response(status_code=404)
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
