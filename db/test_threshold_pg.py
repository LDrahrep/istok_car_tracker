"""Порог пассажиров для водителя — на настоящем Postgres.

Бот после сохранения пассажиров говорит водителю, с какого дня ему
засчитываются водительские дни. Порог должен быть тот же, что в сводке:
функция min_passengers по объекту водителя (Childress с 19.10 — трое,
остальные — двое). Водителя ищем по telegram_id, а если его там нет —
по имени: новый водитель может ещё не быть привязан к Telegram в базе.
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

DAY = date(2026, 12, 3)


@pytest.fixture
def db(pg, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg)
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE carpool, presence, carpool_snapshot, person,"
                     " payout_rule RESTART IDENTITY CASCADE")
        conn.execute("INSERT INTO site (id, name) VALUES ('CHILDRESS', 'Childress'),"
                     " ('TULANE', 'Tulane') ON CONFLICT DO NOTHING")
        conn.execute("INSERT INTO payout_rule (site_id, valid_from, min_passengers)"
                     " VALUES ('CHILDRESS', '2026-10-19', 3)")
        yield conn


def _person(conn, name, site=None, tg=None):
    conn.execute(
        "INSERT INTO person (full_name, name_key, current_site_id, telegram_id)"
        " VALUES (%s, %s, %s, %s)",
        (name, " ".join(sorted(name.lower().split())), site, tg))


def test_childress_driver_needs_three(db):
    _person(db, "Nurzaman Malikov", "CHILDRESS", 501)
    assert read.driver_threshold(501, "X Y", DAY) == 3


def test_other_site_needs_two(db):
    _person(db, "Navruz Rakhmonov", "TULANE", 502)
    assert read.driver_threshold(502, "X Y", DAY) == 2


def test_empty_site_defaults_to_two(db):
    _person(db, "Muhsin Umarov", None, 503)
    assert read.driver_threshold(503, "X Y", DAY) == 2


def test_found_by_name_when_telegram_unknown(db):
    _person(db, "Astanali Sagbayev", "CHILDRESS")
    assert read.driver_threshold(999, "Sagbayev Astanali", DAY) == 3


def test_telegram_match_wins_over_name_match(db):
    _person(db, "Same Name", "TULANE")
    _person(db, "Other Person", "CHILDRESS", 504)
    assert read.driver_threshold(504, "Same Name", DAY) == 3


def test_unknown_driver_gives_none(db):
    assert read.driver_threshold(999, "Nobody Here", DAY) is None


def test_without_database_gives_none(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert read.driver_threshold(501, "X Y", DAY) is None
