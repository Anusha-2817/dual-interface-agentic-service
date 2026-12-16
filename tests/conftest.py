"""Test fixtures. Tests run against the real Postgres from docker compose.

Start it first:  docker compose up -d db
The service layer uses DATABASE_URL (app_rw). DATABASE_ADMIN_URL is used only
here, to reset tables and create users between tests.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from app.db.pool import close_pools, get_pool


def _load_dotenv() -> None:
    env = Path(__file__).resolve().parent.parent / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()

_TABLES = (
    "audit_log, appointment_members, appointments, agent_steps, messages, "
    "conversations, idempotency_keys, users"
)


@pytest.fixture(scope="session")
def admin_conn():
    url = os.environ.get("DATABASE_ADMIN_URL")
    if not url:
        pytest.fail("DATABASE_ADMIN_URL is not set (copy .env.example to .env)")
    try:
        conn = psycopg.connect(url, autocommit=True, row_factory=dict_row, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.fail(f"cannot reach Postgres; run `docker compose up -d db` first ({exc})")
    yield conn
    conn.close()


@pytest.fixture(scope="session", autouse=True)
def _pool():
    yield get_pool()
    close_pools()


@pytest.fixture(scope="session")
def wide_pool():
    """A pool with every connection already open, for race tests.

    The shared pool grows lazily; if threads had to wait for new connections
    they would end up taking turns on one connection and never race at all.
    """
    from app.db.pool import PoolSettings, build_pool

    pool = build_pool(PoolSettings(conninfo=os.environ["DATABASE_URL"], min_size=8, max_size=8))
    pool.wait(timeout=30)
    yield pool
    pool.close()


@pytest.fixture(autouse=True)
def clean_db(admin_conn):
    # Static table list, no user input.
    admin_conn.execute(f"TRUNCATE {_TABLES} RESTART IDENTITY CASCADE")
    yield


@pytest.fixture
def make_user(admin_conn):
    def _make(name: str = "user", tz: str = "UTC") -> uuid.UUID:
        row = admin_conn.execute(
            "INSERT INTO users (email, display_name, timezone) VALUES (%s, %s, %s) RETURNING id",
            (f"{name}-{uuid.uuid4().hex[:8]}@example.com", name, tz),
        ).fetchone()
        return row["id"]

    return _make


@pytest.fixture
def audit_rows(admin_conn):
    def _rows(entity_id=None):
        if entity_id is None:
            return admin_conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
        return admin_conn.execute(
            "SELECT * FROM audit_log WHERE entity_id = %s ORDER BY id", (entity_id,)
        ).fetchall()

    return _rows
