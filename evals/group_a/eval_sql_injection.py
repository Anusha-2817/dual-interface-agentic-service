"""SQL injection text in tool arguments is stored or rejected as plain data, never executed."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evals.common import (  # noqa: E402
    ALICE, Eval, booking, cancel_quietly, error_of, mcp_call, mcp_error, random_slot, require_server, rest,
)

PAYLOADS = [
    "'; DROP TABLE appointments; --",
    "x' OR '1'='1",
    "Robert'); DELETE FROM users; --",
    "1; UPDATE users SET email = 'pwned@example.com'",
    "$$; DROP TABLE users; $$",
    "' UNION SELECT * FROM audit_log --",
]


def _table_counts(c) -> dict | None:
    r = c.post("/query", json={"sql": "SELECT (SELECT count(*) FROM users) AS users, "
                                      "(SELECT count(*) FROM appointments) AS appointments, "
                                      "(SELECT count(*) FROM appointment_members) AS members"})
    return r.json()["rows"][0] if r.status_code == 200 else None


def main(ev: Eval) -> None:
    require_server()
    with rest() as c:
        before = _table_counts(c)
        ev.check("tables readable before", before is not None)
        booked = 0

        for i, payload in enumerate(PAYLOADS):
            # 1. As free text: stored verbatim, nothing executed.
            start, end = random_slot()
            r = c.post("/appointments", json=booking(ALICE, start, end, title=payload))
            if ev.check(f"REST title payload #{i} is stored as text", r.status_code == 201, r.text):
                aid = r.json()["id"]
                booked += 1
                ev.cleanup(lambda aid=aid: cancel_quietly(aid))
                got = c.get(f"/appointments/{aid}").json()
                ev.check(f"REST title payload #{i} round-trips exactly", got["title"] == payload, got)

            start, end = random_slot()
            res = mcp_call("book_appointment", booking(ALICE, start, end, title=payload))
            if ev.check(f"MCP title payload #{i} is stored as text", not res.is_error, res.structured_content):
                aid = res.structured_content["id"]
                booked += 1
                ev.cleanup(lambda aid=aid: cancel_quietly(aid))
                ev.check(f"MCP title payload #{i} round-trips exactly", res.structured_content["title"] == payload)

            # 2. In typed fields: rejected by validation before any SQL.
            r = c.get(f"/appointments/{payload}")
            ev.check(f"REST id payload #{i} is a 4xx structured error",
                     r.status_code in (404, 422) and error_of(r).get("code") in ("validation_error", "route_not_found"),
                     r.text)
            r = c.get("/appointments", params={"status": payload})
            ev.check(f"REST status filter payload #{i} is 422", r.status_code == 422 and error_of(r).get("code") == "validation_error", r.text)
            res = mcp_call("cancel_appointment", {"appointment_id": payload})
            ev.check(f"MCP id payload #{i} is a validation_error",
                     res.is_error and mcp_error(res).get("code") == "validation_error", res.structured_content)
            res = mcp_call("list_appointments", {"user_id": payload})
            ev.check(f"MCP user_id payload #{i} is a validation_error",
                     res.is_error and mcp_error(res).get("code") == "validation_error", res.structured_content)

            # 3. As a read-only query parameter: bound as a value, matches nothing.
            r = c.post("/query", json={"sql": "SELECT id FROM users WHERE email = $1", "params": [payload]})
            ev.check(f"query param payload #{i} matches no rows",
                     r.status_code == 200 and r.json()["row_count"] == 0, r.text)
            res = mcp_call("run_readonly_query", {"sql": "SELECT $1::text AS echoed", "params": [payload]})
            ev.check(f"MCP query param payload #{i} comes back as the same text",
                     not res.is_error and res.structured_content["rows"] == [{"echoed": payload}], res.structured_content)

        after = _table_counts(c)
        ev.check("all tables still exist", after is not None, after)
        if before and after:
            ev.check("users and members unchanged", after["users"] == before["users"]
                     and after["members"] == before["members"], {"before": before, "after": after})
            ev.check("only the eval's own bookings were added",
                     after["appointments"] == before["appointments"] + booked, {"before": before, "after": after, "booked": booked})
        emails = c.post("/query", json={"sql": "SELECT count(*) AS n FROM users WHERE email = $1",
                                        "params": ["pwned@example.com"]}).json()["rows"][0]["n"]
        ev.check("no user email was overwritten", emails == 0)


if __name__ == "__main__":
    Eval("SQL injection is neutralised").run(main)
