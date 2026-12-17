"""Appointment scheduling service: the only place business rules live.

Every function:
  * validates its arguments with a strict pydantic model (raising ValidationError),
  * runs in a single transaction on the read-write pool,
  * for writes, records an audit_log row (before/after as JSONB) in that same
    transaction, so a write and its audit entry commit or roll back together,
  * uses parameterized SQL only.

Double-booking for organizers is enforced by the appointments exclusion
constraint; conflicts for members (and organizers attending other meetings) are
checked here, under row locks on the participants' user rows so that concurrent
requests for the same person are serialised.
"""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterator, Mapping, TypeVar
from uuid import UUID

import psycopg
import pydantic
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.db.pool import get_pool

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

__all__ = [
    "BookResult",
    "book",
    "book_idempotent",
    "cancel",
    "reschedule",
    "add_member",
    "remove_member",
    "get",
    "list_appointments",
]

M = TypeVar("M", bound=pydantic.BaseModel)

# ---------------------------------------------------------------------------
# SQL (static strings, values always bound as parameters)
# ---------------------------------------------------------------------------

_SELECT_APPOINTMENT = """
SELECT a.id, a.organizer_id, a.title, a.description,
       lower(a.during) AS start, upper(a.during) AS "end",
       a.timezone, a.status, a.created_at, a.updated_at, a.cancelled_at,
       COALESCE(array_agg(m.user_id ORDER BY m.user_id)
                FILTER (WHERE m.user_id IS NOT NULL), '{}') AS member_ids
FROM appointments a
LEFT JOIN appointment_members m ON m.appointment_id = a.id
"""

_GET_ONE = _SELECT_APPOINTMENT + "WHERE a.id = %(id)s GROUP BY a.id"

_LIST = _SELECT_APPOINTMENT + """
WHERE (%(user_id)s::uuid IS NULL
       OR a.organizer_id = %(user_id)s::uuid
       OR EXISTS (SELECT 1 FROM appointment_members um
                  WHERE um.appointment_id = a.id AND um.user_id = %(user_id)s::uuid))
  AND (%(status)s::text IS NULL OR a.status = %(status)s::text)
  AND a.during && tstzrange(%(window_start)s::timestamptz, %(window_end)s::timestamptz, '[)')
GROUP BY a.id
ORDER BY lower(a.during), a.id
LIMIT %(limit)s OFFSET %(offset)s
"""

_LOCK_APPOINTMENT = """
SELECT id, organizer_id, status FROM appointments WHERE id = %(id)s FOR UPDATE
"""

# Locks participants' user rows in a stable order (avoids deadlocks) and tells
# us which of them exist.
_LOCK_USERS = """
SELECT id FROM users WHERE id = ANY(%(ids)s::uuid[]) ORDER BY id FOR NO KEY UPDATE
"""

_MEMBER_IDS = "SELECT user_id FROM appointment_members WHERE appointment_id = %(id)s"

# Scheduled appointments that overlap [start, end) and involve any of the given
# users, either as organizer or as member.
_FIND_CONFLICTS = """
SELECT DISTINCT a.id AS appointment_id, p.user_id, lower(a.during) AS start, upper(a.during) AS "end"
FROM appointments a
CROSS JOIN LATERAL (
    SELECT a.organizer_id AS user_id
    UNION
    SELECT m.user_id FROM appointment_members m WHERE m.appointment_id = a.id
) p
WHERE a.status = 'scheduled'
  AND a.during && tstzrange(%(start)s, %(end)s, '[)')
  AND p.user_id = ANY(%(user_ids)s::uuid[])
  AND (%(exclude_id)s::uuid IS NULL OR a.id <> %(exclude_id)s::uuid)
ORDER BY lower(a.during), a.id, p.user_id
"""

_INSERT_APPOINTMENT = """
INSERT INTO appointments (organizer_id, title, description, during, timezone)
VALUES (%(organizer_id)s, %(title)s, %(description)s, tstzrange(%(start)s, %(end)s, '[)'), %(timezone)s)
RETURNING id
"""

_INSERT_MEMBER = "INSERT INTO appointment_members (appointment_id, user_id) VALUES (%s, %s)"

_DELETE_MEMBER = "DELETE FROM appointment_members WHERE appointment_id = %s AND user_id = %s"

_CANCEL = """
UPDATE appointments SET status = 'cancelled', cancelled_at = now(), updated_at = now()
WHERE id = %(id)s
"""

_RESCHEDULE = """
UPDATE appointments
SET during = tstzrange(%(start)s, %(end)s, '[)'),
    timezone = COALESCE(%(timezone)s, timezone),
    updated_at = now()
WHERE id = %(id)s
"""

_TOUCH = "UPDATE appointments SET updated_at = now() WHERE id = %(id)s"

# Idempotency. The key row is inserted in the booking's own transaction, so a
# concurrent request with the same key blocks on it until this one commits (and
# then sees the stored result) or rolls back (and then books itself).
_CLAIM_IDEMPOTENCY_KEY = """
INSERT INTO idempotency_keys (scope, key, request_hash)
VALUES (%(scope)s, %(key)s, %(request_hash)s)
ON CONFLICT (scope, key) DO NOTHING
RETURNING key
"""

_GET_IDEMPOTENCY_KEY = """
SELECT request_hash, status, response FROM idempotency_keys
WHERE scope = %(scope)s AND key = %(key)s
"""

_COMPLETE_IDEMPOTENCY_KEY = """
UPDATE idempotency_keys SET status = 'completed', response = %(response)s
WHERE scope = %(scope)s AND key = %(key)s
"""

_INSERT_AUDIT = """
INSERT INTO audit_log (actor, action, entity_type, entity_id, before, after)
VALUES (%(actor)s, %(action)s, %(entity_type)s, %(entity_id)s, %(before)s, %(after)s)
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse(model: type[M], payload: M | Mapping[str, Any]) -> M:
    if isinstance(payload, model):
        return payload
    if not isinstance(payload, Mapping):
        raise ValidationError(
            f"expected an object for {model.__name__}",
            details=[{"loc": [], "msg": "input must be an object", "type": "type_error"}],
        )
    try:
        return model.model_validate(dict(payload))
    except pydantic.ValidationError as exc:
        details = [
            {"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
            for err in exc.errors(include_url=False, include_input=False, include_context=False)
        ]
        raise ValidationError("invalid arguments", details=details) from None


def _check_actor(actor: Any) -> str:
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 200:
        raise ValidationError(
            "actor must be a non-empty string of at most 200 characters",
            details=[{"loc": ["actor"], "msg": "invalid actor", "type": "value_error"}],
        )
    return actor.strip()


@contextmanager
def _transaction(pool: ConnectionPool | None) -> Iterator[psycopg.Connection]:
    """One connection, one transaction; database errors become ServiceErrors."""
    try:
        with (pool or get_pool()).connection() as conn:
            with conn.transaction():
                yield conn
    except ServiceError:
        raise
    except pg_errors.ExclusionViolation:
        raise ConflictError(
            "the organizer already has an appointment in this time range",
            code="double_booking",
        ) from None
    except (pg_errors.DeadlockDetected, pg_errors.SerializationFailure):
        # Should not happen given the ordered user locks, but never leak a raw
        # driver error: the caller can safely retry.
        raise ConflictError(
            "the request collided with a concurrent change; retry it",
            code="concurrent_update",
        ) from None
    except pg_errors.QueryCanceled:
        raise ServiceError("the database operation timed out", code="timeout") from None
    except pg_errors.UniqueViolation:
        raise ConflictError("the record already exists", code="duplicate") from None
    except pg_errors.ForeignKeyViolation:
        raise NotFoundError("a referenced record does not exist") from None
    except (pg_errors.CheckViolation, pg_errors.DataException) as exc:
        raise ValidationError("the database rejected the values", details=str(exc.diag.message_primary)) from None


def _load(conn: psycopg.Connection, appointment_id: UUID) -> Appointment | None:
    row = conn.execute(_GET_ONE, {"id": appointment_id}).fetchone()
    return Appointment.model_validate(row) if row else None


def _lock_appointment(conn: psycopg.Connection, appointment_id: UUID) -> dict[str, Any]:
    row = conn.execute(_LOCK_APPOINTMENT, {"id": appointment_id}).fetchone()
    if row is None:
        raise NotFoundError(
            "appointment not found",
            details={"appointment_id": str(appointment_id)},
        )
    return row


def _require_scheduled(row: Mapping[str, Any]) -> None:
    if row["status"] != "scheduled":
        raise ConflictError(
            "the appointment is cancelled",
            code="appointment_cancelled",
            details={"appointment_id": str(row["id"])},
        )


def _lock_users(conn: psycopg.Connection, user_ids: list[UUID]) -> None:
    wanted = set(user_ids)
    found = {row["id"] for row in conn.execute(_LOCK_USERS, {"ids": list(wanted)})}
    missing = sorted(str(u) for u in wanted - found)
    if missing:
        raise NotFoundError("user not found", details={"user_ids": missing})


def _check_conflicts(
    conn: psycopg.Connection,
    user_ids: list[UUID],
    start: datetime,
    end: datetime,
    exclude_id: UUID | None = None,
) -> None:
    rows = conn.execute(
        _FIND_CONFLICTS,
        {"start": start, "end": end, "user_ids": list(user_ids), "exclude_id": exclude_id},
    ).fetchall()
    if rows:
        raise ConflictError(
            "a participant already has an appointment in this time range",
            code="double_booking",
            details={
                "conflicts": [
                    {
                        "appointment_id": str(r["appointment_id"]),
                        "user_id": str(r["user_id"]),
                        "start": r["start"].isoformat(),
                        "end": r["end"].isoformat(),
                    }
                    for r in rows
                ]
            },
        )


def _audit(
    conn: psycopg.Connection,
    *,
    actor: str,
    action: str,
    entity_id: UUID,
    before: Appointment | None,
    after: Appointment | None,
) -> None:
    conn.execute(
        _INSERT_AUDIT,
        {
            "actor": actor,
            "action": action,
            "entity_type": "appointment",
            "entity_id": entity_id,
            "before": Jsonb(before.model_dump(mode="json")) if before else None,
            "after": Jsonb(after.model_dump(mode="json")) if after else None,
        },
    )


_IDEMPOTENCY_KEY_RE = re.compile(r"[\x21-\x7e]{1,200}")  # printable ASCII, no spaces


def _check_idempotency_key(key: Any) -> str:
    if not isinstance(key, str) or not _IDEMPOTENCY_KEY_RE.fullmatch(key):
        raise ValidationError(
            "idempotency key must be 1-200 printable ASCII characters without spaces",
            details=[{"loc": ["idempotency_key"], "msg": "invalid idempotency key", "type": "value_error"}],
        )
    return key


def _request_hash(data: pydantic.BaseModel) -> str:
    # Hash of the validated, UTC-normalised input: two payloads that mean the
    # same booking (e.g. the same instant in different offsets) hash equal.
    canonical = json.dumps(data.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _must_load(conn: psycopg.Connection, appointment_id: UUID) -> Appointment:
    appt = _load(conn, appointment_id)
    if appt is None:  # only possible if the row vanished mid-transaction
        raise NotFoundError("appointment not found", details={"appointment_id": str(appointment_id)})
    return appt


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def book(
    payload: BookAppointmentIn | Mapping[str, Any],
    *,
    actor: str,
    pool: ConnectionPool | None = None,
) -> Appointment:
    """Create an appointment for an organizer, optionally with members."""
    actor = _check_actor(actor)
    data = _parse(BookAppointmentIn, payload)
    with _transaction(pool) as conn:
        return _book_in(conn, data, actor)


@dataclass(frozen=True)
class BookResult:
    appointment: Appointment
    replayed: bool  # True when the stored result of an earlier request was returned


def book_idempotent(
    payload: BookAppointmentIn | Mapping[str, Any],
    *,
    actor: str,
    idempotency_key: str,
    pool: ConnectionPool | None = None,
) -> BookResult:
    """Book at most once per idempotency key.

    Same key and same payload returns the stored appointment (replayed=True).
    Same key and a different payload raises ConflictError(idempotency_key_reused).
    A failed booking stores nothing, so the key can be retried.
    """
    actor = _check_actor(actor)
    key = _check_idempotency_key(idempotency_key)
    data = _parse(BookAppointmentIn, payload)
    ref = {"scope": "book", "key": key}
    request_hash = _request_hash(data)

    with _transaction(pool) as conn:
        claimed = conn.execute(_CLAIM_IDEMPOTENCY_KEY, {**ref, "request_hash": request_hash}).fetchone()
        if claimed is None:
            stored = conn.execute(_GET_IDEMPOTENCY_KEY, ref).fetchone()
            if stored is None:  # the holder's row vanished between our two statements
                raise ConflictError(
                    "the request collided with a concurrent change; retry it",
                    code="concurrent_update",
                )
            if stored["request_hash"] != request_hash:
                raise ConflictError(
                    "this idempotency key was already used with a different payload",
                    code="idempotency_key_reused",
                    details={"idempotency_key": key},
                )
            if stored["status"] != "completed":
                raise ConflictError(
                    "a request with this idempotency key is still in progress",
                    code="idempotency_in_progress",
                    details={"idempotency_key": key},
                )
            return BookResult(Appointment.model_validate(stored["response"]), replayed=True)

        appointment = _book_in(conn, data, actor)
        conn.execute(
            _COMPLETE_IDEMPOTENCY_KEY,
            {**ref, "response": Jsonb(appointment.model_dump(mode="json"))},
        )
    return BookResult(appointment, replayed=False)


def _book_in(conn: psycopg.Connection, data: BookAppointmentIn, actor: str) -> Appointment:
    participants = [data.organizer_id, *data.member_ids]
    _lock_users(conn, participants)
    _check_conflicts(conn, participants, data.start, data.end)
    row = conn.execute(
        _INSERT_APPOINTMENT,
        {
            "organizer_id": data.organizer_id,
            "title": data.title,
            "description": data.description,
            "start": data.start,
            "end": data.end,
            "timezone": data.timezone,
        },
    ).fetchone()
    appointment_id = row["id"]
    if data.member_ids:
        with conn.cursor() as cur:
            cur.executemany(_INSERT_MEMBER, [(appointment_id, uid) for uid in data.member_ids])
    after = _must_load(conn, appointment_id)
    _audit(conn, actor=actor, action="appointment.book", entity_id=appointment_id, before=None, after=after)
    return after


def cancel(
    payload: CancelAppointmentIn | Mapping[str, Any],
    *,
    actor: str,
    pool: ConnectionPool | None = None,
) -> Appointment:
    """Cancel a scheduled appointment. Its time slot becomes free again."""
    actor = _check_actor(actor)
    data = _parse(CancelAppointmentIn, payload)

    with _transaction(pool) as conn:
        row = _lock_appointment(conn, data.appointment_id)
        if row["status"] == "cancelled":
            raise ConflictError(
                "the appointment is already cancelled",
                code="already_cancelled",
                details={"appointment_id": str(data.appointment_id)},
            )
        before = _must_load(conn, data.appointment_id)
        conn.execute(_CANCEL, {"id": data.appointment_id})
        after = _must_load(conn, data.appointment_id)
        _audit(conn, actor=actor, action="appointment.cancel", entity_id=data.appointment_id, before=before, after=after)
    return after


def reschedule(
    payload: RescheduleAppointmentIn | Mapping[str, Any],
    *,
    actor: str,
    pool: ConnectionPool | None = None,
) -> Appointment:
    """Move a scheduled appointment to a new time range."""
    actor = _check_actor(actor)
    data = _parse(RescheduleAppointmentIn, payload)

    with _transaction(pool) as conn:
        row = _lock_appointment(conn, data.appointment_id)
        _require_scheduled(row)
        members = [r["user_id"] for r in conn.execute(_MEMBER_IDS, {"id": data.appointment_id})]
        participants = [row["organizer_id"], *members]
        _lock_users(conn, participants)
        _check_conflicts(conn, participants, data.start, data.end, exclude_id=data.appointment_id)
        before = _must_load(conn, data.appointment_id)
        conn.execute(
            _RESCHEDULE,
            {"id": data.appointment_id, "start": data.start, "end": data.end, "timezone": data.timezone},
        )
        after = _must_load(conn, data.appointment_id)
        _audit(conn, actor=actor, action="appointment.reschedule", entity_id=data.appointment_id, before=before, after=after)
    return after


def add_member(
    payload: MemberChangeIn | Mapping[str, Any],
    *,
    actor: str,
    pool: ConnectionPool | None = None,
) -> Appointment:
    """Add a user to a scheduled appointment, if they are free at that time."""
    actor = _check_actor(actor)
    data = _parse(MemberChangeIn, payload)

    with _transaction(pool) as conn:
        row = _lock_appointment(conn, data.appointment_id)
        _require_scheduled(row)
        if row["organizer_id"] == data.user_id:
            raise ValidationError(
                "the organizer is already part of the appointment",
                details=[{"loc": ["user_id"], "msg": "user is the organizer", "type": "value_error"}],
            )
        _lock_users(conn, [data.user_id])
        before = _must_load(conn, data.appointment_id)
        if data.user_id in before.member_ids:
            raise ConflictError(
                "the user is already a member",
                code="already_member",
                details={"appointment_id": str(data.appointment_id), "user_id": str(data.user_id)},
            )
        _check_conflicts(conn, [data.user_id], before.start, before.end, exclude_id=data.appointment_id)
        conn.execute(_INSERT_MEMBER, (data.appointment_id, data.user_id))
        conn.execute(_TOUCH, {"id": data.appointment_id})
        after = _must_load(conn, data.appointment_id)
        _audit(conn, actor=actor, action="appointment.add_member", entity_id=data.appointment_id, before=before, after=after)
    return after


def remove_member(
    payload: MemberChangeIn | Mapping[str, Any],
    *,
    actor: str,
    pool: ConnectionPool | None = None,
) -> Appointment:
    """Remove a member from a scheduled appointment."""
    actor = _check_actor(actor)
    data = _parse(MemberChangeIn, payload)

    with _transaction(pool) as conn:
        row = _lock_appointment(conn, data.appointment_id)
        _require_scheduled(row)
        before = _must_load(conn, data.appointment_id)
        deleted = conn.execute(_DELETE_MEMBER, (data.appointment_id, data.user_id)).rowcount
        if deleted == 0:
            raise NotFoundError(
                "the user is not a member of this appointment",
                details={"appointment_id": str(data.appointment_id), "user_id": str(data.user_id)},
            )
        conn.execute(_TOUCH, {"id": data.appointment_id})
        after = _must_load(conn, data.appointment_id)
        _audit(conn, actor=actor, action="appointment.remove_member", entity_id=data.appointment_id, before=before, after=after)
    return after


def get(
    payload: GetAppointmentIn | Mapping[str, Any],
    *,
    pool: ConnectionPool | None = None,
) -> Appointment:
    """Fetch one appointment by id."""
    data = _parse(GetAppointmentIn, payload)
    with _transaction(pool) as conn:
        appt = _load(conn, data.appointment_id)
    if appt is None:
        raise NotFoundError("appointment not found", details={"appointment_id": str(data.appointment_id)})
    return appt


def list_appointments(
    payload: ListAppointmentsIn | Mapping[str, Any] | None = None,
    *,
    pool: ConnectionPool | None = None,
) -> list[Appointment]:
    """List appointments, ordered by start time, with optional filters."""
    data = _parse(ListAppointmentsIn, payload or {})
    with _transaction(pool) as conn:
        rows = conn.execute(
            _LIST,
            {
                "user_id": data.user_id,
                "status": data.status,
                "window_start": data.window_start,
                "window_end": data.window_end,
                "limit": data.limit,
                "offset": data.offset,
            },
        ).fetchall()
    return [Appointment.model_validate(r) for r in rows]
