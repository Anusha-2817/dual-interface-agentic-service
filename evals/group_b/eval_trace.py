"""FakeLLM: the trace of a run is complete (every step, in order, nothing missing)
and readable (plain JSON fields a person can follow)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uuid  # noqa: E402
from datetime import timedelta  # noqa: E402

from common_b import find_appointment, print_trace, run_fake_turn, trace  # noqa: E402

from agent.llm import FakeLLM, ToolCall, fake_reply  # noqa: E402
from evals.common import ALICE, Eval, cancel_quietly, random_slot, require_server  # noqa: E402

FIELDS = {"id", "run_id", "step_index", "reasoning_summary", "tool_name", "arguments", "result",
          "latency_ms", "status", "error", "created_at"}


def body(ev: Eval) -> None:
    require_server()
    title = f"Eval trace {uuid.uuid4().hex[:6]}"
    start, end = random_slot(30)
    ev.cleanup(lambda: [cancel_quietly(r["id"]) for r in find_appointment(title)])
    book_args = {"organizer_id": ALICE, "title": title, "start": start.isoformat(), "end": end.isoformat()}
    fake = FakeLLM(
        fake_reply("Checking Alice's calendar first.", calls=[ToolCall(id="l1", name="list_appointments", arguments={
            "user_id": ALICE, "window_start": start.isoformat(), "window_end": (end + timedelta(hours=1)).isoformat()})]),
        fake_reply(calls=[ToolCall(id="b1", name="book_appointment", arguments=book_args)]),
        fake_reply("Booked."),
    )
    result = run_fake_turn(fake, "book it")
    ev.check("turn ok", result.status == "ok", result.__dict__)

    data = trace(str(result.conversation_id))
    steps = data["steps"]
    print_trace(steps)
    ev.check("trace is for the right conversation", data["conversation_id"] == str(result.conversation_id))
    ev.check("5 steps: llm, list, llm, book, final answer", [s["tool_name"] for s in steps] ==
             [None, "list_appointments", None, "book_appointment", None], [s["tool_name"] for s in steps])
    ev.check("step indexes are 0..n-1 in order, one run id",
             [s["step_index"] for s in steps] == list(range(len(steps)))
             and {s["run_id"] for s in steps} == {str(result.run_id)})
    ev.check("every step has every field", all(set(s) == FIELDS for s in steps), steps[0])
    ev.check("every step has a status, latency and a reasoning summary",
             all(s["status"] == "ok" and s["latency_ms"] is not None and s["reasoning_summary"] for s in steps))
    ev.check("LLM step keeps the model's own reasoning text",
             steps[0]["reasoning_summary"] == "Checking Alice's calendar first.", steps[0])
    ev.check("tool steps carry arguments and results as JSON",
             steps[3]["arguments"] == book_args and steps[3]["result"]["title"] == title, steps[3])
    ev.check("final step holds the answer", steps[-1]["result"] == {"answer": "Booked."}, steps[-1])
    ev.check("the booking really happened", len(find_appointment(title)) == 1)


if __name__ == "__main__":
    Eval("Group B: trace is complete and readable (FakeLLM)").run(body)
