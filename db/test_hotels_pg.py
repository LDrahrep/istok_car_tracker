"""Отели на настоящем Postgres: где человек живёт на дату и кто его соседи."""
from __future__ import annotations

from datetime import date

import pytest

psycopg = pytest.importorskip("psycopg")

DAY = date(2026, 12, 29)


@pytest.fixture
def conn(pg):
    with psycopg.connect(pg, autocommit=True) as c:
        c.execute("TRUNCATE hotel_stay, hotel_name_map, hotel_import_run, hotel,"
                  " tg_link, tg_link_attempt, person RESTART IDENTITY CASCADE")
        c.execute("INSERT INTO site (id, name) VALUES ('BROWNSVILLE', 'Brownsville')"
                  " ON CONFLICT DO NOTHING")
        # 1, 2 — рядом на Expressway 83 (один район), 3 — другой район.
        c.execute("INSERT INTO hotel (site_id, name, address, city, area) VALUES"
                  " ('BROWNSVILLE', 'Candlewood', '4319 S Expy 83', 'Harlingen', 'Expy 83'),"
                  " ('BROWNSVILLE', 'Best Western', '4317 S Expy 83', 'Harlingen', 'Expy 83'),"
                  " ('BROWNSVILLE', 'La Copa', '350 Padre Blvd', 'South Padre Island', 'Padre')")
        for name, shift in [("Firuz Rasulov", "night"), ("Ismatov Navid", "night"),
                            ("Isfandiyor Boltubaev", "night"), ("Afsona Bovarova", "day"),
                            ("Maksim Zosimov", "day"), ("Andrii Pylka", "day")]:
            c.execute("INSERT INTO person (full_name, name_key, shift) VALUES (%s, %s, %s)",
                      (name, " ".join(sorted(name.lower().split())), shift))
        yield c


def stay(c, hotel, person, room="", ref="", dates=("2026-12-23", "2026-12-30"),
         status="active", current=True):
    c.execute("INSERT INTO hotel_stay (hotel_id, room, raw_name, name_key, person_id,"
              " match_method, dates_raw, check_in, check_out, status, booking_ref, is_current)"
              " SELECT %s, %s, p.full_name, p.name_key, p.id, 'key', %s, %s, %s, %s, %s, %s"
              " FROM person p WHERE p.id = %s",
              (hotel, room, f"{dates[0]}-{dates[1]}", dates[0], dates[1], status, ref,
               current, person))


def where(c, person, day=DAY):
    return c.execute("SELECT hotel_id, room FROM person_stay(%s, %s)", (person, day)).fetchall()


def neighbors(c, person, day=DAY):
    return [(r[0], r[5]) for r in c.execute(
        "SELECT * FROM hotel_neighbors(%s, %s)", (person, day)).fetchall()]


def test_stay_on_date_skips_canceled_future_and_stale(conn):
    stay(conn, 1, 1, room="208", ref="AF2")
    assert where(conn, 1) == [(1, "208")]
    assert where(conn, 1, date(2026, 12, 22)) == []          # ещё не заехал
    stay(conn, 2, 2, status="canceled")
    stay(conn, 3, 3, current=False)                          # пропал из листа
    assert where(conn, 2) == [] and where(conn, 3) == []


def test_active_outlives_check_out_by_21_days(conn):
    """Продления в листе не отмечают: Active «11/29-12/14» на 12/29 ещё живёт."""
    stay(conn, 1, 1, dates=("2026-11-29", "2026-12-14"))
    assert where(conn, 1) == [(1, "")]
    assert where(conn, 1, date(2027, 1, 4)) == [(1, "")]     # 21-й день
    assert where(conn, 1, date(2027, 1, 5)) == []


def test_other_statuses_end_on_check_out(conn):
    stay(conn, 1, 1, dates=("2026-12-20", "2026-12-28"), status="unknown")
    stay(conn, 1, 2, dates=("2027-01-03", "2027-02-03"), status="upcoming")
    assert where(conn, 1) == [] and where(conn, 2) == []
    assert where(conn, 2, date(2027, 1, 3)) == [(1, "")]


def test_overdue_stay_gives_way_to_new_booking(conn):
    stay(conn, 1, 4, dates=("2026-11-29", "2026-12-14"))
    stay(conn, 3, 4, dates=("2026-12-27", "2027-01-27"))
    assert where(conn, 4) == [(3, "")]


def test_moved_hotel_takes_latest_check_in(conn):
    stay(conn, 3, 4, dates=("2026-12-14", "2027-01-14"))
    stay(conn, 1, 4, dates=("2026-12-24", "2027-01-24"))
    assert where(conn, 4) == [(1, "")]


def test_neighbors_rank_room_then_hotel_then_area(conn):
    stay(conn, 1, 1, room="208", ref="AF2")
    stay(conn, 1, 3, room="208", ref="AF2")                  # сосед по комнате
    stay(conn, 1, 2, room="206", ref="AF6")                  # тот же отель
    stay(conn, 2, 5, room="303", ref="K4")                   # соседний отель района
    stay(conn, 3, 6, room="104", ref="B2")                   # другой район — не видно
    assert neighbors(conn, 1) == [(3, 1), (2, 2), (5, 3)]


def test_hotel_without_area_shows_only_own_hotel(conn):
    conn.execute("UPDATE hotel SET area = ''")
    stay(conn, 1, 1, ref="A1")
    stay(conn, 1, 2, ref="A3")
    stay(conn, 2, 5, ref="K4")
    assert neighbors(conn, 1) == [(2, 2)]


def test_no_stay_no_neighbors(conn):
    stay(conn, 1, 2, ref="A3")
    assert neighbors(conn, 1) == []


def test_same_booking_twice_is_one_row(conn):
    stay(conn, 1, 1, room="208")
    with pytest.raises(psycopg.errors.UniqueViolation):
        stay(conn, 1, 1, room="208")


def test_name_map_goes_with_person(conn):
    conn.execute("INSERT INTO hotel_name_map (name_key, raw_name, person_id)"
                 " VALUES ('isnatov navid', 'ISNATOV NAVID', 2), ('charge no', 'no charge', NULL)")
    conn.execute("DELETE FROM person WHERE id = 2")
    assert conn.execute("SELECT name_key FROM hotel_name_map").fetchall() == [("charge no",)]


def test_one_live_link_per_account_and_per_person(conn):
    conn.execute("INSERT INTO tg_link (telegram_id, person_id, method) VALUES (111, 2, 'hotel_check')")
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO tg_link (telegram_id, person_id, method) VALUES (111, 3, 'admin')")
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO tg_link (telegram_id, person_id, method) VALUES (222, 2, 'admin')")
    conn.execute("UPDATE tg_link SET revoked_at = now(), revoked_by = 'admin:1' WHERE telegram_id = 111")
    conn.execute("INSERT INTO tg_link (telegram_id, person_id, method) VALUES (222, 2, 'admin')")
    assert conn.execute("SELECT count(*) FROM tg_link").fetchone()[0] == 2
