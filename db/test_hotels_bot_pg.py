"""Отели в боте на настоящем Postgres: опознание, привязка, кого предложить,
запросы «попроситься» и лимиты."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from db import hotels as H

psycopg = pytest.importorskip("psycopg")

DAY = date(2026, 12, 29)
DRIVER_TG = 5001

PEOPLE = [  # имя, смена, telegram_id
    ("Maksim Zosimov", "day", DRIVER_TG),      # 1 — водитель
    ("Andrii Pylka", "day", None),             # 2 — сосед по комнате
    ("Sadonsho Davlatshoev", "day", None),     # 3 — тот же отель
    ("Firuz Rasulov", "night", None),          # 4 — другая смена
    ("Umar Mukharamov", "day", 5002),          # 5 — другой водитель, тот же отель
    ("Afsona Bovarova", "day", None),          # 6 — соседний отель того же района
    ("Umedjon Islomov", "day", None),          # 7 — заехал давно, без отметок
    ("Biloljon Yusupov", "day", None),         # 8 — новичок без отметок
    ("Alpamyshova Chynara", "day", None),      # 9 — под запретом
]


@pytest.fixture
def conn(pg):
    with psycopg.connect(pg, autocommit=True) as c:
        c.execute("TRUNCATE ride_request, hotel_stay, hotel_name_map, hotel_import_run, hotel,"
                  " tg_link, tg_link_attempt, passenger_block, unlink_hold, presence, carpool,"
                  " audit_log, person RESTART IDENTITY CASCADE")
        c.execute("INSERT INTO site (id, name) VALUES ('BROWNSVILLE', 'Brownsville'),"
                  " ('TULANE', 'Tulane') ON CONFLICT DO NOTHING")
        c.execute("INSERT INTO hotel (site_id, name, area) VALUES"
                  " ('BROWNSVILLE', 'Candlewood', 'Harlingen-south'),"
                  " ('BROWNSVILLE', 'Best Western', 'Harlingen-south'),"
                  " ('BROWNSVILLE', 'La Copa', 'Island')")
        for name, shift, tg in PEOPLE:
            c.execute("INSERT INTO person (full_name, name_key, shift, telegram_id, current_site_id)"
                      " VALUES (%s, %s, %s, %s, 'BROWNSVILLE')",
                      (name, " ".join(sorted(name.lower().split())), shift, tg))
        yield c


def stay(c, hotel, person, ref="", check_in="2026-12-20", check_out="2027-01-20"):
    c.execute("INSERT INTO hotel_stay (hotel_id, raw_name, name_key, person_id, match_method,"
              " dates_raw, check_in, check_out, status, booking_ref)"
              " SELECT %s, full_name, name_key, id, 'key', %s, %s, %s, 'active', %s"
              " FROM person WHERE id = %s",
              (hotel, f"{check_in}-{check_out}", check_in, check_out, ref, person))


def mark(c, person, day=DAY - timedelta(days=2)):
    c.execute("INSERT INTO presence (person_id, work_date, site_id, source)"
              " VALUES (%s, %s, 'BROWNSVILLE', 'test')", (person, day))


@pytest.fixture
def town(conn):
    """Водитель 1 живёт в Candlewood с 2; 3, 4, 5, 7, 8, 9 — тоже Candlewood,
    6 — в Best Western того же района."""
    stay(conn, 1, 1, ref="AF2")
    stay(conn, 1, 2, ref="AF2")
    for p in (3, 4, 5, 9):
        stay(conn, 1, p, ref=f"R{p}")
    stay(conn, 2, 6)
    stay(conn, 1, 7, check_in="2026-11-01")
    stay(conn, 1, 8, check_in="2026-12-26")
    for p in (1, 2, 3, 4, 5, 6, 9):
        mark(conn, p)
    mark(conn, 7, DAY - timedelta(days=40))
    conn.execute("INSERT INTO passenger_block (name_key, full_name) VALUES"
                 " ('alpamyshova chynara', 'Alpamyshova Chynara')")
    return conn


def names(cands):
    return [c.full_name for c in cands]


# ─────────────────────────── опознание и привязка ───────────────────────────

def test_whoami_driver_link_and_stranger(conn):
    assert H.whoami(conn, DRIVER_TG).via == "driver"
    assert H.whoami(conn, 777) is None
    assert H.link(conn, 777, 2)
    me = H.whoami(conn, 777)
    assert (me.full_name, me.via) == ("Andrii Pylka", "link")


def test_name_lookup_ignores_order_and_case(conn):
    assert H.person_by_name(conn, "pylka ANDRII").full_name == "Andrii Pylka"
    assert H.person_by_name(conn, "Andrii Pilka") is None
    assert "Andrii Pylka" in H.suggest_names(conn, "Andrii Pilka")


def test_one_account_one_person(conn):
    assert H.link(conn, 777, 2)
    assert H.link(conn, 777, 2), "повторная привязка того же — не ошибка"
    assert not H.link(conn, 888, 2), "чужое имя уже привязано"
    assert not H.link(conn, 777, 3), "аккаунт уже привязан к другому"
    assert not H.link(conn, 888, 1), "за водителем стоит его аккаунт"
    assert H.link_owner(conn, 2) == 777


def test_link_pauses_after_two_wrong_hotels(conn):
    H.log_attempt(conn, 777, 2, "Andrii Pylka", "wrong_hotel")
    assert not H.link_blocked(conn, 777)
    H.log_attempt(conn, 777, 2, "Andrii Pylka", "wrong_hotel")
    assert H.link_blocked(conn, 777)


def test_link_pauses_after_three_names(conn):
    for p in (2, 3, 6):
        H.log_attempt(conn, 777, p, "", "not_me")
    assert H.link_blocked(conn, 777)


def test_stay_of_only_brownsville(conn):
    stay(conn, 1, 2)
    assert H.stay_of(conn, 2, DAY).hotel_name == "Candlewood"
    conn.execute("UPDATE hotel SET site_id = 'TULANE' WHERE id = 1")
    assert H.stay_of(conn, 2, DAY) is None


def test_linked_accounts_for_notice(conn):
    H.link(conn, 777, 2)
    assert H.linked_accounts(conn, ["pylka andrii", "Sadonsho Davlatshoev"]) == {"pylka andrii": 777}


# ─────────────────────────── кого предложить водителю ───────────────────────────

def test_driver_sees_own_shift_roommate_first(town):
    cands = H.driver_candidates(town, 1, DRIVER_TG, DAY)
    assert names(cands)[0] == "Andrii Pylka" and cands[0].roommate
    assert "Firuz Rasulov" not in names(cands), "ночная смена дневному водителю не нужна"
    assert "Afsona Bovarova" not in names(cands), "соседний отель — отдельной кнопкой"


def test_hidden_blocked_stale_kept_newcomer(town):
    cands = {c.full_name: c for c in H.driver_candidates(town, 1, DRIVER_TG, DAY)}
    assert "Alpamyshova Chynara" not in cands, "под запретом"
    assert "Umedjon Islomov" not in cands, "заехал давно и 40 дней без отметок"
    assert cands["Biloljon Yusupov"].new, "заехал 3 дня назад — новичок с 🆕"


def test_unlink_hold_hides_only_from_that_driver(town):
    town.execute("INSERT INTO unlink_hold (driver_tg, name_key, full_name)"
                 " VALUES (%s, 'davlatshoev sadonsho', 'Sadonsho Davlatshoev')", (DRIVER_TG,))
    assert "Sadonsho Davlatshoev" not in names(H.driver_candidates(town, 1, DRIVER_TG, DAY))
    assert "Sadonsho Davlatshoev" in names(H.driver_candidates(town, 5, 5002, DAY))


def test_own_passengers_hidden_others_marked(town):
    town.execute("INSERT INTO carpool (ride_date, driver_id, passenger_id, seat, source) VALUES"
                 " (%s, 1, 2, 1, 'bot'), (%s, 5, 3, 1, 'bot')", (DAY, DAY))
    cands = {c.full_name: c for c in H.driver_candidates(town, 1, DRIVER_TG, DAY)}
    assert "Andrii Pylka" not in cands, "уже едет с этим водителем"
    assert cands["Sadonsho Davlatshoev"].taken_by == "Umar Mukharamov"


def test_area_list_is_separate(town):
    assert names(H.driver_candidates(town, 1, DRIVER_TG, DAY, area=True)) == ["Afsona Bovarova"]


def test_driver_without_stay_gets_nothing(conn):
    assert H.driver_candidates(conn, 1, DRIVER_TG, DAY) == []


# ─────────────────────────── водители для пассажира ───────────────────────────

def test_passenger_sees_drivers_of_hotel_then_area(town):
    hits = H.hotel_drivers(town, 3, DAY)
    assert [(h.full_name, h.same_hotel) for h in hits] == [
        ("Maksim Zosimov", True), ("Umar Mukharamov", True)]
    assert [h.full_name for h in H.hotel_drivers(town, 6, DAY)] == [
        "Maksim Zosimov", "Umar Mukharamov"], "из соседнего отеля района"
    assert all(not h.same_hotel for h in H.hotel_drivers(town, 6, DAY))


def test_passenger_does_not_see_other_shift_or_stale_drivers(town):
    assert H.hotel_drivers(town, 4, DAY) == [], "ночному — дневные водители не нужны"
    town.execute("DELETE FROM presence WHERE person_id = 5")
    assert [h.full_name for h in H.hotel_drivers(town, 3, DAY)] == ["Maksim Zosimov"]


# ─────────────────────────── лимиты ───────────────────────────

def test_hotel_adds_counted_per_driver(conn):
    H.log_hotel_add(conn, DRIVER_TG, "Maksim Zosimov", ["Andrii Pylka", "Sadonsho Davlatshoev"])
    H.log_hotel_add(conn, 5002, "Umar Mukharamov", ["Afsona Bovarova"])
    assert H.hotel_adds_used(conn, DRIVER_TG) == 2
    conn.execute("UPDATE audit_log SET happened_at = now() - interval '8 days'"
                 " WHERE (details->>'driver_tg')::bigint = %s", (DRIVER_TG,))
    assert H.hotel_adds_used(conn, DRIVER_TG) == 0


def test_request_limits(conn):
    assert H.request_refusal(conn, 2, 1) is None
    r1 = H.request_create(conn, 2, 777, 1, DRIVER_TG)
    assert H.request_refusal(conn, 2, 1) == "hreq.already_sent"
    H.request_create(conn, 2, 777, 5, 5002)
    assert H.request_refusal(conn, 2, 3) == "hreq.too_many_pending"
    assert H.request_close(conn, r1, "declined")
    assert not H.request_close(conn, r1, "accepted"), "второй ответ не срабатывает"
    assert H.request_refusal(conn, 2, 1) == "hreq.declined_recently"


def test_requests_per_day(conn):
    for d in (1, 3, 5, 6, 7):
        rid = H.request_create(conn, 2, 777, d, 9000 + d)
        H.request_close(conn, rid, "canceled")
    assert H.request_refusal(conn, 2, 8) == "hreq.too_many_today"


def test_request_remind_once_then_expire(conn):
    rid = H.request_create(conn, 2, 777, 1, DRIVER_TG)
    assert H.requests_due(conn) == ([], [])
    conn.execute("UPDATE ride_request SET created_at = now() - interval '7 hours'")
    remind, expired = H.requests_due(conn)
    assert [r.id for r in remind] == [rid] and expired == []
    assert H.requests_due(conn) == ([], []), "напоминание одно"
    conn.execute("UPDATE ride_request SET created_at = now() - interval '25 hours'")
    remind, expired = H.requests_due(conn)
    assert remind == [] and [(r.id, r.status) for r in expired] == [(rid, "expired")]
    req = H.request_get(conn, rid)
    assert (req.passenger_name, req.driver_name) == ("Andrii Pylka", "Maksim Zosimov")


def test_admin_revokes_a_link(conn):
    H.link(conn, 777, 2)
    assert H.revoke_link(conn, "pylka andrii", "admin:1") == ("Andrii Pylka", 777)
    assert H.whoami(conn, 777) is None
    assert H.revoke_link(conn, "Andrii Pylka", "admin:1") is None
    assert H.link(conn, 888, 2), "после отзыва имя можно привязать заново"
