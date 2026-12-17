"""Double-booking is rejected, for organizers (DB constraint) and members (service check)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from datetime import timedelta  # noqa: E402

from evals.common import (  # noqa: E402
    ALICE, BOB, DAVE, Eval, booking, cancel_quietly, error_of, mcp_call, mcp_error, random_slot, require_server, rest,
)


def main(ev: Eval) -> None:
    require_server()
    start, end = random_slot(60)
    with rest() as c:
        r = c.post("/appointments", json=booking(ALICE, start, end, title="Original"))
        if not ev.check("first booking succeeds", r.status_code == 201, r.text):
            return
        first = r.json()["id"]
        ev.cleanup(lambda: cancel_quietly(first))

        overlap_start = start + timedelta(minutes=30)
        r = c.post("/appointments", json=booking(ALICE, overlap_start, overlap_start + timedelta(minutes=60)))
        err = error_of(r)
        ev.check("REST: overlapping booking for the organizer is 409 double_booking",
                 r.status_code == 409 and err.get("code") == "double_booking", r.text)

        res = mcp_call("book_appointment", booking(ALICE, start, end, title="Exact same slot"))
        ev.check("MCP: same slot is rejected with double_booking",
                 res.is_error and mcp_error(res).get("code") == "double_booking", res.structured_content)

        # Member conflict: Bob is booked as a member, then as an organizer at the same time.
        r = c.post(f"/appointments/{first}/members", json={"user_id": BOB})
        ev.check("add Bob as a member", r.status_code == 200, r.text)
        r = c.post("/appointments", json=booking(BOB, start, end, title="Bob clash"))
        ev.check("REST: member already busy is 409 double_booking",
                 r.status_code == 409 and error_of(r).get("code") == "double_booking", r.text)

        # Rescheduling someone else's meeting onto Alice's slot also clashes.
        s2, e2 = random_slot(30)
        r = c.post("/appointments", json=booking(DAVE, s2, e2, title="Dave", members=[ALICE]))
        if ev.check("book a second meeting with Alice as member", r.status_code == 201, r.text):
            second = r.json()["id"]
            ev.cleanup(lambda: cancel_quietly(second))
            res = mcp_call("reschedule_appointment", {"appointment_id": second, "start": start.isoformat(),
                                                      "end": end.isoformat()})
            ev.check("MCP: reschedule into a busy slot is rejected",
                     res.is_error and mcp_error(res).get("code") == "double_booking", res.structured_content)

        # Back-to-back is fine: slots are half-open [start, end).
        r = c.post("/appointments", json=booking(ALICE, end, end + timedelta(minutes=30), title="Right after"))
        ok = r.status_code == 201
        ev.check("back-to-back booking is allowed", ok, r.text)
        if ok:
            after = r.json()["id"]
            ev.cleanup(lambda: cancel_quietly(after))

        # Cancelling frees the slot.
        c.post(f"/appointments/{first}/cancel")
        r = c.post("/appointments", json=booking(ALICE, start, end, title="After cancel"))
        ok = r.status_code == 201
        ev.check("slot is free again after cancel", ok, r.text)
        if ok:
            again = r.json()["id"]
            ev.cleanup(lambda: cancel_quietly(again))


if __name__ == "__main__":
    Eval("double-booking is rejected").run(main)
