"""A missing or wrong API key is rejected on REST and MCP; public paths stay open."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import httpx  # noqa: E402

from evals.common import API_KEY, BASE_URL, Eval, error_of, mcp_list_tools, require_server  # noqa: E402

PROTECTED = [
    ("GET", "/appointments", None),
    ("POST", "/appointments", {"title": "x"}),
    ("GET", "/appointments/00000000-0000-0000-0000-000000000000", None),
    ("POST", "/query", {"sql": "SELECT 1"}),
    ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
]
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def main(ev: Eval) -> None:
    require_server()
    bad_keys = [
        ("missing", None, "missing_api_key"),
        ("empty", "", "missing_api_key"),
        ("wrong", "wrong-key", "invalid_api_key"),
        ("truncated", API_KEY[:-1], "invalid_api_key"),
        ("with suffix", API_KEY + "x", "invalid_api_key"),
    ]
    with httpx.Client(base_url=BASE_URL, timeout=15) as c:
        for label, key, code in bad_keys:
            for method, path, body in PROTECTED:
                headers = dict(MCP_HEADERS) if path == "/mcp" else {}
                if key is not None:
                    headers["X-API-Key"] = key
                r = c.request(method, path, json=body, headers=headers)
                err = error_of(r)
                ev.check(f"{label} key: {method} {path} -> 401 {code}",
                         r.status_code == 401 and err.get("code") == code and err.get("type") == "AuthError", r.text)

        r = c.get("/appointments", params={"api_key": API_KEY})
        ev.check("key in the query string is not accepted", r.status_code == 401, r.text)
        r = c.get("/appointments", headers={"Authorization": f"Bearer {API_KEY}"})
        ev.check("key as a bearer token is not accepted", r.status_code == 401, r.text)

        for path in ("/health", "/docs", "/openapi.json"):
            r = c.get(path)
            ev.check(f"{path} is public", r.status_code == 200, r.text[:200])
        r = c.get("/redoc")
        ev.check("other paths stay protected (/redoc)", r.status_code == 401, r.text[:200])

        r = c.get("/appointments", headers={"X-API-Key": API_KEY})
        ev.check("the right key works on REST", r.status_code == 200, r.text[:200])

    try:
        tools = mcp_list_tools(api_key="wrong-key")
        ev.check("MCP client with a wrong key is refused", False, tools)
    except Exception:
        ev.check("MCP client with a wrong key is refused", True)
    tools = mcp_list_tools()
    ev.check("the right key works on MCP", "book_appointment" in tools and "run_readonly_query" in tools, tools)


if __name__ == "__main__":
    Eval("API key is required").run(main)
