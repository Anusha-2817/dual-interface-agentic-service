"""MCP server (mcp SDK 2.x `MCPServer`, formerly FastMCP) over Streamable HTTP.

One tool per service function. Each tool advertises the service's own pydantic
input model as its JSON schema, and the raw arguments go straight to the
service, which validates them with that same model. So the schema an agent
sees and the validation it gets cannot drift, and every failure (bad
arguments included) comes back as a structured tool error:

    CallToolResult(is_error=True, structured_content={"error": {type, code, message, details}})

never as a stack trace.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from typing import Any

import pydantic
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.tools.base import Tool
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase, FuncMetadata
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from starlette.routing import BaseRoute

from app import service
from app.service.errors import ServiceError
from app.service.models import (
    Appointment,
    BookAppointmentIn,
    CancelAppointmentIn,
    GetAppointmentIn,
    ListAppointmentsIn,
    MemberChangeIn,
    ReadOnlyQueryIn,
    RescheduleAppointmentIn,
)

logger = logging.getLogger(__name__)

MCP_ACTOR = "mcp"
MCP_PATH = "/mcp"


# ---------------------------------------------------------------------------
# Tool plumbing
# ---------------------------------------------------------------------------

class _NoArgs(ArgModelBase):
    pass


class _ServiceValidatedArgs(FuncMetadata):
    """Hands the raw arguments to the tool; the service layer validates them."""

    def validate_arguments(self, arguments_to_validate: dict[str, Any]) -> dict[str, Any]:
        return {"arguments": dict(arguments_to_validate)}


def _json_result(payload: dict[str, Any], *, is_error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))],
        structured_content=payload,
        is_error=is_error,
    )


def _appointment(appt: Appointment) -> dict[str, Any]:
    return appt.model_dump(mode="json")


def _make_tool(
    *,
    name: str,
    description: str,
    input_model: type[pydantic.BaseModel],
    call: Callable[[dict[str, Any]], dict[str, Any]],
    annotations: ToolAnnotations,
) -> Tool:
    def run(arguments: dict[str, Any]) -> CallToolResult:
        try:
            return _json_result(call(arguments))
        except ServiceError as exc:
            return _json_result(exc.to_dict(), is_error=True)
        except Exception:
            logger.exception("tool %s failed unexpectedly", name)
            return _json_result(
                {
                    "error": {
                        "type": "InternalError",
                        "code": "internal_error",
                        "message": "an unexpected error occurred",
                        "details": None,
                    }
                },
                is_error=True,
            )

    run.__name__ = name
    return Tool(
        fn=run,
        name=name,
        description=description,
        parameters=input_model.model_json_schema(mode="validation"),
        fn_metadata=_ServiceValidatedArgs(arg_model=_NoArgs),
        is_async=False,  # the SDK runs it on a worker thread
        annotations=annotations,
    )


# ---------------------------------------------------------------------------
# Tools: each is one service call
# ---------------------------------------------------------------------------

def _tools() -> list[Tool]:
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
    destructive = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
    read = ToolAnnotations(read_only_hint=True, open_world_hint=False)
    return [
        _make_tool(
            name="book_appointment",
            description=(
                "Book an appointment for an organizer, optionally with members. Times are ISO 8601 "
                "with a UTC offset; the slot is [start, end). Fails with a conflict if any participant "
                "is already booked in that range."
            ),
            input_model=BookAppointmentIn,
            call=lambda a: _appointment(service.book(a, actor=MCP_ACTOR)),
            annotations=write,
        ),
        _make_tool(
            name="cancel_appointment",
            description="Cancel a scheduled appointment. Its time slot becomes free again.",
            input_model=CancelAppointmentIn,
            call=lambda a: _appointment(service.cancel(a, actor=MCP_ACTOR)),
            annotations=destructive,
        ),
        _make_tool(
            name="reschedule_appointment",
            description=(
                "Move a scheduled appointment to a new [start, end) range. Fails with a conflict if "
                "any participant is busy then. Omit timezone to keep the current one."
            ),
            input_model=RescheduleAppointmentIn,
            call=lambda a: _appointment(service.reschedule(a, actor=MCP_ACTOR)),
            annotations=write,
        ),
        _make_tool(
            name="add_member",
            description="Add a user to a scheduled appointment, if they are free at that time.",
            input_model=MemberChangeIn,
            call=lambda a: _appointment(service.add_member(a, actor=MCP_ACTOR)),
            annotations=write,
        ),
        _make_tool(
            name="remove_member",
            description="Remove a member from a scheduled appointment.",
            input_model=MemberChangeIn,
            call=lambda a: _appointment(service.remove_member(a, actor=MCP_ACTOR)),
            annotations=destructive,
        ),
        _make_tool(
            name="get_appointment",
            description="Fetch one appointment by id.",
            input_model=GetAppointmentIn,
            call=lambda a: _appointment(service.get(a)),
            annotations=read,
        ),
        _make_tool(
            name="list_appointments",
            description=(
                "List appointments ordered by start time. Optional filters: user_id (organizer or "
                "member), status, and a [window_start, window_end) overlap window."
            ),
            input_model=ListAppointmentsIn,
            call=lambda a: {"appointments": [_appointment(x) for x in service.list_appointments(a)]},
            annotations=read,
        ),
        _make_tool(
            name="run_readonly_query",
            description=(
                "Run one read-only SQL SELECT (PostgreSQL) over the tables users, appointments and "
                "appointment_members. Pass values as $1, $2, ... placeholders with a params list, "
                "never inside the SQL text. Writes, multiple statements, locking clauses and system "
                "functions are rejected. Returns at most max_rows rows (default 100, max 500) and a "
                "truncated flag. appointments.during is a tstzrange [start, end) in UTC."
            ),
            input_model=ReadOnlyQueryIn,
            call=lambda a: service.run_readonly_query(a, actor=MCP_ACTOR).model_dump(mode="json"),
            annotations=read,
        ),
    ]


# ---------------------------------------------------------------------------
# Server and HTTP routes
# ---------------------------------------------------------------------------

def build_mcp_server() -> MCPServer:
    return MCPServer(
        name="appointment-scheduler",
        instructions="Book, cancel, reschedule and manage members of appointments. All times are UTC-normalised.",
        tools=_tools(),
    )


def _transport_security() -> TransportSecuritySettings:
    # The API key is what protects /mcp. Host/Origin checks (DNS rebinding
    # protection) are opt-in via MCP_ALLOWED_HOSTS, a comma-separated list such
    # as "api.example.com,localhost:*", because the right hosts depend on the
    # deployment.
    hosts = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if not hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    origins = [h.strip() for h in os.environ.get("MCP_ALLOWED_ORIGINS", "").split(",") if h.strip()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
    )


def mcp_routes(server: MCPServer) -> list[BaseRoute]:
    """The Streamable HTTP route(s) for `server`, at MCP_PATH.

    Stateless with JSON responses: every request stands alone, so the service
    can run behind several workers without sticky sessions. The caller must run
    `server.session_manager.run()` in its lifespan.
    """
    starlette_app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=_transport_security(),
    )
    return list(starlette_app.routes)
