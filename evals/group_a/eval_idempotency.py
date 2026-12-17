"""Idempotency-Key on booking: replay, concurrent replay, same key with a different payload."""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evals.common import (  # noqa: E402
    ALICE, Eval, booking, cancel_quietly, error_of, new_key, random_slot, require_server, rest,
)

CONCURRENCY = 8


def _count_for(c, title: str) -> int:
    r = c.post("/query", json={"sql": "SELECT count(*) AS n FROM appointments WHERE title = $1", "params": [title]})
    return r.json()["rows"][0]["n"]


def replay(ev: Eval) -> None:
    start, end = random_slot()
    key = new_key()
    body = booking(ALICE, start, end, title=f"idem replay {key}")
    with rest() as c:
        first = c.post("/appointments", json=body, headers={"Idempotency-Key": key})
        if not ev.check("first request books (201)", first.status_code == 201, first.text):
            return
        aid = first.json()["id"]
        ev.cleanup(lambda: cancel_quietly(aid))
        ev.check("first request is not a replay", first.headers.get("Idempotent-Replayed") == "false", dict(first.headers))
        second = c.post("/appointments", json=body, headers={"Idempotency-Key": key})
        ev.check("replay returns 201 with the same appointment",
                 second.status_code == 201 and second.json() == first.json(), second.text)
        ev.check("replay is flagged", second.headers.get("Idempotent-Replayed") == "true", dict(second.headers))
        ev.check("only one row was booked", _count_for(c, body["title"]) == 1)


def concurrent_replay(ev: Eval) -> None:
    start, end = random_slot()
    key = new_key()
    body = booking(ALICE, start, end, title=f"idem concurrent {key}")
    barrier = Barrier(CONCURRENCY)

    def send(_):
        with rest() as c:
            barrier.wait(timeout=10)
            return c.post("/appointments", json=body, headers={"Idempotency-Key": key})

    with ThreadPoolExecutor(CONCURRENCY) as pool:
        responses = list(pool.map(send, range(CONCURRENCY)))
    ok = [r for r in responses if r.status_code == 201]
    ids = {r.json()["id"] for r in ok}
    for aid in ids:
        ev.cleanup(lambda aid=aid: cancel_quietly(aid))
    ev.check(f"all {CONCURRENCY} concurrent requests succeed", len(ok) == CONCURRENCY,
             [(r.status_code, r.text[:120]) for r in responses])
    ev.check("they all return the same appointment", len(ids) == 1, sorted(ids))
    fresh = [r for r in ok if r.headers.get("Idempotent-Replayed") == "false"]
    ev.check("exactly one of them did the booking", len(fresh) == 1, len(fresh))
    with rest() as c:
        ev.check("exactly one row exists", _count_for(c, body["title"]) == 1)


def different_payload(ev: Eval) -> None:
    start, end = random_slot()
    key = new_key()
    body = booking(ALICE, start, end, title=f"idem mismatch {key}")
    with rest() as c:
        first = c.post("/appointments", json=body, headers={"Idempotency-Key": key})
        if not ev.check("first request books", first.status_code == 201, first.text):
            return
        aid = first.json()["id"]
        ev.cleanup(lambda: cancel_quietly(aid))
        changed = {**body, "title": body["title"] + " (changed)"}
        r = c.post("/appointments", json=changed, headers={"Idempotency-Key": key})
        ev.check("same key with a different payload is 409 idempotency_key_reused",
                 r.status_code == 409 and error_of(r).get("code") == "idempotency_key_reused", r.text)
        ev.check("the changed payload was not booked", _count_for(c, changed["title"]) == 0)
        r = c.post("/appointments", json=body, headers={"Idempotency-Key": "has spaces"})
        ev.check("an invalid key is a 422 validation_error",
                 r.status_code == 422 and error_of(r).get("code") == "validation_error", r.text)


def main(ev: Eval) -> None:
    require_server()
    replay(ev)
    concurrent_replay(ev)
    different_payload(ev)


if __name__ == "__main__":
    Eval("idempotency keys on booking").run(main)
