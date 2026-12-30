"""Ручной импорт таблицы «Hotels Brownsville» в hotel / hotel_stay.

Автосинхронизации нет (решение 12/29): лист переносим в базу вручную время от
времени. Сервисный аккаунт бота лист не видит, поэтому вход — JSON с
ответами коннектора Google Sheets: {"Hotels": [[...]], "People": [[...]]}
или сырой ответ get_values {"range": ..., "values": [[...]]}.

Три шага, первые два без базы — их проверяют тесты:
  parse_sheet(values)          → отели и брони, как они стоят в листе;
  plan(parsed, persons, ...)   → сопоставление имён и отчёт;
  apply(conn, plan, ...)       → запись одной транзакцией.

Запуск (адрес базы — DATABASE_URL):
  python db/hotels_import.py sheet.json            # пробный прогон, только отчёт
  python db/hotels_import.py sheet.json --apply    # запись
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.importer import name_key  # noqa: E402
from db.hotels import default_label  # noqa: E402

SITE = "BROWNSVILLE"
CITIES = ("South Padre Island", "Port Isabel", "San Benito", "Harlingen", "Brownsville")
STATUSES = {"active": "active", "upcoming": "upcoming", "canceled": "canceled", "cancelled": "canceled"}
# Если в листе нашлось меньше этой доли прошлых жильцов — лист прочитан не
# весь (обрезанный диапазон, чужая вкладка). Старое не затираем.
MIN_SHARE = 0.5


# ─────────────────────────── разбор листа ───────────────────────────

@dataclass
class Hotel:
    header: str          # заголовок блока как в листе
    name: str
    address: str
    city: str
    cell: str


@dataclass
class Occupant:
    hotel: int           # индекс в ParsedSheet.hotels
    booking_no: str
    room: str
    room_type: str
    raw_name: str
    dates_raw: str
    status: str
    has_car: Optional[bool]
    notes: str
    booking_ref: str     # ячейка первой строки комнаты
    slot: int
    source_cell: str     # ячейка с именем


@dataclass
class ParsedSheet:
    hotels: list[Hotel] = field(default_factory=list)
    occupants: list[Occupant] = field(default_factory=list)
    rooms: int = 0
    empty_rooms: int = 0


def col_letter(c: int) -> str:
    s = ""
    c += 1
    while c:
        c, r = divmod(c - 1, 26)
        s = chr(65 + r) + s
    return s


def cell(r: int, c: int) -> str:
    return f"{col_letter(c)}{r + 1}"


def clean(s) -> str:
    s = unicodedata.normalize("NFKC", str(s or ""))
    s = s.replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "")
    return " ".join(s.split())


def split_header(text: str) -> tuple[str, str, str]:
    """«Candlewood Suites Harlingen By IHG   4319 South Expressway 83, Harlingen, TX»
    → (название, адрес, город). Адрес — с первого номера дома (3+ цифры) или со
    второй строки ячейки: в «Motel 6 Harlingen, TX \\n205 US-77…» цифра есть и в названии."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    if "\n" in raw:
        name, _, address = raw.partition("\n")
    else:
        m = re.search(r"\s(\d{3,5}\s+\S.*)$", raw)
        name, address = (raw[:m.start()], m.group(1)) if m else (raw, "")
    name, address = clean(name).rstrip(" ,-"), clean(address)
    city = next((c for c in CITIES if c.lower() in (address or name).lower()), "")
    return name, address, city


def _get(values, r, c) -> str:
    row = values[r] if r < len(values) else []
    return clean(row[c]) if c < len(row) else ""


def _is_room_line(values, r, c0) -> bool:
    """Первая строка комнаты: есть номер по порядку, тип, номер комнаты или статус.
    У второй строки бывают свои даты и машина, но этих полей нет."""
    return any(_get(values, r, c0 + k) for k in (0, 2, 3, 5))


def _car(v: str) -> Optional[bool]:
    v = v.lower()
    return True if v in ("y", "yes", "да") else False if v in ("n", "no", "нет") else None


def parse_sheet(values: list[list]) -> ParsedSheet:
    out = ParsedSheet()
    headers = []                                   # (строка, начало блока)
    for r, row in enumerate(values):
        for c in range(2, len(row) - 1):
            if clean(row[c]).lower() == "type" and clean(row[c + 1]).lower() == "room #":
                headers.append((r, c - 2))
    for i, (hr, c0) in enumerate(headers):
        # Блок идёт вниз до следующего заголовка в тех же колонках.
        end = min([r for r, c in headers if c == c0 and r > hr] or [len(values)])
        name, address, city = split_header(values[hr][c0 + 1])
        out.hotels.append(Hotel(clean(values[hr][c0 + 1]), name, address, city, cell(hr, c0 + 1)))
        h = len(out.hotels) - 1
        r = hr + 1
        while r < end:
            if not _is_room_line(values, r, c0):
                r += 1
                continue
            out.rooms += 1
            base = dict(hotel=h, booking_no=_get(values, r, c0), room=_get(values, r, c0 + 3),
                        room_type=_get(values, r, c0 + 2).lower().rstrip("s") if _get(values, r, c0 + 2) else "",
                        status=STATUSES.get(_get(values, r, c0 + 5).lower(), "unknown"),
                        booking_ref=cell(r, c0))
            lines = [r]
            if r + 1 < end and not _is_room_line(values, r + 1, c0):
                lines.append(r + 1)
            found = 0
            for slot, rr in enumerate(lines, 1):
                nm = _get(values, rr, c0 + 1)
                if not nm:
                    continue
                car_cell = _get(values, rr, c0 + 6)
                car = _car(car_cell)
                notes = " ".join(x for x in (_get(values, rr, c0 + 7),
                                             car_cell if car is None else "") if x)
                out.occupants.append(Occupant(
                    raw_name=nm, slot=slot, source_cell=cell(rr, c0 + 1),
                    # У второго жильца бывают свои даты — тогда это его бронь.
                    dates_raw=_get(values, rr, c0 + 4) or _get(values, r, c0 + 4),
                    has_car=car, notes=notes, **base))
                found += 1
            if not found:
                out.empty_rooms += 1
            r = lines[-1] + 1
    return out


_DATES = re.compile(r"(\d{1,2})\s*/\s*(\d{1,2})\s*/?\s*-\s*(\d{1,2})\s*/\s*(\d{1,2})")


def _md(m: int, d: int, year: int) -> Optional[date]:
    try:
        return date(year, m, d)
    except ValueError:
        return None


def parse_dates(raw: str, today: date) -> tuple[Optional[date], Optional[date]]:
    """«12/25-1/24» → (2026-12-25, 2027-01-24). Год в листе не пишут: берём тот,
    при котором заезд ближе всего к дню импорта. Выезд раньше заезда — переход
    через Новый год, если разница в месяцах большая, иначе опечатка (None)."""
    m = _DATES.search(raw or "")
    if not m:
        return None, None
    m1, d1, m2, d2 = map(int, m.groups())
    cands = [x for x in (_md(m1, d1, today.year + k) for k in (-1, 0, 1)) if x]
    check_in = min(cands, key=lambda x: abs((x - today).days)) if cands else None
    if check_in is None:
        # «12/00-01/10»: заезд не разобрать, выезд — ближайший к сегодняшнему дню.
        outs = [x for x in (_md(m2, d2, today.year + k) for k in (-1, 0, 1)) if x]
        return None, (min(outs, key=lambda x: abs((x - today).days)) if outs else None)
    check_out = _md(m2, d2, check_in.year)
    if check_out and check_out < check_in:
        check_out = _md(m2, d2, check_in.year + 1) if m1 - m2 >= 6 else None
    return check_in, check_out


# ─────────────────────────── сопоставление ───────────────────────────

# Приписки в ячейке имени: «Odil Yusupov dad», «Bakhrom Atoev leaves 7th».
_TAIL = re.compile(r"\s+(leaves?\b.*|dad|mom|wife|husband|son|daughter)$", re.I)


def clean_name(raw: str) -> str:
    return _TAIL.sub("", clean(raw)).strip(" ,.")


def _drop_initials(n: str) -> str:
    """«ARMEN K SAHAKYAN», «Tashmatov Akmal V» — одиночные буквы не часть имени."""
    return " ".join(t for t in n.split() if len(t.strip(".")) > 1)


def _dehyphen(n: str) -> str:
    return n.replace("-", " ")


@dataclass
class Person:
    id: int
    full_name: str
    name_key: str
    shift: str = "unknown"
    site: Optional[str] = None
    active: bool = True


class Matcher:
    """Детерминированные уровни сами, нечёткие — только подсказкой: сопоставление
    по опечатке подтверждает человек и кладёт в hotel_name_map."""

    def __init__(self, persons: list[Person], name_map: dict[str, Optional[int]]):
        self.by_id = {p.id: p for p in persons}
        self.by_key = {p.name_key: p.id for p in persons}
        self.alt: dict[str, Optional[int]] = {}
        for p in persons:
            for k in {name_key(_drop_initials(p.full_name)), name_key(_dehyphen(p.full_name))}:
                self.alt[k] = p.id if self.alt.get(k, p.id) == p.id else None   # тёзки — не угадываем
        self.name_map = name_map
        self.names = {p.full_name: p.id for p in persons}

    def one(self, name: str) -> tuple[Optional[int], str]:
        """→ (person_id, способ). Способ 'ignore' — админ пометил «не сотрудник»."""
        key = name_key(name)
        if key in self.name_map:
            pid = self.name_map[key]
            return (pid, "map") if pid else (None, "ignore")
        if key in self.by_key:
            return self.by_key[key], "key"
        for k in (name_key(_drop_initials(name)), name_key(_dehyphen(name)),
                  name_key(_dehyphen(_drop_initials(name)))):
            if k in self.by_key:
                return self.by_key[k], "key"
            if self.alt.get(k):
                return self.alt[k], "key"
        return None, "none"

    def names_in_cell(self, raw: str) -> list[tuple[str, Optional[int], str]]:
        """Ячейка → [(имя, person_id, способ)]. Двое в одной ячейке
        («Haroon Naderi Kathryn Naderi») делятся пополам, только если целиком
        имя не нашлось, а обе половины нашлись."""
        n = clean_name(raw)
        if not n:
            return []
        pid, how = self.one(n)
        toks = n.split()
        if pid is None and how != "ignore" and len(toks) >= 4 and len(toks) % 2 == 0:
            a, b = " ".join(toks[:len(toks) // 2]), " ".join(toks[len(toks) // 2:])
            (pa, ha), (pb, hb) = self.one(a), self.one(b)
            if pa and pb and pa != pb:
                return [(a, pa, ha), (b, pb, hb)]
        return [(n, pid, how)]

    def suggest(self, name: str, k: int = 3) -> list[str]:
        """Подсказки для несопоставленных: опечатки и лишние/недостающие слова."""
        toks = set(name_key(name).split())
        sub = [p.full_name for p in self.by_id.values()
               if len(toks) >= 2 and (set(p.name_key.split()) <= toks or toks <= set(p.name_key.split()))]
        close = difflib.get_close_matches(" ".join(sorted(toks)), list(self.by_key), n=k, cutoff=0.8)
        out = sub + [self.by_id[self.by_key[c]].full_name for c in close]
        return list(dict.fromkeys(out))[:k]


# ─────────────────────────── план ───────────────────────────

@dataclass
class StayRow:
    hotel: int
    room: str
    room_type: str
    raw_name: str
    name_key: str
    person_id: Optional[int]
    match_method: str
    dates_raw: str
    check_in: Optional[date]
    check_out: Optional[date]
    status: str
    has_car: Optional[bool]
    notes: str
    booking_ref: str
    slot: int
    source_cell: str


@dataclass
class Plan:
    hotels: list[Hotel]
    stays: list[StayRow]
    rooms: int
    empty_rooms: int
    unmatched: list[dict]
    bad_dates: list[dict]
    stale: list[dict]
    other_site: list[dict]
    shift_mismatch: list[dict]
    ignored: int

    @property
    def matched(self) -> int:
        return sum(1 for s in self.stays if s.person_id)


def people_shifts(values: Optional[list[list]]) -> dict[str, str]:
    """Лист People: колонка A — DAY, колонка C — NIGHT. → {name_key: 'day'|'night'|'both'}."""
    out: dict[str, str] = {}
    for row in (values or [])[1:]:
        for c, sh in ((0, "day"), (2, "night")):
            n = clean(row[c]) if c < len(row) else ""
            if n:
                k = name_key(clean_name(n))
                out[k] = sh if out.get(k, sh) == sh else "both"
    return out


def plan(parsed: ParsedSheet, persons: list[Person], name_map: dict[str, Optional[int]],
         today: date, people: Optional[list[list]] = None) -> Plan:
    m = Matcher(persons, name_map)
    stays: dict[tuple, StayRow] = {}
    unmatched, bad_dates, stale, other_site = [], [], [], []
    ignored = 0
    for o in parsed.occupants:
        h = parsed.hotels[o.hotel]
        ci, co = parse_dates(o.dates_raw, today)
        if o.dates_raw and (ci is None or co is None):
            bad_dates.append({"hotel": h.name, "name": o.raw_name, "dates": o.dates_raw, "cell": o.source_cell})
        for slot_i, (nm, pid, how) in enumerate(m.names_in_cell(o.raw_name)):
            if how == "ignore":
                ignored += 1
                continue
            row = StayRow(hotel=o.hotel, room=o.room, room_type=o.room_type, raw_name=o.raw_name,
                          name_key=name_key(nm), person_id=pid, match_method=how,
                          dates_raw=o.dates_raw, check_in=ci, check_out=co, status=o.status,
                          has_car=o.has_car, notes=o.notes, booking_ref=o.booking_ref,
                          slot=o.slot + slot_i, source_cell=o.source_cell)
            # Один человек дважды в одной брони — одна строка (ключ таблицы).
            stays.setdefault((o.hotel, row.name_key, row.room, row.dates_raw), row)
            if pid is None:
                unmatched.append({"hotel": h.name, "name": nm, "cell": o.source_cell,
                                  "suggest": m.suggest(nm)})
            elif o.status != "canceled":
                p = m.by_id[pid]
                if p.site not in (None, SITE):
                    other_site.append({"name": p.full_name, "site": p.site, "hotel": h.name})
            if o.status == "active" and co and co < today:
                stale.append({"hotel": h.name, "name": nm, "dates": o.dates_raw, "cell": o.source_cell})
    shifts = people_shifts(people)
    shift_mismatch = []
    for pid in {s.person_id for s in stays.values() if s.person_id}:
        p = m.by_id[pid]
        sh = shifts.get(p.name_key)
        if sh and sh != p.shift:
            shift_mismatch.append({"name": p.full_name, "base": p.shift, "people": sh})
    return Plan(parsed.hotels, list(stays.values()), parsed.rooms, parsed.empty_rooms,
                unmatched, bad_dates, stale, other_site, shift_mismatch, ignored)


# ─────────────────────────── запись ───────────────────────────

_STAY_UPSERT = """
INSERT INTO hotel_stay (hotel_id, room, room_type, raw_name, name_key, person_id, match_method,
                        dates_raw, check_in, check_out, status, has_car, notes, booking_ref, slot,
                        source_cell, is_current, first_run_id, last_run_id)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, true, %s, %s)
ON CONFLICT (hotel_id, name_key, room, dates_raw) DO UPDATE SET
    room_type    = EXCLUDED.room_type,
    raw_name     = EXCLUDED.raw_name,
    -- Сопоставление, поставленное админом руками, импорт не трогает.
    person_id    = CASE WHEN hotel_stay.match_method = 'manual' THEN hotel_stay.person_id
                        ELSE EXCLUDED.person_id END,
    match_method = CASE WHEN hotel_stay.match_method = 'manual' THEN 'manual'
                        ELSE EXCLUDED.match_method END,
    check_in     = EXCLUDED.check_in,
    check_out    = EXCLUDED.check_out,
    status       = EXCLUDED.status,
    has_car      = EXCLUDED.has_car,
    notes        = EXCLUDED.notes,
    booking_ref  = EXCLUDED.booking_ref,
    slot         = EXCLUDED.slot,
    source_cell  = EXCLUDED.source_cell,
    is_current   = true,
    last_run_id  = EXCLUDED.last_run_id,
    updated_at   = now()
RETURNING id
"""


class TooFewRows(RuntimeError):
    pass


def norm_header(s: str) -> str:
    return clean(s).casefold()


def default_area(name: str, city: str) -> str:
    """Район нового отеля по карте 12/29 (Q9): остров и Port Isabel отдельно
    от материка, San Benito отдельно, в Harlingen центр (Quality Inn, Motel 6)
    и юг у Expressway 83. Район потом можно поправить в базе руками."""
    n, c = clean(name).casefold(), clean(city).casefold()
    if "padre" in c or "isabel" in c or "padre" in n:
        return "island"
    if "san benito" in c or "san benito" in n:
        return "san-benito"
    if "quality inn" in n or "motel 6" in n:
        return "harlingen-center"
    return "harlingen-south"


def load_persons(cur) -> list[Person]:
    cur.execute("SELECT id, full_name, name_key, shift, current_site_id, is_active FROM person")
    return [Person(*r) for r in cur.fetchall()]


def load_name_map(cur) -> dict[str, Optional[int]]:
    cur.execute("SELECT to_regclass('hotel_name_map') IS NOT NULL")
    if not cur.fetchone()[0]:
        return {}
    cur.execute("SELECT name_key, person_id FROM hotel_name_map")
    return dict(cur.fetchall())


def apply(conn, p: Plan, *, source: str, actor: str, force: bool = False) -> dict:
    """Пишет план одной транзакцией. Пропавшие из листа брони — is_current = false.
    Новый отель получает район по default_area; пустой район у старого
    отеля заполняется так же (ручной район не трогаем)."""
    from psycopg.pq import TransactionStatus
    # Внутри открытой транзакции conn.transaction() — всего лишь savepoint:
    # запись не закоммитится, а чужой rollback сотрёт и её.
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("apply(): у соединения открыта транзакция — сначала commit или rollback")
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM hotel_stay WHERE is_current")
        before = cur.fetchone()[0]
        if before and len(p.stays) < before * MIN_SHARE and not force:
            raise TooFewRows(f"в листе {len(p.stays)} жильцов, в базе {before} — лист прочитан не весь?")
        cur.execute("INSERT INTO hotel_import_run (source, actor) VALUES (%s, %s) RETURNING id",
                    (source, actor))
        run = cur.fetchone()[0]
        cur.execute("SELECT id, name, address, aliases FROM hotel WHERE site_id = %s", (SITE,))
        known = cur.fetchall()
        ids, new_hotels, readdressed, new_labels = [], [], [], {}
        for h in p.hotels:
            alias = norm_header(h.header)
            hid = next((i for i, n, a, al in known
                        if alias in (al or []) or (norm_header(n), norm_header(a)) == (norm_header(h.name), norm_header(h.address))),
                       None)
            if hid is None:
                # В шапке поправили адрес: тот же отель, если название
                # совпало ровно с одним известным (тёзок не склеиваем).
                same = [i for i, n, _a, _al in known if norm_header(n) == norm_header(h.name)]
                twins = sum(norm_header(x.name) == norm_header(h.name) for x in p.hotels)
                if len(same) == 1 and twins == 1:
                    hid = same[0]
                    cur.execute("UPDATE hotel SET address = %s, city = %s WHERE id = %s"
                                " AND NOT EXISTS (SELECT 1 FROM hotel o WHERE o.name = %s"
                                "                 AND o.address = %s AND o.id <> %s)",
                                (h.address, h.city, hid, h.name, h.address, hid))
                    readdressed.append(h.name)
            if hid is None:
                cur.execute("INSERT INTO hotel (site_id, name, address, city, area, aliases)"
                            " VALUES (%s, %s, %s, %s, %s, %s)"
                            " ON CONFLICT (name, address) DO UPDATE SET aliases = hotel.aliases RETURNING id",
                            (SITE, h.name, h.address, h.city, default_area(h.name, h.city), [alias]))
                hid = cur.fetchone()[0]
                new_hotels.append(h.name)
                new_labels[h.name] = default_label(h.name, h.city)
            cur.execute("UPDATE hotel SET aliases = array_append(aliases, %s)"
                        " WHERE id = %s AND NOT (%s = ANY(aliases))", (alias, hid, alias))
            cur.execute("UPDATE hotel SET is_active = true,"
                        " area = CASE WHEN area = '' THEN %s ELSE area END WHERE id = %s",
                        (default_area(h.name, h.city), hid))
            ids.append(hid)
        seen = []
        for s in p.stays:
            cur.execute(_STAY_UPSERT, (ids[s.hotel], s.room, s.room_type, s.raw_name, s.name_key,
                                       s.person_id, s.match_method, s.dates_raw, s.check_in, s.check_out,
                                       s.status, s.has_car, s.notes, s.booking_ref, s.slot,
                                       s.source_cell, run, run))
            seen.append(cur.fetchone()[0])
        cur.execute("UPDATE hotel_stay SET is_current = false, updated_at = now()"
                    " WHERE is_current AND NOT (id = ANY(%s))", (seen,))
        gone = cur.rowcount
        cur.execute("UPDATE hotel SET is_active = false WHERE is_active AND site_id = %s"
                    " AND NOT (id = ANY(%s))", (SITE, list(set(ids))))
        stats = {"run": run, "hotels": len(ids), "new_hotels": new_hotels,
                 "readdressed": readdressed, "new_labels": new_labels, "stays": len(p.stays),
                 "matched": p.matched, "unmatched": len(p.unmatched), "gone": gone}
        cur.execute("UPDATE hotel_import_run SET finished_at = now(), hotels = %s, stays = %s,"
                    " matched = %s, unmatched = %s WHERE id = %s",
                    (len(ids), len(p.stays), p.matched, len(p.unmatched), run))
        cur.execute("INSERT INTO audit_log (actor, action, subject, details) VALUES (%s, 'hotel_import', %s, %s)",
                    (actor, source, json.dumps(stats, ensure_ascii=False)))
    return stats


# ─────────────────────────── отчёт и запуск ───────────────────────────

def report(p: Plan, limit: int = 40) -> str:
    by_how: dict[str, int] = {}
    for s in p.stays:
        by_how[s.match_method] = by_how.get(s.match_method, 0) + 1
    lines = [f"Отелей {len(p.hotels)}, комнат {p.rooms} (пустых {p.empty_rooms}), жильцов {len(p.stays)}:"
             f" сопоставлено {p.matched} {by_how}, пропущено «не сотрудник» {p.ignored}"]
    for title, rows, fmt in (
        ("Не сопоставлены", p.unmatched, lambda x: f"{x['name']} ({x['hotel']}, {x['cell']})"
                                                   + (f" → похоже: {', '.join(x['suggest'])}" if x['suggest'] else "")),
        ("Active, а выезд прошёл (продлить или убрать)", p.stale, lambda x: f"{x['name']} {x['dates']} ({x['hotel']}, {x['cell']})"),
        ("Не разобрать даты", p.bad_dates, lambda x: f"{x['name']} «{x['dates']}» ({x['hotel']}, {x['cell']})"),
        ("В базе другой объект", p.other_site, lambda x: f"{x['name']}: {x['site']} ({x['hotel']})"),
        ("Смена в People не как в базе", p.shift_mismatch, lambda x: f"{x['name']}: база {x['base']}, People {x['people']}"),
    ):
        if rows:
            lines.append(f"\n{title} — {len(rows)}:")
            lines += [f"  • {fmt(x)}" for x in rows[:limit]]
            if len(rows) > limit:
                lines.append(f"  … ещё {len(rows) - limit}")
    return "\n".join(lines)


def load_input(path: str) -> tuple[list[list], Optional[list[list]]]:
    data = json.load(open(path, encoding="utf-8"))
    if "values" in data:
        return data["values"], None
    return data["Hotels"], data.get("People")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sheet_json")
    ap.add_argument("--apply", action="store_true", help="записать (без флага — только отчёт)")
    ap.add_argument("--force", action="store_true", help="записать, даже если жильцов меньше половины прошлого")
    ap.add_argument("--today", help="день импорта YYYY-MM-DD (по умолчанию сегодня по Чикаго)")
    ap.add_argument("--actor", default="admin:claude")
    ap.add_argument("--source", default="1h1l8DEmXigo89ERFbWulieN95R4AS1PzE5mkvpxF1e8")
    a = ap.parse_args(argv)
    from zoneinfo import ZoneInfo
    today = date.fromisoformat(a.today) if a.today else datetime.now(ZoneInfo("America/Chicago")).date()
    hotels_values, people_values = load_input(a.sheet_json)
    parsed = parse_sheet(hotels_values)
    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        if not a.apply:
            conn.execute("SET SESSION default_transaction_read_only = on")
        with conn.cursor() as cur:
            persons, name_map = load_persons(cur), load_name_map(cur)
        conn.rollback()
        p = plan(parsed, persons, name_map, today, people_values)
        print(report(p))
        if not a.apply:
            print("\nПробный прогон: в базу ничего не записано. Записать — с --apply.")
            return 0
        stats = apply(conn, p, source=a.source, actor=a.actor, force=a.force)
        print("\nЗаписано:", json.dumps(stats, ensure_ascii=False))
        if stats["new_hotels"]:
            # Новый отель — проверить район: от него зависит выдача соседям.
            print("\n⚠️  НОВЫЕ ОТЕЛИ (проверь район и подпись кнопки в таблице hotel):\n  • "
                  + "\n  • ".join(f"{n} → кнопка «{stats['new_labels'].get(n, n)}»"
                                    for n in stats["new_hotels"]))
        if stats["readdressed"]:
            print("\nАдрес обновлён по названию:\n  • " + "\n  • ".join(stats["readdressed"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
