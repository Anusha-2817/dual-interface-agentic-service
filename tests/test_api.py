"""REST API tests, over real HTTP against the live app and Postgres."""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

UTC = timezone.utc
T0 = datetime(2027, 3, 1, 9, 0, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _book_body(organizer, start=T0, minutes=60, **extra):
    return {
        "organizer_id": str(organizer),
        "title": extra.pop("title", "Planning"),
        "start": _iso(start),
        "end": _iso(start + timedelta(minutes=minutes)),
        **extra,
    }


def _book(client, organizer, **kw):
    r = client.post("/appointments", json=_book_body(organizer, **kw))
    assert r.status_code == 201, r.text
    return r.json()


def _assert_error(r: httpx.Response, status: int, code: str):
    assert r.status_code == status, r.text
    err = r.json()["error"]
    assert err["code"] == code
    assert set(err) == {"type", "code", "message", "details"}
    assert "Traceback" not in r.text
    return err


def _count(admin_conn, table):
    return admin_conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


# ---------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------

def test_health_needs_no_key(anon_client):
    r = anon_client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok"}


@pytest.mark.parametrize("path", ["/docs", "/openapi.json"])
def test_docs_need_no_key(anon_client, path):
    r = anon_client.get(path)
    assert r.status_code == 200, r.text
    if path == "/openapi.json":
        assert "/appointments" in r.json()["paths"]


@pytest.mark.parametrize("path", ["/docs/", "/openapi.json/", "/docsx", "/redoc", "/docs/oauth2-redirect"])
def test_only_exact_doc_paths_are_public(anon_client, path):
    assert anon_client.get(path).status_code == 401


# ---------------------------------------------------------------------------
# book
# ---------------------------------------------------------------------------

class TestBook:
    def test_success(self, client, make_user, audit_rows):
        alice, bob = make_user("alice"), make_user("bob")
        r = client.post("/appointments", json=_book_body(alice, member_ids=[str(bob)], timezone="Europe/Paris"))
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["organizer_id"] == str(alice)
        assert body["member_ids"] == [str(bob)]
        assert body["status"] == "scheduled"
        assert body["timezone"] == "Europe/Paris"
        assert datetime.fromisoformat(body["start"]) == T0
        rows = audit_rows(uuid.UUID(body["id"]))
        assert [(x["action"], x["actor"]) for x in rows] == [("appointment.book", "rest-api")]

    def test_offset_is_normalised_to_utc(self, client, make_user):
        alice = make_user()
        start = T0.astimezone(timezone(timedelta(hours=5, minutes=30)))
        body = _book(client, alice, start=start)
        assert datetime.fromisoformat(body["start"]) == T0
        assert datetime.fromisoformat(body["start"]).utcoffset() == timedelta(0)

    def test_validation_error_end_before_start(self, client, make_user):
        body = _book_body(make_user(), minutes=-30)
        err = _assert_error(client.post("/appointments", json=body), 422, "validation_error")
        assert err["type"] == "ValidationError"
        assert any("end must be after start" in d["msg"] for d in err["details"])

    def test_validation_error_naive_datetime_and_unknown_field(self, client, make_user):
        body = _book_body(make_user())
        body["start"] = "2027-03-01T09:00:00"  # no offset
        body["room"] = "A1"  # not a field
        err = _assert_error(client.post("/appointments", json=body), 422, "validation_error")
        locs = {tuple(d["loc"]) for d in err["details"]}
        assert ("start",) in locs and ("room",) in locs

    def test_malformed_json(self, client):
        r = client.post("/appointments", content=b"{not json", headers={"Content-Type": "application/json"})
        _assert_error(r, 422, "validation_error")

    def test_conflict_double_booking(self, client, make_user, admin_conn):
        alice = make_user()
        _book(client, alice)
        r = client.post("/appointments", json=_book_body(alice, start=T0 + timedelta(minutes=30)))
        err = _assert_error(r, 409, "double_booking")
        assert err["type"] == "ConflictError"
        assert err["details"]["conflicts"][0]["user_id"] == str(alice)
        assert _count(admin_conn, "appointments") == 1

    def test_unknown_organizer(self, client):
        _assert_error(client.post("/appointments", json=_book_body(uuid.uuid4())), 404, "not_found")


# ---------------------------------------------------------------------------
# get / list
# ---------------------------------------------------------------------------

class TestGet:
    def test_success(self, client, make_user):
        appt = _book(client, make_user())
        r = client.get(f"/appointments/{appt['id']}")
        assert r.status_code == 200
        assert r.json() == appt

    def test_not_found(self, client):
        _assert_error(client.get(f"/appointments/{uuid.uuid4()}"), 404, "not_found")

    def test_validation_error_bad_id(self, client):
        err = _assert_error(client.get("/appointments/not-a-uuid"), 422, "validation_error")
        assert err["details"][0]["in"] == "path"


class TestList:
    def test_success_with_filters(self, client, make_user):
        alice, bob = make_user("alice"), make_user("bob")
        a1 = _book(client, alice)
        a2 = _book(client, alice, start=T0 + timedelta(hours=2))
        b1 = _book(client, bob)
        client.post(f"/appointments/{a2['id']}/cancel").raise_for_status()

        r = client.get("/appointments", params={"user_id": str(alice)})
        assert r.status_code == 200
        assert [a["id"] for a in r.json()["appointments"]] == [a1["id"], a2["id"]]

        r = client.get("/appointments", params={"user_id": str(alice), "status": "scheduled"})
        assert [a["id"] for a in r.json()["appointments"]] == [a1["id"]]

        r = client.get("/appointments", params={"limit": 1})
        assert len(r.json()["appointments"]) == 1
        assert {a["id"] for a in client.get("/appointments").json()["appointments"]} == {a1["id"], a2["id"], b1["id"]}

    def test_validation_errors(self, client):
        _assert_error(client.get("/appointments", params={"limit": 0}), 422, "validation_error")
        _assert_error(client.get("/appointments", params={"status": "maybe"}), 422, "validation_error")
        _assert_error(client.get("/appointments", params={"bogus": "1"}), 422, "validation_error")


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------

class TestCancel:
    def test_success(self, client, make_user, audit_rows):
        appt = _book(client, make_user())
        r = client.post(f"/appointments/{appt['id']}/cancel")
        assert r.status_code == 200
        assert r.json()["status"] == "cancelled"
        assert r.json()["cancelled_at"] is not None
        assert [x["action"] for x in audit_rows(uuid.UUID(appt["id"]))] == ["appointment.book", "appointment.cancel"]

    def test_conflict_already_cancelled(self, client, make_user):
        appt = _book(client, make_user())
        client.post(f"/appointments/{appt['id']}/cancel").raise_for_status()
        _assert_error(client.post(f"/appointments/{appt['id']}/cancel"), 409, "already_cancelled")

    def test_not_found(self, client):
        _assert_error(client.post(f"/appointments/{uuid.uuid4()}/cancel"), 404, "not_found")

    def test_validation_error_bad_id(self, client):
        _assert_error(client.post("/appointments/123/cancel"), 422, "validation_error")


# ---------------------------------------------------------------------------
# reschedule
# ---------------------------------------------------------------------------

class TestReschedule:
    def _body(self, start, minutes=60, **extra):
        return {"start": _iso(start), "end": _iso(start + timedelta(minutes=minutes)), **extra}

    def test_success(self, client, make_user):
        appt = _book(client, make_user(), timezone="Asia/Tokyo")
        new_start = T0 + timedelta(days=1)
        r = client.post(f"/appointments/{appt['id']}/reschedule", json=self._body(new_start, 30))
        assert r.status_code == 200, r.text
        body = r.json()
        assert datetime.fromisoformat(body["start"]) == new_start
        assert datetime.fromisoformat(body["end"]) == new_start + timedelta(minutes=30)
        assert body["timezone"] == "Asia/Tokyo"  # kept when omitted

    def test_conflict(self, client, make_user):
        alice = make_user()
        _book(client, alice)
        later = _book(client, alice, start=T0 + timedelta(hours=3))
        r = client.post(f"/appointments/{later['id']}/reschedule", json=self._body(T0 + timedelta(minutes=15)))
        _assert_error(r, 409, "double_booking")

    def test_validation_errors(self, client, make_user):
        appt = _book(client, make_user())
        url = f"/appointments/{appt['id']}/reschedule"
        _assert_error(client.post(url, json=self._body(T0, minutes=0)), 422, "validation_error")
        _assert_error(client.post(url, json=self._body(T0, timezone="Mars/Olympus")), 422, "validation_error")
        _assert_error(client.post(url, json={**self._body(T0), "appointment_id": appt["id"]}), 422, "validation_error")

    def test_not_found(self, client):
        r = client.post(f"/appointments/{uuid.uuid4()}/reschedule", json=self._body(T0))
        _assert_error(r, 404, "not_found")


# ---------------------------------------------------------------------------
# members
# ---------------------------------------------------------------------------

class TestMembers:
    def test_add_and_remove(self, client, make_user, audit_rows):
        alice, bob = make_user("alice"), make_user("bob")
        appt = _book(client, alice)

        r = client.post(f"/appointments/{appt['id']}/members", json={"user_id": str(bob)})
        assert r.status_code == 200, r.text
        assert r.json()["member_ids"] == [str(bob)]

        r = client.delete(f"/appointments/{appt['id']}/members/{bob}")
        assert r.status_code == 200, r.text
        assert r.json()["member_ids"] == []
        assert [x["action"] for x in audit_rows(uuid.UUID(appt["id"]))] == [
            "appointment.book", "appointment.add_member", "appointment.remove_member",
        ]

    def test_add_conflicts(self, client, make_user):
        alice, bob = make_user("alice"), make_user("bob")
        appt = _book(client, alice, member_ids=[str(bob)])
        url = f"/appointments/{appt['id']}/members"
        _assert_error(client.post(url, json={"user_id": str(bob)}), 409, "already_member")

        carol = make_user("carol")
        _book(client, carol)  # carol is busy at T0
        _assert_error(client.post(url, json={"user_id": str(carol)}), 409, "double_booking")

    def test_add_validation_errors(self, client, make_user):
        appt = _book(client, make_user())
        url = f"/appointments/{appt['id']}/members"
        _assert_error(client.post(url, json={"user_id": "nope"}), 422, "validation_error")
        _assert_error(client.post(url, json={}), 422, "validation_error")

    def test_add_unknown_user(self, client, make_user):
        appt = _book(client, make_user())
        r = client.post(f"/appointments/{appt['id']}/members", json={"user_id": str(uuid.uuid4())})
        _assert_error(r, 404, "not_found")

    def test_remove_not_a_member(self, client, make_user):
        appt = _book(client, make_user())
        _assert_error(client.delete(f"/appointments/{appt['id']}/members/{make_user()}"), 404, "not_found")

    def test_remove_validation_error(self, client, make_user):
        appt = _book(client, make_user())
        _assert_error(client.delete(f"/appointments/{appt['id']}/members/xyz"), 422, "validation_error")

    def test_member_change_on_cancelled_is_conflict(self, client, make_user):
        appt = _book(client, make_user())
        client.post(f"/appointments/{appt['id']}/cancel").raise_for_status()
        r = client.post(f"/appointments/{appt['id']}/members", json={"user_id": str(make_user())})
        _assert_error(r, 409, "appointment_cancelled")


# ---------------------------------------------------------------------------
# API key
# ---------------------------------------------------------------------------

def _all_routes(appt_id, user_id):
    body = _book_body(user_id)
    resched = {"start": body["start"], "end": body["end"]}
    return [
        ("POST", "/appointments", body),
        ("GET", "/appointments", None),
        ("GET", f"/appointments/{appt_id}", None),
        ("POST", f"/appointments/{appt_id}/cancel", None),
        ("POST", f"/appointments/{appt_id}/reschedule", resched),
        ("POST", f"/appointments/{appt_id}/members", {"user_id": str(user_id)}),
        ("DELETE", f"/appointments/{appt_id}/members/{user_id}", None),
        ("POST", "/query", {"sql": "SELECT 1"}),
        ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
    ]


class TestApiKey:
    @pytest.mark.parametrize("headers, code", [
        ({}, "missing_api_key"),
        ({"X-API-Key": ""}, "missing_api_key"),
        ({"X-API-Key": "wrong-key"}, "invalid_api_key"),
        ({"X-API-Key": "test-api-key-012345678"}, "invalid_api_key"),  # a prefix of the real key
    ])
    def test_rejected_on_every_route(self, anon_client, make_user, admin_conn, headers, code):
        user = make_user()
        for method, path, body in _all_routes(uuid.uuid4(), user):
            r = anon_client.request(method, path, json=body, headers=headers)
            err = _assert_error(r, 401, code)
            assert err["type"] == "AuthError", path
        assert _count(admin_conn, "appointments") == 0
        assert _count(admin_conn, "audit_log") == 0

    def test_key_in_query_string_is_not_accepted(self, anon_client, api_key):
        _assert_error(anon_client.get("/appointments", params={"api_key": api_key}), 401, "missing_api_key")

    def test_unknown_route_is_structured_404(self, client):
        _assert_error(client.get("/nope"), 404, "route_not_found")


# ---------------------------------------------------------------------------
# Idempotency-Key
# ---------------------------------------------------------------------------

class TestIdempotency:
    def test_replay_returns_stored_result(self, client, make_user, admin_conn):
        body = _book_body(make_user())
        headers = {"Idempotency-Key": "book-123"}
        first = client.post("/appointments", json=body, headers=headers)
        second = client.post("/appointments", json=body, headers=headers)
        assert first.status_code == second.status_code == 201
        assert first.headers["Idempotent-Replayed"] == "false"
        assert second.headers["Idempotent-Replayed"] == "true"
        assert second.json() == first.json()
        assert _count(admin_conn, "appointments") == 1
        assert _count(admin_conn, "audit_log") == 1
        row = admin_conn.execute("SELECT status, response FROM idempotency_keys").fetchone()
        assert row["status"] == "completed" and row["response"]["id"] == first.json()["id"]

    def test_same_instant_in_another_offset_is_a_replay(self, client, make_user, admin_conn):
        organizer = make_user()
        headers = {"Idempotency-Key": "k-offset"}
        first = client.post("/appointments", json=_book_body(organizer), headers=headers)
        shifted = _book_body(organizer, start=T0.astimezone(timezone(timedelta(hours=-4))))
        second = client.post("/appointments", json=shifted, headers=headers)
        assert second.status_code == 201
        assert second.headers["Idempotent-Replayed"] == "true"
        assert second.json()["id"] == first.json()["id"]

    def test_same_key_different_payload_is_409(self, client, make_user, admin_conn):
        organizer = make_user()
        headers = {"Idempotency-Key": "k-reuse"}
        client.post("/appointments", json=_book_body(organizer), headers=headers).raise_for_status()
        other = _book_body(organizer, start=T0 + timedelta(days=1))
        err = _assert_error(client.post("/appointments", json=other, headers=headers), 409, "idempotency_key_reused")
        assert err["details"] == {"idempotency_key": "k-reuse"}
        assert _count(admin_conn, "appointments") == 1

    def test_failed_booking_does_not_burn_the_key(self, client, make_user, admin_conn):
        organizer = make_user()
        blocker = _book(client, organizer)
        headers = {"Idempotency-Key": "k-retry"}
        body = _book_body(organizer)
        _assert_error(client.post("/appointments", json=body, headers=headers), 409, "double_booking")
        assert _count(admin_conn, "idempotency_keys") == 0

        client.post(f"/appointments/{blocker['id']}/cancel").raise_for_status()
        r = client.post("/appointments", json=body, headers=headers)
        assert r.status_code == 201
        assert r.headers["Idempotent-Replayed"] == "false"

    def test_without_key_books_twice_would_conflict(self, client, make_user):
        # Control: without a key, the same request is a new booking (and here a double booking).
        body = _book_body(make_user())
        client.post("/appointments", json=body).raise_for_status()
        _assert_error(client.post("/appointments", json=body), 409, "double_booking")

    @pytest.mark.parametrize("key", ["", "has space", "x" * 201])
    def test_invalid_key_is_422(self, client, make_user, key):
        r = client.post("/appointments", json=_book_body(make_user()), headers={"Idempotency-Key": key})
        err = _assert_error(r, 422, "validation_error")
        assert err["details"][0]["loc"] == ["idempotency_key"]

    def test_concurrent_replay_books_once(self, live_server, api_key, make_user, admin_conn):
        body = _book_body(make_user())
        headers = {"X-API-Key": api_key, "Idempotency-Key": "k-race"}
        barrier = threading.Barrier(6)
        results = []

        def worker():
            with httpx.Client(base_url=live_server, timeout=15) as c:
                barrier.wait()
                r = c.post("/appointments", json=body, headers=headers)
                results.append((r.status_code, r.json().get("id"), r.headers.get("Idempotent-Replayed")))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert {status for status, _, _ in results} == {201}
        assert len({appt_id for _, appt_id, _ in results}) == 1
        assert sorted(flag for _, _, flag in results) == ["false"] + ["true"] * 5
        assert _count(admin_conn, "appointments") == 1
