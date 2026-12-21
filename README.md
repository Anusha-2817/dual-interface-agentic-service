# Appointment scheduling service: REST + MCP + agent

Book, cancel and reschedule appointments and manage their members through
three front doors that share one service layer:

* a **REST API** (FastAPI),
* an **MCP server** (official `mcp` SDK, Streamable HTTP at `/mcp`), and
* an **agent**: an LLM loop that acts as an MCP client and turns plain
  English ("book a sync with Bob on Friday at 3pm", "move it to Monday") into
  tool calls.

Double-booking is impossible at the database level, every write is audited,
SQL is parameterized everywhere, and a read-only SQL tool lets the agent (or
you) run validated `SELECT`s under a SELECT-only role.

**Live:** `https://139-59-91-80.sslip.io`. REST, `/mcp`, `/agent/chat`
and `/conversations/{id}/trace`; interactive docs at `/docs`; a minimal chat
UI at `/ui`. The API key is
provided in the submission email.

---

## Architecture

```
                  X-API-Key on every route except /health, /docs and /ui
                                            │
 ┌──────────┐  HTTPS   ┌────────┐   /agent/*   ┌───────────────────────────────┐
 │  client  │ ───────▶ │ Caddy  │ ───────────▶ │ agent  (agent/)               │
 │ curl/MCP │          │ (TLS)  │              │  POST /agent/chat             │
 └──────────┘          └────────┘              │  loop: history → LLM → tool   │
                           │                   │        → result → ... → answer│
                           │ everything else   └──────┬──────────────┬─────────┘
                           ▼                          │ MCP client   │ chat(messages, tools)
 ┌──────────────────────────────────────────┐         │ (HTTP /mcp)  ▼
 │ app  (app/)                              │◀────────┘        ┌──────────────┐
 │  REST routes (app/api)   MCP tools       │                  │ LLM provider │
 │        │                 (app/mcp)       │                  │ Gemini /     │
 │        └──────┬──────────────┘           │                  │ OpenAI-compat│
 │               ▼                          │                  └──────────────┘
 │  service layer (app/service): the only   │
 │  place with business rules; validates    │   agent memory + step log are
 │  with pydantic, one transaction per call,│   written through the same
 │  audit_log row in the same transaction   │◀─ service layer (conversations.py)
 │               │                          │
 │  pools (app/db): app_rw  /  app_ro       │
 └───────────────┼──────────────────────────┘
                 ▼
 ┌──────────────────────────────────────────────────────────────────────────┐
 │ Postgres 16: users, appointments (tstzrange + EXCLUDE constraint),       │
 │ appointment_members, conversations, messages, agent_steps, audit_log,    │
 │ idempotency_keys. Roles: app_rw (no UPDATE/DELETE on audit_log),         │
 │ app_ro (SELECT on scheduling tables only).                               │
 └──────────────────────────────────────────────────────────────────────────┘
```

| Path | What it is |
|---|---|
| `app/service/` | Business logic: `appointments.py`, `readonly_query.py`, `conversations.py` (agent memory, trace) |
| `app/api/` | REST routes and the API-key middleware; mounts the MCP app at `/mcp`; `ui.py` serves the web UI |
| `app/ui/` | The web UI: `index.html`, `app.js`, `ui.css` (static, no build step) |
| `app/mcp/server.py` | One MCP tool per service function; schemas come from the same pydantic models |
| `app/guardrails/sql_validator.py` | sqlglot checks for the read-only query tool |
| `agent/llm.py` | Provider-agnostic `chat(messages, tools)`, plus `FakeLLM` for tests |
| `agent/loop.py` | MCP client and the agent loop (step cap, error handling, step log) |
| `agent/server.py` | `POST /agent/chat`; `agent/cli.py` is a small terminal client |
| `db/` | `roles.sql`, `schema.sql`, `seed_demo.sql` (run by Postgres on first start) |
| `tests/` | pytest suite (real Postgres, live uvicorn server, FakeLLM) |
| `evals/` | Group A (tools and guardrails) and Group B (agent) eval scripts |

### Agent loop

1. Load the last 40 messages of the conversation from `messages` (new
   conversation if no `conversation_id`), add the system prompt (with the
   current UTC time) and the user message.
2. Call the LLM with the MCP tool list.
3. If it asks for tools, run each one over MCP and feed back the structured
   result, **including errors** (not found, conflict, invalid arguments,
   unknown tool, malformed JSON arguments). Go to 2.
4. A text reply is the final answer. LLM failures (timeout, HTTP error,
   malformed or empty output) end the turn with a plain apology; the step cap
   (`AGENT_MAX_STEPS`, default 6 LLM calls) ends a runaway loop.

Every LLM call and every tool call is a row in `agent_steps` (reasoning
summary, tool, arguments, result, latency, status `ok` / `error` /
`rejected`); `GET /conversations/{id}/trace` returns them as JSON. Each
message and step write also adds an `audit_log` row in the same transaction.
Cancel confirmation is out of scope.

---

## Quickstart (Docker Compose)

```bash
cp .env.example .env
# Edit .env: set every change-me value (see "Environment variables") and LLM_API_KEY.
# Generate secrets with: python -c "import secrets; print(secrets.token_urlsafe(32))"

docker compose up -d --build
docker compose ps        # db, app, agent all "healthy"
```

Locally `docker-compose.override.yml` publishes, on 127.0.0.1 only:

| Service | URL |
|---|---|
| app (REST, `/mcp`, `/docs`) | http://127.0.0.1:8000 |
| agent (`/agent/chat`) | http://127.0.0.1:8001 |
| web UI (Caddy in front of app + agent) | http://127.0.0.1:8088/ui |
| Postgres | 127.0.0.1:5433 |

The database is seeded with four demo users (`db/seed_demo.sql`):

| Name | id | timezone |
|---|---|---|
| Alice Organizer | `11111111-1111-4111-8111-111111111111` | Europe/London |
| Bob Member | `22222222-2222-4222-8222-222222222222` | America/New_York |
| Carol Member | `33333333-3333-4333-8333-333333333333` | Asia/Kolkata |
| Dave Member | `44444444-4444-4444-8444-444444444444` | UTC |

Chat from the terminal: `python -m agent.cli --trace`.

Production (Caddy + Let's Encrypt, no other published ports): see
[docs/DEPLOY.md](docs/DEPLOY.md).

### Development setup (tests and evals run on the host)

```bash
python3.13 -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
docker compose up -d db
pytest                       # ~320 tests; creates and uses a separate "<db>_test" database
```

### Web UI (`/ui`)

A single page served by the app container: plain HTML, CSS and JavaScript,
no build step and nothing loaded from other sites. Open `<base>/ui`.

* **API key.** The page asks for it on load and checks it with a harmless
  read. It is kept in a JavaScript variable only (not in `localStorage`,
  cookies or the URL), so a reload asks again. "Change key" replaces it.
* **Chat.** Each message is `POST /agent/chat`; the returned
  `conversation_id` is sent with the next message, so follow-ups ("move it to
  Friday") work. "New conversation" clears the chat and trace and starts over.
* **Trace panel.** After every reply the page calls
  `GET /conversations/{id}/trace` and lists each step, grouped by turn: tool
  name (or "LLM call"), status, latency, reasoning summary, error, and the
  arguments and result (expandable).
* **Errors** are shown in plain words: a rejected key (401) reopens the key
  prompt; no answer within 180 s, or a 504 from the proxy, is reported as a
  timeout; a 429, or an LLM step that failed with `quota_exhausted`, as a
  quota or rate limit; `step_cap` and other LLM failures have their own
  messages.
* **Security.** `/ui`, `/ui/app.js` and `/ui/ui.css` are the only public
  additions (exact paths, like `/docs`); they hold no data and are not in the
  OpenAPI schema. They are sent with `Content-Security-Policy: default-src
  'self'` (also `script-src`, `style-src`, `connect-src 'self'`,
  `frame-ancestors 'none'`, `object-src 'none'`, `base-uri 'none'`), plus
  `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` and
  `Referrer-Policy: no-referrer`. Server text is inserted as text, never as
  HTML. Tests: `tests/test_ui.py`.
* **Same origin.** The page calls `/agent/chat` and `/conversations/...` on
  the origin it was loaded from. In production Caddy puts both on one origin.
  Locally, `docker-compose.override.yml` adds a small Caddy proxy
  (`deploy/Caddyfile.local`) that does the same: open
  **http://127.0.0.1:8088/ui** (`/agent/*` goes to the agent, everything else
  to the app). `http://127.0.0.1:8000/ui` also loads, but its chat box gets a
  404 because the agent is not on that origin. The override file is never
  used in production, so the live site is unchanged.

---

## Environment variables

All are documented in [.env.example](.env.example). `.env` is git-ignored.

| Variable | Used by | Meaning |
|---|---|---|
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | db | Database and superuser (the app never sees the superuser) |
| `APP_RW_PASSWORD`, `APP_RO_PASSWORD` | db, app, agent | Passwords of the `app_rw` and `app_ro` roles |
| `API_KEY` | app, agent | The single key for REST, `/mcp` and `/agent/chat` (`X-API-Key` header) |
| `MCP_ALLOWED_HOSTS`, `MCP_ALLOWED_ORIGINS` | app | DNS-rebinding allow-list for `/mcp`. Empty locally; in production defaults to `$DOMAIN,app:8000` |
| `WEB_CONCURRENCY` | app | uvicorn workers |
| `DB_POOL_MIN_SIZE`, `DB_POOL_MAX_SIZE`, `DB_POOL_TIMEOUT`, `DB_POOL_MAX_IDLE`, `DB_POOL_MAX_LIFETIME` | app, agent | Connection pool limits (per worker) |
| `DB_STATEMENT_TIMEOUT_MS` | app, agent | Statement timeout on every pooled connection |
| `READONLY_QUERY_TIMEOUT_MS` | app | Timeout for the read-only query tool |
| `LLM_PROVIDER` | agent | `gemini` (default) or `openai` (any OpenAI-compatible server, e.g. a local Qwen) |
| `LLM_BASE_URL` | agent | Override the endpoint, e.g. `http://host.docker.internal:11434/v1` for Ollama |
| `LLM_API_KEY` | agent | Provider key (may be empty for a local server) |
| `LLM_MODEL` | agent | Default `gemini-3.6-flash` |
| `LLM_REASONING_EFFORT` | agent | Unset: `minimal` for the default Gemini model; `default` = provider's own |
| `LLM_TIMEOUT_S`, `LLM_MAX_RETRIES` | agent | Per-request read timeout (default 120) and retries on 429/5xx (default 2) |
| `AGENT_MAX_STEPS` | agent | LLM calls per user turn before the loop stops (default 6) |
| `DOMAIN`, `ACME_EMAIL` | caddy (prod) | Public hostname and Let's Encrypt contact |
| `DB_HOST_PORT`, `APP_HOST_PORT`, `AGENT_HOST_PORT`, `UI_HOST_PORT` | local dev | Host ports (127.0.0.1 only; UI proxy default 8088) |
| `DATABASE_URL`, `DATABASE_URL_RO`, `DATABASE_ADMIN_URL` | pytest, evals | Host-side URLs; tests switch them to the `_test` database |
| `EVAL_BASE_URL`, `EVAL_AGENT_URL`, `EVAL_API_KEY` | evals | Target server, agent and key |

---

## Evals

Each script prints `PASS` / `FAIL` per check and exits non-zero on failure.
`run_all.py` runs them all and prints a summary.

```bash
python evals/run_all.py              # Group A and Group B
python evals/run_all.py group_a      # one group
python evals/group_b/eval_trace.py   # one script
```

**Group A: tools and guardrails (no LLM, deterministic).** Talks to the
server over HTTP and MCP like any client: lifecycle on REST and MCP,
double-booking, SQL injection, writes through the read-only tool,
multi-statement / non-SELECT rejection, invalid arguments, idempotency,
API key. Target: `EVAL_BASE_URL` (default `http://127.0.0.1:8000`).

**Group B: agent.**

| Script | LLM | Checks |
|---|---|---|
| `eval_nl_booking.py` | real | A natural-language request creates the right row (organizer, member, start, end, status) |
| `eval_follow_up.py` | real | "move it to Friday" in the same conversation reschedules that appointment |
| `eval_tool_failure.py` | FakeLLM | Not found / invalid args / unknown tool / bad JSON go back to the LLM as structured errors; LLM failures end gracefully |
| `eval_step_cap.py` | FakeLLM | A model that never stops calling tools is cut off after `AGENT_MAX_STEPS` |
| `eval_trace.py` | FakeLLM | The trace has every step in order with all fields, arguments, results and the answer |

* Real-model evals call the agent service at `EVAL_AGENT_URL` (default
  `http://127.0.0.1:8001`) and check rows through the REST API. **They make
  several LLM calls each and can take a few minutes**, depending on the
  provider's latency and rate limits.
* FakeLLM evals run the loop in the eval process against the server's real
  `/mcp`. They store memory directly, so `DATABASE_URL` must point at the same
  database as the server (true for the local Compose setup with `.env`).

Against the live deployment:

```bash
EVAL_BASE_URL=https://139-59-91-80.sslip.io EVAL_AGENT_URL=https://139-59-91-80.sslip.io \
EVAL_API_KEY=<key> python evals/run_all.py group_a
EVAL_BASE_URL=https://139-59-91-80.sslip.io EVAL_AGENT_URL=https://139-59-91-80.sslip.io \
EVAL_API_KEY=<key> python evals/group_b/eval_nl_booking.py
```

---

## Examples

```bash
BASE=http://127.0.0.1:8000          # or https://139-59-91-80.sslip.io
AGENT=http://127.0.0.1:8001         # or https://139-59-91-80.sslip.io
KEY=<your API key>
```

### REST

```bash
# Book (Idempotency-Key is optional; a replay returns the stored result)
curl -s -X POST $BASE/appointments -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-123" \
  -d '{"organizer_id":"11111111-1111-4111-8111-111111111111","title":"Design review",
       "start":"2031-03-03T14:00:00+00:00","end":"2031-03-03T14:30:00+00:00",
       "member_ids":["22222222-2222-4222-8222-222222222222"]}'

curl -s "$BASE/appointments?user_id=11111111-1111-4111-8111-111111111111&status=scheduled" -H "X-API-Key: $KEY"
curl -s $BASE/appointments/<id> -H "X-API-Key: $KEY"
curl -s -X POST $BASE/appointments/<id>/reschedule -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"start":"2031-03-05T14:00:00+00:00","end":"2031-03-05T14:30:00+00:00"}'
curl -s -X POST $BASE/appointments/<id>/members -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"user_id":"33333333-3333-4333-8333-333333333333"}'
curl -s -X DELETE $BASE/appointments/<id>/members/33333333-3333-4333-8333-333333333333 -H "X-API-Key: $KEY"
curl -s -X POST $BASE/appointments/<id>/cancel -H "X-API-Key: $KEY"

# Read-only query: one SELECT, values as $n parameters
curl -s -X POST $BASE/query -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"sql":"SELECT id, display_name FROM users WHERE display_name ILIKE $1","params":["%bob%"]}'
```

Errors are always structured:
`{"error": {"type": "ConflictError", "code": "double_booking", "message": "...", "details": {...}}}`.

### Agent and trace

```bash
curl -s -X POST $AGENT/agent/chat -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"message":"Book a 30 minute sync for Alice Organizer with Bob Member on 3 March 2031 at 14:00 UTC"}'
# -> {"conversation_id":"<uuid>","run_id":"<uuid>","answer":"...","status":"ok","steps":5}

curl -s -X POST $AGENT/agent/chat -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"conversation_id":"<uuid>","message":"move it to Friday"}'

curl -s $BASE/conversations/<uuid>/trace -H "X-API-Key: $KEY"
# -> {"conversation_id":"<uuid>","steps":[{"step_index":0,"tool_name":null,"status":"ok",
#      "reasoning_summary":"calls run_readonly_query","latency_ms":1360,...}, ...]}
```

`status` is `ok`, `llm_error` (provider failed; answer is an apology) or
`step_cap`.

### MCP client

Tools: `book_appointment`, `cancel_appointment`, `reschedule_appointment`,
`add_member`, `remove_member`, `get_appointment`, `list_appointments`,
`run_readonly_query`. Their input schemas are the service's pydantic models.

```python
import anyio
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

URL, KEY = "http://127.0.0.1:8000/mcp", "<your API key>"

async def main():
    async with create_mcp_http_client(headers={"X-API-Key": KEY}) as http:
        async with Client(streamable_http_client(URL, http_client=http)) as client:
            print([t.name for t in (await client.list_tools()).tools])
            result = await client.call_tool("list_appointments", {"status": "scheduled"})
            print(result.is_error, result.structured_content)

anyio.run(main)
```

Any MCP client that speaks Streamable HTTP works, e.g. the MCP Inspector:
`npx @modelcontextprotocol/inspector`, transport "Streamable HTTP", URL
`<base>/mcp`, header `X-API-Key: <key>`.

---

## Threat model: guardrails and the tests that prove them

| Threat | Guardrail | Proven by |
|---|---|---|
| SQL injection through tool or REST arguments | Parameterized queries only (psycopg placeholders), no SQL string building | `tests/test_service.py::test_injection_payload_is_inert`, `tests/test_readonly_query.py::test_injection_text_in_params_is_just_a_value`, `evals/group_a/eval_sql_injection.py` |
| Writes or DDL through the read-only query tool | sqlglot: exactly one statement, must be `SELECT`, no hidden writes, locking clauses, system functions or disallowed tables | `tests/test_sql_validator.py` (`test_multiple_statements_rejected`, `test_non_select_rejected`, `test_hidden_writes_and_locks_rejected`, `test_dangerous_functions_rejected`, `test_disallowed_tables_rejected`), `evals/group_a/eval_readonly_rejects.py` |
| Validator bypass | Defence in depth: `app_ro` role (SELECT on scheduling tables only), `SET TRANSACTION READ ONLY`, read-only session default | `tests/test_readonly_query.py::test_ro_pool_refuses`, `::test_ro_session_is_read_only_by_default`, `tests/test_service.py::test_ro_cannot_write`, `::test_ro_cannot_read_audit_log`, `evals/group_a/eval_readonly_write_blocked.py` |
| Expensive or unbounded reads | Statement timeout, row cap with `truncated` flag, `LIMIT` enforced and capped | `tests/test_readonly_query.py::test_timeout`, `::test_truncated_flag`, `tests/test_sql_validator.py::test_limit_above_cap_is_lowered`, `::test_inner_limit_does_not_bypass_outer_cap` |
| Double-booking, including under concurrency | Postgres `EXCLUDE USING gist (organizer_id WITH =, during WITH &&)`; member conflicts checked under row locks | `tests/test_service.py::test_database_constraint_blocks_double_booking_directly`, `::test_concurrent_double_booking_only_one_wins`, `::test_concurrent_member_booking_only_one_wins`, `evals/group_a/eval_double_booking.py` |
| Time-zone bugs | `timestamptz`, offsets required (naive datetimes rejected), stored as UTC | `tests/test_service.py::test_offsets_are_normalised_to_utc`, `::test_conflict_detected_across_zones`, `::test_dst_transition_duration`, `tests/test_api.py::test_validation_error_naive_datetime_and_unknown_field` |
| Malformed or out-of-range arguments | Strict pydantic models (`extra="forbid"`, types, ranges) shared by REST and MCP; structured errors | `tests/test_service.py::test_invalid_arguments`, `tests/test_mcp.py::test_invalid_arguments_are_structured_tool_errors`, `evals/group_a/eval_invalid_args.py` |
| Unauthenticated access | One API key (`X-API-Key`, constant-time compare) on REST, `/mcp` and `/agent/chat`; not accepted in the query string | `tests/test_api.py::test_rejected_on_every_route`, `::test_key_in_query_string_is_not_accepted`, `tests/test_mcp.py::test_mcp_rejects_missing_and_wrong_key`, `tests/test_agent.py::test_agent_http_service`, `evals/group_a/eval_auth.py` |
| DNS rebinding against `/mcp` | Host allow-list in production (`MCP_ALLOWED_HOSTS`) | Configuration (`docker-compose.prod.yml`) |
| Duplicate bookings from retries | Idempotency keys stored in the booking's own transaction | `tests/test_api.py::test_replay_returns_stored_result`, `::test_concurrent_replay_books_once`, `::test_same_key_different_payload_is_409`, `evals/group_a/eval_idempotency.py` |
| Untraceable or tampered changes | `audit_log` row in the same transaction as every write (rolls back together); `app_rw` cannot UPDATE/DELETE it | `tests/test_service.py::test_audit_failure_rolls_back_the_write`, `::test_rw_cannot_tamper_with_audit_log`, `tests/test_agent.py::test_booking_flows_to_a_db_row_with_a_trace` |
| Agent calling tools that don't exist, or with garbage arguments | Tool name checked against the MCP list; arguments parsed as a JSON object; server-side validation; errors fed back, never executed blindly | `tests/test_agent.py::test_invalid_arguments_and_unknown_tool_are_rejected_not_fatal`, `evals/group_b/eval_tool_failure.py` |
| Runaway agent (cost, loops) | Step cap (default 6 LLM calls), at most 8 tool calls per reply, LLM request timeout | `tests/test_agent.py::test_step_cap_stops_a_runaway_loop`, `evals/group_b/eval_step_cap.py` |
| LLM outage or malformed output crashing the service | Timeouts, bounded retries, daily-quota detection, malformed-response checks; the turn ends with a recorded error step | `tests/test_agent.py::test_llm_failure_ends_the_turn_gracefully`, `::test_parse_response_variants`, `::test_daily_quota_429_is_not_retried`, `evals/group_b/eval_tool_failure.py` |
| Secret leakage | Secrets only in `.env` (git- and docker-ignored); the app container never gets the superuser password; the LLM key is never echoed in errors | `tests/test_agent.py::test_chat_errors_never_leak_the_key`; `.gitignore`, `.dockerignore` |
| Exposed internals | Only Caddy publishes ports in production (db, app and agent publish none; the agent is reached only via Caddy's `/agent/*`, with the API key); containers run as non-root | Configuration (`docker-compose.prod.yml`, `Dockerfile`) |
