"""Real LLM: a natural-language booking request creates the correct database row."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uuid  # noqa: E402
from datetime import timedelta  # noqa: E402

from common_b import agent_chat, as_utc, find_appointment, print_trace, require_agent, trace  # noqa: E402

from evals.common import ALICE, BOB, Eval, cancel_quietly, random_slot  # noqa: E402


def body(ev: Eval) -> None:
    require_agent()
    title = f"Eval NL {uuid.uuid4().hex[:6]}"
    start, end = random_slot(30)
    ev.cleanup(lambda: [cancel_quietly(r["id"]) for r in find_appointment(title)])
    message = (f"Book a meeting titled '{title}' organized by Alice Organizer with Bob Member, "
               f"on {start:%A %d %B %Y} from {start:%H:%M} to {end:%H:%M} UTC.")
    print(f"        user> {message}")
    r = agent_chat(message)
    if not ev.check("agent answers 200", r.status_code == 200, r.text):
        return
    out = r.json()
    print(f"        agent> {out['answer']}")
    ev.check("turn finished normally", out["status"] == "ok", out)

    rows = find_appointment(title)
    if not ev.check("exactly one appointment with that title", len(rows) == 1, rows):
        print_trace(trace(out["conversation_id"])["steps"])
        return
    row = rows[0]
    ev.check("organizer is Alice", row["organizer_id"] == ALICE, row)
    ev.check("Bob is a member", row["members"] == [BOB], row)
    ev.check("start is correct (UTC)", as_utc(row["start"]) == start, row)
    ev.check("end is correct (30 minutes later)", as_utc(row["end_"]) - as_utc(row["start"]) == timedelta(minutes=30), row)
    ev.check("status is scheduled", row["status"] == "scheduled", row)

    steps = trace(out["conversation_id"])["steps"]
    print_trace(steps)
    ev.check("trace shows a successful book_appointment",
             any(s["tool_name"] == "book_appointment" and s["status"] == "ok" for s in steps), steps)


if __name__ == "__main__":
    Eval("Group B: natural-language booking (real LLM)").run(body)
