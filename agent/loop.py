"""The agent loop and its MCP client.

MCP client: open_tools() connects to our /mcp endpoint over Streamable HTTP
with the API key and exposes the tool list (OpenAI format) and call().
  MCP_URL        e.g. http://app:8000/mcp (default http://127.0.0.1:8000/mcp)
  MCP_API_KEY    sent as X-API-Key (falls back to API_KEY)

run_turn(): take the user message, load the conversation's history from the
database, call the LLM with the MCP tool list, execute each tool it picks over
MCP, feed the results back, and repeat until the model answers in text.

Every LLM call and every tool call is recorded in agent_steps (reasoning
summary, tool, arguments, result, latency, status); the messages are stored
so the next turn sees them. Failures never escape as exceptions: a tool error
goes back to the model as a structured result, and an LLM failure or the step
cap ends the turn with a plain-language answer and a recorded step.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import anyio
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from pydantic import BaseModel, ConfigDict, Field

from app.service import conversations as memory
from app.service.errors import ValidationError

from .llm import LLMError, LLMResponse, chat

ACTOR = "agent"
DEFAULT_MAX_STEPS = 6
HISTORY_LIMIT = 40
MAX_TOOL_CALLS_PER_REPLY = 8
_SUMMARY_LEN = 500

ChatFn = Callable[[list[dict[str, Any]], list[dict[str, Any]]], LLMResponse]

SYSTEM_PROMPT = """\
You are a scheduling assistant. You book, cancel and reschedule appointments and \
add or remove members, using only the tools provided.

Rules:
- The current time is {now} (UTC). Resolve relative dates ("tomorrow", "Friday") from it.
- Tool times are ISO 8601 with a UTC offset, e.g. 2027-01-05T14:00:00+00:00. If the user \
gives a local time without a zone, use the organizer's timezone from the users table.
- Ids are UUIDs. Never invent one: look users up by name or email with run_readonly_query \
(table users: id, email, display_name, timezone) and appointments with list_appointments \
or get_appointment.
- When the user refers to an earlier appointment ("move it"), use the id from this conversation.
- If a tool returns an error, explain it plainly and suggest a fix; do not retry the same \
call unchanged.
- Keep answers short and state the final times in the organizer's timezone and UTC.
"""


# ---------------------------------------------------------------------------
# MCP client
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolResult:
    ok: bool
    payload: dict[str, Any]


class MCPTools:
    """An open MCP session: the tool list in OpenAI format, and call()."""

    def __init__(self, client: Client, tools: list[Any]) -> None:
        self._client = client
        self.names = {t.name for t in tools}
        self.destructive = {t.name for t in tools if t.annotations and t.annotations.destructive_hint}
        self.openai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description or "",
                    "parameters": t.input_schema,
                },
            }
            for t in tools
        ]

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        result = await self._client.call_tool(name, arguments)
        payload = result.structured_content
        if payload is None:
            text = "".join(getattr(c, "text", "") for c in result.content)
            try:
                payload = json.loads(text) if text else {}
            except ValueError:
                payload = {"text": text}
            if not isinstance(payload, dict):
                payload = {"result": payload}
        return ToolResult(ok=not result.is_error, payload=payload)


def mcp_settings() -> tuple[str, str]:
    url = os.environ.get("MCP_URL", "http://127.0.0.1:8000/mcp").strip()
    key = (os.environ.get("MCP_API_KEY") or os.environ.get("API_KEY") or "").strip()
    return url, key


@asynccontextmanager
async def open_tools(url: str | None = None, api_key: str | None = None) -> AsyncIterator[MCPTools]:
    default_url, default_key = mcp_settings()
    url, api_key = url or default_url, api_key if api_key is not None else default_key
    async with create_mcp_http_client(headers={"X-API-Key": api_key}) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            tools = (await client.list_tools()).tools
            yield MCPTools(client, tools)


# ---------------------------------------------------------------------------
# Loop
# ---------------------------------------------------------------------------

class TurnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: UUID | None = None


@dataclass
class TurnResult:
    conversation_id: UUID
    run_id: UUID
    answer: str
    status: str  # ok | llm_error | step_cap
    steps: int


def max_steps_from_env() -> int:
    value = int(os.environ.get("AGENT_MAX_STEPS", "") or DEFAULT_MAX_STEPS)
    if not 1 <= value <= 50:
        raise ValueError("AGENT_MAX_STEPS must be between 1 and 50")
    return value


def _history_to_messages(stored: list[memory.StoredMessage]) -> list[dict[str, Any]]:
    # A history window may start mid-exchange (e.g. with a tool result whose
    # tool call was cut off). Providers reject that, so start at a user message.
    while stored and stored[0].role != "user":
        stored = stored[1:]
    out: list[dict[str, Any]] = []
    for m in stored:
        if m.role == "tool":
            out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content or ""})
        elif m.role == "assistant":
            msg: dict[str, Any] = {"role": "assistant", "content": m.content}
            if m.tool_calls:
                msg["tool_calls"] = m.tool_calls
            out.append(msg)
        else:
            out.append({"role": m.role, "content": m.content or ""})
    return out


def _error_payload(type_: str, code: str, message: str) -> dict[str, Any]:
    return {"error": {"type": type_, "code": code, "message": message, "details": None}}


class _Turn:
    def __init__(self, conversation_id: UUID, run_id: UUID) -> None:
        self.conversation_id = conversation_id
        self.run_id = run_id
        self.step_index = 0

    async def step(self, **fields: Any) -> None:
        payload = {"conversation_id": self.conversation_id, "run_id": self.run_id,
                   "step_index": self.step_index, **fields}
        self.step_index += 1
        await anyio.to_thread.run_sync(lambda: memory.record_step(payload, actor=ACTOR))

    async def save(self, **fields: Any) -> None:
        payload = {"conversation_id": self.conversation_id, **fields}
        await anyio.to_thread.run_sync(lambda: memory.append_message(payload, actor=ACTOR))


async def run_turn(
    payload: TurnIn | dict[str, Any],
    *,
    tools: MCPTools,
    chat_fn: ChatFn = chat,
    max_steps: int | None = None,
    now: datetime | None = None,
) -> TurnResult:
    """Run one user turn to a final answer. Raises only ServiceError for bad input
    (invalid message, unknown conversation_id)."""
    try:
        data = payload if isinstance(payload, TurnIn) else TurnIn.model_validate(payload)
    except Exception as exc:  # pydantic.ValidationError
        raise ValidationError("invalid agent request", details=str(exc)) from None
    max_steps = max_steps or max_steps_from_env()

    if data.conversation_id is None:
        conversation_id = await anyio.to_thread.run_sync(
            lambda: memory.create_conversation({"title": data.message[:200]}, actor=ACTOR)
        )
        history: list[memory.StoredMessage] = []
    else:
        conversation_id = data.conversation_id
        history = await anyio.to_thread.run_sync(
            lambda: memory.load_messages(conversation_id, limit=HISTORY_LIMIT)
        )

    turn = _Turn(conversation_id, uuid.uuid4())
    await turn.save(role="user", content=data.message)
    now = now or datetime.now(timezone.utc)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT.format(now=now.isoformat(timespec="minutes"))},
        *_history_to_messages(history),
        {"role": "user", "content": data.message},
    ]

    for _ in range(max_steps):
        started = time.perf_counter()
        try:
            reply = await anyio.to_thread.run_sync(lambda: chat_fn(messages, tools.openai_tools))
        except LLMError as exc:
            return await _finish_on_llm_error(turn, exc, started)

        if len(reply.tool_calls) > MAX_TOOL_CALLS_PER_REPLY:
            exc = LLMError(f"the model asked for {len(reply.tool_calls)} tool calls at once "
                           f"(limit {MAX_TOOL_CALLS_PER_REPLY})", code="too_many_tool_calls")
            return await _finish_on_llm_error(turn, exc, started)

        if not reply.tool_calls:
            answer = (reply.content or "").strip()
            await turn.step(
                reasoning_summary="final answer",
                result={"answer": answer},
                latency_ms=reply.latency_ms,
                status="ok",
            )
            await turn.save(role="assistant", content=answer)
            return TurnResult(conversation_id, turn.run_id, answer, "ok", turn.step_index)

        names = [c.name for c in reply.tool_calls]
        await turn.step(
            reasoning_summary=(reply.content or "").strip()[:_SUMMARY_LEN] or f"calls {', '.join(names)}",
            result={"tool_calls": names},
            latency_ms=reply.latency_ms,
            status="ok",
        )
        await turn.save(role="assistant", content=reply.content, tool_calls=reply.message["tool_calls"])
        messages.append(reply.message)

        for call in reply.tool_calls:
            result, status, error = await _execute(tools, call.name, call.arguments, call.error)
            await turn.step(
                reasoning_summary=f"tool {call.name}",
                tool_name=call.name[:200],
                arguments=call.arguments,
                result=result["payload"],
                latency_ms=result["latency_ms"],
                status=status,
                error=error,
            )
            content = json.dumps(result["payload"], default=str)
            await turn.save(role="tool", content=content, tool_call_id=call.id[:200])
            messages.append({"role": "tool", "tool_call_id": call.id, "content": content})

    answer = (f"I stopped after {max_steps} steps without finishing. "
              "Please rephrase or split the request.")
    await turn.step(reasoning_summary="step cap reached", status="rejected",
                    error=f"step cap of {max_steps} LLM calls reached")
    await turn.save(role="assistant", content=answer)
    return TurnResult(conversation_id, turn.run_id, answer, "step_cap", turn.step_index)


async def _execute(
    tools: MCPTools, name: str, arguments: dict[str, Any] | None, parse_error: str | None
) -> tuple[dict[str, Any], str, str | None]:
    """Run one tool call. Returns ({payload, latency_ms}, status, error)."""
    if parse_error is not None:
        payload = _error_payload("InvalidToolCall", "malformed_arguments", parse_error)
        return {"payload": payload, "latency_ms": 0}, "rejected", parse_error
    if name not in tools.names:
        msg = f"unknown tool {name!r}"
        return {"payload": _error_payload("InvalidToolCall", "unknown_tool", msg), "latency_ms": 0}, "rejected", msg
    started = time.perf_counter()
    try:
        res = await tools.call(name, arguments or {})
    except Exception as exc:  # transport failure: report it to the model, keep going
        payload = _error_payload("ToolUnavailable", "tool_unavailable",
                                 f"the tool could not be reached ({type(exc).__name__})")
        res_ok, res_payload = False, payload
    else:
        res_ok, res_payload = res.ok, res.payload
    latency_ms = int((time.perf_counter() - started) * 1000)
    error = None
    if not res_ok:
        err = res_payload.get("error") if isinstance(res_payload, dict) else None
        error = (err.get("message") if isinstance(err, dict) else None) or "tool error"
    return {"payload": res_payload, "latency_ms": latency_ms}, ("ok" if res_ok else "error"), error


async def _finish_on_llm_error(turn: _Turn, exc: LLMError, started: float) -> TurnResult:
    await turn.step(
        reasoning_summary="LLM call failed",
        latency_ms=int((time.perf_counter() - started) * 1000),
        status="error",
        error=f"{exc.code}: {exc.message}"[:2000],
    )
    answer = "Sorry, I could not get a usable answer from the language model. Please try again."
    await turn.save(role="assistant", content=answer)
    return TurnResult(turn.conversation_id, turn.run_id, answer, "llm_error", turn.step_index)


__all__ = ["MCPTools", "ToolResult", "open_tools", "TurnIn", "TurnResult", "run_turn", "SYSTEM_PROMPT"]
