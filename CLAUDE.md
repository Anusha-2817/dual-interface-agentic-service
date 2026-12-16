# Appointment scheduling service (REST + MCP + agent)
Read docs/ASSIGNMENT.md and docs/SPEC.md before planning any work.

Stack: Python 3.13 (local venv and every Dockerfile: `python:3.13-slim`), FastAPI, official `mcp` SDK (FastMCP, streamable HTTP at /mcp),
psycopg3 + pool, sqlglot, pytest, httpx, Docker Compose, Postgres.

Rules
- REST and MCP are thin wrappers over app/service/. No business logic elsewhere.
- Parameterized queries only. Never build SQL with f-strings or concatenation.
- All timestamps are timestamptz (UTC). Double-booking is blocked by a DB exclusion constraint.
- Every write also writes audit_log in the same transaction.
- Every tool validates its arguments (pydantic) and returns structured errors.
- Build one step at a time. Stop after each step with tests passing.
- Never invent requirements. Ask if the spec is unclear.

Commands: `docker compose up -d db`, `pytest`, `python evals/run_all.py`