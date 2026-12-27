"""Данные для подсказок «Похожие» (п.21) — на настоящем Postgres.

Подсказка не должна предлагать «призрака» (12/14: Alijon Akhmedov без объекта
и отметок вместо Alijon Kiyobekov) и человека из другого города (12/07:
Saifullin Timur из Brownsville водителю с Tesla). Для этого боту нужны по
каждому человеку последняя отметка, город объекта и дата заведения.
"""
from __future__ import annotations

import os
import sys
from datetime import date

import pytest

psycopg = pytest.importorskip("psycopg")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from db import read  # noqa: E402


@pytest.fixture
def db(pg, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg)
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE carpool, presence, carpool_snapshot, person RESTART IDENTITY CASCADE")
        conn.execute("INSERT INTO site (id, name, city) VALUES ('BROWNSVILLE', 'Brownsville', 'Brownsville'),"
                     " ('TESLA', 'Tesla', 'Austin') ON CONFLICT (id) DO UPDATE SET city = EXCLUDED.city")
        yield conn


def _person(conn, name, site=None):
    return conn.execute(
        "INSERT INTO person (full_name, name_key, current_site_id) VALUES (%s, %s, %s) RETURNING id",
        (name, " ".join(sorted(name.lower().split())), site)).fetchone()[0]


def test_facts_give_last_mark_city_and_creation_date(db):
    timur = _person(db, "Saifullin Timur", "BROWNSVILLE")
    _person(db, "Alijon Akhmedov")
    for d in (date(2026, 12, 18), date(2026, 12, 19)):
        db.execute("INSERT INTO presence (person_id, work_date, site_id, source)"
                   " VALUES (%s, %s, 'BROWNSVILLE', 'test')", (timur, d))
    _person(db, "Vadzim Papko", "TESLA")

    ref, facts = read.suggestion_facts()

    today = db.execute("SELECT now()::date").fetchone()[0]
    assert ref == date(2026, 12, 19)
    assert facts["saifullin timur"] == (date(2026, 12, 19), "Brownsville", today)
    assert facts["akhmedov alijon"] == (None, None, today)
    assert facts["papko vadzim"] == (None, "Austin", today)


def test_no_timesheets_loaded_means_no_filter(db):
    _person(db, "Ivan Ivanov", "BROWNSVILLE")
    assert read.suggestion_facts() is None
