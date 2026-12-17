"""Single API key check, shared by the REST routes and the MCP endpoint.

A pure ASGI middleware (not BaseHTTPMiddleware) so it does not buffer the
MCP transport's streamed responses. The key is compared in constant time.
"""

from __future__ import annotations

import hmac
from collections.abc import Iterable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

API_KEY_HEADER = "x-api-key"


def _unauthorized(code: str, message: str) -> JSONResponse:
    body = {"error": {"type": "AuthError", "code": code, "message": message, "details": None}}
    return JSONResponse(body, status_code=401, headers={"WWW-Authenticate": "ApiKey"})


class ApiKeyMiddleware:
    def __init__(self, app: ASGIApp, *, api_key: str, exempt_paths: Iterable[str] = ()) -> None:
        if not api_key:
            raise ValueError("api_key must be a non-empty string")
        self.app = app
        self._expected = api_key.encode("utf-8")
        self._exempt = frozenset(exempt_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or scope["path"] in self._exempt:
            await self.app(scope, receive, send)
            return

        provided = None
        for name, value in scope.get("headers", ()):
            if name == API_KEY_HEADER.encode("latin-1"):
                provided = value
                break

        if not provided:
            response = _unauthorized("missing_api_key", "the X-API-Key header is required")
        elif not hmac.compare_digest(provided, self._expected):
            response = _unauthorized("invalid_api_key", "the API key is not valid")
        else:
            await self.app(scope, receive, send)
            return
        await response(scope, receive, send)
