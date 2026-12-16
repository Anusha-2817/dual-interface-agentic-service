"""Structured errors raised by the service layer.

REST and MCP map these to responses; each carries a stable machine-readable
code, a human message and JSON-safe details.
"""

from __future__ import annotations

from typing import Any


class ServiceError(Exception):
    code = "service_error"

    def __init__(self, message: str, *, code: str | None = None, details: Any = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "type": type(self).__name__,
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }

    def __repr__(self) -> str:
        return f"{type(self).__name__}(code={self.code!r}, message={self.message!r})"


class ValidationError(ServiceError):
    """Arguments are malformed or out of range."""

    code = "validation_error"


class NotFoundError(ServiceError):
    """A referenced appointment, user or membership does not exist."""

    code = "not_found"


class ConflictError(ServiceError):
    """The request clashes with current state (double-booking, already cancelled...)."""

    code = "conflict"
