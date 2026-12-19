"""Real LLM: "move it to Friday" resolves "it" from the conversation memory."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import random  # noqa: E402
import uuid  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

from common_b import agent_chat, as_utc, find_appointment, print_trace, require_agent, trace  # noqa: E402

from evals.common import Eval, cancel_quietly  # noqa: E402


def next_week_wednesday_slot() -> datetime:
    """A Wednesday 8-14 days ahead, at a random quarter hour between 06:00 and 19:45 UTC,
    so "Friday" can only mean two days later."""
    today = datetime.now(timezone.utc).date()
    days = (2 - today.weekday()) % 7 + 7  # next week's Wednesday
    day = today + timedelta(days=days)
    minute = 15 * random.SystemRandom().randrange(6 * 4, 20 * 4)
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=minute)


def body(ev: Eval) -> None:
    require_agent()
    title = f"Eval follow-up {uuid.uuid4().hex[:6]}"
    start = next_week_wednesday_slot()
    friday = start + timedelta(days=2)
    ev.cleanup(lambda: [cancel_quietly(r["id"]) for r in find_appointment(title)])

    first = (f"Book '{title}' for Dave Member on Wednesday {start:%d %B %Y} "
             f"from {start:%H:%M} to {start + timedelta(minutes=30):%H:%M} UTC.")
    print(f"        user> {first}")
    r = agent_chat(first)
    if not ev.check("first turn answers 200", r.status_code == 200, r.text):
        return
    conv = r.json()["conversation_id"]
    print(f"        agent> {r.json()['answer']}")
    rows = find_appointment(title)
    if not ev.check("the appointment was booked", len(rows) == 1 and as_utc(rows[0]["start"]) == start, rows):
        return

    print("        user> move it to Friday")
    r = agent_chat("move it to Friday", conv)
    if not ev.check("follow-up answers 200", r.status_code == 200, r.text):
        return
    out = r.json()
    print(f"        agent> {out['answer']}")
    ev.check("same conversation", out["conversation_id"] == conv, out)

    rows = find_appointment(title)
    ev.check("still exactly one appointment (moved, not re-booked)", len(rows) == 1, rows)
    if rows:
        ev.check("moved to Friday at the same time", as_utc(rows[0]["start"]) == friday, rows[0])
        ev.check("duration kept (30 minutes)",
                 as_utc(rows[0]["end_"]) - as_utc(rows[0]["start"]) == timedelta(minutes=30), rows[0])
    steps = [s for s in trace(conv)["steps"] if s["run_id"] == out["run_id"]]
    print_trace(steps)
    ev.check("follow-up used reschedule_appointment",
             any(s["tool_name"] == "reschedule_appointment" and s["status"] == "ok" for s in steps), steps)


if __name__ == "__main__":
    Eval("Group B: multi-turn follow-up (real LLM)").run(body)
