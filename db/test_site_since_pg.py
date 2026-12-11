"""Текущий объект человека и импорт табелей — на настоящем Postgres (п.2 недочётов).

12/07/2026: импорт табелей 11/23–12/06 вернул 131 человеку объект их последней
отметки, хотя 12/06 их перевели в Brownsville/Childress по спискам. Объект
меняется только более свежей отметкой, чем дата, с которой он известен.
"""
from __future__ import annotations

import os
import sys
from datetime import date

import pytest

psycopg = pytest.importorskip("psycopg")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.importer import PresenceRow, build_people  # noqa: E402
from db.roster import PERSON_UPSERT  # noqa: E402


@pytest.fixture
def db(pg):
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE carpool, presence, carpool_snapshot, person RESTART IDENTITY CASCADE")
        conn.execute("INSERT INTO site (id, name) VALUES ('TULANE', 'Tulane'),"
                     " ('BROWNSVILLE', 'Brownsville') ON CONFLICT DO NOTHING")
        yield conn


def _import(conn, marks):
    """marks: [(имя, объект, дата)] — как строки табеля."""
    rows = [PresenceRow(name=n, work_date=d, site_id=s, hours=None) for n, s, d in marks]
    people = build_people([], {}, rows)
    with conn.cursor() as cur:
        cur.executemany(PERSON_UPSERT, [
            (p.full_name, p.name_key, p.shift, p.telegram_id, p.current_site_id, p.site_since)
            for p in people])


def _site(conn, name="Ivan Ivanov"):
    return conn.execute("SELECT current_site_id, site_since FROM person WHERE full_name = %s",
                        (name,)).fetchone()


def _move(conn, site, since, name="Ivan Ivanov"):
    conn.execute("UPDATE person SET current_site_id = %s, site_since = %s WHERE full_name = %s",
                 (site, since, name))


def test_old_timesheet_does_not_undo_a_later_move(db):
    _import(db, [("Ivan Ivanov", "TULANE", date(2026, 12, 5))])
    _move(db, "BROWNSVILLE", date(2026, 12, 6))
    _import(db, [("Ivan Ivanov", "TULANE", date(2026, 12, 6))])
    assert _site(db) == ("BROWNSVILLE", date(2026, 12, 6))


def test_newer_mark_moves_the_person(db):
    _import(db, [("Ivan Ivanov", "TULANE", date(2026, 12, 5))])
    _move(db, "BROWNSVILLE", date(2026, 12, 6))
    _import(db, [("Ivan Ivanov", "TULANE", date(2026, 12, 9))])
    assert _site(db) == ("TULANE", date(2026, 12, 9))


def test_first_import_sets_site_and_date(db):
    _import(db, [("Ivan Ivanov", "TULANE", date(2026, 12, 5)),
                 ("Ivan Ivanov", "BROWNSVILLE", date(2026, 12, 8))])
    assert _site(db) == ("BROWNSVILLE", date(2026, 12, 8))


def test_without_known_date_the_mark_wins_as_before(db):
    """Записи до этой правки без даты — импорт ведёт себя как раньше."""
    _import(db, [("Ivan Ivanov", "TULANE", date(2026, 12, 5))])
    db.execute("UPDATE person SET current_site_id = 'BROWNSVILLE', site_since = NULL")
    _import(db, [("Ivan Ivanov", "TULANE", date(2026, 12, 6))])
    assert _site(db) == ("TULANE", date(2026, 12, 6))
