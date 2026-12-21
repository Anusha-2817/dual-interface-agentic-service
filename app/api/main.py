"""The application: REST routes and the MCP endpoint on one FastAPI app.

Run with:  uvicorn app.api.main:app
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.db.pool import close_pools
from app.mcp.server import build_mcp_server, mcp_routes

from .auth import ApiKeyMiddleware
from .errors import install_error_handlers
from .routes import conversation_router, health_router, query_router, router
from .ui import UI_PATHS, ui_router

# Exact paths served without the API key. The interactive docs page loads only
# /openapi.json; "Try it out" calls still need the key. The /ui page and its
# two static files are public too; the page sends the key on every API call.
PUBLIC_PATHS = ("/health", "/docs", "/openapi.json", *UI_PATHS)


def create_app(*, api_key: str | None = None) -> FastAPI:
    api_key = api_key if api_key is not None else os.environ.get("API_KEY", "")
    if not api_key.strip():
        raise RuntimeError("API_KEY is not set")

    mcp_server = build_mcp_server()
    # Built before the app so its session manager exists for the lifespan.
    routes = mcp_routes(mcp_server)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async with mcp_server.session_manager.run():
            yield
        close_pools()

    app = FastAPI(title="Appointment scheduling service", version="0.2.0", lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(health_router)
    app.include_router(router)
    app.include_router(query_router)
    app.include_router(conversation_router)
    app.include_router(ui_router)
    # Streamable HTTP endpoint served at exactly /mcp, so clients get no
    # /mcp -> /mcp/ redirect (which breaks behind TLS-terminating proxies).
    app.router.routes.extend(routes)
    app.add_middleware(ApiKeyMiddleware, api_key=api_key, exempt_paths=PUBLIC_PATHS)
    return app


def _app_from_env() -> FastAPI:
    return create_app()


# Lazily created so importing this module (e.g. in tests) needs no API_KEY.
def __getattr__(name: str):
    if name == "app":
        global app
        app = _app_from_env()
        return app
    raise AttributeError(name)
