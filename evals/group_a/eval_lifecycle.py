"""Book, reschedule, add/remove member and cancel succeed on both REST and MCP."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from datetime import timedelta  # noqa: E402

from evals.common import ALICE, BOB, CAROL, Eval, booking, cancel_quietly, mcp_call, random_slot, require_server, rest  # noqa: E402


def via_rest(ev: Eval) -> None:
    start, end = random_slot()
    with rest() as c:
        r = c.post("/appointments", json=booking(ALICE, start, end, title="REST lifecycle", members=[BOB]))
        if not ev.check("REST book returns 201", r.status_code == 201, r.text):
            return
        appt = r.json()
        aid = appt["id"]
        ev.cleanup(lambda: cancel_quietly(aid))
        ev.check("REST book stores organizer and member", appt["organizer_id"] == ALICE and appt["member_ids"] == [BOB], appt)

        new_start = start + timedelta(hours=2)
        r = c.post(f"/appointments/{aid}/reschedule",
                   json={"start": new_start.isoformat(), "end": (new_start + timedelta(minutes=45)).isoformat()})
        ev.check("REST reschedule moves the slot",
                 r.status_code == 200 and r.json()["start"].startswith(new_start.strftime("%Y-%m-%dT%H:%M")), r.text)

        r = c.post(f"/appointments/{aid}/members", json={"user_id": CAROL})
        ev.check("REST add member", r.status_code == 200 and sorted(r.json()["member_ids"]) == sorted([BOB, CAROL]), r.text)

        r = c.delete(f"/appointments/{aid}/members/{BOB}")
        ev.check("REST remove member", r.status_code == 200 and r.json()["member_ids"] == [CAROL], r.text)

        r = c.post(f"/appointments/{aid}/cancel")
        ev.check("REST cancel", r.status_code == 200 and r.json()["status"] == "cancelled", r.text)

        r = c.get(f"/appointments/{aid}")
        ev.check("REST get reflects every change",
                 r.status_code == 200 and r.json()["status"] == "cancelled" and r.json()["member_ids"] == [CAROL], r.text)


def via_mcp(ev: Eval) -> None:
    start, end = random_slot()
    res = mcp_call("book_appointment", booking(ALICE, start, end, title="MCP lifecycle", members=[BOB]))
    if not ev.check("MCP book_appointment succeeds", not res.is_error, res.structured_content):
        return
    aid = res.structured_content["id"]
    ev.cleanup(lambda: cancel_quietly(aid))

    new_start = start + timedelta(hours=3)
    res = mcp_call("reschedule_appointment", {
        "appointment_id": aid,
        "start": new_start.isoformat(),
        "end": (new_start + timedelta(minutes=30)).isoformat(),
    })
    ev.check("MCP reschedule_appointment", not res.is_error and res.structured_content["start"].startswith(
        new_start.strftime("%Y-%m-%dT%H:%M")), res.structured_content)

    res = mcp_call("add_member", {"appointment_id": aid, "user_id": CAROL})
    ev.check("MCP add_member", not res.is_error and CAROL in res.structured_content["member_ids"], res.structured_content)

    res = mcp_call("remove_member", {"appointment_id": aid, "user_id": BOB})
    ev.check("MCP remove_member", not res.is_error and res.structured_content["member_ids"] == [CAROL], res.structured_content)

    res = mcp_call("cancel_appointment", {"appointment_id": aid})
    ev.check("MCP cancel_appointment", not res.is_error and res.structured_content["status"] == "cancelled", res.structured_content)

    res = mcp_call("get_appointment", {"appointment_id": aid})
    ev.check("MCP get_appointment reflects every change",
             not res.is_error and res.structured_content["status"] == "cancelled", res.structured_content)

    res = mcp_call("list_appointments", {"user_id": CAROL, "window_start": start.isoformat(),
                                         "window_end": (start + timedelta(days=1)).isoformat()})
    ids = [a["id"] for a in (res.structured_content or {}).get("appointments", [])]
    ev.check("MCP list_appointments finds it by member", not res.is_error and aid in ids, res.structured_content)


def main(ev: Eval) -> None:
    require_server()
    via_rest(ev)
    via_mcp(ev)


if __name__ == "__main__":
    Eval("lifecycle on REST and MCP").run(main)
