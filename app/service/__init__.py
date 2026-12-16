"""Shared service layer. REST and MCP are thin wrappers over these functions."""

from .appointments import (
    add_member,
    book,
    cancel,
    get,
    list_appointments,
    remove_member,
    reschedule,
)
from .errors import ConflictError, NotFoundError, ServiceError, ValidationError
from .models import (
    Appointment,
    BookAppointmentIn,
    CancelAppointmentIn,
    GetAppointmentIn,
    ListAppointmentsIn,
    MemberChangeIn,
    RescheduleAppointmentIn,
)

# `list` is the spec's name; exported as an alias so the builtin is not shadowed inside the package.
list = list_appointments  # noqa: A001

__all__ = [
    "book", "cancel", "reschedule", "add_member", "remove_member", "get", "list", "list_appointments",
    "Appointment", "BookAppointmentIn", "CancelAppointmentIn", "GetAppointmentIn",
    "ListAppointmentsIn", "MemberChangeIn", "RescheduleAppointmentIn",
    "ServiceError", "ConflictError", "NotFoundError", "ValidationError",
]
