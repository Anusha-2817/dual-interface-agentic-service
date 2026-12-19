"""FakeLLM: the step cap stops a model that keeps calling tools forever."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uuid  # noqa: E402

from common_b import print_trace, run_fake_turn, trace  # noqa: E402

from agent.llm import FakeLLM, ToolCall, fake_reply  # noqa: E402
from agent.loop import DEFAULT_MAX_STEPS  # noqa: E402
from evals.common import Eval, require_server  # noqa: E402


def body(ev: Eval) -> None:
    require_server()
    runaway = FakeLLM(
        lambda _m: fake_reply(calls=[ToolCall(id=uuid.uuid4().hex[:12], name="list_appointments",
                                              arguments={"status": "scheduled"})]),
        repeat_last=True,
    )
    result = run_fake_turn(runaway, "keep looking", max_steps=DEFAULT_MAX_STEPS)
    ev.check("turn stops with status step_cap", result.status == "step_cap", result.__dict__)
    ev.check(f"the LLM was called exactly {DEFAULT_MAX_STEPS} times", len(runaway.seen) == DEFAULT_MAX_STEPS,
             len(runaway.seen))
    ev.check("the user gets an explanation", "stopped after" in result.answer, result.answer)

    steps = trace(str(result.conversation_id))["steps"]
    print_trace(steps[-3:])
    ev.check("trace ends with a rejected 'step cap' step",
             steps[-1]["status"] == "rejected" and "step cap" in (steps[-1]["error"] or ""), steps[-1])
    ev.check("every capped iteration is in the trace (LLM step + tool step each, + cap step)",
             len(steps) == 2 * DEFAULT_MAX_STEPS + 1, len(steps))


if __name__ == "__main__":
    Eval("Group B: step cap stops a runaway loop (FakeLLM)").run(body)
