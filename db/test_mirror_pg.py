"""Зеркало карточки в carpool — на настоящем Postgres.

12/10/2026: Saifullin Timur у Vadzim Papko за 12/10 дописан админом вручную
(source='admin', место 2). Правка карточки водителя переписывает сегодняшний
день целиком и стирала эту строку вместе со строками бота. Ручные строки
админа — решение человека, и правка карточки их не трогает.
"""
from __future__ import annotations

import os
import sys
from datetime import date

import pytest

psycopg = pytest.importorskip("psycopg")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from db import mirror  # noqa: E402

DAY = date(2026, 12, 10)
TG = 111


@pytest.fixture
def db(pg, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg)
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE carpool, presence, carpool_snapshot, person RESTART IDENTITY CASCADE")
        for name, tg in (("Vadzim Papko", TG), ("Saifullin Timur", None),
                         ("Samat Choibekov", None), ("Ivan Ivanov", None)):
            conn.execute(
                "INSERT INTO person (full_name, name_key, telegram_id) VALUES (%s, %s, %s)",
                (name, " ".join(sorted(name.lower().split())), tg))
        yield conn


def _pid(conn, name):
    return conn.execute("SELECT id FROM person WHERE full_name = %s", (name,)).fetchone()[0]


def _rows(conn):
    return conn.execute(
        "SELECT p.full_name, c.seat, c.source FROM carpool c JOIN person p ON p.id = c.passenger_id"
        " WHERE c.ride_date = %s ORDER BY c.seat", (DAY,)).fetchall()


def _admin_row(conn, name, seat):
    conn.execute(
        "INSERT INTO carpool (ride_date, driver_id, passenger_id, seat, source)"
        " VALUES (%s, %s, %s, %s, 'admin')", (DAY, _pid(conn, "Vadzim Papko"), _pid(conn, name), seat))


def test_card_edit_keeps_admin_row_of_today(db):
    _admin_row(db, "Saifullin Timur", 2)
    mirror.sync_carpool(TG, "Vadzim Papko", ["Samat Choibekov"], day=DAY)
    assert ("Saifullin Timur", 2, "admin") in _rows(db)


def test_bot_rows_take_seats_around_admin_row(db):
    """Место 2 занято ручной строкой — бот пишет своих на 1 и 3, а не теряет второго."""
    _admin_row(db, "Saifullin Timur", 2)
    mirror.sync_carpool(TG, "Vadzim Papko", ["Samat Choibekov", "Ivan Ivanov"], day=DAY)
    assert _rows(db) == [("Samat Choibekov", 1, "bot"), ("Saifullin Timur", 2, "admin"),
                         ("Ivan Ivanov", 3, "bot")]


def test_admin_passenger_also_in_card_stays_admin(db):
    _admin_row(db, "Saifullin Timur", 2)
    mirror.sync_carpool(TG, "Vadzim Papko", ["Saifullin Timur", "Samat Choibekov"], day=DAY)
    assert _rows(db) == [("Samat Choibekov", 1, "bot"), ("Saifullin Timur", 2, "admin")]


def test_bot_rows_are_still_rewritten(db):
    """Без ручных строк поведение прежнее: день водителя переписывается целиком."""
    mirror.sync_carpool(TG, "Vadzim Papko", ["Samat Choibekov", "Ivan Ivanov"], day=DAY)
    mirror.sync_carpool(TG, "Vadzim Papko", ["Ivan Ivanov"], day=DAY)
    assert _rows(db) == [("Ivan Ivanov", 1, "bot")]


def test_six_passengers_get_six_seats(db):
    """С 12/11 в машине шесть мест (CHECK seat 1..6)."""
    names = [f"Pass N{i}" for i in range(1, 7)]
    for name in names:
        db.execute("INSERT INTO person (full_name, name_key) VALUES (%s, %s)",
                   (name, " ".join(sorted(name.lower().split()))))
    mirror.sync_carpool(TG, "Vadzim Papko", names, day=DAY)
    assert [(n, s) for n, s, _ in _rows(db)] == list(zip(names, range(1, 7)))


def test_schema_widens_old_four_seat_check(db):
    """Рабочая база создана с CHECK (seat BETWEEN 1 AND 4); схема на старте его расширяет."""
    from pathlib import Path
    db.execute("ALTER TABLE carpool DROP CONSTRAINT carpool_seat_check")
    db.execute("ALTER TABLE carpool ADD CONSTRAINT carpool_seat_check CHECK (seat BETWEEN 1 AND 4)")
    db.execute((Path(ROOT) / "db" / "schema.sql").read_text(encoding="utf-8"))
    db.execute((Path(ROOT) / "db" / "schema.sql").read_text(encoding="utf-8"))  # идемпотентно
    _admin_row(db, "Ivan Ivanov", 6)
    assert ("Ivan Ivanov", 6, "admin") in _rows(db)
    with pytest.raises(psycopg.errors.CheckViolation):
        _admin_row(db, "Samat Choibekov", 7)


def test_refusal_is_found_later_by_the_refused_name(db):
    """П.16: когда человека вносят в список, по журналу находим водителей,
    которым бот в нём отказал."""
    from models import Reason

    assert mirror.log_refusal(TG, "Vadzim Papko", ["Timur Aidaraliev"], [
        Reason("passenger_warning.not_found", {"name": "Timur Aidaraliev"})]) is True
    rows = db.execute(
        "SELECT actor, subject, details->>'telegram_id' FROM audit_log"
        " WHERE action = 'passengers_refused' AND details->'input' ? %s",
        ("Timur Aidaraliev",)).fetchall()
    assert rows == [("bot", "Vadzim Papko", str(TG))]
