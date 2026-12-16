1. Core product
The scheduling service holds the business logic and has no AI in it.

Must: book, cancel, reschedule, add member, remove member, and list or get appointments.

Must: conflict detection (no double-booking) and time-zone-safe timestamps.

Must: a shared service layer, so REST and MCP call the same functions.

Services (what runs in Docker Compose)
Service    Role
db    Postgres, with separate write and read-only roles
mcp-server    FastMCP server exposing the tools over Streamable HTTP at /mcp
api    FastAPI REST endpoints (can share a container with the MCP server, as long as both use the same service layer)
agent    The agent runtime: LLM loop acting as an MCP client
Add health checks, depends_on, and a .env.example.

Database and guardrails
Must: tables for users, appointments, appointment_members, conversations, messages, agent_steps and audit_log.

Must: parameterized queries everywhere, with no SQL built by string concatenation.

Must: a connection pool with limits.

Must: a read-only query tool. It takes only a single SELECT (checked with a SQL parser), runs in a read-only transaction under a SELECT-only role, and has a timeout and row limit.

Must: strict argument validation on every tool (types, ranges, allowed values).

Agent runtime
Must: a loop that takes the user message, loads history, calls the LLM with the MCP tool list, executes the chosen tool, feeds back the result and repeats until a final answer.

Must: a step cap and a graceful error path when a tool fails or the LLM returns something malformed.

Plus: a confirmation step before destructive actions such as cancel.

Plus: a provider-agnostic chat(messages, tools) function configured by environment variables (local Qwen, hosted model or other).

Memory and audit
Must: multi-turn context stored in the database and keyed by conversation_id.

Must: a structured log of every step (reasoning summary, tool name, arguments, result, latency, status).

Must: an audit trail of writes (who, what, when, before and after).

Plus: a GET /conversations/{id}/trace endpoint that returns the steps as JSON.

Evaluation scripts
Split them into two groups. Group A needs no LLM and is deterministic. Group B runs through the agent.

Group A: tools and guardrails

Book, cancel, reschedule and member changes succeed on both REST and MCP.

A double-booking conflict is rejected.

A SQL injection payload in a tool argument is neutralized.

A write attempted through the read-only query tool is blocked.

A multi-statement or non-SELECT query is rejected.

Invalid arguments return structured errors.

Idempotency: replay, concurrent replay, and same-key-different-payload.

A missing or wrong API key is rejected.

Group B: agent

A natural-language booking flows through to a correct database row.

A multi-turn follow-up resolves a reference such as "move it to Friday."

A tool failure is handled gracefully.

The step cap stops a runaway loop.

The trace for the run is complete and readable.

Each script should print a clear pass or fail and exit non-zero on failure, and a single run_all command should run them.

Beyond the basics (what we keep)
Plus: a single API key for the REST and MCP endpoints.

Plus: idempotency keys on booking.

Plus: the trace endpoint above.

Skip: full user accounts and OAuth.

Minimal UI (only if time permits)
One page with a chat box that calls the agent, and a panel that shows the trace steps for the last reply. Nothing more. A CLI client is an acceptable substitute.

Deployment and docs
Must: a public URL for the API and the MCP endpoint.

Must: a README covering architecture, the docker compose up quickstart, env vars, how to run the evals, and example curl and MCP client calls.

Plus: a short threat-model section mapping each guardrail to the test that proves it.

Scope calls

One app container for REST and MCP. FastAPI mounts the FastMCP app at /mcp, and both call the same service layer. The agent is a second container.
Deploy a stub on day 1 or 2, not at the end. A public URL is a hard deliverable, and deployment is where surprises happen. Compose on a small VPS is the least painful option. Render or Railway work if you split the services.
Cut or defer: the UI (use a CLI client), concurrent-replay idempotency tests, and the delete confirmation flow unless time is left. Keep basic idempotency keys.
Pick the LLM now. Use one hosted model with a free tier, behind your chat(messages, tools) wrapper.

Design choices that save time

Conflict detection in the database. Store tstzrange(start, end) and add an exclusion constraint (btree_gist) on organizer and range. Postgres then rejects double-booking even under concurrency, and your service just maps the error to a clean message. Check member conflicts in the service layer.
Schema as a plain init.sql mounted into Postgres. Skip Alembic.
Roles: create app_rw and app_ro (SELECT-only) in init.sql. The read-only query tool uses app_ro and a SET TRANSACTION READ ONLY transaction. Add statement_timeout and a row limit. Validate with sqlglot: exactly one statement, and it must be a SELECT.
Audit log written in the same transaction as each write, with before and after as JSONB.

Stack: Python 3.13, FastAPI, the official mcp SDK (FastMCP, Streamable HTTP), psycopg[pool], pytest, httpx.