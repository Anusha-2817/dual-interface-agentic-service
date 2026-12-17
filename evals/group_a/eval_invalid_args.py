"""Invalid arguments get structured errors ({type, code, message, details}) on REST and MCP."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from datetime import timedelta  # noqa: E402

from evals.common import (  # noqa: E402
    ALICE, BOB, Eval, booking, error_of, is_structured_error, mcp_call, mcp_error, random_slot, require_server, rest,
)


def main(ev: Eval) -> None:
    require_server()
    start, end = random_slot()
    good = booking(ALICE, start, end)
    missing_id = str(uuid.uuid4())

    rest_cases = [
        ("book: organizer_id not a uuid", "POST", "/appointments", {**good, "organizer_id": "alice"}, 422, "validation_error"),
        ("book: end before start", "POST", "/appointments", {**good, "end": (start - timedelta(hours=1)).isoformat()}, 422, "validation_error"),
        ("book: naive datetime", "POST", "/appointments", {**good, "start": "2031-01-01T10:00:00"}, 422, "validation_error"),
        ("book: longer than 24h", "POST", "/appointments", {**good, "end": (start + timedelta(days=2)).isoformat()}, 422, "validation_error"),
        ("book: empty title", "POST", "/appointments", {**good, "title": ""}, 422, "validation_error"),
        ("book: unknown field", "POST", "/appointments", {**good, "is_admin": True}, 422, "validation_error"),
        ("book: bad time zone", "POST", "/appointments", {**good, "timezone": "Mars/Olympus"}, 422, "validation_error"),
        ("book: organizer listed as member", "POST", "/appointments", {**good, "member_ids": [ALICE]}, 422, "validation_error"),
        ("book: duplicate members", "POST", "/appointments", {**good, "member_ids": [BOB, BOB]}, 422, "validation_error"),
        ("book: missing required fields", "POST", "/appointments", {"title": "x"}, 422, "validation_error"),
        ("book: unknown organizer", "POST", "/appointments", {**good, "organizer_id": missing_id}, 404, "not_found"),
        ("get: bad id", "GET", "/appointments/not-a-uuid", None, 422, "validation_error"),
        ("get: unknown id", "GET", f"/appointments/{missing_id}", None, 404, "not_found"),
        ("list: limit out of range", "GET", "/appointments?limit=100000", None, 422, "validation_error"),
        ("list: bad status", "GET", "/appointments?status=deleted", None, 422, "validation_error"),
        ("reschedule: missing end", "POST", f"/appointments/{missing_id}/reschedule", {"start": start.isoformat()}, 422, "validation_error"),
        ("add member: bad user id", "POST", f"/appointments/{missing_id}/members", {"user_id": 5}, 422, "validation_error"),
        ("query: max_rows too big", "POST", "/query", {"sql": "SELECT 1", "max_rows": 10_000}, 422, "validation_error"),
        ("query: params not a list", "POST", "/query", {"sql": "SELECT $1", "params": "x"}, 422, "validation_error"),
        ("query: wrong parameter count", "POST", "/query", {"sql": "SELECT $1, $2", "params": [1]}, 422, "query_rejected"),
    ]
    with rest() as c:
        r = c.post("/appointments", content=b"{not json", headers={"Content-Type": "application/json"})
        ev.check("REST malformed JSON -> 422 structured", r.status_code == 422 and is_structured_error(error_of(r)), r.text)
        for label, method, path, body, status, code in rest_cases:
            r = c.request(method, path, json=body)
            err = error_of(r)
            ev.check(f"REST {label} -> {status} {code}",
                     r.status_code == status and err.get("code") == code and is_structured_error(err), r.text)

    mcp_cases = [
        ("book_appointment", {**good, "organizer_id": "alice"}, "validation_error"),
        ("book_appointment", {**good, "start": "tomorrow"}, "validation_error"),
        ("book_appointment", {**good, "extra": 1}, "validation_error"),
        ("book_appointment", {}, "validation_error"),
        ("cancel_appointment", {"appointment_id": 42}, "validation_error"),
        ("cancel_appointment", {"appointment_id": missing_id}, "not_found"),
        ("reschedule_appointment", {"appointment_id": missing_id, "start": start.isoformat(),
                                    "end": start.isoformat()}, "validation_error"),
        ("add_member", {"appointment_id": missing_id}, "validation_error"),
        ("remove_member", {"appointment_id": "x", "user_id": "y"}, "validation_error"),
        ("get_appointment", {"appointment_id": missing_id}, "not_found"),
        ("list_appointments", {"limit": 0}, "validation_error"),
        ("list_appointments", {"status": ["scheduled"]}, "validation_error"),
        ("run_readonly_query", {"sql": 7}, "validation_error"),
        ("run_readonly_query", {"sql": "SELECT 1", "params": [{"a": 1}]}, "validation_error"),
        ("run_readonly_query", {"sql": "SELECT no_such_column FROM users"}, "query_failed"),
    ]
    for name, args, code in mcp_cases:
        res = mcp_call(name, args)
        err = mcp_error(res)
        ev.check(f"MCP {name} {sorted(args)} -> {code}",
                 res.is_error and err.get("code") == code and is_structured_error(err), res.structured_content)
        text = res.content[0].text if res.content else ""
        ev.check(f"MCP {name} error has no stack trace", "Traceback" not in text and "psycopg" not in text, text)


if __name__ == "__main__":
    Eval("invalid arguments return structured errors").run(main)
