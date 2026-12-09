"""Порог пассажиров по объекту — на настоящем Postgres.

Сводка — это SQL, и фейковый курсор проверил бы только число подстановок,
а не то, что считается. Поэтому сводка считается на временном кластере
(фикстура `pg` в conftest.py).

Правило пользователя от 24.10: в Childress день засчитывается только при
трёх пассажирах, начиная с недели 19.10. Остальные объекты — два, как было.
"""
from __future__ import annotations

import os
import sys
from datetime import date

import pytest

psycopg = pytest.importorskip("psycopg")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from db import svodka  # noqa: E402


RULE_DAY = date(2026, 10, 19)       # с этого понедельника в Childress нужно трое
BEFORE = date(2026, 10, 18)         # воскресенье прошлой недели — ещё по-старому
AFTER = date(2026, 10, 20)


@pytest.fixture
def db(pg, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg)
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE carpool, presence, carpool_snapshot, person,"
                     " payout_rule RESTART IDENTITY CASCADE")
        conn.execute("INSERT INTO site (id, name) VALUES ('CHILDRESS', 'Childress'),"
                     " ('TULANE', 'Tulane'), ('MELTECH', 'Meltech'), ('BUFFALO', 'Buffalo'),"
                     " ('BROWNSVILLE', 'Brownsville') ON CONFLICT DO NOTHING")
        # Города как на рабочей базе (решение 12/09): Мемфис — Tulane и Meltech.
        conn.execute("UPDATE site SET city = CASE WHEN id IN ('TULANE', 'MELTECH')"
                     " THEN 'Memphis' END")
        conn.execute("INSERT INTO payout_rule (site_id, valid_from, min_passengers)"
                     " VALUES ('CHILDRESS', %s, 3)", (RULE_DAY,))
        yield World(conn)


class World:
    """Люди, отметки и поездки — ровно столько, сколько нужно тесту."""

    def __init__(self, conn):
        self.conn = conn

    def person(self, name: str, site: str | None = None) -> int:
        row = self.conn.execute(
            "INSERT INTO person (full_name, name_key, current_site_id)"
            " VALUES (%s, %s, %s) RETURNING id",
            (name, " ".join(sorted(name.lower().split())), site)).fetchone()
        return row[0]

    def present(self, pid: int, day: date, site: str) -> None:
        self.conn.execute(
            "INSERT INTO presence (person_id, work_date, site_id, source)"
            " VALUES (%s, %s, %s, 'test')", (pid, day, site))

    def ride(self, day: date, driver: int, passengers: list[int]) -> None:
        for seat, pid in enumerate(passengers, start=1):
            self.conn.execute(
                "INSERT INTO carpool (ride_date, driver_id, passenger_id, seat, source)"
                " VALUES (%s, %s, %s, %s, 'snapshot')", (day, driver, pid, seat))

    def car(self, site: str, day: date, n_passengers: int, *, prefix: str,
            driver_present: bool = True) -> tuple[int, list[int]]:
        driver = self.person(f"Driver {prefix}", site)
        pax = [self.person(f"Pax {prefix}{i}", site) for i in range(n_passengers)]
        if driver_present:
            self.present(driver, day, site)
        self.ride(day, driver, pax)
        return driver, pax


def _days(info: dict, site: str, name: str) -> str:
    table = info["tables"].get(site, [])
    for row in table[1:]:
        if row[0] == name:
            return row[1]
    return ""


# ───────────────────────────── строгое правило ─────────────────────────────

def test_childress_two_passengers_are_not_enough_after_the_rule(db):
    db.car("CHILDRESS", AFTER, 2, prefix="c2")
    info = svodka.build(AFTER, AFTER, mode="strict")
    assert _days(info, "CHILDRESS", "Driver c2") == ""


def test_childress_three_passengers_count(db):
    db.car("CHILDRESS", AFTER, 3, prefix="c3")
    info = svodka.build(AFTER, AFTER, mode="strict")
    assert _days(info, "CHILDRESS", "Driver c3") == "1"


def test_childress_two_passengers_still_count_before_the_rule(db):
    """Правило со дня, а не задним числом: пересчёт прошлой недели не меняется."""
    db.car("CHILDRESS", BEFORE, 2, prefix="old")
    info = svodka.build(BEFORE, BEFORE, mode="strict")
    assert _days(info, "CHILDRESS", "Driver old") == "1"


def test_other_sites_keep_two_passengers(db):
    db.car("TULANE", AFTER, 2, prefix="t2")
    info = svodka.build(AFTER, AFTER, mode="strict")
    assert _days(info, "TULANE", "Driver t2") == "1"


def test_threshold_follows_the_site_of_the_day_not_the_home_site(db):
    """Объект дня — из присутствия: тюлейновец, отмеченный в Childress, по правилу Childress."""
    driver = db.person("Driver moved", "TULANE")
    pax = [db.person(f"Pax moved{i}", "TULANE") for i in range(2)]
    db.present(driver, AFTER, "CHILDRESS")
    db.ride(AFTER, driver, pax)
    info = svodka.build(AFTER, AFTER, mode="strict")
    assert _days(info, "CHILDRESS", "Driver moved") == ""


# ──────────────────────────── справедливое правило ───────────────────────────

def test_fair_childress_recorded_two_is_not_enough(db):
    db.car("CHILDRESS", AFTER, 2, prefix="f2")
    info = svodka.build(AFTER, AFTER, mode="fair")
    assert _days(info, "CHILDRESS", "Driver f2") == ""


def test_fair_disputed_childress_day_needs_three_free_passengers_at_work(db):
    """Спорный день: записи нет, но постоянные пассажиры на работе.
    В Childress их должно быть трое, а не двое."""
    two = date(2026, 10, 21)
    three = date(2026, 10, 22)
    driver, pax = db.car("CHILDRESS", AFTER, 3, prefix="pool")
    for day, at_work in ((two, pax[:2]), (three, pax)):
        db.present(driver, day, "CHILDRESS")
        for p in at_work:
            db.present(p, day, "CHILDRESS")
    info = svodka.build(AFTER, three, mode="fair")
    # 20.10 записан с тремя, 22.10 спорный и трое на работе; 21.10 — только двое.
    assert _days(info, "CHILDRESS", "Driver pool") == "2"


def test_fair_disputed_tulane_day_still_needs_two(db):
    driver, pax = db.car("TULANE", AFTER, 2, prefix="tp")
    day = date(2026, 10, 21)
    db.present(driver, day, "TULANE")
    for p in pax:
        db.present(p, day, "TULANE")
    info = svodka.build(AFTER, day, mode="fair")
    assert _days(info, "TULANE", "Driver tp") == "2"


# ─────────────────────── колонки «возил», табель, без отметки ───────────────────────

def test_drove_column_counts_only_days_that_meet_the_site_rule(db):
    driver, pax = db.car("CHILDRESS", AFTER, 2, prefix="dr")
    day = date(2026, 10, 21)
    extra = db.person("Pax dr2", "CHILDRESS")
    db.present(driver, day, "CHILDRESS")
    db.ride(day, driver, pax + [extra])
    info = svodka.build(AFTER, day, mode="strict")
    row = next(r for r in info["tables"]["CHILDRESS"][1:] if r[0] == "Driver dr")
    drove = row[-4]
    assert drove == "1"


def test_timesheet_rule_needs_one_qualifying_ride_per_site(db):
    """Правило GAS: день за отметку, если в периоде была хоть одна поездка,
    проходящая порог объекта."""
    db.car("CHILDRESS", AFTER, 2, prefix="ts")
    info = svodka.build(AFTER, AFTER, mode="timesheet")
    assert _days(info, "CHILDRESS", "Driver ts") == ""


def test_unmarked_list_uses_the_home_site_rule(db):
    """Без отметки объекта дня нет — порог берётся по текущему объекту человека."""
    db.car("CHILDRESS", AFTER, 2, prefix="um2", driver_present=False)
    db.car("CHILDRESS", AFTER, 3, prefix="um3", driver_present=False)
    info = svodka.build(AFTER, AFTER, mode="strict")
    names = [name for name, _ in info["unmarked"]]
    assert "Driver um3" in names
    assert "Driver um2" not in names


# ─────────────────────────────── город объекта ───────────────────────────────

SCHEMA = os.path.join(ROOT, "db", "schema.sql")


def test_schema_puts_tulane_and_meltech_in_memphis_once(pg):
    """Решение 12/09: Мемфис — это Tulane и Meltech, остальные объекты — свои
    города. Город засевается один раз, при появлении колонки: дальше
    справочником владеет администратор, и рестарт бота его правку не трогает."""
    schema = open(SCHEMA, encoding="utf-8").read()
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("INSERT INTO site (id, name) VALUES ('TULANE', 'Tulane'),"
                     " ('MELTECH', 'Meltech'), ('BUFFALO', 'Buffalo')"
                     " ON CONFLICT DO NOTHING")
        conn.execute("ALTER TABLE site DROP COLUMN IF EXISTS city")
        conn.execute(schema)
        city = dict(conn.execute(
            "SELECT id, city FROM site WHERE id IN ('TULANE', 'MELTECH', 'BUFFALO')"))
        assert city == {"TULANE": "Memphis", "MELTECH": "Memphis", "BUFFALO": None}

        conn.execute("UPDATE site SET city = 'Elsewhere' WHERE id = 'MELTECH'")
        conn.execute(schema)
        assert conn.execute("SELECT city FROM site WHERE id = 'MELTECH'").fetchone()[0] == "Elsewhere"
        conn.execute("UPDATE site SET city = 'Memphis' WHERE id = 'MELTECH'")


def test_site_city_falls_back_to_the_site_itself(pg):
    """Объект без города — сам себе город: Buffalo не равен Childress."""
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("INSERT INTO site (id, name, city) VALUES ('TULANE', 'Tulane', 'Memphis'),"
                     " ('BUFFALO', 'Buffalo', NULL) ON CONFLICT (id) DO UPDATE SET city = EXCLUDED.city")
        got = conn.execute("SELECT site_city('TULANE'), site_city('BUFFALO'),"
                           " site_city('NOWHERE')").fetchone()
    assert got == ("Memphis", "BUFFALO", "NOWHERE")


# ──────────────── одна поездка — один водитель, тот же город ────────────────
# Решения 12/07 и 12/09 (bot_issues.md п.9). Сводка 11/23–12/06 снимала такие
# дни руками: пассажир из пула сам вёз свою машину, один пассажир держал порог
# у двух водителей, пассажир работал в другом городе.

D1, D2, D3 = date(2026, 10, 20), date(2026, 10, 21), date(2026, 10, 22)


def _comment(info: dict, site: str, name: str) -> str:
    table = info["tables"].get(site, [])
    return next((row[-1] for row in table[1:] if row[0] == name), "")


def test_recorded_passenger_who_worked_only_in_another_city_does_not_count(db):
    """Anbar Ghazalov: пассажиры в карточке, а работали в Buffalo."""
    driver, pax = db.car("TULANE", D1, 2, prefix="away")
    db.present(pax[1], D1, "BUFFALO")
    info = svodka.build(D1, D1, mode="fair")
    assert _days(info, "TULANE", "Driver away") == ""


def test_unmarked_recorded_passenger_still_counts(db):
    """Решение 06.10 остаётся: присутствие записанных пассажиров не проверяется,
    снимает только отметка в другом городе."""
    db.car("TULANE", D1, 2, prefix="off")
    info = svodka.build(D1, D1, mode="fair")
    assert _days(info, "TULANE", "Driver off") == "1"


def test_meltech_is_the_same_city_as_tulane(db):
    driver, pax = db.car("TULANE", D1, 2, prefix="mem")
    db.present(pax[1], D1, "MELTECH")
    info = svodka.build(D1, D1, mode="fair")
    assert _days(info, "TULANE", "Driver mem") == "1"


def test_passenger_marked_in_two_cities_counts_if_one_is_the_drivers(db):
    driver, pax = db.car("TULANE", D1, 2, prefix="two")
    db.present(pax[1], D1, "BUFFALO")
    db.present(pax[1], D1, "TULANE")
    info = svodka.build(D1, D1, mode="fair")
    assert _days(info, "TULANE", "Driver two") == "1"


def test_disputed_day_counts_only_pool_passengers_at_work_in_the_drivers_city(db):
    """FARRUKHJON Muminov: JAMSHED OLIMOV из пула уже работал в Brownsville."""
    driver, pax = db.car("TULANE", D1, 2, prefix="far")
    db.present(driver, D2, "TULANE")
    db.present(pax[0], D2, "BROWNSVILLE")
    db.present(pax[1], D2, "TULANE")
    info = svodka.build(D1, D2, mode="fair")
    assert _days(info, "TULANE", "Driver far") == "1"


def test_pool_passenger_who_drove_his_own_car_that_day_does_not_count(db):
    """Alier Shabolov: Vadim Nasilobekov из его пула в тот же день вёз свою машину."""
    driver, pax = db.car("TULANE", D1, 2, prefix="al")
    vadim = pax[1]
    db.present(driver, D2, "TULANE")
    db.present(pax[0], D2, "TULANE")
    db.present(vadim, D2, "TULANE")
    db.ride(D2, vadim, [db.person("Rider x", "TULANE"), db.person("Rider y", "TULANE")])
    info = svodka.build(D1, D2, mode="fair")
    assert _days(info, "TULANE", "Driver al") == "1"
    assert _days(info, "TULANE", "Pax al1") == "1"      # свои дни он сохраняет


def test_pool_passenger_of_two_drivers_counts_for_the_one_who_added_him_later(db):
    """Sarvinoz 11/29 держала порог у Ruslan Uzhakhov и у Firdavs Ramonbekov.
    Засчитывается тому, у кого она записана позже (правило конфликтов)."""
    shared = db.person("Shared pax", "TULANE")
    early, late = db.person("Driver early", "TULANE"), db.person("Driver late", "TULANE")
    p_early, p_late = db.person("Pax early", "TULANE"), db.person("Pax late", "TULANE")
    db.present(early, D1, "TULANE")
    db.ride(D1, early, [shared, p_early])
    db.present(late, D2, "TULANE")
    db.ride(D2, late, [shared, p_late])
    for p in (early, late, shared, p_early, p_late):
        db.present(p, D3, "TULANE")
    info = svodka.build(D1, D3, mode="fair")
    assert _days(info, "TULANE", "Driver early") == "1"
    assert _days(info, "TULANE", "Driver late") == "2"


def test_lost_days_are_named_not_silent(db):
    """Снятый день должен быть виден: в отчёте и в комментарии водителя."""
    driver, pax = db.car("TULANE", D1, 2, prefix="far")
    db.present(driver, D2, "TULANE")
    db.present(pax[0], D2, "BROWNSVILLE")
    db.present(pax[1], D2, "TULANE")
    info = svodka.build(D1, D2, mode="fair")
    assert ("Driver far", D2, "Pax far0", "работал в Brownsville") in info["dropped"]
    assert "10/21: Pax far0 работал в Brownsville" in _comment(info, "TULANE", "Driver far")


def test_lost_day_names_the_driver_who_kept_the_passenger(db):
    shared = db.person("Shared pax", "TULANE")
    early, late = db.person("Driver early", "TULANE"), db.person("Driver late", "TULANE")
    p_early = db.person("Pax early", "TULANE")
    db.present(early, D1, "TULANE")
    db.ride(D1, early, [shared, p_early])
    db.present(late, D2, "TULANE")
    db.ride(D2, late, [shared, db.person("Pax late", "TULANE")])
    for p in (early, late, shared, p_early):
        db.present(p, D3, "TULANE")
    info = svodka.build(D1, D3, mode="fair")
    assert ("Driver early", D3, "Shared pax", "ехал у Driver late") in info["dropped"]
