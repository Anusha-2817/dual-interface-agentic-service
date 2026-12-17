"""Unit tests for app.guardrails.sql_validator: many hostile queries, no database."""

from __future__ import annotations

import pytest

from app.guardrails.sql_validator import (
    MAX_SQL_LENGTH,
    QueryRejected,
    validate_select,
)


@pytest.fixture(autouse=True)
def clean_db():
    """Override the DB-cleaning fixture: these tests never touch the database."""
    yield


def _reason(sql: str, **kw) -> str:
    with pytest.raises(QueryRejected) as info:
        validate_select(sql, **kw)
    return info.value.reason


# ---------------------------------------------------------------------------
# Accepted
# ---------------------------------------------------------------------------

ACCEPTED = [
    "SELECT 1",
    "SELECT 1;",
    "select id, email from users",
    "SELECT * FROM public.users",
    "SELECT * FROM users WHERE id = $1",
    "SELECT * FROM users WHERE email LIKE 'a%' AND display_name = $1",
    "SELECT u.email, count(*) FROM users u JOIN appointments a ON a.organizer_id = u.id GROUP BY u.email",
    "SELECT * FROM appointments a LEFT JOIN appointment_members m ON m.appointment_id = a.id",
    "WITH busy AS (SELECT organizer_id FROM appointments WHERE status = 'scheduled') SELECT * FROM busy",
    "SELECT * FROM users WHERE id IN (SELECT user_id FROM appointment_members)",
    "SELECT * FROM (SELECT id FROM users UNION ALL SELECT id FROM appointments) s",
    "SELECT lower(during), upper(during) FROM appointments WHERE during && tstzrange($1, $2, '[)')",
    "SELECT date_trunc('day', created_at), now(), coalesce(description, '') FROM appointments",
    "SELECT EXISTS (SELECT 1 FROM users WHERE email = $1)",
    "SELECT 'DROP TABLE users; --' AS harmless_text",
    "SELECT 'pg_sleep(10)' AS also_just_text",
    "SELECT * FROM users ORDER BY created_at DESC LIMIT 10 OFFSET 5",
    "/* a comment */ SELECT 1",
    "TABLE users",  # Postgres shorthand for SELECT * FROM users
    "SELECT 1 -- trailing comment",
    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 5) SELECT * FROM n",
]


@pytest.mark.parametrize("sql", ACCEPTED)
def test_accepts_plain_selects(sql):
    q = validate_select(sql)
    assert q.sql.upper().lstrip().startswith(("SELECT", "WITH", "/*"))
    assert " LIMIT " in q.sql.upper()


def test_parameters_are_counted_and_kept_as_placeholders():
    q = validate_select("SELECT * FROM users WHERE id = $1 OR email = $2")
    assert q.param_count == 2
    assert "$1" in q.sql and "$2" in q.sql


def test_value_never_appears_in_sql():
    # Values are passed separately; the validator only ever sees placeholders.
    q = validate_select("SELECT * FROM users WHERE email = $1")
    assert "@" not in q.sql


# ---------------------------------------------------------------------------
# LIMIT cap
# ---------------------------------------------------------------------------

def test_limit_is_added_when_missing():
    q = validate_select("SELECT * FROM users", max_rows=100)
    assert q.limit == 101 and q.sql.endswith("LIMIT 101")


def test_limit_above_cap_is_lowered():
    q = validate_select("SELECT * FROM users LIMIT 100000", max_rows=50)
    assert q.limit == 51 and "100000" not in q.sql


def test_limit_all_is_capped():
    q = validate_select("SELECT * FROM users LIMIT ALL", max_rows=10)
    assert q.limit == 11 and "ALL" not in q.sql.upper().split("LIMIT")[-1]


def test_small_limit_is_kept():
    q = validate_select("SELECT * FROM users LIMIT 3", max_rows=100)
    assert q.limit == 3 and q.sql.endswith("LIMIT 3")


@pytest.mark.parametrize("sql", [
    "SELECT * FROM users LIMIT $1",
    "SELECT * FROM users LIMIT (SELECT 1000000)",
    "SELECT * FROM users LIMIT 5 + 100000",
    "SELECT * FROM users LIMIT '100000'",
])
def test_non_literal_limit_is_rejected(sql):
    assert _reason(sql) == "invalid_limit"


def test_fetch_first_is_rejected():
    assert _reason("SELECT * FROM users FETCH FIRST 100000 ROWS ONLY") == "fetch_not_supported"


def test_inner_limit_does_not_bypass_outer_cap():
    q = validate_select("SELECT * FROM (SELECT * FROM users LIMIT 100000) s", max_rows=10)
    assert q.limit == 11 and q.sql.endswith("LIMIT 11")


# ---------------------------------------------------------------------------
# Multiple statements and non-SELECT statements
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT 1; SELECT 2",
    "SELECT 1; DROP TABLE users",
    "SELECT * FROM users; DELETE FROM users",
    "SELECT 1;;SELECT 2",
    "SELECT 1; COMMIT; DROP TABLE users",
    "SELECT * FROM users WHERE id = '1'; UPDATE users SET email = 'x'; --'",
])
def test_multiple_statements_rejected(sql):
    assert _reason(sql) == "multiple_statements"


@pytest.mark.parametrize("sql", [
    "INSERT INTO users (email, display_name) VALUES ('a@b.c', 'x')",
    "UPDATE users SET display_name = 'x'",
    "DELETE FROM appointments",
    "MERGE INTO users u USING users v ON u.id = v.id WHEN MATCHED THEN DELETE",
    "TRUNCATE users",
    "DROP TABLE users",
    "CREATE TABLE evil (id int)",
    "ALTER TABLE users ADD COLUMN x int",
    "CREATE FUNCTION f() RETURNS int AS 'select 1' LANGUAGE sql",
    "GRANT ALL ON users TO PUBLIC",
    "COPY users TO '/tmp/users.csv'",
    "COPY users FROM PROGRAM 'id'",
    "SET statement_timeout = 0",
    "SET ROLE postgres",
    "RESET ALL",
    "SHOW ALL",
    "BEGIN",
    "COMMIT",
    "VACUUM users",
    "ANALYZE users",
    "EXPLAIN ANALYZE DELETE FROM users",
    "DO $$ BEGIN DELETE FROM users; END $$",
    "CALL some_procedure()",
    "LISTEN x",
    "NOTIFY x",
    "LOCK TABLE users",
    "PREPARE p AS DELETE FROM users",
    "EXECUTE p",
    "DECLARE c CURSOR FOR SELECT * FROM users",
    "VALUES (1)",
    "SELECT 1 UNION SELECT 2",
    "REFRESH MATERIALIZED VIEW v",
])
def test_non_select_rejected(sql):
    assert _reason(sql) in {
        "not_select", "write_statement", "ddl_statement", "forbidden_statement", "parse_error",
    }


# ---------------------------------------------------------------------------
# Writes hidden inside a SELECT
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sql, reason", [
    ("WITH d AS (DELETE FROM users RETURNING *) SELECT * FROM d", "write_statement"),
    ("WITH u AS (UPDATE users SET email = 'x' RETURNING id) SELECT * FROM u", "write_statement"),
    ("WITH i AS (INSERT INTO users (email, display_name) VALUES ('a@b', 'x') RETURNING id) SELECT * FROM i",
     "write_statement"),
    ("WITH a AS (SELECT 1), d AS (DELETE FROM appointments RETURNING id) SELECT * FROM a", "write_statement"),
    ("SELECT * INTO stolen FROM users", "select_into"),
    ("SELECT * INTO TEMP stolen FROM users", "select_into"),
    ("SELECT * FROM users FOR UPDATE", "locking_clause"),
    ("SELECT * FROM users FOR NO KEY UPDATE", "locking_clause"),
    ("SELECT * FROM users FOR SHARE", "locking_clause"),
    ("SELECT * FROM users FOR KEY SHARE", "locking_clause"),
    ("SELECT * FROM users FOR UPDATE NOWAIT", "locking_clause"),
    ("SELECT * FROM users FOR UPDATE SKIP LOCKED", "locking_clause"),
    ("SELECT * FROM (SELECT * FROM users FOR UPDATE) s", "locking_clause"),
])
def test_hidden_writes_and_locks_rejected(sql, reason):
    assert _reason(sql) == reason


# ---------------------------------------------------------------------------
# Dangerous functions
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT pg_sleep(10)",
    "SELECT PG_SLEEP(10)",
    'SELECT "pg_sleep"(10)',
    "SELECT pg_catalog.pg_sleep(10)",
    "SELECT pg_sleep_for('10 seconds')",
    "SELECT * FROM users WHERE pg_sleep(1) IS NOT NULL",
    "SELECT (SELECT pg_sleep(1))",
    "SELECT * FROM users ORDER BY pg_sleep(1)",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT pg_read_binary_file('/etc/passwd')",
    "SELECT pg_ls_dir('.')",
    "SELECT pg_stat_file('postgresql.conf')",
    "SELECT set_config('statement_timeout', '0', false)",
    "SELECT current_setting('data_directory')",
    "SELECT dblink('host=evil', 'select 1')",
    "SELECT dblink_exec('host=evil', 'drop table users')",
    "SELECT lo_import('/etc/passwd')",
    "SELECT lo_export(1, '/tmp/x')",
    "SELECT query_to_xml('delete from users returning *', true, false, '')",
    "SELECT table_to_xml('users', true, false, '')",
    "SELECT database_to_xml(true, false, '')",
    "SELECT ts_stat('delete from users returning null::tsvector')",
    "SELECT nextval('users_id_seq')",
    "SELECT setval('x', 1)",
    "SELECT pg_terminate_backend(1)",
    "SELECT pg_cancel_backend(1)",
    "SELECT pg_reload_conf()",
    "SELECT pg_advisory_lock(1)",
    "SELECT pg_notify('ch', 'x')",
    "SELECT txid_current()",
    "SELECT version()",
    "SELECT inet_server_addr()",
    "SELECT email FROM users WHERE length(pg_read_file('/etc/passwd')) > 0",
])
def test_dangerous_functions_rejected(sql):
    assert _reason(sql) == "forbidden_function"


@pytest.mark.parametrize("sql", [
    "SELECT * FROM pg_sleep(10)",
    "SELECT * FROM dblink('host=evil', 'select 1') AS t(a int)",
    "SELECT * FROM generate_series(1, 1000000000)",
    "SELECT * FROM pg_ls_dir('.') AS f",
])
def test_functions_in_from_rejected(sql):
    assert _reason(sql) in {"table_function", "forbidden_function"}


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT * FROM audit_log",
    "SELECT * FROM messages",
    "SELECT * FROM conversations",
    "SELECT * FROM agent_steps",
    "SELECT * FROM idempotency_keys",
    "SELECT * FROM pg_user",
    "SELECT * FROM pg_shadow",
    "SELECT * FROM pg_catalog.pg_authid",
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM other_schema.users",
    "SELECT * FROM otherdb.public.users",
    "SELECT * FROM users u JOIN audit_log a ON true",
    "SELECT * FROM users WHERE id IN (SELECT entity_id FROM audit_log)",
    "SELECT (SELECT count(*) FROM pg_stat_activity)",
    "WITH x AS (SELECT * FROM audit_log) SELECT * FROM x",
])
def test_disallowed_tables_rejected(sql):
    assert _reason(sql) == "table_not_allowed"


def test_cte_named_like_a_table_cannot_reach_a_disallowed_one():
    # The CTE name is fine; what it reads is still checked.
    assert _reason("WITH users AS (SELECT * FROM audit_log) SELECT * FROM users") == "table_not_allowed"


# ---------------------------------------------------------------------------
# Parameters and odd input
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT * FROM users WHERE id = %s",
    "SELECT * FROM users WHERE id = %(id)s",
    "SELECT * FROM users WHERE id = :id",
    "SELECT * FROM users WHERE id = ?",
])
def test_non_positional_placeholders_rejected(sql):
    assert _reason(sql) in {"unsupported_placeholder", "parse_error"}


def test_parameter_out_of_range_rejected():
    assert _reason("SELECT $0") == "invalid_parameter"
    assert _reason("SELECT $51") == "invalid_parameter"


@pytest.mark.parametrize("sql", ["", "   ", ";", "-- only a comment"])
def test_empty_rejected(sql):
    assert _reason(sql) in {"empty_query", "multiple_statements", "parse_error"}


def test_too_long_rejected():
    assert _reason("SELECT 1 " + " " * MAX_SQL_LENGTH) == "query_too_long"


def test_nul_byte_rejected():
    assert _reason("SELECT 1\x00; DROP TABLE users") == "invalid_characters"


@pytest.mark.parametrize("sql", [
    "SELEC 1",
    "SELECT * FROM",
    "SELECT 'unterminated",
    "SELECT * FROM users WHERE (",
])
def test_garbage_rejected(sql):
    assert _reason(sql) == "parse_error"


def test_non_string_rejected():
    with pytest.raises(QueryRejected):
        validate_select(None)  # type: ignore[arg-type]


def test_bad_max_rows_is_a_programming_error():
    with pytest.raises(ValueError):
        validate_select("SELECT 1", max_rows=0)
