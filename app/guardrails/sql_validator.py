"""Validation for the read-only query tool, using sqlglot's Postgres parser.

A query is accepted only if it is exactly one plain SELECT that:
  * reads only the allowed tables (users, appointments, appointment_members),
    directly or through CTEs and subqueries, in schema public or unqualified;
  * contains no data-changing or DDL statement anywhere (INSERT/UPDATE/DELETE/
    MERGE in a CTE, SELECT INTO, COPY, SET, ...);
  * has no locking clause (FOR UPDATE / FOR SHARE / ...);
  * calls no dangerous function (pg_sleep, pg_read_file, set_config, dblink,
    lo_import, query_to_xml, nextval, ...) and no table function in FROM;
  * uses only PostgreSQL positional parameters ($1, $2, ...) for values.

The parsed tree is then given a LIMIT of at most `max_rows + 1` (one extra row
lets the caller tell whether the result was truncated), and the SQL that runs
is generated from that tree. So the database executes what the validator
understood, not the raw text. The generated SQL is parsed and checked once more
before it is returned.

This is the first layer only. The query also runs under the SELECT-only role
app_ro, in a READ ONLY transaction, with a statement timeout.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

__all__ = [
    "ALLOWED_TABLES",
    "DEFAULT_MAX_ROWS",
    "MAX_SQL_LENGTH",
    "QueryRejected",
    "ValidatedQuery",
    "validate_select",
]

ALLOWED_TABLES = frozenset({"users", "appointments", "appointment_members"})
ALLOWED_SCHEMAS = frozenset({"", "public"})
DEFAULT_MAX_ROWS = 100
MAX_SQL_LENGTH = 10_000
MAX_PARAMS = 50

# Statement and clause types that must not appear anywhere in the tree.
_FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.DML,            # INSERT, UPDATE, DELETE, MERGE, COPY
    exp.DDL,            # CREATE ...
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Copy,
    exp.Create, exp.Drop, exp.Alter, exp.TruncateTable,
    exp.Command,        # anything sqlglot could not parse (SHOW, VACUUM, DO, ...)
    exp.Set, exp.Transaction, exp.Commit, exp.Rollback,
    exp.Into,           # SELECT ... INTO new_table
    exp.Lock,           # FOR UPDATE / FOR NO KEY UPDATE / FOR SHARE / FOR KEY SHARE
)

# Functions that sleep, touch the file system or the network, run SQL from a
# string, change settings or sequences, take locks, signal backends, or read
# server internals. Names are compared case-insensitively, schema ignored.
_DENIED_FUNCTIONS = frozenset({
    "set_config", "current_setting",
    "dblink", "dblink_exec", "dblink_connect", "dblink_open", "dblink_send_query",
    "query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema",
    "cursor_to_xml", "cursor_to_xmlschema", "ts_stat",
    "nextval", "setval", "currval", "lastval",
    "inet_server_addr", "inet_server_port", "inet_client_addr", "inet_client_port",
    "version", "current_version",
})
_DENIED_PREFIXES = (
    "pg_",        # pg_sleep, pg_read_file, pg_ls_dir, pg_terminate_backend, pg_advisory_lock, ...
    "dblink",
    "lo_",        # large objects: lo_import, lo_export, lo_get, ...
    "txid_", "binary_upgrade_", "brin_", "gin_",
)
_DENIED_SUBSTRINGS = ("_to_xml",)  # table_to_xml, schema_to_xml, database_to_xml, ...


class QueryRejected(ValueError):
    """The query is not an acceptable read-only SELECT.

    `reason` is a stable machine-readable code; the message is for humans.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class ValidatedQuery:
    sql: str                 # SQL to execute, generated from the checked tree
    param_count: int         # highest $n used (0 if none)
    limit: int               # LIMIT applied to the query
    max_rows: int            # rows the caller may return; limit == max_rows + 1 means "probe"


def validate_select(sql: str, *, max_rows: int = DEFAULT_MAX_ROWS) -> ValidatedQuery:
    """Check `sql` and return the query to run, or raise QueryRejected."""
    if not isinstance(max_rows, int) or isinstance(max_rows, bool) or max_rows < 1:
        raise ValueError("max_rows must be a positive integer")
    tree = _parse_single_select(sql)
    _check_tree(tree)
    limit = _apply_limit(tree, max_rows)
    out = tree.sql(dialect="postgres", normalize_functions=False)

    # Defense in depth: what we generated must pass the same checks.
    again = _parse_single_select(out)
    _check_tree(again)
    if out != again.sql(dialect="postgres", normalize_functions=False):
        raise QueryRejected("unstable_sql", "the query could not be normalised safely")

    return ValidatedQuery(sql=out, param_count=_param_count(tree), limit=limit, max_rows=max_rows)


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def _parse_single_select(sql: str) -> exp.Select:
    if not isinstance(sql, str) or not sql.strip():
        raise QueryRejected("empty_query", "the query is empty")
    if len(sql) > MAX_SQL_LENGTH:
        raise QueryRejected("query_too_long", f"the query is longer than {MAX_SQL_LENGTH} characters")
    if "\x00" in sql:
        raise QueryRejected("invalid_characters", "the query contains a NUL character")
    try:
        statements = sqlglot.parse(sql, read="postgres", error_level=sqlglot.ErrorLevel.RAISE)
    except SqlglotError as exc:
        raise QueryRejected("parse_error", f"the query could not be parsed: {_first_line(exc)}") from None
    # A trailing ";" yields no extra statement; anything else counts.
    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        raise QueryRejected(
            "multiple_statements",
            f"exactly one statement is allowed, got {len(statements)}",
        )
    tree = statements[0]
    if not isinstance(tree, exp.Select):
        raise QueryRejected(
            "not_select",
            f"only a plain SELECT is allowed, got {type(tree).__name__.upper()}",
        )
    return tree


def _check_tree(tree: exp.Select) -> None:
    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}

    for node in tree.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise QueryRejected(_forbidden_reason(node), _forbidden_message(node))

        if isinstance(node, exp.Placeholder):
            raise QueryRejected(
                "unsupported_placeholder",
                "use PostgreSQL positional parameters ($1, $2, ...) for values",
            )

        if isinstance(node, exp.Parameter):
            _check_parameter(node)

        if isinstance(node, exp.Func):
            _check_function(node)

        if isinstance(node, exp.Table):
            _check_table(node, cte_names)

    if tree.args.get("fetch") is not None:
        raise QueryRejected("fetch_not_supported", "use LIMIT instead of FETCH FIRST")


def _forbidden_reason(node: exp.Expression) -> str:
    if isinstance(node, exp.Into):
        return "select_into"
    if isinstance(node, exp.Lock):
        return "locking_clause"
    if isinstance(node, (exp.DML, exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Copy)):
        return "write_statement"
    if isinstance(node, (exp.DDL, exp.Create, exp.Drop, exp.Alter, exp.TruncateTable)):
        return "ddl_statement"
    return "forbidden_statement"


def _forbidden_message(node: exp.Expression) -> str:
    if isinstance(node, exp.Into):
        return "SELECT ... INTO is not allowed"
    if isinstance(node, exp.Lock):
        return "locking clauses (FOR UPDATE, FOR SHARE, ...) are not allowed"
    if isinstance(node, exp.Command):
        return f"{str(node.this).upper()} statements are not allowed"
    return f"{type(node).__name__.upper()} is not allowed in a read-only query"


def _check_parameter(node: exp.Parameter) -> None:
    name = node.name
    if not name.isdigit() or int(name) < 1 or int(name) > MAX_PARAMS:
        raise QueryRejected(
            "invalid_parameter",
            f"parameters must be $1 to ${MAX_PARAMS}",
        )


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    return node.sql_name().lower()


def _check_function(node: exp.Func) -> None:
    name = _function_name(node)
    if (
        name in _DENIED_FUNCTIONS
        or name.startswith(_DENIED_PREFIXES)
        or any(s in name for s in _DENIED_SUBSTRINGS)
    ):
        raise QueryRejected("forbidden_function", f"the function {name}() is not allowed")


def _check_table(node: exp.Table, cte_names: set[str]) -> None:
    if not isinstance(node.this, exp.Identifier):
        # e.g. FROM pg_sleep(1), FROM generate_series(...), FROM dblink(...)
        raise QueryRejected("table_function", "functions are not allowed in FROM; select from a table")
    name = node.name.lower()
    schema = (node.db or "").lower()
    if node.catalog:
        raise QueryRejected("table_not_allowed", f"cross-database reference {node.sql()} is not allowed")
    if not schema and name in cte_names:
        return
    if schema not in ALLOWED_SCHEMAS or name not in ALLOWED_TABLES:
        qualified = f"{schema}.{name}" if schema else name
        raise QueryRejected(
            "table_not_allowed",
            f"table {qualified} is not allowed; allowed tables: {', '.join(sorted(ALLOWED_TABLES))}",
        )


def _apply_limit(tree: exp.Select, max_rows: int) -> int:
    """Cap the outer LIMIT at max_rows + 1 and return the LIMIT in force."""
    probe = max_rows + 1
    limit = tree.args.get("limit")
    if limit is None:
        tree.limit(probe, copy=False)
        return probe
    if isinstance(limit, exp.Fetch):
        raise QueryRejected("fetch_not_supported", "use LIMIT instead of FETCH FIRST")
    value = limit.expression
    if isinstance(value, exp.Var) and value.name.upper() == "ALL":
        tree.limit(probe, copy=False)
        return probe
    if not (isinstance(value, exp.Literal) and not value.is_string and value.this.isdigit()):
        raise QueryRejected("invalid_limit", "LIMIT must be a non-negative integer literal")
    requested = int(value.this)
    if requested <= max_rows:
        return requested
    tree.limit(probe, copy=False)
    return probe


def _param_count(tree: exp.Select) -> int:
    return max((int(p.name) for p in tree.find_all(exp.Parameter)), default=0)


def _first_line(exc: Exception) -> str:
    return str(exc).strip().splitlines()[0][:200] if str(exc).strip() else type(exc).__name__
