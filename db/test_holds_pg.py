"""Открепление админом (п.5 недочётов) — на настоящем Postgres.

Админ открепил пассажира от водителя — этот водитель не вписывает его обратно,
пока админ не разрешит (/allow). Другие водители — могут.
"""
from __future__ import annotations

import os
import sys

import pytest

psycopg = pytest.importorskip("psycopg")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import holds  # noqa: E402


@pytest.fixture
def db(pg, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg)
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE unlink_hold, audit_log RESTART IDENTITY")
        holds.invalidate()
        yield conn


def test_hold_is_per_driver(db):
    holds.add(111, "Chingiz Churiumov", by="admin:1")
    assert holds.keys_for(111) == {"chingiz churiumov"}
    assert holds.keys_for(222) == set()


def test_allow_releases_for_every_driver(db):
    holds.add(111, "Chingiz Churiumov", by="admin:1")
    holds.add(222, "CHURIUMOV Chingiz", by="admin:1")
    assert holds.release("Chingiz Churiumov", by="admin:1") == 2
    assert holds.keys_for(111) == set() and holds.keys_for(222) == set()


def test_hold_and_release_are_in_audit_log(db):
    holds.add(111, "Chingiz Churiumov", by="admin:1")
    holds.release("Chingiz Churiumov", by="admin:1")
    acts = [r[0] for r in db.execute("SELECT action FROM audit_log ORDER BY id").fetchall()]
    assert acts == ["unlink_hold", "unlink_release"]


def test_repeat_unlink_is_one_hold(db):
    holds.add(111, "Chingiz Churiumov", by="admin:1")
    holds.add(111, "Chingiz Churiumov", by="admin:1")
    assert db.execute("SELECT count(*) FROM unlink_hold").fetchone()[0] == 1


def test_without_database_nobody_is_held(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    holds.invalidate()
    assert holds.keys_for(111) == set()
