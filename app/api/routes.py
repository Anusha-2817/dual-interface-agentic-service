"""REST routes. Each one parses the request and calls one service function."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app import service
from app.service.models import (
    Appointment,
    BookAppointmentIn,
    ListAppointmentsIn,
    MemberBody,
    ReadOnlyQueryIn,
    ReadOnlyQueryResult,
    RescheduleBody,
)

REST_ACTOR = "rest-api"

router = APIRouter(prefix="/appointments", tags=["appointments"])


class AppointmentList(BaseModel):
    appointments: list[Appointment]


@router.post("", status_code=201, response_model=Appointment)
def book_appointment(
    body: BookAppointmentIn,
    response: Response,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> Appointment:
    if idempotency_key is None:
        return service.book(body, actor=REST_ACTOR)
    result = service.book_idempotent(body, actor=REST_ACTOR, idempotency_key=idempotency_key)
    response.headers["Idempotent-Replayed"] = "true" if result.replayed else "false"
    return result.appointment


@router.get("", response_model=AppointmentList)
def list_appointments(filters: Annotated[ListAppointmentsIn, Query()]) -> AppointmentList:
    return AppointmentList(appointments=service.list_appointments(filters))


@router.get("/{appointment_id}", response_model=Appointment)
def get_appointment(appointment_id: UUID) -> Appointment:
    return service.get({"appointment_id": appointment_id})


@router.post("/{appointment_id}/cancel", response_model=Appointment)
def cancel_appointment(appointment_id: UUID) -> Appointment:
    return service.cancel({"appointment_id": appointment_id}, actor=REST_ACTOR)


@router.post("/{appointment_id}/reschedule", response_model=Appointment)
def reschedule_appointment(appointment_id: UUID, body: RescheduleBody) -> Appointment:
    return service.reschedule({"appointment_id": appointment_id, **body.model_dump()}, actor=REST_ACTOR)


@router.post("/{appointment_id}/members", response_model=Appointment)
def add_member(appointment_id: UUID, body: MemberBody) -> Appointment:
    return service.add_member({"appointment_id": appointment_id, "user_id": body.user_id}, actor=REST_ACTOR)


@router.delete("/{appointment_id}/members/{user_id}", response_model=Appointment)
def remove_member(appointment_id: UUID, user_id: UUID) -> Appointment:
    return service.remove_member({"appointment_id": appointment_id, "user_id": user_id}, actor=REST_ACTOR)


query_router = APIRouter(tags=["read-only query"])


@query_router.post("/query", response_model=ReadOnlyQueryResult)
def run_readonly_query(body: ReadOnlyQueryIn) -> ReadOnlyQueryResult:
    """Run one validated SELECT on the read-only role. See app/service/readonly_query.py."""
    return service.run_readonly_query(body, actor=REST_ACTOR)


conversation_router = APIRouter(prefix="/conversations", tags=["agent"])


@conversation_router.get("/{conversation_id}/trace", response_model=service.conversations.Trace)
def conversation_trace(conversation_id: UUID) -> service.conversations.Trace:
    """Every agent step recorded for the conversation, oldest first."""
    return service.conversations.get_trace(conversation_id)


health_router = APIRouter(tags=["health"])


@health_router.get("/health")
def health() -> JSONResponse:
    if service.health.ping():
        return JSONResponse({"status": "ok", "database": "ok"})
    return JSONResponse({"status": "degraded", "database": "unavailable"}, status_code=503)
