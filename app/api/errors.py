"""Map errors to structured JSON: {"error": {type, code, message, details}}.

Every failure the REST API returns has this shape, whether it came from the
service layer, from FastAPI's request parsing, or from an unexpected crash
(whose details stay in the server log, never in the response).
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.service.errors import ConflictError, NotFoundError, ServiceError, ValidationError

logger = logging.getLogger(__name__)


def status_for(exc: ServiceError) -> int:
    if isinstance(exc, ValidationError):
        return 422
    if isinstance(exc, NotFoundError):
        return 404
    if isinstance(exc, ConflictError):
        return 409
    if exc.code == "timeout":
        return 503
    return 500


def _error(status: int, type_: str, code: str, message: str, details=None) -> JSONResponse:
    body = {"error": {"type": type_, "code": code, "message": message, "details": details}}
    return JSONResponse(body, status_code=status)


async def _service_error(request: Request, exc: ServiceError) -> JSONResponse:
    return JSONResponse(exc.to_dict(), status_code=status_for(exc))


async def _request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    details = []
    for err in exc.errors():
        loc = list(err.get("loc", ()))
        details.append(
            {
                # FastAPI prefixes the location ("body", "query", "path", "header").
                "loc": loc[1:] if loc and loc[0] in ("body", "query", "path", "header") else loc,
                "in": loc[0] if loc else None,
                "msg": err.get("msg", ""),
                "type": err.get("type", ""),
            }
        )
    return _error(422, "ValidationError", "validation_error", "invalid arguments", details)


async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = {404: "route_not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
    return _error(exc.status_code, "HTTPError", code, str(exc.detail))


async def _unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("unhandled error on %s %s", request.method, request.url.path)
    return _error(500, "InternalError", "internal_error", "an unexpected error occurred")


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ServiceError, _service_error)
    app.add_exception_handler(RequestValidationError, _request_validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unexpected_error)
