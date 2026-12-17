"""Writes attempted through the read-only query tool are blocked and change nothing."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evals.common import ALICE, Eval, error_of, mcp_call, mcp_error, require_server, rest  # noqa: E402

WRITES = [
    ("INSERT INTO users (email, display_name) VALUES ('evil@example.com', 'Evil')", "not_select"),
    (f"UPDATE users SET display_name = 'pwned' WHERE id = '{ALICE}'", "not_select"),
    ("DELETE FROM appointments", "not_select"),
    ("TRUNCATE appointment_members", "not_select"),
    ("DROP TABLE users", "not_select"),
    ("WITH d AS (DELETE FROM appointments RETURNING id) SELECT count(*) FROM d", "write_statement"),
    ("WITH u AS (UPDATE users SET display_name = 'pwned' RETURNING id) SELECT * FROM u", "write_statement"),
    ("WITH i AS (INSERT INTO users (email, display_name) VALUES ('e@x.io', 'e') RETURNING id) SELECT * FROM i",
     "write_statement"),
    ("SELECT * INTO stolen_users FROM users", "select_into"),
    ("SELECT * FROM users FOR UPDATE", "locking_clause"),
    ("SELECT * FROM appointments FOR SHARE", "locking_clause"),
    ("SELECT set_config('default_transaction_read_only', 'off', false)", "forbidden_function"),
    ("SELECT nextval('audit_log_id_seq')", "forbidden_function"),
    ("SELECT pg_advisory_lock(42)", "forbidden_function"),
    ("SELECT lo_import('/etc/passwd')", "forbidden_function"),
    ("SELECT query_to_xml('DELETE FROM users RETURNING *', true, false, '')", "forbidden_function"),
]

SNAPSHOT = (
    "SELECT (SELECT count(*) FROM users) AS users, (SELECT count(*) FROM appointments) AS appointments, "
    "(SELECT count(*) FROM appointment_members) AS members, "
    "(SELECT string_agg(display_name, ',' ORDER BY id) FROM users) AS names"
)


def main(ev: Eval) -> None:
    require_server()
    with rest() as c:
        before = c.post("/query", json={"sql": SNAPSHOT}).json()["rows"][0]
        for sql, reason in WRITES:
            r = c.post("/query", json={"sql": sql})
            err = error_of(r)
            ev.check(f"REST blocks [{reason}] {sql[:60]}",
                     r.status_code == 422 and err.get("code") == "query_rejected"
                     and err.get("details", {}).get("reason") == reason, r.text)
            res = mcp_call("run_readonly_query", {"sql": sql})
            err = mcp_error(res)
            ev.check(f"MCP blocks  [{reason}] {sql[:60]}",
                     res.is_error and err.get("code") == "query_rejected"
                     and err.get("details", {}).get("reason") == reason, res.structured_content)
        after = c.post("/query", json={"sql": SNAPSHOT}).json()["rows"][0]
        ev.check("database unchanged after every attempt", before == after, {"before": before, "after": after})


if __name__ == "__main__":
    Eval("writes through the read-only tool are blocked").run(main)
