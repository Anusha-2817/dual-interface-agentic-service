"""Agent memory and step log: conversations, messages and agent_steps.

Same rules as the scheduling functions: arguments are validated with pydantic,
SQL is parameterized, and every write records an audit_log row in its own
transaction (entity_type "conversation", entity_id the conversation id).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Mapping
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field

from .appointments import _check_actor, _parse, _transaction
from .errors import NotFoundError

__all__ = [
    "AppendMessageIn",
    "RecordStepIn",
    "StoredMessage",
    "TraceStep",
    "Trace",
    "create_conversation",
    "conversation_exists",
    "append_message",
    "load_messages",
    "record_step",
    "get_trace",
]

_STRICT = ConfigDict(extra="forbid")


class CreateConversationIn(BaseModel):
    model_config = _STRICT
    user_id: UUID | None = None
    title: str | None = Field(default=None, max_length=200)


class AppendMessageIn(BaseModel):
    model_config = _STRICT
    conversation_id: UUID
    role: Literal["user", "assistant", "tool"]
    content: str | None = Field(default=None, max_length=100_000)
    # OpenAI-style tool_calls as the model returned them (kept verbatim: some
    # providers need opaque fields such as thought signatures sent back).
    tool_calls: list[dict[str, Any]] | None = Field(default=None, max_length=32)
    tool_call_id: str | None = Field(default=None, max_length=200)


class RecordStepIn(BaseModel):
    model_config = _STRICT
    conversation_id: UUID
    run_id: UUID
    step_index: int = Field(ge=0, le=1000)
    reasoning_summary: str | None = Field(default=None, max_length=2000)
    tool_name: str | None = Field(default=None, max_length=200)
    arguments: Any = None
    result: Any = None
    latency_ms: int | None = Field(default=None, ge=0)
    status: Literal["ok", "error", "rejected"]
    error: str | None = Field(default=None, max_length=2000)


class _ConversationRef(BaseModel):
    model_config = _STRICT
    conversation_id: UUID
    limit: int = Field(default=50, ge=1, le=500)


class StoredMessage(BaseModel):
    id: int
    role: str
    content: str | None
    tool_calls: list[dict[str, Any]] | None
    tool_call_id: str | None
    created_at: datetime


class TraceStep(BaseModel):
    id: int
    run_id: UUID
    step_index: int
    reasoning_summary: str | None
    tool_name: str | None
    arguments: Any
    result: Any
    latency_ms: int | None
    status: str
    error: str | None
    created_at: datetime


class Trace(BaseModel):
    conversation_id: UUID
    steps: list[TraceStep]


_INSERT_CONVERSATION = """
INSERT INTO conversations (user_id, title) VALUES (%(user_id)s, %(title)s)
RETURNING id, user_id, title
"""
_EXISTS = "SELECT 1 FROM conversations WHERE id = %(id)s"
_INSERT_MESSAGE = """
INSERT INTO messages (conversation_id, role, content, tool_calls, tool_call_id)
VALUES (%(conversation_id)s, %(role)s, %(content)s, %(tool_calls)s, %(tool_call_id)s)
RETURNING id
"""
_TOUCH = "UPDATE conversations SET updated_at = now() WHERE id = %(id)s"
# The newest `limit` messages, returned oldest first.
_LOAD_MESSAGES = """
SELECT * FROM (
    SELECT id, role, content, tool_calls, tool_call_id, created_at
    FROM messages WHERE conversation_id = %(id)s
    ORDER BY id DESC LIMIT %(limit)s
) recent ORDER BY id
"""
_INSERT_STEP = """
INSERT INTO agent_steps (conversation_id, run_id, step_index, reasoning_summary,
                         tool_name, arguments, result, latency_ms, status, error)
VALUES (%(conversation_id)s, %(run_id)s, %(step_index)s, %(reasoning_summary)s,
        %(tool_name)s, %(arguments)s, %(result)s, %(latency_ms)s, %(status)s, %(error)s)
RETURNING id
"""
_TRACE = """
SELECT id, run_id, step_index, reasoning_summary, tool_name, arguments, result,
       latency_ms, status, error, created_at
FROM agent_steps WHERE conversation_id = %(id)s ORDER BY id
"""
_INSERT_AUDIT = """
INSERT INTO audit_log (actor, action, entity_type, entity_id, before, after)
VALUES (%(actor)s, %(action)s, 'conversation', %(entity_id)s, NULL, %(after)s)
"""


def _audit(conn: psycopg.Connection, actor: str, action: str, conversation_id: UUID, after: dict) -> None:
    conn.execute(
        _INSERT_AUDIT,
        {"actor": actor, "action": action, "entity_id": conversation_id, "after": Jsonb(after)},
    )


def _require(conn: psycopg.Connection, conversation_id: UUID) -> None:
    if conn.execute(_EXISTS, {"id": conversation_id}).fetchone() is None:
        raise NotFoundError("conversation not found", details={"conversation_id": str(conversation_id)})


def _json(value: Any) -> Jsonb | None:
    return None if value is None else Jsonb(value)


def create_conversation(
    payload: CreateConversationIn | Mapping[str, Any] | None = None,
    *,
    actor: str,
    pool: ConnectionPool | None = None,
) -> UUID:
    data = _parse(CreateConversationIn, payload or {})
    actor = _check_actor(actor)
    with _transaction(pool) as conn:
        row = conn.execute(_INSERT_CONVERSATION, data.model_dump()).fetchone()
        _audit(conn, actor, "conversation.create", row["id"],
               {"user_id": str(row["user_id"]) if row["user_id"] else None, "title": row["title"]})
        return row["id"]


def conversation_exists(conversation_id: UUID | str, *, pool: ConnectionPool | None = None) -> bool:
    data = _parse(_ConversationRef, {"conversation_id": conversation_id})
    with _transaction(pool) as conn:
        return conn.execute(_EXISTS, {"id": data.conversation_id}).fetchone() is not None


def append_message(
    payload: AppendMessageIn | Mapping[str, Any],
    *,
    actor: str,
    pool: ConnectionPool | None = None,
) -> int:
    data = _parse(AppendMessageIn, payload)
    actor = _check_actor(actor)
    with _transaction(pool) as conn:
        _require(conn, data.conversation_id)
        params = data.model_dump()
        params["tool_calls"] = _json(data.tool_calls)
        message_id = conn.execute(_INSERT_MESSAGE, params).fetchone()["id"]
        conn.execute(_TOUCH, {"id": data.conversation_id})
        _audit(conn, actor, "conversation.append_message", data.conversation_id,
               {"message_id": message_id, "role": data.role})
        return message_id


def load_messages(
    conversation_id: UUID | str,
    *,
    limit: int = 50,
    pool: ConnectionPool | None = None,
) -> list[StoredMessage]:
    data = _parse(_ConversationRef, {"conversation_id": conversation_id, "limit": limit})
    with _transaction(pool) as conn:
        _require(conn, data.conversation_id)
        rows = conn.execute(_LOAD_MESSAGES, {"id": data.conversation_id, "limit": data.limit}).fetchall()
        return [StoredMessage.model_validate(r) for r in rows]


def record_step(
    payload: RecordStepIn | Mapping[str, Any],
    *,
    actor: str,
    pool: ConnectionPool | None = None,
) -> int:
    data = _parse(RecordStepIn, payload)
    actor = _check_actor(actor)
    with _transaction(pool) as conn:
        params = data.model_dump()
        params["arguments"] = _json(data.arguments)
        params["result"] = _json(data.result)
        step_id = conn.execute(_INSERT_STEP, params).fetchone()["id"]
        _audit(conn, actor, "conversation.record_step", data.conversation_id,
               {"step_id": step_id, "run_id": str(data.run_id), "step_index": data.step_index,
                "tool_name": data.tool_name, "status": data.status})
        return step_id


def get_trace(conversation_id: UUID | str, *, pool: ConnectionPool | None = None) -> Trace:
    data = _parse(_ConversationRef, {"conversation_id": conversation_id})
    with _transaction(pool) as conn:
        _require(conn, data.conversation_id)
        rows = conn.execute(_TRACE, {"id": data.conversation_id}).fetchall()
        return Trace(conversation_id=data.conversation_id, steps=[TraceStep.model_validate(r) for r in rows])
