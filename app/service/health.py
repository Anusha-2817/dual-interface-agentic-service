"""Liveness check for the database behind the service layer."""

from __future__ import annotations

from psycopg_pool import ConnectionPool

from app.db.pool import get_pool


def ping(pool: ConnectionPool | None = None) -> bool:
    """True if a pooled connection can run a trivial query."""
    try:
        with (pool or get_pool()).connection() as conn:
            conn.execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False
