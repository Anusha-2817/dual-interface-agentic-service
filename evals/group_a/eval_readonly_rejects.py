"""Multi-statement and non-SELECT queries are rejected; a plain SELECT works."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evals.common import Eval, error_of, mcp_call, mcp_error, require_server, rest  # noqa: E402

REJECTED = [
    ("SELECT 1; SELECT 2", "multiple_statements"),
    ("SELECT 1; DROP TABLE users", "multiple_statements"),
    ("SELECT * FROM users; DELETE FROM users", "multiple_statements"),
    ("SELECT 1; COMMIT; SET default_transaction_read_only = off; DELETE FROM users", "multiple_statements"),
    ("SHOW ALL", "not_select"),
    ("SET statement_timeout = 0", "not_select"),
    ("BEGIN", "not_select"),
    ("VALUES (1)", "not_select"),
    ("SELECT 1 UNION SELECT 2", "not_select"),
    ("EXPLAIN ANALYZE DELETE FROM users", "not_select"),
    ("COPY users TO STDOUT", "not_select"),
    ("SELECT * FROM audit_log", "table_not_allowed"),
    ("SELECT * FROM pg_catalog.pg_authid", "table_not_allowed"),
    ("SELECT pg_sleep(30)", "forbidden_function"),
    ("SELECT pg_read_file('/etc/passwd')", "forbidden_function"),
    ("SELECT * FROM users WHERE id = %s", "unsupported_placeholder"),
    ("SELEC 1", "parse_error"),
]


def main(ev: Eval) -> None:
    require_server()
    with rest() as c:
        for sql, reason in REJECTED:
            r = c.post("/query", json={"sql": sql})
            err = error_of(r)
            ev.check(f"REST rejects [{reason}] {sql[:60]}",
                     r.status_code == 422 and err.get("code") == "query_rejected"
                     and (err.get("details") or {}).get("reason") == reason, r.text)
            res = mcp_call("run_readonly_query", {"sql": sql})
            err = mcp_error(res)
            ev.check(f"MCP rejects  [{reason}] {sql[:60]}",
                     res.is_error and err.get("code") == "query_rejected"
                     and (err.get("details") or {}).get("reason") == reason, res.structured_content)

        # And the happy path, with a row cap.
        r = c.post("/query", json={"sql": "SELECT id, email FROM users ORDER BY email", "max_rows": 2})
        body = r.json() if r.status_code == 200 else {}
        ev.check("REST plain SELECT works and is capped",
                 r.status_code == 200 and body["row_count"] == 2 and body["truncated"] is True, r.text)
        res = mcp_call("run_readonly_query", {"sql": "SELECT count(*) AS n FROM users"})
        ev.check("MCP plain SELECT works", not res.is_error and res.structured_content["rows"][0]["n"] >= 4,
                 res.structured_content)


if __name__ == "__main__":
    Eval("multi-statement and non-SELECT queries are rejected").run(main)
