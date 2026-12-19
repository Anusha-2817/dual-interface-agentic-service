"""FakeLLM: tool failures and LLM failures are handled calmly, never crash the loop."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import json  # noqa: E402
import uuid  # noqa: E402

from common_b import print_trace, run_fake_turn, trace  # noqa: E402

from agent.llm import FakeLLM, LLMError, ToolCall, fake_reply  # noqa: E402
from evals.common import Eval, require_server  # noqa: E402


def body(ev: Eval) -> None:
    require_server()
    missing = str(uuid.uuid4())
    fake = FakeLLM(
        fake_reply(calls=[
            ToolCall(id="t1", name="cancel_appointment", arguments={"appointment_id": missing}),
            ToolCall(id="t2", name="reschedule_appointment", arguments={"appointment_id": "nope"}),
            ToolCall(id="t3", name="delete_everything", arguments={}),
            ToolCall(id="t4", name="get_appointment", arguments=None, error="arguments are not valid JSON"),
        ]),
        fake_reply("I couldn't find that appointment, so nothing was cancelled."),
    )
    result = run_fake_turn(fake, f"cancel appointment {missing}")
    ev.check("turn ends normally with an answer", result.status == "ok" and "nothing was cancelled" in result.answer,
             result.__dict__)

    fed_back = [json.loads(m["content"]) for m in fake.seen[1] if m["role"] == "tool"]
    codes = [r.get("error", {}).get("code") for r in fed_back]
    ev.check("every failure is reported back to the LLM as a structured error",
             codes == ["not_found", "validation_error", "unknown_tool", "malformed_arguments"], codes)

    steps = trace(str(result.conversation_id))["steps"]
    print_trace(steps)
    statuses = [(s["tool_name"], s["status"]) for s in steps if s["tool_name"]]
    ev.check("trace records error / rejected statuses", statuses == [
        ("cancel_appointment", "error"), ("reschedule_appointment", "error"),
        ("delete_everything", "rejected"), ("get_appointment", "rejected")], statuses)

    # The LLM itself failing (provider error, malformed output) ends the turn gracefully.
    for exc in (LLMError("HTTP 503: busy", code="http_503"),
                LLMError("response has no choices[0].message", code="malformed_response")):
        r = run_fake_turn(FakeLLM(exc), "hello")
        steps = trace(str(r.conversation_id))["steps"]
        ev.check(f"LLM failure ({exc.code}) ends gracefully with a recorded error step",
                 r.status == "llm_error" and r.answer and len(steps) == 1
                 and steps[0]["status"] == "error" and exc.code in steps[0]["error"], [r.__dict__, steps])


if __name__ == "__main__":
    Eval("Group B: tool failure handled gracefully (FakeLLM)").run(body)
