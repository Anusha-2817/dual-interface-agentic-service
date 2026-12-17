"""MCP tests: the SDK client talks Streamable HTTP to /mcp on the live app."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import anyio
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

UTC = timezone.utc
T0 = datetime(2027, 4, 5, 14, 0, tzinfo=UTC)

EXPECTED_TOOLS = {
    "book_appointment",
    "cancel_appointment",
    "reschedule_appointment",
    "add_member",
    "remove_member",
    "get_appointment",
    "list_appointments",
    "run_readonly_query",
}


def _run_with_client(url: str, api_key: str, fn):
    """Open an MCP client session to `url` with the API key and run `fn(client)`."""

    async def main():
        async with create_mcp_http_client(headers={"X-API-Key": api_key}) as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                return await fn(client)

    return anyio.run(main)


def _payload(result) -> dict:
    """The structured result, checked against the text content it mirrors."""
    assert result.structured_content is not None
    assert json.loads(result.content[0].text) == result.structured_content
    return result.structured_content


@pytest.fixture
def mcp_call(live_server, api_key):
    def _call(fn):
        return _run_with_client(f"{live_server}/mcp", api_key, fn)

    return _call


def test_list_tools(mcp_call):
    async def fn(client):
        return (await client.list_tools()).tools

    tools = {t.name: t for t in mcp_call(fn)}
    assert set(tools) == EXPECTED_TOOLS

    book = tools["book_appointment"].input_schema
    assert set(book["required"]) == {"organizer_id", "title", "start", "end"}
    assert book["additionalProperties"] is False
    assert book["properties"]["organizer_id"]["format"] == "uuid"
    assert tools["cancel_appointment"].annotations.destructive_hint is True
    assert tools["list_appointments"].annotations.read_only_hint is True


def test_book_then_cancel(mcp_call, make_user, audit_rows):
    alice, bob = make_user("alice"), make_user("bob")

    async def fn(client):
        booked = await client.call_tool(
            "book_appointment",
            {
                "organizer_id": str(alice),
                "title": "Design review",
                "start": T0.isoformat(),
                "end": (T0 + timedelta(minutes=45)).isoformat(),
                "member_ids": [str(bob)],
            },
        )
        appt_id = booked.structured_content["id"]
        cancelled = await client.call_tool("cancel_appointment", {"appointment_id": appt_id})
        fetched = await client.call_tool("get_appointment", {"appointment_id": appt_id})
        return booked, cancelled, fetched

    booked, cancelled, fetched = mcp_call(fn)

    assert booked.is_error is False
    appt = _payload(booked)
    assert appt["organizer_id"] == str(alice)
    assert appt["member_ids"] == [str(bob)]
    assert appt["status"] == "scheduled"
    assert datetime.fromisoformat(appt["start"]) == T0

    assert cancelled.is_error is False
    assert _payload(cancelled)["status"] == "cancelled"
    assert _payload(fetched)["status"] == "cancelled"

    rows = audit_rows(uuid.UUID(appt["id"]))
    assert [(r["action"], r["actor"]) for r in rows] == [
        ("appointment.book", "mcp"),
        ("appointment.cancel", "mcp"),
    ]


def test_invalid_arguments_are_structured_tool_errors(mcp_call, make_user, admin_conn):
    alice = make_user()

    async def fn(client):
        bad_time = await client.call_tool(
            "book_appointment",
            {"organizer_id": str(alice), "title": "x", "start": T0.isoformat(), "end": T0.isoformat()},
        )
        bad_type = await client.call_tool("cancel_appointment", {"appointment_id": "not-a-uuid"})
        extra = await client.call_tool("get_appointment", {"appointment_id": str(uuid.uuid4()), "sql": "1;DROP"})
        missing = await client.call_tool("cancel_appointment", {})
        return bad_time, bad_type, extra, missing

    for result in mcp_call(fn):
        assert result.is_error is True
        err = _payload(result)["error"]
        assert err["type"] == "ValidationError"
        assert err["code"] == "validation_error"
        assert "Traceback" not in result.content[0].text
    assert admin_conn.execute("SELECT count(*) AS n FROM appointments").fetchone()["n"] == 0


def test_service_errors_are_structured_tool_errors(mcp_call, make_user):
    alice = make_user()
    args = {
        "organizer_id": str(alice),
        "title": "1:1",
        "start": T0.isoformat(),
        "end": (T0 + timedelta(hours=1)).isoformat(),
    }

    async def fn(client):
        await client.call_tool("book_appointment", args)
        clash = await client.call_tool("book_appointment", args)
        missing = await client.call_tool("cancel_appointment", {"appointment_id": str(uuid.uuid4())})
        return clash, missing

    clash, missing = mcp_call(fn)
    assert clash.is_error and _payload(clash)["error"]["code"] == "double_booking"
    assert missing.is_error and _payload(missing)["error"]["code"] == "not_found"


def test_mcp_rejects_missing_and_wrong_key(live_server):
    import httpx

    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    with httpx.Client(base_url=live_server, timeout=10) as c:
        for headers, code in (({}, "missing_api_key"), ({"X-API-Key": "nope"}, "invalid_api_key")):
            r = c.post("/mcp", json=msg, headers=headers)
            assert r.status_code == 401
            assert r.json()["error"]["code"] == code

    with pytest.raises(Exception):
        _run_with_client(f"{live_server}/mcp", "wrong-key", lambda client: client.list_tools())
