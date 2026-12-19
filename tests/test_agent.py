"""Agent runtime tests: a scripted fake LLM drives the real loop, which calls the
real MCP server (live_server) and stores memory and steps in the test database.
No network LLM is used here; Group B evals cover the real model."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import anyio
import httpx
import pytest

from agent import llm, loop
from agent.llm import FakeLLM, LLMConfig, LLMError, ToolCall, fake_reply, parse_response
from agent.loop import open_tools, run_turn
from app.service import conversations as memory
from app.service.errors import NotFoundError, ValidationError

UTC = timezone.utc
START = "2027-06-07T09:00:00+00:00"
END = "2027-06-07T09:30:00+00:00"


_reply = fake_reply
ScriptedLLM = FakeLLM


@pytest.fixture
def turn(live_server, api_key):
    def _turn(fake, message, conversation_id=None, max_steps=None):
        async def main():
            async with open_tools(f"{live_server}/mcp", api_key) as tools:
                return await run_turn(
                    {"message": message, "conversation_id": conversation_id},
                    tools=tools, chat_fn=fake, max_steps=max_steps,
                    now=datetime(2027, 6, 1, 12, tzinfo=UTC),
                )
        return anyio.run(main)
    return _turn


def _book_call(organizer, call_id="c1"):
    return ToolCall(id=call_id, name="book_appointment",
                    arguments={"organizer_id": str(organizer), "title": "Sync", "start": START, "end": END})


def _appointment_id_from_tool_message(messages):
    tool_msgs = [m for m in messages if m["role"] == "tool"]
    return json.loads(tool_msgs[-1]["content"])["id"]


def test_booking_flows_to_a_db_row_with_a_trace(turn, make_user, admin_conn, client):
    alice = make_user("alice")
    fake = ScriptedLLM(_reply(calls=[_book_call(alice)]), _reply("Booked your sync."))
    result = turn(fake, "Book a sync for Alice on 7 June 2027 at 09:00 UTC for 30 minutes")

    assert result.status == "ok" and result.answer == "Booked your sync."
    rows = admin_conn.execute("SELECT * FROM appointments WHERE organizer_id = %s", (alice,)).fetchall()
    assert len(rows) == 1 and rows[0]["title"] == "Sync"

    # The second LLM call saw the tool result, tied to the call id.
    tool_msg = fake.seen[1][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "c1"
    assert json.loads(tool_msg["content"])["id"] == str(rows[0]["id"])
    # System prompt carries the reference time.
    assert "2027-06-01T12:00+00:00" in fake.seen[0][0]["content"]

    trace = client.get(f"/conversations/{result.conversation_id}/trace")
    assert trace.status_code == 200
    steps = trace.json()["steps"]
    assert [(s["step_index"], s["tool_name"], s["status"]) for s in steps] == [
        (0, None, "ok"), (1, "book_appointment", "ok"), (2, None, "ok"),
    ]
    assert steps[1]["arguments"]["organizer_id"] == str(alice)
    assert steps[1]["result"]["id"] == str(rows[0]["id"])
    assert steps[1]["latency_ms"] is not None
    assert steps[2]["result"] == {"answer": "Booked your sync."}
    assert all(s["run_id"] == str(result.run_id) for s in steps)

    # Memory writes are audited too.
    actions = [r["action"] for r in admin_conn.execute(
        "SELECT action FROM audit_log WHERE entity_type = 'conversation' ORDER BY id").fetchall()]
    assert actions[0] == "conversation.create"
    assert actions.count("conversation.append_message") == 4  # user, assistant+call, tool, answer
    assert actions.count("conversation.record_step") == 3


def test_multi_turn_follow_up_uses_stored_history(turn, make_user, admin_conn):
    alice = make_user("alice")
    first = turn(ScriptedLLM(_reply(calls=[_book_call(alice)]), _reply("Booked.")), "Book a sync")

    def move_it(messages):
        # History replayed from the database, thought signature included.
        assistant = next(m for m in messages if m.get("tool_calls"))
        assert assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig-c1"
        appt_id = _appointment_id_from_tool_message(messages)
        return _reply(calls=[ToolCall(id="c2", name="reschedule_appointment", arguments={
            "appointment_id": appt_id, "start": "2027-06-11T09:00:00+00:00", "end": "2027-06-11T09:30:00+00:00"})])

    fake = ScriptedLLM(move_it, _reply("Moved to Friday."))
    second = turn(fake, "move it to Friday", conversation_id=first.conversation_id)

    assert second.status == "ok" and second.conversation_id == first.conversation_id
    roles = [m["role"] for m in fake.seen[0]]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "user"]
    row = admin_conn.execute("SELECT lower(during) AS s FROM appointments WHERE organizer_id = %s", (alice,)).fetchone()
    assert row["s"] == datetime(2027, 6, 11, 9, tzinfo=UTC)


def test_tool_failure_is_fed_back_and_handled(turn, client):
    missing = str(uuid.uuid4())
    fake = ScriptedLLM(
        _reply(calls=[ToolCall(id="c1", name="get_appointment", arguments={"appointment_id": missing})]),
        _reply("I could not find that appointment."),
    )
    result = turn(fake, "show appointment " + missing)
    assert result.status == "ok"
    fed_back = json.loads(fake.seen[1][-1]["content"])
    assert fed_back["error"]["code"] == "not_found"
    steps = client.get(f"/conversations/{result.conversation_id}/trace").json()["steps"]
    assert steps[1]["status"] == "error" and steps[1]["error"] == "appointment not found"


def test_invalid_arguments_and_unknown_tool_are_rejected_not_fatal(turn, client):
    fake = ScriptedLLM(
        _reply(calls=[
            ToolCall(id="a", name="cancel_appointment", arguments=None, error="arguments are not valid JSON"),
            ToolCall(id="b", name="drop_database", arguments={}),
            ToolCall(id="c", name="cancel_appointment", arguments={"appointment_id": "not-a-uuid"}),
        ]),
        _reply("Sorry, that did not work."),
    )
    result = turn(fake, "cancel it")
    assert result.status == "ok"
    steps = client.get(f"/conversations/{result.conversation_id}/trace").json()["steps"]
    assert [(s["tool_name"], s["status"]) for s in steps[1:4]] == [
        ("cancel_appointment", "rejected"), ("drop_database", "rejected"), ("cancel_appointment", "error"),
    ]
    tool_results = [json.loads(m["content"]) for m in fake.seen[1] if m["role"] == "tool"]
    assert [r["error"]["code"] for r in tool_results] == ["malformed_arguments", "unknown_tool", "validation_error"]


def test_llm_failure_ends_the_turn_gracefully(turn, client):
    result = turn(ScriptedLLM(LLMError("HTTP 503", code="http_503")), "hello")
    assert result.status == "llm_error" and "language model" in result.answer
    steps = client.get(f"/conversations/{result.conversation_id}/trace").json()["steps"]
    assert len(steps) == 1 and steps[0]["status"] == "error" and "http_503" in steps[0]["error"]
    stored = memory.load_messages(result.conversation_id)
    assert [m.role for m in stored] == ["user", "assistant"]


def test_default_step_cap_is_six(monkeypatch):
    monkeypatch.delenv("AGENT_MAX_STEPS", raising=False)
    assert loop.max_steps_from_env() == 6


def test_step_cap_stops_a_runaway_loop(turn, client):
    looping = lambda _m: _reply(calls=[ToolCall(id=uuid.uuid4().hex, name="list_appointments", arguments={})])
    fake = FakeLLM(looping, repeat_last=True)
    result = turn(fake, "loop forever", max_steps=3)
    assert result.status == "step_cap"
    assert len(fake.seen) == 3
    steps = client.get(f"/conversations/{result.conversation_id}/trace").json()["steps"]
    assert steps[-1]["status"] == "rejected" and "step cap" in steps[-1]["error"]
    assert len(steps) == 3 * 2 + 1


def test_history_window_starts_at_a_user_message(turn, make_user):
    alice = make_user("alice")
    first = turn(ScriptedLLM(_reply(calls=[_book_call(alice)]), _reply("Booked.")), "Book")
    # Load only the last 2 stored messages (tool result + answer): the loop
    # must drop the orphaned tool message rather than send it.
    from agent import loop
    stored = memory.load_messages(first.conversation_id, limit=2)
    assert [m["role"] for m in loop._history_to_messages(stored)] == []


def test_unknown_conversation_and_bad_message():
    class NoTools:
        openai_tools, names = [], set()

    def run(payload):
        return anyio.run(lambda: run_turn(payload, tools=NoTools(), chat_fn=ScriptedLLM(), max_steps=1))

    with pytest.raises(NotFoundError):
        run({"message": "hi", "conversation_id": str(uuid.uuid4())})
    for bad in ({"message": ""}, {"message": "x" * 4001}, {"message": "hi", "extra": 1}):
        with pytest.raises(ValidationError):
            run(bad)


def test_trace_endpoint_errors(client, anon_client):
    assert client.get(f"/conversations/{uuid.uuid4()}/trace").status_code == 404
    assert client.get("/conversations/not-a-uuid/trace").status_code == 422
    assert anon_client.get(f"/conversations/{uuid.uuid4()}/trace").status_code == 401


def test_agent_http_service(live_server, api_key, make_user, admin_conn):
    from fastapi.testclient import TestClient

    from agent.server import create_app

    alice = make_user("alice")
    fake = ScriptedLLM(_reply(calls=[_book_call(alice)]), _reply("Done."))
    app = create_app(api_key=api_key, chat_fn=fake, mcp_url=f"{live_server}/mcp", mcp_api_key=api_key)
    with TestClient(app) as http:
        assert http.post("/agent/chat", json={"message": "hi"}).status_code == 401
        resp = http.post("/agent/chat", json={"message": "Book a sync"}, headers={"X-API-Key": api_key})
        assert resp.status_code == 200, resp.text
        assert resp.json()["answer"] == "Done." and resp.json()["status"] == "ok"
        bad = http.post("/agent/chat", json={"message": ""}, headers={"X-API-Key": api_key})
        assert bad.status_code == 422
        missing = http.post("/agent/chat", json={"message": "hi", "conversation_id": str(uuid.uuid4())},
                            headers={"X-API-Key": api_key})
        assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"
    assert admin_conn.execute("SELECT count(*) AS n FROM appointments").fetchone()["n"] == 1


# ---------------------------------------------------------------------------
# agent/llm.py: parsing and the HTTP wrapper (mock transport, no network)
# ---------------------------------------------------------------------------

CFG = LLMConfig(base_url="https://llm.test/v1", api_key="secret-key-xyz", model="m",
                reasoning_effort="low", timeout_s=5, max_retries=2)


def _body(message):
    return {"choices": [{"message": message}]}


def test_parse_response_variants():
    r = parse_response(_body({"role": "assistant", "content": None, "tool_calls": [
        {"id": "x", "function": {"name": "get_appointment", "arguments": '{"appointment_id": "1"}'}},
        {"id": "y", "function": {"name": "get_appointment", "arguments": "{oops"}},
        {"id": "z", "function": {"name": "get_appointment", "arguments": "[1]"}},
    ]}))
    assert r.tool_calls[0].arguments == {"appointment_id": "1"} and r.tool_calls[0].error is None
    assert r.tool_calls[1].arguments is None and "JSON" in r.tool_calls[1].error
    assert r.tool_calls[2].error == "arguments must be a JSON object"
    assert parse_response(_body({"content": "hi"})).content == "hi"
    for bad in ({}, {"choices": []}, _body("text"), _body({"content": 3}), _body({"content": "  "}),
                _body({"tool_calls": [{"function": {}}]})):
        with pytest.raises(LLMError):
            parse_response(bad)


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_chat_sends_model_tools_and_effort_and_retries_503(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer secret-key-xyz"
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {"message": "busy"}})
        return httpx.Response(200, json=_body({"content": "ok"}))

    with _client(handler) as c:
        r = llm.chat([{"role": "user", "content": "x"}], [{"type": "function"}], config=CFG, client=c)
    assert r.content == "ok" and len(calls) == 2
    assert calls[0]["model"] == "m" and calls[0]["reasoning_effort"] == "low" and calls[0]["tools"]


def test_retry_delay_honours_provider_hints():
    req = httpx.Request("POST", "https://llm.test")
    rate = [{"error": {"message": "quota", "details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "27s"}]}}]
    assert llm._retry_delay(httpx.Response(429, json=rate, request=req), 0) == 27.0
    assert llm._retry_delay(httpx.Response(429, headers={"retry-after": "5"}, request=req), 0) == 5.0
    assert llm._retry_delay(httpx.Response(429, request=req), 1) == 30.0
    assert llm._retry_delay(httpx.Response(503, request=req), 2) == 4.0
    assert llm._retry_delay(httpx.Response(429, headers={"retry-after": "999"}, request=req), 0) == 60.0


def test_daily_quota_429_is_not_retried(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: pytest.fail("must not wait"))
    body = [{"error": {"message": "per day limit", "details": [{"@type": "x.QuotaFailure", "violations": [
        {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}}]
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, json=body)

    with _client(handler) as c:
        with pytest.raises(LLMError) as exc:
            llm.chat([], [], config=CFG, client=c)
    assert exc.value.code == "quota_exhausted" and len(calls) == 1


def test_chat_errors_never_leak_the_key(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    with _client(lambda r: httpx.Response(400, json=[{"error": {"message": "bad model"}}])) as c:
        with pytest.raises(LLMError) as exc:
            llm.chat([], [], config=CFG, client=c)
    assert exc.value.code == "http_400" and "bad model" in exc.value.message
    assert "secret-key-xyz" not in str(exc.value)

    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    with _client(slow) as c:
        with pytest.raises(LLMError) as exc:
            llm.chat([], [], config=CFG, client=c)
    assert exc.value.code == "timeout"

    with _client(lambda r: httpx.Response(503)) as c:
        with pytest.raises(LLMError) as exc:
            llm.chat([], [], config=CFG, client=c)
    assert exc.value.code == "http_503"


def test_config_from_env(monkeypatch):
    for var in ("LLM_PROVIDER", "LLM_BASE_URL", "LLM_MODEL", "LLM_REASONING_EFFORT", "LLM_TIMEOUT_S", "LLM_MAX_RETRIES"):
        monkeypatch.delenv(var, raising=False)
    cfg = LLMConfig.from_env()
    assert cfg.model == llm.DEFAULT_GEMINI_MODEL and "generativelanguage" in cfg.base_url
    assert cfg.timeout_s == llm.DEFAULT_TIMEOUT_S
    assert cfg.reasoning_effort == llm.DEFAULT_GEMINI_REASONING_EFFORT
    monkeypatch.setenv("LLM_MODEL", "gemini-3.8-flash")  # rejects "minimal": not sent
    assert LLMConfig.from_env().reasoning_effort is None
    monkeypatch.setenv("LLM_REASONING_EFFORT", "low")
    assert LLMConfig.from_env().reasoning_effort == "low"
    monkeypatch.setenv("LLM_REASONING_EFFORT", "default")
    monkeypatch.delenv("LLM_MODEL")
    assert LLMConfig.from_env().reasoning_effort is None
    monkeypatch.delenv("LLM_REASONING_EFFORT")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1/")
    monkeypatch.setenv("LLM_MODEL", "qwen2.5")
    cfg = LLMConfig.from_env()
    assert cfg.base_url == "http://localhost:11434/v1" and cfg.model == "qwen2.5"
