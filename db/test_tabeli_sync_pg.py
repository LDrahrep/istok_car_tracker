"""Новички из Табеля: запись в базу на настоящем Postgres (план 2026-12-31-tabeli-sync)."""
from __future__ import annotations

import os
import sys
from datetime import date

import pytest

psycopg = pytest.importorskip("psycopg")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.roster import PERSON_UPSERT  # noqa: E402
from db.tabeli_sync import (  # noqa: E402
    Held, NewPerson, SyncPlan, apply_sync, load_decisions, load_persons,
)

FEDOROV = NewPerson("EMP-9", "Anatolii Fedorov", "anatolii fedorov", "day",
                    "BROWNSVILLE", date(2026, 12, 30))
HAJEZY = Held("EMP-5", "Ahamad Farid Hajezy", "look_alike", ("Ahmad Farid Hajezy",))


@pytest.fixture
def db(pg):
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE tabeli_hold, audit_log, person RESTART IDENTITY CASCADE")
        conn.execute("INSERT INTO site (id, name) VALUES ('BROWNSVILLE', 'Brownsville'),"
                     " ('CHILDRESS', 'Childress') ON CONFLICT DO NOTHING")
        conn.execute("INSERT INTO person (full_name, name_key, shift, current_site_id)"
                     " VALUES ('Eraj Saidmirzoev', 'eraj saidmirzoev', 'day', 'BROWNSVILLE')")
        yield conn


def _audit(conn):
    return conn.execute("SELECT actor, action, details FROM audit_log").fetchall()


def test_apply_links_and_adds(db):
    info = apply_sync(db, SyncPlan([(1, "EMP-1")], [FEDOROV], []))
    assert info["linked"] == 1 and info["added"] == [FEDOROV]
    assert db.execute("SELECT emp_uuid FROM person WHERE id = 1").fetchone() == ("EMP-1",)
    row = db.execute("SELECT full_name, name_key, shift, current_site_id, site_since, emp_uuid"
                     " FROM person WHERE emp_uuid = 'EMP-9'").fetchone()
    assert row == ("Anatolii Fedorov", "anatolii fedorov", "day", "BROWNSVILLE",
                   date(2026, 12, 30), "EMP-9")
    audit = _audit(db)
    assert len(audit) == 1 and audit[0][:2] == ("tabeli", "tabeli_sync")
    assert audit[0][2]["linked"] == 1 and audit[0][2]["added"][0][1] == "Anatolii Fedorov"


def test_existing_person_fields_untouched(db):
    apply_sync(db, SyncPlan([(1, "EMP-1")], [], []))
    assert db.execute("SELECT full_name, shift, current_site_id FROM person WHERE id = 1"
                      ).fetchone() == ("Eraj Saidmirzoev", "day", "BROWNSVILLE")


def test_car_bot_upsert_keeps_link(db):
    apply_sync(db, SyncPlan([], [FEDOROV], []))
    db.execute(PERSON_UPSERT, ("Anatolii Fedorov", "anatolii fedorov", "night", None, None, None))
    rows = db.execute("SELECT shift, emp_uuid FROM person WHERE name_key = 'anatolii fedorov'"
                      ).fetchall()
    assert rows == [("night", "EMP-9")]


def test_held_notified_once(db):
    first = apply_sync(db, SyncPlan([], [], [HAJEZY]))
    second = apply_sync(db, SyncPlan([], [], [HAJEZY]))
    assert first["held_new"] == [HAJEZY]
    assert second["held_new"] == []
    assert len(_audit(db)) == 1


def test_resolved_hold_row_disappears(db):
    apply_sync(db, SyncPlan([], [], [HAJEZY]))
    db.execute("INSERT INTO tabeli_hold (emp_uuid, name, reason, decision)"
               " VALUES ('EMP-7', 'X Y', 'look_alike', 'skip')")
    apply_sync(db, SyncPlan([(1, "EMP-5")], [], []))
    assert db.execute("SELECT emp_uuid FROM tabeli_hold ORDER BY 1").fetchall() == [("EMP-7",)]
    assert load_decisions(db) == {"EMP-7": "skip"}


def test_nothing_changed_writes_no_audit(db):
    info = apply_sync(db, SyncPlan([], [], []))
    assert info == {"linked": 0, "added": [], "held_new": []}
    assert _audit(db) == []


def test_load_persons(db):
    apply_sync(db, SyncPlan([(1, "EMP-1")], [], []))
    persons = load_persons(db)
    assert [(p.id, p.full_name, p.emp_uuid) for p in persons] == [(1, "Eraj Saidmirzoev", "EMP-1")]
