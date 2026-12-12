"""Снимок карточек (carpool_snapshot) — на настоящем Postgres.

12/11/2026: PR #12 разрешил шесть пассажиров и расширил CHECK мест в carpool,
но в carpool_snapshot остался CHECK (cardinality(passengers) <= 4). Вечерний
снимок пишется одной транзакцией, и одна карточка с пятью пассажирами
(Farogat Mamadsaidov) оставила весь день без снимка: три попытки 21:05–21:35
упали с carpool_snapshot_max_4.
"""
from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DAY = date(2026, 12, 11)
SCHEMA = Path(ROOT) / "db" / "schema.sql"


@pytest.fixture
def db(pg):
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE carpool_snapshot")
        yield conn


def _snap(conn, tg, n):
    conn.execute(
        "INSERT INTO carpool_snapshot (snapshot_date, telegram_id, driver_name, passengers, source)"
        " VALUES (%s, %s, %s, %s, 'live')",
        (DAY, tg, f"Driver {tg}", [f"Pass {i}" for i in range(1, n + 1)]))


def _checks(conn):
    return {r[0] for r in conn.execute(
        "SELECT conname FROM pg_constraint"
        " WHERE conrelid = 'carpool_snapshot'::regclass AND contype = 'c'")}


def test_snapshot_holds_six_passengers(db):
    _snap(db, 1, 5)
    _snap(db, 2, 6)
    assert db.execute("SELECT count(*) FROM carpool_snapshot").fetchone()[0] == 2
    with pytest.raises(psycopg.errors.CheckViolation):
        _snap(db, 3, 7)


def test_schema_widens_old_four_passenger_snapshot_check(db):
    """Рабочая база создана с carpool_snapshot_max_4; схема на старте его заменяет."""
    for name in _checks(db):
        db.execute(f"ALTER TABLE carpool_snapshot DROP CONSTRAINT {name}")
    db.execute("ALTER TABLE carpool_snapshot ADD CONSTRAINT carpool_snapshot_max_4"
               " CHECK (cardinality(passengers) <= 4)")
    db.execute(SCHEMA.read_text(encoding="utf-8"))
    db.execute(SCHEMA.read_text(encoding="utf-8"))  # идемпотентно
    assert _checks(db) == {"carpool_snapshot_max_6"}
    _snap(db, 1, 6)
    with pytest.raises(psycopg.errors.CheckViolation):
        _snap(db, 2, 7)
