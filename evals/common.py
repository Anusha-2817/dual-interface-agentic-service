"""Shared helpers for the eval scripts.

The evals talk to a running server over HTTP, exactly as a client would:
the REST API and the MCP endpoint at /mcp. Nothing here imports the app.

Configuration (environment, falling back to .env in the repo root):
  EVAL_BASE_URL   server to test, default http://127.0.0.1:8000
  EVAL_API_KEY    API key to use, default API_KEY

The Group A evals use the demo users from db/seed_demo.sql, book in random
far-future slots so repeated runs do not collide, and cancel what they book.
"""

from __future__ import annotations

import json
import os
import random
import sys
import traceback
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import anyio
import httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc

# Demo users from db/seed_demo.sql.
ALICE = "11111111-1111-4111-8111-111111111111"
BOB = "22222222-2222-4222-8222-222222222222"
CAROL = "33333333-3333-4333-8333-333333333333"
DAVE = "44444444-4444-4444-8444-444444444444"


def _load_dotenv() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()

BASE_URL = os.environ.get("EVAL_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
API_KEY = os.environ.get("EVAL_API_KEY") or os.environ.get("API_KEY", "")
MCP_URL = f"{BASE_URL}/mcp"


# ---------------------------------------------------------------------------
# Pass / fail reporting
# ---------------------------------------------------------------------------

class Eval:
    """Collects checks for one eval script and sets its exit code."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.passed = 0
        self.failed = 0
        self._cleanups: list[Callable[[], Any]] = []
        print(f"== {name}  ({BASE_URL})")

    def check(self, label: str, ok: bool, detail: Any = "") -> bool:
        if ok:
            self.passed += 1
            print(f"  PASS  {label}")
        else:
            self.failed += 1
            extra = detail if isinstance(detail, str) else json.dumps(detail, default=str)[:600]
            print(f"  FAIL  {label}" + (f"\n        {extra}" if extra else ""))
        return ok

    def cleanup(self, fn: Callable[[], Any]) -> None:
        self._cleanups.append(fn)

    def run(self, body: Callable[["Eval"], None]) -> None:
        try:
            body(self)
        except Exception:
            self.failed += 1
            print("  FAIL  unexpected exception")
            traceback.print_exc(file=sys.stdout)
        finally:
            for fn in reversed(self._cleanups):
                try:
                    fn()
                except Exception:
                    pass
        verdict = "PASS" if self.failed == 0 else "FAIL"
        print(f"{verdict}: {self.name}  ({self.passed} passed, {self.failed} failed)")
        sys.exit(0 if self.failed == 0 else 1)


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------

def rest(api_key: str | None = API_KEY) -> httpx.Client:
    headers = {"X-API-Key": api_key} if api_key is not None else {}
    return httpx.Client(base_url=BASE_URL, headers=headers, timeout=20)


def error_of(response: httpx.Response) -> dict:
    """The structured error body, or {} if the response is not one."""
    try:
        body = response.json()
    except ValueError:
        return {}
    err = body.get("error") if isinstance(body, dict) else None
    return err if isinstance(err, dict) else {}


def is_structured_error(err: dict) -> bool:
    return isinstance(err, dict) and set(err) == {"type", "code", "message", "details"} and all(
        isinstance(err[k], str) and err[k] for k in ("type", "code", "message")
    )


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------

def mcp_call(name: str, arguments: dict[str, Any], *, api_key: str = API_KEY):
    """Call one MCP tool over Streamable HTTP; returns the CallToolResult."""

    async def main():
        async with create_mcp_http_client(headers={"X-API-Key": api_key}) as http:
            async with Client(streamable_http_client(MCP_URL, http_client=http)) as client:
                return await client.call_tool(name, arguments)

    return anyio.run(main)


def mcp_list_tools(*, api_key: str = API_KEY) -> list[str]:
    async def main():
        async with create_mcp_http_client(headers={"X-API-Key": api_key}) as http:
            async with Client(streamable_http_client(MCP_URL, http_client=http)) as client:
                return [t.name for t in (await client.list_tools()).tools]

    return anyio.run(main)


def mcp_error(result) -> dict:
    sc = result.structured_content or {}
    return sc.get("error", {}) if result.is_error else {}


# ---------------------------------------------------------------------------
# Booking helpers
# ---------------------------------------------------------------------------

_rng = random.SystemRandom()


def random_slot(minutes: int = 30) -> tuple[datetime, datetime]:
    """A random 15-minute-aligned slot in 2031-2040, so runs do not collide."""
    base = datetime(2031, 1, 1, tzinfo=UTC)
    start = base + timedelta(minutes=15 * _rng.randrange(0, 10 * 365 * 24 * 4))
    return start, start + timedelta(minutes=minutes)


def booking(organizer: str, start: datetime, end: datetime, *, title: str = "Eval meeting", members=()) -> dict:
    return {
        "organizer_id": organizer,
        "title": title,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "member_ids": list(members),
    }


def cancel_quietly(appointment_id: str) -> None:
    with rest() as c:
        c.post(f"/appointments/{appointment_id}/cancel")


def new_key() -> str:
    return f"eval-{uuid.uuid4()}"


def require_server() -> None:
    """Exit with a clear message if the server or the demo users are missing."""
    try:
        r = httpx.get(f"{BASE_URL}/health", timeout=5)
    except httpx.HTTPError as exc:
        print(f"FAIL: cannot reach {BASE_URL}/health ({exc}). Start the server first.")
        sys.exit(2)
    if r.status_code != 200:
        print(f"FAIL: {BASE_URL}/health returned {r.status_code}: {r.text[:200]}")
        sys.exit(2)
    if not API_KEY:
        print("FAIL: no API key; set EVAL_API_KEY or API_KEY")
        sys.exit(2)
    with rest() as c:
        q = c.post("/query", json={"sql": "SELECT count(*) AS n FROM users WHERE id = ANY($1::uuid[])",
                                   "params": ["{" + ",".join((ALICE, BOB, CAROL, DAVE)) + "}"]})
    if q.status_code != 200 or q.json()["rows"][0]["n"] != 4:
        print("FAIL: the demo users from db/seed_demo.sql are missing on this server")
        sys.exit(2)
