"""Импорт листа отелей: разбор, сопоставление имён и запись."""
from __future__ import annotations

import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import hotels_import as hi  # noqa: E402
from db.hotels import default_label  # noqa: E402

TODAY = date(2026, 12, 29)
H = ["#", "type", "room #", "dates", "status", "car", "notes", ""]


def block(header, rows):
    """Блок листа: заголовок и строки по 8 колонок + пустая разделительная."""
    head = ["#", header, "type", "room #", "dates", "status", "car", "notes", ""]
    return [head] + [r + [""] * (9 - len(r)) for r in rows]


def grid():
    a = block("Candlewood Suites Harlingen By IHG   4319 South Expressway 83, Harlingen, TX", [
        ["1", "Langarova Davlatsulton", "single", "301", "11/29-12/14", "Active"],
        ["", "Farrukh Khushdilov "],
        ["2", "ISNATOV NAVID", "doubles ", "208", "12/23-12/30", "Active", "", "La Copa"],
        ["", "Odil Yusupov dad", "", "", "12/25-1/24", "", "y"],
        ["3", "", "double", "110", "12/20-12/21", "Canceled", "", "1 night"],
        [""],
    ])
    b = block("Motel 6 Harlingen, TX \n205 US-77 Frontage Rd, Harlingen, TX", [
        ["1", "Haroon Naderi Kathryn Naderi", "doubles", "107", "12/06-12/05", "Active"],
        ["", "ARMEN K SAHAKYAN"],
        ["2", "Nobody Unknown", "king", "", "12/00-01/10", "Active", "lacopa"],
        [""],
        [""],
        [""],
    ])
    rows = [ra + rb for ra, rb in zip(a, b)]
    # Второй отель ниже в колонке A — как Guest Inn под Candlewood.
    rows.append(["#", "Guest Inn - San Benito/Harlingen 2597 US-77 Bldg C, San Benito ", "type", "room #",
                 "dates", "status", "car", "notes"])
    rows.append(["1", "Bek Toromamatov", "king", "203", "12/12-12/26", "Active"])
    return rows


PERSONS = [
    hi.Person(1, "Langarova Davlatsulton", "davlatsulton langarova", "day", "BROWNSVILLE"),
    hi.Person(2, "Farrukh Khushdilov", "farrukh khushdilov", "day", "BROWNSVILLE"),
    hi.Person(3, "Ismatov Navid", "ismatov navid", "night", "BROWNSVILLE"),
    hi.Person(4, "Odil Yusupov", "odil yusupov", "night", "BROWNSVILLE"),
    hi.Person(5, "Haroon Naderi", "haroon naderi", "day", "BROWNSVILLE"),
    hi.Person(6, "Kathryn Naderi", "kathryn naderi", "day", "TULANE"),
    hi.Person(7, "Armen Sahakyan", "armen sahakyan", "night", "BROWNSVILLE"),
    hi.Person(8, "Bek Toromamatov", "bek toromamatov", "day", "BROWNSVILLE"),
]


# ─── разбор ───

def test_parse_finds_all_hotels_including_one_below():
    p = hi.parse_sheet(grid())
    assert [(h.name, h.city) for h in p.hotels] == [
        ("Candlewood Suites Harlingen By IHG", "Harlingen"),
        ("Motel 6 Harlingen, TX", "Harlingen"),
        ("Guest Inn - San Benito/Harlingen", "San Benito"),
    ]
    assert p.hotels[1].address == "205 US-77 Frontage Rd, Harlingen, TX"


def test_parse_room_is_two_lines_and_second_may_have_own_dates():
    p = hi.parse_sheet(grid())
    cw = [o for o in p.occupants if o.hotel == 0]
    assert [(o.raw_name, o.slot, o.room, o.booking_ref) for o in cw] == [
        ("Langarova Davlatsulton", 1, "301", "A2"), ("Farrukh Khushdilov", 2, "301", "A2"),
        ("ISNATOV NAVID", 1, "208", "A4"), ("Odil Yusupov dad", 2, "208", "A4"),
    ]
    assert cw[1].dates_raw == "11/29-12/14"                   # второй жилец — даты комнаты
    assert cw[3].dates_raw == "12/25-1/24" and cw[3].has_car is True
    assert cw[2].room_type == "double" and cw[2].notes == "La Copa"
    assert p.empty_rooms == 1                                 # отменённая без имён


def test_parse_block_ends_at_next_header_in_same_columns():
    p = hi.parse_sheet(grid())
    assert [o.raw_name for o in p.occupants if o.hotel == 2] == ["Bek Toromamatov"]


def test_car_column_junk_goes_to_notes():
    o = next(o for o in hi.parse_sheet(grid()).occupants if o.raw_name == "Nobody Unknown")
    assert o.has_car is None and o.notes == "lacopa"


@pytest.mark.parametrize("raw,ci,co", [
    ("12/25-1/24", date(2026, 12, 25), date(2027, 1, 24)),
    ("11/29-12/14", date(2026, 11, 29), date(2026, 12, 14)),
    ("12/21/-1/21", date(2026, 12, 21), date(2027, 1, 21)),
    ("1/3-2/3", date(2027, 1, 3), date(2027, 2, 3)),
    ("12/06-12/05", date(2026, 12, 6), None),                 # опечатка
    ("12/00-01/10", None, date(2027, 1, 10)),
    ("", None, None),
])
def test_dates(raw, ci, co):
    assert hi.parse_dates(raw, TODAY) == (ci, co)


# ─── сопоставление ───

def test_matching_levels():
    m = hi.Matcher(PERSONS, {"isnatov navid": 3})
    assert m.one("Langarova Davlatsulton") == (1, "key")
    assert m.one("DAVLATSULTON langarova") == (1, "key")      # регистр и порядок
    assert m.one("ISNATOV NAVID") == (3, "map")
    assert m.one("ARMEN K SAHAKYAN") == (7, "key")            # инициал
    assert m.one("Nobody Unknown") == (None, "none")


def test_two_people_in_one_cell_split_only_when_both_found():
    m = hi.Matcher(PERSONS, {})
    assert [(n, p) for n, p, _ in m.names_in_cell("Haroon Naderi Kathryn Naderi")] == [
        ("Haroon Naderi", 5), ("Kathryn Naderi", 6)]
    assert [p for _, p, _ in m.names_in_cell("Haroon Naderi Nobody Known")] == [None]


def test_tail_words_are_dropped():
    assert hi.clean_name("Odil Yusupov dad") == "Odil Yusupov"
    assert hi.clean_name("Bakhrom Atoev leaves 7th") == "Bakhrom Atoev"


def test_namesakes_are_not_guessed():
    persons = [hi.Person(1, "Alisher Kurbonov 1", "1 alisher kurbonov"),
               hi.Person(2, "Alisher Kurbonov 2", "2 alisher kurbonov")]
    assert hi.Matcher(persons, {}).one("Alisher Kurbonov II") == (None, "none")


def test_ignored_name():
    assert hi.Matcher(PERSONS, {"charge no": None}).one("no charge") == (None, "ignore")


def test_plan_report():
    p = hi.plan(hi.parse_sheet(grid()), PERSONS, {"isnatov navid": 3}, TODAY,
                people=[["DAY", "", "NIGHT"], ["Farrukh Khushdilov", "", "Ismatov Navid"],
                        ["", "", "Langarova Davlatsulton"]])
    assert len(p.stays) == 9 and p.matched == 8
    assert [u["name"] for u in p.unmatched] == ["Nobody Unknown"]
    assert {s["name"] for s in p.stale} == {"Langarova Davlatsulton", "Farrukh Khushdilov", "Bek Toromamatov"}
    assert {b["dates"] for b in p.bad_dates} == {"12/06-12/05", "12/00-01/10"}
    assert p.other_site == [{"name": "Kathryn Naderi", "site": "TULANE", "hotel": "Motel 6 Harlingen, TX"}]
    assert p.shift_mismatch == [{"name": "Langarova Davlatsulton", "base": "day", "people": "night"}]
    text = hi.report(p)
    assert "Не сопоставлены — 1" in text and "Nobody Unknown" in text


# ─── запись (настоящий Postgres) ───

psycopg = pytest.importorskip("psycopg")


@pytest.fixture
def conn(pg):
    with psycopg.connect(pg) as c:
        with c.cursor() as cur:
            cur.execute("TRUNCATE hotel_stay, hotel_name_map, hotel_import_run, hotel, audit_log,"
                        " person RESTART IDENTITY CASCADE")
            cur.execute("INSERT INTO site (id, name) VALUES ('BROWNSVILLE', 'Brownsville'),"
                        " ('TULANE', 'Tulane') ON CONFLICT DO NOTHING")
            for p in PERSONS:
                cur.execute("INSERT INTO person (id, full_name, name_key, shift, current_site_id)"
                            " VALUES (%s, %s, %s, %s, %s)", (p.id, p.full_name, p.name_key, p.shift, p.site))
        c.commit()
        yield c


def run(c, values=None, force=False):
    with c.cursor() as cur:
        persons, nm = hi.load_persons(cur), hi.load_name_map(cur)
    c.rollback()
    p = hi.plan(hi.parse_sheet(values or grid()), persons, nm, TODAY)
    return hi.apply(c, p, source="test", actor="test", force=force)


def q(c, sql, *a):
    with c.cursor() as cur:
        cur.execute(sql, a)
        return cur.fetchall()


def test_apply_writes_and_is_idempotent(conn):
    s1 = run(conn)
    assert s1["hotels"] == 3 and s1["stays"] == 9 and s1["gone"] == 0
    assert len(s1["new_hotels"]) == 3
    s2 = run(conn)
    assert s2["new_hotels"] == [] and s2["gone"] == 0
    assert q(conn, "SELECT count(*) FROM hotel_stay")[0][0] == 9
    assert q(conn, "SELECT count(*) FROM hotel")[0][0] == 3
    assert q(conn, "SELECT count(*) FROM hotel_import_run WHERE finished_at IS NOT NULL")[0][0] == 2
    assert q(conn, "SELECT count(*) FROM audit_log WHERE action = 'hotel_import'")[0][0] == 2
    # Сосед по комнате — одинаковый booking_ref, функция соседей его видит.
    assert q(conn, "SELECT person_id, rank FROM hotel_neighbors(1, %s)", TODAY)[0] == (2, 1)


def test_vanished_rows_become_history(conn):
    run(conn)
    g = grid()
    g[3][1] = ""                                               # ISNATOV NAVID выписан
    s = run(conn, g)
    assert s["gone"] == 1
    assert q(conn, "SELECT is_current FROM hotel_stay WHERE raw_name = 'ISNATOV NAVID'") == [(False,)]


def test_manual_match_survives_reimport(conn):
    run(conn)
    with conn.cursor() as cur:
        cur.execute("UPDATE hotel_stay SET person_id = 8, match_method = 'manual' WHERE raw_name = 'Nobody Unknown'")
    conn.commit()
    run(conn)
    assert q(conn, "SELECT person_id, match_method FROM hotel_stay WHERE raw_name = 'Nobody Unknown'") == [(8, "manual")]


def test_name_map_applies_on_next_import(conn):
    run(conn)
    assert q(conn, "SELECT person_id FROM hotel_stay WHERE raw_name = 'ISNATOV NAVID'") == [(None,)]
    with conn.cursor() as cur:
        cur.execute("INSERT INTO hotel_name_map (name_key, raw_name, person_id) VALUES ('isnatov navid', 'ISNATOV NAVID', 3)")
    conn.commit()
    run(conn)
    assert q(conn, "SELECT person_id, match_method FROM hotel_stay WHERE raw_name = 'ISNATOV NAVID'") == [(3, "map")]


def test_truncated_sheet_is_refused(conn):
    run(conn)
    tiny = grid()[:2]                                          # заголовок и первые строки
    with pytest.raises(hi.TooFewRows):
        run(conn, tiny)
    conn.rollback()
    assert q(conn, "SELECT count(*) FROM hotel_stay WHERE is_current")[0][0] == 9
    assert run(conn, tiny, force=True)["gone"] > 0


def test_apply_refuses_open_transaction(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT 1")
    p = hi.plan(hi.parse_sheet(grid()), PERSONS, {}, TODAY)
    with pytest.raises(RuntimeError):
        hi.apply(conn, p, source="t", actor="t")


@pytest.mark.parametrize("name,city,area", [
    ("La Copa Inn Beach Hotel", "South Padre Island", "island"),
    ("Casa Rosa Inn", "Port Isabel", "island"),
    ("ABVI & Suites San Benito", "San Benito", "san-benito"),
    ("Quality Inn Harlingen", "Harlingen", "harlingen-center"),
    ("Motel 6 Harlingen, TX", "Harlingen", "harlingen-center"),
    ("Candlewood Suites Harlingen By IHG", "Harlingen", "harlingen-south"),
])
def test_default_area(name, city, area):
    assert hi.default_area(name, city) == area


@pytest.mark.parametrize("name,city,label", [
    ("Candlewood Suites Harlingen By IHG", "Harlingen", "Candlewood · Harlingen"),
    ("Best Western Casa Villa Suites", "Harlingen", "Best Western Casa Villa · Harlingen"),
    ("Americas Best Value Inn Harlingen", "Harlingen", "Americas Best Value Inn · Harlingen"),
    ("Motel 6 Harlingen, TX", "Harlingen", "Motel 6 · Harlingen"),
    ("Americas Best Value Inn & Suites San Benito", "San Benito", "Americas Best Value Inn · San Benito"),
    ("Quality Inn Harlingen", "Harlingen", "Quality Inn · Harlingen"),
    ("Lone Star Inn - San Benito Los Indios", "San Benito", "Lone Star Inn · San Benito"),
    ("Casa Rosa Inn", "Port Isabel", "Casa Rosa Inn · Port Isabel"),
    ("Country Inn & Suites by Radisson, Harlingen", "Harlingen", "Country Inn · Harlingen"),
    ("La Copa Inn Beach Hotel", "South Padre Island", "La Copa Inn · South Padre"),
    ("Peninsula Island Resort & Spa", "South Padre Island", "Peninsula Island Resort · South Padre"),
    ("Blue Bay Inn and Suites", "South Padre Island", "Blue Bay Inn · South Padre"),
    ("South Padre Island Inn", "South Padre Island", "South Padre Island Inn"),
    ("Guest Inn - San Benito/Harlingen", "San Benito", "Guest Inn · San Benito"),
    ("Stay by the Sea Inn", "", "Stay by the Sea Inn"),
    ("Hotel", "Harlingen", "Hotel · Harlingen"),
    ("Candlewood", "", "Candlewood"),
    # ревью 12/30: «and» только целым словом, и общее слово — не подпись
    ("Padre Island Suites", "South Padre Island", "Padre Island · South Padre"),
    ("Highland Suites", "Harlingen", "Highland · Harlingen"),
    ("Grand Suites", "Harlingen", "Grand Suites · Harlingen"),
    ("The Hotel Harlingen", "Harlingen", "The Hotel · Harlingen"),
    ("Island Hotel", "South Padre Island", "Island Hotel · South Padre"),
    ("Inn by the Sea", "South Padre Island", "Inn by the Sea · South Padre"),
])
def test_default_label(name, city, label):
    assert default_label(name, city) == label


def test_new_hotels_get_an_area_and_manual_area_is_kept(conn):
    run(conn)
    areas = dict(q(conn, "SELECT name, area FROM hotel"))
    assert areas["Motel 6 Harlingen, TX"] == "harlingen-center"
    assert areas["Candlewood Suites Harlingen By IHG"] == "harlingen-south"
    assert all(areas.values()), "без района соседние отели не находятся"
    with conn.cursor() as cur:
        cur.execute("UPDATE hotel SET area = 'custom' WHERE name LIKE 'Candlewood%%'")
    conn.commit()
    run(conn)
    assert q(conn, "SELECT area FROM hotel WHERE name LIKE 'Candlewood%%'") == [("custom",)]


def test_edited_address_keeps_the_same_hotel(conn):
    run(conn)
    g = grid()
    g[0][1] = "Candlewood Suites Harlingen By IHG   4321 South Expressway 83, Harlingen, TX"
    s = run(conn, g)
    assert s["new_hotels"] == [] and s["readdressed"] == ["Candlewood Suites Harlingen By IHG"]
    assert q(conn, "SELECT count(*) FROM hotel")[0][0] == 3
    assert s["gone"] == 0
    assert "4321" in q(conn, "SELECT address FROM hotel WHERE name LIKE 'Candlewood%%'")[0][0]
