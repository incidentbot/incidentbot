"""The web server: health, the API, MCP, sign-in and Matrix widgets."""

from contextlib import AsyncExitStack, asynccontextmanager
from importlib.util import find_spec

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from granian.utils.proxies import wrap_asgi_with_proxy_headers
from starlette.concurrency import run_in_threadpool

from incidentbot import startup
from incidentbot.api import errors
from incidentbot.api.door import DOCS, MCP, Door
from incidentbot.api.routes import v3
from incidentbot.configuration.settings import settings
from incidentbot.models.database import db_verify
from incidentbot.version import APP_VERSION


def create_app() -> FastAPI:
    has_mcp = find_spec("mcp") is not None
    tools = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await run_in_threadpool(startup.start)
        try:
            async with AsyncExitStack() as running:
                if tools is not None:
                    await running.enter_async_context(tools.session_manager.run())
                yield
        finally:
            await run_in_threadpool(startup.stop)

    docs, schema = sorted(DOCS)
    app = FastAPI(
        title="Incident Bot",
        summary="Incidents, reports and proposals.",
        version=APP_VERSION,
        docs_url=docs if settings.ENABLE_API_DOCS else None,
        openapi_url=schema if settings.ENABLE_API_DOCS else None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        redirect_slashes=False,
        lifespan=lifespan,
    )
    errors.install(app)

    @app.get("/health", include_in_schema=False)
    async def health():
        """Whether the process is alive."""
        return {"healthy": True}

    @app.get("/ready", include_in_schema=False)
    def ready():
        """Whether it can also reach its database."""
        if not db_verify():
            return errors.answer(503, "The database cannot be reached.")
        return {"ready": True}

    app.include_router(v3.router)
    if settings.platform == "matrix":
        from incidentbot.api.routes import widget

        app.include_router(widget.router)

    if has_mcp:
        from incidentbot.api import mcp

        tools = mcp.mount(app)
        if settings.can_sign_in:
            from incidentbot.api import oauth

            oauth.mount(app)
    else:

        @app.api_route(MCP, methods=["GET", "POST"], include_in_schema=False)
        def no_mcp():
            return errors.answer(
                503, "MCP needs the mcp package. Install incidentbot[mcp]."
            )

    app.add_middleware(Door, sign_in=has_mcp and settings.can_sign_in)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "Last-Event-ID",
                "Mcp-Protocol-Version",
                "Mcp-Session-Id",
            ],
            expose_headers=[
                "Idempotent-Replayed",
                "Mcp-Session-Id",
                "WWW-Authenticate",
            ],
        )
    return app


def behind_proxies(app):
    """Learn callers' addresses from the proxies in TRUSTED_PROXIES, for limits."""
    if not settings.trusted_proxies:
        return app
    return wrap_asgi_with_proxy_headers(app, trusted_hosts=settings.trusted_proxies)


app = behind_proxies(create_app())
