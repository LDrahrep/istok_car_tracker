"""Снятые админом поездки (п.18 недочётов) — на настоящем Postgres.

Импорт пересобирает строки snapshot из карточек целиком, и удалённая вручную
строка возвращалась. Снятие пишет исключение, которое пересборка пропускает.
"""
from __future__ import annotations

import os
import sys
from datetime import date

import pytest

psycopg = pytest.importorskip("psycopg")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import exclusions, roster  # noqa: E402

DAY = date(2026, 12, 14)


@pytest.fixture
def db(pg, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg)
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE carpool_exclusion, carpool, presence, audit_log, person"
                     " RESTART IDENTITY CASCADE")
        conn.execute("INSERT INTO person (full_name, name_key) VALUES"
                     " ('Illia Kotliar', 'illia kotliar'), ('Nikita Lozovan', 'lozovan nikita'),"
                     " ('Aslan Gagiev', 'aslan gagiev')")
        conn.execute("INSERT INTO carpool (ride_date, driver_id, passenger_id, seat, source) VALUES"
                     " (%s, 1, 2, 1, 'snapshot'), (%s, 1, 3, 2, 'snapshot')", (DAY, DAY))
        yield conn


def test_exclude_removes_the_ride_and_remembers_it(db):
    assert exclusions.exclude(DAY, passenger_id=2, driver_id=1, by="admin:claude",
                              reason="с 12/15 не водитель") == 1
    assert db.execute("SELECT passenger_id FROM carpool ORDER BY seat").fetchall() == [(3,)]
    assert db.execute("SELECT ride_date, passenger_id, driver_id FROM carpool_exclusion"
                      ).fetchall() == [(DAY, 2, 1)]
    assert db.execute("SELECT action FROM audit_log").fetchall() == [("carpool_exclude",)]


def test_exclude_leaves_admin_rows_alone(db):
    db.execute("UPDATE carpool SET source = 'admin' WHERE passenger_id = 3")
    assert exclusions.exclude(DAY, passenger_id=3, driver_id=1, by="admin:claude") == 0
    assert db.execute("SELECT count(*) FROM carpool").fetchone() == (2,)


def test_allow_forgets_the_exclusion(db):
    exclusions.exclude(DAY, passenger_id=2, driver_id=1, by="admin:claude")
    assert exclusions.allow(DAY, passenger_id=2, driver_id=1, by="admin:claude") is True
    assert db.execute("SELECT count(*) FROM carpool_exclusion").fetchone() == (0,)


def test_merge_keeps_exclusions_of_the_old_spelling(db):
    db.execute("INSERT INTO person (full_name, name_key) VALUES ('Nikita Lozovan2', 'lozovan2 nikita')")
    exclusions.exclude(DAY, passenger_id=4, driver_id=1, by="admin:claude")
    roster.merge_people("Nikita Lozovan2", "Nikita Lozovan")
    assert db.execute("SELECT passenger_id FROM carpool_exclusion").fetchall() == [(2,)]
