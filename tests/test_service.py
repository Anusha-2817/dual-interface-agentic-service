"""Service-layer tests against the real Postgres."""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg import errors as pg_errors

from app import service
from app.service import ConflictError, NotFoundError, ValidationError
from app.service import appointments as appt_module

UTC = timezone.utc
ACTOR = "test-suite"
T0 = datetime(2027, 1, 15, 10, 0, tzinfo=UTC)


def _book(organizer, start=T0, minutes=60, pool=None, **extra):
    payload = {
        "organizer_id": str(organizer),
        "title": extra.pop("title", "Sync"),
        "start": start.isoformat(),
        "end": (start + timedelta(minutes=minutes)).isoformat(),
        **extra,
    }
    return service.book(payload, actor=ACTOR, pool=pool)


def _count(admin_conn, table):
    return admin_conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


# ---------------------------------------------------------------------------
# book
# ---------------------------------------------------------------------------

class TestBook:
    def test_book_with_members_writes_audit(self, make_user, audit_rows):
        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
        appt = _book(alice, member_ids=[str(bob), str(carol)], description="weekly")

        assert appt.status == "scheduled"
        assert appt.organizer_id == alice
        assert appt.start == T0 and appt.end == T0 + timedelta(hours=1)
        assert sorted(appt.member_ids) == sorted([bob, carol])

        rows = audit_rows(appt.id)
        assert len(rows) == 1
        assert rows[0]["action"] == "appointment.book"
        assert rows[0]["actor"] == ACTOR
        assert rows[0]["before"] is None
        assert rows[0]["after"]["id"] == str(appt.id)
        assert rows[0]["after"]["title"] == "Sync"

    def test_double_booking_is_rejected(self, make_user, admin_conn, audit_rows):
        alice = make_user("alice")
        _book(alice)
        with pytest.raises(ConflictError) as exc:
            _book(alice, start=T0 + timedelta(minutes=30))
        assert exc.value.code == "double_booking"
        assert exc.value.details["conflicts"][0]["user_id"] == str(alice)
        assert _count(admin_conn, "appointments") == 1
        assert len(audit_rows()) == 1  # the failed attempt wrote nothing

    def test_back_to_back_is_allowed(self, make_user):
        alice = make_user("alice")
        _book(alice)
        second = _book(alice, start=T0 + timedelta(hours=1))
        assert second.start == T0 + timedelta(hours=1)

    def test_other_organizers_may_overlap(self, make_user):
        _book(make_user("alice"))
        _book(make_user("bob"))

    def test_member_conflict_is_rejected(self, make_user):
        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
        _book(alice, member_ids=[str(bob)])
        with pytest.raises(ConflictError) as exc:
            _book(carol, start=T0 + timedelta(minutes=15), member_ids=[str(bob)])
        assert {c["user_id"] for c in exc.value.details["conflicts"]} == {str(bob)}

    def test_organizer_busy_as_member_elsewhere(self, make_user):
        alice, bob = make_user("alice"), make_user("bob")
        _book(alice, member_ids=[str(bob)])
        with pytest.raises(ConflictError):
            _book(bob)

    def test_database_constraint_blocks_double_booking_directly(self, make_user, admin_conn):
        """Even bypassing the service, Postgres rejects the overlap."""
        alice = make_user("alice")
        _book(alice)
        with pytest.raises(pg_errors.ExclusionViolation):
            admin_conn.execute(
                "INSERT INTO appointments (organizer_id, title, during) "
                "VALUES (%s, 'raw', tstzrange(%s, %s, '[)'))",
                (alice, T0 + timedelta(minutes=10), T0 + timedelta(minutes=20)),
            )

    def test_concurrent_double_booking_only_one_wins(self, make_user, admin_conn, wide_pool):
        alice = make_user("alice")
        results: list[str] = []
        barrier = threading.Barrier(6)

        def attempt():
            barrier.wait()
            try:
                _book(alice, pool=wide_pool)
                results.append("ok")
            except ConflictError:
                results.append("conflict")

        threads = [threading.Thread(target=attempt) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count("ok") == 1
        assert results.count("conflict") == 5
        assert _count(admin_conn, "appointments") == 1

    def test_concurrent_member_booking_only_one_wins(self, make_user, admin_conn, monkeypatch, wide_pool):
        """Different organizers, same member, same slot.

        The exclusion constraint only covers organizers, so nothing in the
        database stops this race: only the service's user row locks do.
        A pause between the conflict check and the insert makes the race
        window wide enough that, without the locks, every thread would pass
        the check before any of them commits.
        """
        real_check = appt_module._check_conflicts

        def slow_check(*args, **kwargs):
            real_check(*args, **kwargs)
            time.sleep(0.2)

        monkeypatch.setattr(appt_module, "_check_conflicts", slow_check)
        bob = make_user("bob")
        organizers = [make_user(f"org{i}") for i in range(6)]
        results: list[str] = []
        barrier = threading.Barrier(len(organizers))

        def attempt(org):
            barrier.wait()
            try:
                _book(org, member_ids=[str(bob)], pool=wide_pool)
                results.append("ok")
            except ConflictError:
                results.append("conflict")

        threads = [threading.Thread(target=attempt, args=(o,)) for o in organizers]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count("ok") == 1, results
        assert results.count("conflict") == len(organizers) - 1
        assert admin_conn.execute(
            "SELECT count(*) AS n FROM appointment_members WHERE user_id = %s", (bob,)
        ).fetchone()["n"] == 1

    def test_reversed_participant_order_does_not_deadlock(self, make_user, wide_pool):
        """Two bookings share members listed in opposite order.

        Users are locked in sorted id order, so both bookings take the locks in
        the same sequence and neither can wait on the other in a cycle.
        """
        u1, u2 = make_user("u1"), make_user("u2")
        org_a, org_b = make_user("orgA"), make_user("orgB")
        errors: list[BaseException] = []

        for round_ in range(5):
            barrier = threading.Barrier(2)
            base = T0 + timedelta(days=round_)

            def attempt(org, members, start):
                barrier.wait()
                try:
                    _book(org, start=start, member_ids=[str(m) for m in members], pool=wide_pool)
                except BaseException as exc:  # a deadlock would surface here
                    errors.append(exc)

            threads = [
                threading.Thread(target=attempt, args=(org_a, [u1, u2], base)),
                # Different time, so both bookings are valid.
                threading.Thread(target=attempt, args=(org_b, [u2, u1], base + timedelta(hours=2))),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert errors == []

    def test_unknown_organizer(self):
        with pytest.raises(NotFoundError) as exc:
            _book(uuid.uuid4())
        assert exc.value.code == "not_found"

    def test_unknown_member(self, make_user):
        ghost = uuid.uuid4()
        with pytest.raises(NotFoundError) as exc:
            _book(make_user("alice"), member_ids=[str(ghost)])
        assert exc.value.details["user_ids"] == [str(ghost)]

    @pytest.mark.parametrize(
        "override, loc",
        [
            ({"start": "2027-01-15T10:00:00"}, "start"),            # naive datetime
            ({"end": "2027-01-15T09:00:00+00:00"}, None),             # end before start
            ({"end": "2027-01-17T10:00:00+00:00"}, None),             # longer than 24h
            ({"title": ""}, "title"),
            ({"title": "x" * 201}, "title"),
            ({"timezone": "Mars/Olympus"}, "timezone"),
            ({"organizer_id": "not-a-uuid"}, "organizer_id"),
            ({"unexpected": 1}, "unexpected"),
        ],
    )
    def test_invalid_arguments(self, make_user, override, loc):
        payload = {
            "organizer_id": str(make_user("alice")),
            "title": "Sync",
            "start": "2027-01-15T10:00:00+00:00",
            "end": "2027-01-15T11:00:00+00:00",
            **override,
        }
        with pytest.raises(ValidationError) as exc:
            service.book(payload, actor=ACTOR)
        err = exc.value.to_dict()["error"]
        assert err["code"] == "validation_error"
        json.dumps(err)  # structured and JSON-safe
        if loc:
            assert any(loc in d["loc"] for d in err["details"])

    def test_organizer_listed_as_member(self, make_user):
        alice = make_user("alice")
        with pytest.raises(ValidationError):
            _book(alice, member_ids=[str(alice)])

    def test_blank_actor_rejected(self, make_user):
        with pytest.raises(ValidationError):
            service.book(
                {"organizer_id": str(make_user()), "title": "x",
                 "start": T0.isoformat(), "end": (T0 + timedelta(hours=1)).isoformat()},
                actor="   ",
            )

    def test_audit_failure_rolls_back_the_write(self, make_user, admin_conn, monkeypatch):
        """The audit row is in the same transaction: if it fails, nothing is booked."""
        def broken_audit(*args, **kwargs):
            raise RuntimeError("audit store down")

        monkeypatch.setattr(appt_module, "_audit", broken_audit)
        with pytest.raises(RuntimeError):
            _book(make_user("alice"))
        assert _count(admin_conn, "appointments") == 0


# ---------------------------------------------------------------------------
# time zones
# ---------------------------------------------------------------------------

class TestTimeZones:
    def test_offsets_are_normalised_to_utc(self, make_user):
        alice = make_user("alice", tz="Asia/Kolkata")
        start = datetime(2027, 1, 15, 15, 30, tzinfo=ZoneInfo("Asia/Kolkata"))  # 10:00Z
        appt = service.book(
            {"organizer_id": str(alice), "title": "IST call", "timezone": "Asia/Kolkata",
             "start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()},
            actor=ACTOR,
        )
        assert appt.start == T0
        assert appt.start.utcoffset() == timedelta(0)
        assert appt.timezone == "Asia/Kolkata"
        assert service.get({"appointment_id": str(appt.id)}).start == T0

    def test_conflict_detected_across_zones(self, make_user):
        """10:00 in New York (winter, UTC-5) is 15:00 UTC: same instant, so a conflict."""
        alice = make_user("alice")
        ny = datetime(2027, 1, 15, 10, 0, tzinfo=ZoneInfo("America/New_York"))
        service.book(
            {"organizer_id": str(alice), "title": "NY", "timezone": "America/New_York",
             "start": ny.isoformat(), "end": (ny + timedelta(hours=1)).isoformat()},
            actor=ACTOR,
        )
        with pytest.raises(ConflictError):
            _book(alice, start=datetime(2027, 1, 15, 15, 30, tzinfo=UTC))
        # 16:00 UTC is 11:00 New York: free.
        _book(alice, start=datetime(2027, 1, 15, 16, 0, tzinfo=UTC))

    def test_dst_transition_duration(self, make_user):
        """01:30 to 03:30 local across the US spring-forward gap is one real hour."""
        alice = make_user("alice")
        tz = ZoneInfo("America/New_York")
        start = datetime(2027, 3, 14, 1, 30, tzinfo=tz)
        end = datetime(2027, 3, 14, 3, 30, tzinfo=tz)
        appt = service.book(
            {"organizer_id": str(alice), "title": "DST", "timezone": "America/New_York",
             "start": start.isoformat(), "end": end.isoformat()},
            actor=ACTOR,
        )
        assert appt.end - appt.start == timedelta(hours=1)
        assert appt.start == datetime(2027, 3, 14, 6, 30, tzinfo=UTC)


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------

class TestCancel:
    def test_cancel_writes_before_and_after(self, make_user, audit_rows):
        appt = _book(make_user("alice"))
        cancelled = service.cancel({"appointment_id": str(appt.id)}, actor="alice")
        assert cancelled.status == "cancelled"
        assert cancelled.cancelled_at is not None

        rows = audit_rows(appt.id)
        assert [r["action"] for r in rows] == ["appointment.book", "appointment.cancel"]
        assert rows[1]["actor"] == "alice"
        assert rows[1]["before"]["status"] == "scheduled"
        assert rows[1]["after"]["status"] == "cancelled"

    def test_cancel_twice_conflicts(self, make_user):
        appt = _book(make_user("alice"))
        service.cancel({"appointment_id": str(appt.id)}, actor=ACTOR)
        with pytest.raises(ConflictError) as exc:
            service.cancel({"appointment_id": str(appt.id)}, actor=ACTOR)
        assert exc.value.code == "already_cancelled"

    def test_cancel_frees_the_slot(self, make_user):
        alice = make_user("alice")
        appt = _book(alice)
        service.cancel({"appointment_id": str(appt.id)}, actor=ACTOR)
        assert _book(alice).status == "scheduled"

    def test_cancel_unknown(self):
        with pytest.raises(NotFoundError):
            service.cancel({"appointment_id": str(uuid.uuid4())}, actor=ACTOR)


# ---------------------------------------------------------------------------
# reschedule
# ---------------------------------------------------------------------------

class TestReschedule:
    def test_reschedule(self, make_user, audit_rows):
        appt = _book(make_user("alice"))
        new_start = T0 + timedelta(days=1)
        moved = service.reschedule(
            {"appointment_id": str(appt.id), "start": new_start.isoformat(),
             "end": (new_start + timedelta(minutes=30)).isoformat(), "timezone": "Europe/Berlin"},
            actor=ACTOR,
        )
        assert moved.start == new_start
        assert moved.end == new_start + timedelta(minutes=30)
        assert moved.timezone == "Europe/Berlin"

        last = audit_rows(appt.id)[-1]
        assert last["action"] == "appointment.reschedule"
        assert last["before"]["start"].startswith("2027-01-15T10:00:00")
        assert last["after"]["start"].startswith("2027-01-16T10:00:00")

    def test_overlap_with_own_old_slot_is_fine(self, make_user):
        appt = _book(make_user("alice"))
        start = T0 + timedelta(minutes=30)
        moved = service.reschedule(
            {"appointment_id": str(appt.id), "start": start.isoformat(),
             "end": (start + timedelta(hours=1)).isoformat()},
            actor=ACTOR,
        )
        assert moved.start == start

    def test_reschedule_into_conflict(self, make_user):
        alice = make_user("alice")
        first = _book(alice)
        second = _book(alice, start=T0 + timedelta(hours=2))
        with pytest.raises(ConflictError):
            service.reschedule(
                {"appointment_id": str(second.id), "start": T0.isoformat(),
                 "end": (T0 + timedelta(hours=1)).isoformat()},
                actor=ACTOR,
            )
        assert service.get({"appointment_id": str(second.id)}).start == T0 + timedelta(hours=2)
        assert service.get({"appointment_id": str(first.id)}).start == T0

    def test_reschedule_checks_members(self, make_user):
        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
        appt = _book(alice, member_ids=[str(bob)])
        _book(carol, start=T0 + timedelta(hours=3), member_ids=[str(bob)])
        with pytest.raises(ConflictError):
            service.reschedule(
                {"appointment_id": str(appt.id), "start": (T0 + timedelta(hours=3)).isoformat(),
                 "end": (T0 + timedelta(hours=4)).isoformat()},
                actor=ACTOR,
            )

    def test_reschedule_cancelled(self, make_user):
        appt = _book(make_user("alice"))
        service.cancel({"appointment_id": str(appt.id)}, actor=ACTOR)
        with pytest.raises(ConflictError) as exc:
            service.reschedule(
                {"appointment_id": str(appt.id), "start": T0.isoformat(),
                 "end": (T0 + timedelta(hours=1)).isoformat()},
                actor=ACTOR,
            )
        assert exc.value.code == "appointment_cancelled"

    def test_reschedule_unknown(self):
        with pytest.raises(NotFoundError):
            service.reschedule(
                {"appointment_id": str(uuid.uuid4()), "start": T0.isoformat(),
                 "end": (T0 + timedelta(hours=1)).isoformat()},
                actor=ACTOR,
            )


# ---------------------------------------------------------------------------
# members
# ---------------------------------------------------------------------------

class TestMembers:
    def test_add_and_remove_member(self, make_user, audit_rows):
        alice, bob = make_user("alice"), make_user("bob")
        appt = _book(alice)
        added = service.add_member({"appointment_id": str(appt.id), "user_id": str(bob)}, actor=ACTOR)
        assert added.member_ids == [bob]
        removed = service.remove_member({"appointment_id": str(appt.id), "user_id": str(bob)}, actor=ACTOR)
        assert removed.member_ids == []

        rows = audit_rows(appt.id)
        assert [r["action"] for r in rows] == [
            "appointment.book", "appointment.add_member", "appointment.remove_member",
        ]
        assert rows[1]["before"]["member_ids"] == []
        assert rows[1]["after"]["member_ids"] == [str(bob)]
        assert rows[2]["before"]["member_ids"] == [str(bob)]
        assert rows[2]["after"]["member_ids"] == []

    def test_add_duplicate_member(self, make_user):
        alice, bob = make_user("alice"), make_user("bob")
        appt = _book(alice, member_ids=[str(bob)])
        with pytest.raises(ConflictError) as exc:
            service.add_member({"appointment_id": str(appt.id), "user_id": str(bob)}, actor=ACTOR)
        assert exc.value.code == "already_member"

    def test_add_organizer_as_member(self, make_user):
        alice = make_user("alice")
        appt = _book(alice)
        with pytest.raises(ValidationError):
            service.add_member({"appointment_id": str(appt.id), "user_id": str(alice)}, actor=ACTOR)

    def test_add_unknown_user(self, make_user):
        appt = _book(make_user("alice"))
        with pytest.raises(NotFoundError):
            service.add_member({"appointment_id": str(appt.id), "user_id": str(uuid.uuid4())}, actor=ACTOR)

    def test_add_busy_member(self, make_user, audit_rows):
        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
        appt = _book(alice)
        _book(carol, member_ids=[str(bob)])
        with pytest.raises(ConflictError):
            service.add_member({"appointment_id": str(appt.id), "user_id": str(bob)}, actor=ACTOR)
        assert len(audit_rows(appt.id)) == 1

    def test_add_member_to_cancelled(self, make_user):
        alice, bob = make_user("alice"), make_user("bob")
        appt = _book(alice)
        service.cancel({"appointment_id": str(appt.id)}, actor=ACTOR)
        with pytest.raises(ConflictError):
            service.add_member({"appointment_id": str(appt.id), "user_id": str(bob)}, actor=ACTOR)

    def test_remove_non_member(self, make_user):
        appt = _book(make_user("alice"))
        with pytest.raises(NotFoundError):
            service.remove_member({"appointment_id": str(appt.id), "user_id": str(make_user("bob"))}, actor=ACTOR)

    def test_member_on_unknown_appointment(self, make_user):
        with pytest.raises(NotFoundError):
            service.add_member({"appointment_id": str(uuid.uuid4()), "user_id": str(make_user())}, actor=ACTOR)


# ---------------------------------------------------------------------------
# get / list
# ---------------------------------------------------------------------------

class TestRead:
    def test_get(self, make_user):
        appt = _book(make_user("alice"))
        assert service.get({"appointment_id": str(appt.id)}) == appt

    def test_get_unknown(self):
        with pytest.raises(NotFoundError):
            service.get({"appointment_id": str(uuid.uuid4())})

    def test_get_invalid_id(self):
        with pytest.raises(ValidationError):
            service.get({"appointment_id": "1; DROP TABLE appointments"})

    def test_list_filters(self, make_user):
        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
        a1 = _book(alice, start=T0 + timedelta(hours=2))
        a2 = _book(alice, start=T0, member_ids=[str(bob)])
        c1 = _book(carol, start=T0 + timedelta(days=2))
        service.cancel({"appointment_id": str(a1.id)}, actor=ACTOR)

        assert [a.id for a in service.list()] == [a2.id, a1.id, c1.id]  # ordered by start
        assert [a.id for a in service.list({"user_id": str(alice)})] == [a2.id, a1.id]
        assert [a.id for a in service.list({"user_id": str(bob)})] == [a2.id]
        assert [a.id for a in service.list({"status": "cancelled"})] == [a1.id]
        window = service.list({
            "window_start": (T0 + timedelta(days=1)).isoformat(),
            "window_end": (T0 + timedelta(days=3)).isoformat(),
        })
        assert [a.id for a in window] == [c1.id]
        assert [a.id for a in service.list({"limit": 1, "offset": 1})] == [a1.id]

    @pytest.mark.parametrize(
        "payload",
        [{"limit": 0}, {"limit": 101}, {"offset": -1}, {"status": "deleted"},
         {"window_start": "2027-01-02T00:00:00+00:00", "window_end": "2027-01-01T00:00:00+00:00"}],
    )
    def test_list_invalid(self, payload):
        with pytest.raises(ValidationError):
            service.list(payload)

    def test_injection_payload_is_inert(self, make_user, admin_conn):
        """SQL in a value is stored as text, never executed."""
        payload = "x'); DROP TABLE appointments; --"
        appt = _book(make_user("alice"), title=payload)
        assert service.get({"appointment_id": str(appt.id)}).title == payload
        assert _count(admin_conn, "appointments") == 1


# ---------------------------------------------------------------------------
# roles
# ---------------------------------------------------------------------------

class TestRoles:
    def _ro(self):
        import os
        return psycopg.connect(os.environ["DATABASE_URL_RO"], autocommit=True)

    def test_ro_can_select_scheduling_tables(self, make_user):
        _book(make_user("alice"))
        with self._ro() as conn:
            assert conn.execute("SELECT count(*) FROM appointments").fetchone()[0] == 1

    def test_ro_cannot_write(self, make_user):
        with self._ro() as conn:
            with pytest.raises((pg_errors.InsufficientPrivilege, pg_errors.ReadOnlySqlTransaction)):
                conn.execute("DELETE FROM appointments")

    def test_ro_cannot_read_audit_log(self):
        with self._ro() as conn:
            with pytest.raises(pg_errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM audit_log")

    def test_rw_cannot_tamper_with_audit_log(self, make_user):
        _book(make_user("alice"))
        from app.db.pool import get_pool
        with get_pool().connection() as conn:
            with pytest.raises(pg_errors.InsufficientPrivilege):
                conn.execute("DELETE FROM audit_log")
