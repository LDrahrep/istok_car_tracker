"""Запрет админа на настоящем Postgres: кого водителям вписывать нельзя."""
from __future__ import annotations

import os
import sys

import pytest

psycopg = pytest.importorskip("psycopg")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import blocks  # noqa: E402


@pytest.fixture
def conn(pg, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg)
    blocks.invalidate()
    with psycopg.connect(pg, autocommit=True) as c:
        c.execute("TRUNCATE passenger_block, audit_log, person RESTART IDENTITY CASCADE")
        c.execute("INSERT INTO person (full_name, name_key, shift) VALUES"
                  " ('Ali Shonazarov', 'ali shonazarov', 'day'),"
                  " ('Firuz Ayombekov', 'ayombekov firuz', 'day')")
        yield c
    blocks.invalidate()


def test_block_by_any_word_order_stores_the_roster_name(conn):
    assert blocks.add("SHONAZAROV ali", reason="призрак", by="admin:7") == "Ali Shonazarov"
    assert blocks.keys() == {"ali shonazarov"}
    assert blocks.listing()[0][:2] == ("Ali Shonazarov", "призрак")


def test_unknown_name_is_not_blocked(conn):
    """Опечатка в команде не должна молча ничего не запретить."""
    assert blocks.add("Ali Shonazarovv") is None
    assert blocks.keys() == set()


def test_blocking_twice_keeps_one_row_and_new_reason(conn):
    blocks.add("Ali Shonazarov", reason="старая")
    blocks.add("Ali Shonazarov", reason="новая")
    assert [(n, r) for n, r, _ in blocks.listing()] == [("Ali Shonazarov", "новая")]


def test_allow_lifts_the_block(conn):
    blocks.add("Ali Shonazarov")
    blocks.add("Firuz Ayombekov")
    assert blocks.remove("ali SHONAZAROV") == "Ali Shonazarov"
    assert blocks.keys() == {"ayombekov firuz"}
    assert blocks.remove("Ali Shonazarov") is None


def test_every_change_is_in_the_audit_log(conn):
    blocks.add("Ali Shonazarov", reason="призрак", by="admin:7")
    blocks.remove("Ali Shonazarov", by="admin:7")
    rows = conn.execute("SELECT actor, action, subject FROM audit_log ORDER BY id").fetchall()
    assert rows == [("admin:7", "passenger_block", "Ali Shonazarov"),
                    ("admin:7", "passenger_allow", "Ali Shonazarov")]


def test_keys_see_a_new_block_at_once(conn):
    """Кэш не должен давать вписать человека в первые секунды после запрета."""
    assert blocks.keys() == set()
    blocks.add("Ali Shonazarov")
    assert blocks.keys() == {"ali shonazarov"}


def test_without_database_nobody_is_blocked(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    blocks.invalidate()
    assert blocks.keys() == set()
    assert blocks.listing() == []


def test_broken_database_does_not_break_adding_passengers(monkeypatch):
    """Сбой базы — запрет не действует, но бот продолжает работать."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    blocks.invalidate()
    assert blocks.keys() == set()
