"""Read-only SQL query tool for agents and operators.

Layers, each enough on its own to stop a write:
  1. app.guardrails.sql_validator: exactly one plain SELECT over the allowed
     tables, no writes/locks/dangerous functions, LIMIT capped. The SQL that
     runs is generated from the validated parse tree.
  2. It runs on the read-only pool (role app_ro, SELECT on three tables only).
  3. Inside an explicit READ ONLY transaction with a local statement timeout.
  4. At most max_rows rows come back; `truncated` says whether more existed.

Values are passed as PostgreSQL positional parameters ($1, $2, ...) and sent
separately from the SQL text (psycopg RawCursor, server-side binding), never
spliced into it.

Every call, accepted or not, writes one audit_log row through the read-write
pool: the query text, parameter count, row count and outcome. Parameter values
are not logged.
"""

from __future__ import annotations

import base64
import os
import time
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from typing import Any, Mapping
from uuid import UUID

import psycopg
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb
from psycopg.types.range import Range
from psycopg_pool import ConnectionPool

from app.db.pool import get_pool, get_ro_pool
from app.guardrails.sql_validator import MAX_SQL_LENGTH, QueryRejected, ValidatedQuery, validate_select

from .appointments import _check_actor, _parse
from .errors import ServiceError, ValidationError
from .models import ReadOnlyQueryIn, ReadOnlyQueryResult

__all__ = ["run_readonly_query", "query_timeout_ms"]

_SET_TIMEOUT = "SELECT set_config('statement_timeout', %s, true)"

_INSERT_AUDIT = """
INSERT INTO audit_log (actor, action, entity_type, entity_id, before, after)
VALUES (%(actor)s, 'readonly_query.run', 'readonly_query', NULL, NULL, %(after)s)
"""


def query_timeout_ms() -> int:
    raw = os.environ.get("READONLY_QUERY_TIMEOUT_MS", "").strip()
    value = int(raw) if raw else 2000
    if not 1 <= value <= 60_000:
        raise RuntimeError("READONLY_QUERY_TIMEOUT_MS must be between 1 and 60000")
    return value


def run_readonly_query(
    payload: ReadOnlyQueryIn | Mapping[str, Any],
    *,
    actor: str,
    pool: ConnectionPool | None = None,
    audit_pool: ConnectionPool | None = None,
    timeout_ms: int | None = None,
) -> ReadOnlyQueryResult:
    """Validate and run one read-only SELECT. Raises ServiceError subclasses."""
    actor = _check_actor(actor)
    started = time.monotonic()
    sql_text = payload.get("sql") if isinstance(payload, Mapping) else getattr(payload, "sql", None)
    audit: dict[str, Any] = {"sql": None}
    if isinstance(sql_text, str):
        audit["sql"] = sql_text[:MAX_SQL_LENGTH]
        audit["sql_truncated"] = len(sql_text) > MAX_SQL_LENGTH

    try:
        data = _parse(ReadOnlyQueryIn, payload)
        audit["param_count"] = len(data.params)
        query = _validate(data)
        audit["executed_sql"] = query.sql
        result = _execute(query, data.params, pool=pool, timeout_ms=timeout_ms or query_timeout_ms())
    except ServiceError as exc:
        audit.update(status="error", error_code=exc.code, row_count=0)
        _write_audit(actor, audit, started, audit_pool)
        raise
    audit.update(status="ok", row_count=result.row_count, truncated=result.truncated)
    _write_audit(actor, audit, started, audit_pool)
    return result


def _validate(data: ReadOnlyQueryIn) -> ValidatedQuery:
    try:
        query = validate_select(data.sql, max_rows=data.max_rows)
    except QueryRejected as exc:
        raise ValidationError(exc.message, code="query_rejected", details={"reason": exc.reason}) from None
    if query.param_count != len(data.params):
        raise ValidationError(
            f"the query uses {query.param_count} parameter(s) but {len(data.params)} were given",
            code="query_rejected",
            details={"reason": "parameter_count_mismatch"},
        )
    return query


def _execute(
    query: ValidatedQuery,
    params: list[Any],
    *,
    pool: ConnectionPool | None,
    timeout_ms: int,
) -> ReadOnlyQueryResult:
    try:
        with (pool or get_ro_pool()).connection() as conn:
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute(_SET_TIMEOUT, (f"{int(timeout_ms)}ms",))
                with psycopg.RawCursor(conn) as cur:
                    # Always a parameter list, even empty: that forces the extended
                    # protocol, which runs one statement at most.
                    cur.execute(query.sql, list(params))
                    columns = [c.name for c in cur.description or ()]
                    raw_rows = cur.fetchmany(query.max_rows + 1)
    except pg_errors.QueryCanceled:
        raise ServiceError(
            f"the query exceeded the {timeout_ms} ms time limit",
            code="timeout",
        ) from None
    except (pg_errors.InsufficientPrivilege, pg_errors.ReadOnlySqlTransaction) as exc:
        raise ValidationError(
            "the database refused the query",
            code="query_rejected",
            details={"reason": "permission_denied", "database_message": exc.diag.message_primary},
        ) from None
    except psycopg.errors.Error as exc:
        if isinstance(exc, psycopg.OperationalError):
            raise  # connectivity: an internal error, not the caller's fault
        # Bad column names, type mismatches, division by zero...: the caller's
        # query is wrong; report Postgres' one-line message only.
        raise ValidationError(
            "the query failed",
            code="query_failed",
            details={"sqlstate": exc.sqlstate, "database_message": exc.diag.message_primary},
        ) from None

    truncated = len(raw_rows) > query.max_rows
    rows = raw_rows[: query.max_rows]
    return ReadOnlyQueryResult(
        columns=columns,
        rows=[{k: _json_safe(v) for k, v in row.items()} for row in rows],
        row_count=len(rows),
        truncated=truncated,
        max_rows=query.max_rows,
        executed_sql=query.sql,
    )


def _write_audit(actor: str, audit: dict[str, Any], started: float, pool: ConnectionPool | None) -> None:
    audit["duration_ms"] = int((time.monotonic() - started) * 1000)
    with (pool or get_pool()).connection() as conn:
        with conn.transaction():
            conn.execute(_INSERT_AUDIT, {"actor": actor, "after": Jsonb(audit)})


def _json_safe(value: Any) -> Any:
    """Convert a database value to something JSON can carry."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (datetime, date, dtime)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, Range):
        if value.isempty:
            return {"empty": True}
        return {"lower": _json_safe(value.lower), "upper": _json_safe(value.upper), "bounds": value.bounds}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return str(value)
