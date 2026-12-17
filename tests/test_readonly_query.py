"""Read-only query tool: service, REST and MCP, against the test database."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import anyio
import psycopg
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from app import service
from app.db.pool import get_ro_pool
from app.service.errors import ServiceError, ValidationError

UTC = timezone.utc
T0 = datetime(2027, 6, 1, 9, 0, tzinfo=UTC)


def _count(admin_conn, table: str) -> int:
    return admin_conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]  # static names only


def _query_audits(admin_conn):
    return admin_conn.execute(
        "SELECT * FROM audit_log WHERE entity_type = 'readonly_query' ORDER BY id"
    ).fetchall()


def _book(user, start=T0, title="Standup"):
    return service.book(
        {"organizer_id": user, "title": title, "start": start, "end": start + timedelta(minutes=30)},
        actor="test",
    )


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class TestService:
    def test_select_with_params(self, make_user, admin_conn):
        alice = make_user("alice")
        _book(alice)
        r = service.run_readonly_query(
            {"sql": "SELECT id, title, during FROM appointments WHERE organizer_id = $1", "params": [str(alice)]},
            actor="test",
        )
        assert r.row_count == 1 and r.truncated is False
        assert r.columns == ["id", "title", "during"]
        row = r.rows[0]
        assert row["title"] == "Standup"
        assert row["during"]["bounds"] == "[)"
        assert row["during"]["lower"] == T0.isoformat()
        json.dumps(r.model_dump(mode="json"))  # fully JSON-safe

    def test_truncated_flag(self, make_user):
        alice = make_user("alice")
        for i in range(5):
            _book(alice, start=T0 + timedelta(hours=i))
        r = service.run_readonly_query({"sql": "SELECT id FROM appointments", "max_rows": 3}, actor="test")
        assert r.row_count == 3 and r.truncated is True and r.max_rows == 3
        assert r.executed_sql.endswith("LIMIT 4")

        exact = service.run_readonly_query({"sql": "SELECT id FROM appointments", "max_rows": 5}, actor="test")
        assert exact.row_count == 5 and exact.truncated is False

    def test_injection_text_in_params_is_just_a_value(self, make_user, admin_conn):
        make_user("alice")
        payload = "x' OR '1'='1"
        r = service.run_readonly_query(
            {"sql": "SELECT id FROM users WHERE display_name = $1", "params": [payload]}, actor="test"
        )
        assert r.row_count == 0
        r = service.run_readonly_query({"sql": "SELECT $1::text AS v", "params": ["'; DROP TABLE users; --"]}, actor="test")
        assert r.rows == [{"v": "'; DROP TABLE users; --"}]
        assert _count(admin_conn, "users") == 1

    @pytest.mark.parametrize("sql, reason", [
        ("DELETE FROM users", "not_select"),
        ("SELECT 1; DELETE FROM users", "multiple_statements"),
        ("WITH d AS (DELETE FROM users RETURNING *) SELECT * FROM d", "write_statement"),
        ("SELECT * FROM audit_log", "table_not_allowed"),
        ("SELECT pg_sleep(5)", "forbidden_function"),
    ])
    def test_rejections_are_structured_and_audited(self, make_user, admin_conn, sql, reason):
        make_user("alice")
        with pytest.raises(ValidationError) as info:
            service.run_readonly_query({"sql": sql}, actor="test")
        assert info.value.code == "query_rejected"
        assert info.value.details == {"reason": reason}
        assert _count(admin_conn, "users") == 1
        (audit,) = _query_audits(admin_conn)
        assert audit["action"] == "readonly_query.run"
        assert audit["after"]["sql"] == sql
        assert audit["after"]["status"] == "error"
        assert audit["after"]["error_code"] == "query_rejected"

    def test_success_is_audited_with_query_text_and_row_count(self, make_user, admin_conn):
        make_user("a"), make_user("b")
        service.run_readonly_query({"sql": "SELECT id FROM users WHERE id <> $1", "params": ["00000000-0000-0000-0000-000000000000"]}, actor="tester")
        (audit,) = _query_audits(admin_conn)
        assert audit["actor"] == "tester"
        assert audit["after"]["sql"] == "SELECT id FROM users WHERE id <> $1"
        assert audit["after"]["row_count"] == 2
        assert audit["after"]["param_count"] == 1
        assert audit["after"]["status"] == "ok"
        assert "00000000" not in json.dumps(audit["after"])  # parameter values are not logged

    def test_parameter_count_must_match(self):
        with pytest.raises(ValidationError) as info:
            service.run_readonly_query({"sql": "SELECT $1, $2", "params": ["a"]}, actor="test")
        assert info.value.details == {"reason": "parameter_count_mismatch"}
        with pytest.raises(ValidationError):
            service.run_readonly_query({"sql": "SELECT 1", "params": ["unused"]}, actor="test")

    @pytest.mark.parametrize("payload", [
        {},
        {"sql": ""},
        {"sql": 123},
        {"sql": "SELECT 1", "params": "not-a-list"},
        {"sql": "SELECT $1", "params": [{"nested": "object"}]},
        {"sql": "SELECT 1", "max_rows": 0},
        {"sql": "SELECT 1", "max_rows": 501},
        {"sql": "SELECT 1", "unknown": True},
    ])
    def test_invalid_arguments(self, payload):
        with pytest.raises(ValidationError) as info:
            service.run_readonly_query(payload, actor="test")
        assert info.value.code == "validation_error"

    def test_database_errors_are_structured(self):
        with pytest.raises(ValidationError) as info:
            service.run_readonly_query({"sql": "SELECT no_such_column FROM users"}, actor="test")
        assert info.value.code == "query_failed"
        assert info.value.details["sqlstate"] == "42703"

    def test_timeout(self):
        # A query the validator accepts but that runs too long.
        slow = (
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 100000000) "
            "SELECT count(*) FROM n"
        )
        with pytest.raises(ServiceError) as info:
            service.run_readonly_query({"sql": slow}, actor="test", timeout_ms=200)
        assert info.value.code == "timeout"


# ---------------------------------------------------------------------------
# Defense in depth: the read-only pool refuses writes even without the validator
# ---------------------------------------------------------------------------

class TestReadOnlyRole:
    @pytest.mark.parametrize("sql", [
        "INSERT INTO users (email, display_name) VALUES ('x@example.com', 'x')",
        "DELETE FROM users",
        "SELECT * FROM audit_log",
        "CREATE TABLE evil (id int)",
    ])
    def test_ro_pool_refuses(self, sql, admin_conn):
        with pytest.raises(psycopg.errors.Error) as info:
            with get_ro_pool().connection() as conn:
                conn.execute(sql)
        assert isinstance(info.value, (psycopg.errors.InsufficientPrivilege, psycopg.errors.ReadOnlySqlTransaction))

    def test_ro_session_is_read_only_by_default(self):
        with get_ro_pool().connection() as conn:
            assert conn.execute("SHOW default_transaction_read_only").fetchone() == {"default_transaction_read_only": "on"}
            assert conn.execute("SELECT current_user AS u").fetchone() == {"u": "app_ro"}


# ---------------------------------------------------------------------------
# REST and MCP
# ---------------------------------------------------------------------------

class TestRest:
    def test_success(self, client, make_user):
        alice = make_user("alice")
        r = client.post("/query", json={"sql": "SELECT id FROM users WHERE id = $1", "params": [str(alice)]})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["rows"] == [{"id": str(alice)}] and body["truncated"] is False

    def test_write_rejected(self, client, make_user, admin_conn):
        make_user("alice")
        r = client.post("/query", json={"sql": "DELETE FROM users"})
        assert r.status_code == 422
        err = r.json()["error"]
        assert err["type"] == "ValidationError" and err["code"] == "query_rejected"
        assert err["details"] == {"reason": "not_select"}
        assert _count(admin_conn, "users") == 1

    def test_invalid_args(self, client):
        r = client.post("/query", json={"sql": "SELECT 1", "max_rows": "lots"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"

    def test_needs_key(self, anon_client):
        assert anon_client.post("/query", json={"sql": "SELECT 1"}).status_code == 401


def _mcp(url, api_key, name, args):
    async def main():
        async with create_mcp_http_client(headers={"X-API-Key": api_key}) as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                return await client.call_tool(name, args)

    return anyio.run(main)


class TestMcp:
    def test_success(self, live_server, api_key, make_user):
        alice = make_user("alice")
        res = _mcp(f"{live_server}/mcp", api_key, "run_readonly_query",
                   {"sql": "SELECT display_name FROM users WHERE id = $1", "params": [str(alice)]})
        assert res.is_error is False
        assert res.structured_content["rows"] == [{"display_name": "alice"}]

    @pytest.mark.parametrize("sql, reason", [
        ("UPDATE users SET display_name = 'pwned'", "not_select"),
        ("SELECT 1; DROP TABLE users", "multiple_statements"),
        ("SELECT * FROM users FOR UPDATE", "locking_clause"),
    ])
    def test_rejected(self, live_server, api_key, make_user, admin_conn, sql, reason):
        make_user("alice")
        res = _mcp(f"{live_server}/mcp", api_key, "run_readonly_query", {"sql": sql})
        assert res.is_error is True
        err = res.structured_content["error"]
        assert err["code"] == "query_rejected" and err["details"] == {"reason": reason}
        assert admin_conn.execute("SELECT display_name FROM users").fetchone()["display_name"] == "alice"

    def test_invalid_args(self, live_server, api_key):
        res = _mcp(f"{live_server}/mcp", api_key, "run_readonly_query", {"sql": "SELECT 1", "max_rows": -1})
        assert res.is_error is True and res.structured_content["error"]["code"] == "validation_error"
