"""Helpers for the Group B (agent) evals.

Two kinds of eval:
  * real LLM: send messages to the agent service (POST /agent/chat at
    EVAL_AGENT_URL, default http://127.0.0.1:8001) and check the database
    through the REST API;
  * FakeLLM (deterministic): run the agent loop in this process with a
    scripted LLM against the server's real /mcp endpoint. The loop stores
    memory and steps with the service layer, so DATABASE_URL (from .env) must
    point at the same database as the server; the trace is then read back
    through the server's GET /conversations/{id}/trace.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import anyio  # noqa: E402
import httpx  # noqa: E402

from evals.common import API_KEY, MCP_URL, require_server, rest  # noqa: E402

AGENT_URL = os.environ.get("EVAL_AGENT_URL", "http://127.0.0.1:8001").rstrip("/")


def require_agent() -> None:
    require_server()
    try:
        r = httpx.get(f"{AGENT_URL}/health", timeout=5)
    except httpx.HTTPError as exc:
        print(f"FAIL: cannot reach the agent at {AGENT_URL}/health ({exc}). Start it first.")
        sys.exit(2)
    if r.status_code != 200:
        print(f"FAIL: {AGENT_URL}/health returned {r.status_code}")
        sys.exit(2)


def agent_chat(message: str, conversation_id: str | None = None) -> httpx.Response:
    body: dict[str, Any] = {"message": message}
    if conversation_id:
        body["conversation_id"] = conversation_id
    with httpx.Client(headers={"X-API-Key": API_KEY}, timeout=httpx.Timeout(900, connect=10)) as c:
        return c.post(f"{AGENT_URL}/agent/chat", json=body)


def trace(conversation_id: str) -> dict:
    with rest() as c:
        r = c.get(f"/conversations/{conversation_id}/trace")
    r.raise_for_status()
    return r.json()


def run_fake_turn(fake, message: str, *, conversation_id: str | None = None, max_steps: int | None = None):
    """One agent turn in-process with a FakeLLM, against the server's /mcp."""
    if not os.environ.get("DATABASE_URL"):
        print("FAIL: DATABASE_URL is not set (the FakeLLM evals store memory directly)")
        sys.exit(2)
    from agent.loop import open_tools, run_turn
    from app.db.pool import close_pools

    async def main():
        async with open_tools(MCP_URL, API_KEY) as tools:
            return await run_turn({"message": message, "conversation_id": conversation_id},
                                  tools=tools, chat_fn=fake, max_steps=max_steps)

    try:
        return anyio.run(main)
    finally:
        close_pools()


def find_appointment(title: str) -> list[dict]:
    with rest() as c:
        r = c.post("/query", json={
            "sql": "SELECT a.id, a.organizer_id, a.status, lower(a.during) AS start, upper(a.during) AS end_, "
                   "COALESCE(array_agg(m.user_id::text) FILTER (WHERE m.user_id IS NOT NULL), '{}') AS members "
                   "FROM appointments a LEFT JOIN appointment_members m ON m.appointment_id = a.id "
                   "WHERE a.title = $1 GROUP BY a.id ORDER BY a.created_at",
            "params": [title]})
    r.raise_for_status()
    return r.json()["rows"]


def as_utc(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def print_trace(steps: list[dict]) -> None:
    for s in steps:
        tool = s["tool_name"] or "(llm)"
        detail = s["error"] or s["reasoning_summary"] or ""
        print(f"        #{s['step_index']:<2} {s['status']:<8} {tool:<24} {s['latency_ms'] or 0:>6} ms  {detail[:70]}")
