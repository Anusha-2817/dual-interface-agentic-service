"""Shared service layer. REST and MCP are thin wrappers over these functions."""

from . import conversations, health
from .appointments import (
    BookResult,
    add_member,
    book,
    book_idempotent,
    cancel,
    get,
    list_appointments,
    remove_member,
    reschedule,
)
from .readonly_query import run_readonly_query
from .errors import ConflictError, NotFoundError, ServiceError, ValidationError
from .models import (
    Appointment,
    BookAppointmentIn,
    CancelAppointmentIn,
    GetAppointmentIn,
    ListAppointmentsIn,
    MemberBody,
    MemberChangeIn,
    ReadOnlyQueryIn,
    ReadOnlyQueryResult,
    RescheduleAppointmentIn,
    RescheduleBody,
)

# `list` is the spec's name; exported as an alias so the builtin is not shadowed inside the package.
list = list_appointments  # noqa: A001

__all__ = [
    "conversations", "book", "book_idempotent", "BookResult", "health", "cancel", "reschedule", "add_member", "remove_member", "get", "list", "list_appointments",
    "run_readonly_query", "ReadOnlyQueryIn", "ReadOnlyQueryResult",
    "Appointment", "BookAppointmentIn", "CancelAppointmentIn", "GetAppointmentIn",
    "ListAppointmentsIn", "MemberBody", "MemberChangeIn", "RescheduleAppointmentIn", "RescheduleBody",
    "ServiceError", "ConflictError", "NotFoundError", "ValidationError",
]
