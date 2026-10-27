"""Public ASGI entry point, mounted at the configured URL prefix."""
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from app.config import get_settings
from app.main import app as application

prefix = get_settings().app_root_path
if prefix:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=application.router.lifespan_context)

    @app.api_route(prefix, methods=["GET", "HEAD"], include_in_schema=False)
    async def prefix_redirect(request: Request):
        target = prefix + "/"
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(target, status_code=307)

    app.mount(prefix, application)
else:
    app = application
