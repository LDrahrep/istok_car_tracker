"""Отели в боте: кто пишет, где живёт, кого ему предложить.

Слой SQL для поиска по отелям (решения 12/29, проект — backups/2026-12-29_hotels):
• опознание: водитель — по person.telegram_id, остальные — по tg_link после
  проверки отелем;
• водителю — свободные люди его смены из его отеля и района;
• пассажиру — водители его смены из его отеля и района;
• «🙋 Попроситься» — ride_request с лимитами.

Каждая функция берёт открытое соединение: так её проверяют тесты на настоящем
Postgres, а бот зовёт через run() в отдельном потоке. Работает только для
Brownsville: в других объектах отелей в базе нет.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Optional, TypeVar

from .importer import name_key

logger = logging.getLogger(__name__)

SITE = "BROWNSVILLE"
# Объекты, которые бот предлагает на вопрос «где работаешь»: поиск по отелям
# есть только в первом, остальные уходят в обычный поиск по городу и штату.
SITE_CHOICES = (("BROWNSVILLE", "Brownsville"), ("CHILDRESS", "Childress"),
                ("TULANE", "Tulane"))

STALE_DAYS = 14            # без отметок дольше — в списке не показываем
HOTEL_ADDS_PER_WEEK = 2    # сколько человек водитель добавляет из отеля за 7 дней
LINK_MISSES_PER_DAY = 2    # промахи с отелем, после которых привязка ждёт сутки
NAME_TRIES_PER_DAY = 3     # разные имена с одного аккаунта за сутки
PERSON_MISSES_PER_DAY = 3  # промахи по одному имени со всех аккаунтов — имя замораживается
SHOWN_DAYS = 7             # имя из списка отеля, вписанное руками, — тоже добавление из отеля
YOUNG_LINK = timedelta(hours=48)  # свежая привязка у просящегося — пометка админу

REQ_PENDING_MAX = 2        # запросов «попроситься» в ожидании у пассажира
REQ_PER_DAY = 5
REQ_DECLINE_COOLDOWN = timedelta(days=7)
REQ_TTL = timedelta(hours=24)
REQ_REMIND_AFTER = timedelta(hours=6)

T = TypeVar("T")


def run(fn: Callable[..., T], *args, **kwargs) -> T:
    """Открыть соединение, выполнить, закоммитить. Для asyncio.to_thread."""
    from .store import _connect

    with _connect() as conn:
        out = fn(conn, *args, **kwargs)
        conn.commit()
        return out


def enabled() -> bool:
    from .store import enabled as db_enabled

    return db_enabled()


# ─────────────────────────── кто пишет ───────────────────────────

@dataclass
class Me:
    person_id: int
    full_name: str
    shift: str
    site: Optional[str]
    via: str               # 'driver' — по telegram_id водителя, 'link' — по tg_link


WHOAMI_SQL = """
SELECT p.id, p.full_name, p.shift, p.current_site_id, 'driver'
FROM person p WHERE p.telegram_id = %(tg)s AND p.is_active
UNION ALL
SELECT p.id, p.full_name, p.shift, p.current_site_id, 'link'
FROM tg_link l JOIN person p ON p.id = l.person_id
WHERE l.telegram_id = %(tg)s AND l.revoked_at IS NULL AND p.is_active
"""


def whoami(conn, tg_id: int) -> Optional[Me]:
    rows = conn.execute(WHOAMI_SQL, {"tg": tg_id}).fetchall()
    if not rows:
        return None
    # Водитель важнее привязки: telegram_id ведёт импорт листа drivers.
    rows.sort(key=lambda r: r[4] != "driver")
    pid, name, shift, site, via = rows[0]
    return Me(pid, name, shift, site, via)


@dataclass
class Found:
    person_id: int
    full_name: str
    shift: str
    site: Optional[str]


def person_by_name(conn, typed: str) -> Optional[Found]:
    """Человек по имени, как его написали: порядок слов и регистр не важны."""
    row = conn.execute(
        "SELECT id, full_name, shift, current_site_id FROM person"
        " WHERE name_key = %s AND is_active", (name_key(typed),)).fetchone()
    return Found(*row) if row else None


def suggest_names(conn, typed: str, k: int = 4) -> list[str]:
    """Похожие имена, если точного совпадения нет: опечатки и лишние слова."""
    from .hotels_import import Matcher, Person

    persons = [Person(*r) for r in conn.execute(
        "SELECT id, full_name, name_key, shift, current_site_id FROM person WHERE is_active")]
    return Matcher(persons, {}).suggest(typed, k)


# ─────────────────────────── где живёт ───────────────────────────

@dataclass
class Stay:
    hotel_id: int
    hotel_name: str
    area: str
    booking_ref: str
    check_in: Optional[date]


def stay_of(conn, person_id: int, day: date) -> Optional[Stay]:
    row = conn.execute(
        "SELECT s.hotel_id, h.name, h.area, s.booking_ref, s.check_in"
        " FROM person_stay(%s, %s) s JOIN hotel h ON h.id = s.hotel_id"
        " WHERE h.site_id = %s",
        (person_id, day, SITE)).fetchone()
    return Stay(*row) if row else None


def site_hotels(conn) -> list[tuple[int, str, str]]:
    """(id, название, город) отелей объекта — для кнопок выбора отеля."""
    return [tuple(r) for r in conn.execute(
        "SELECT id, name, city FROM hotel WHERE site_id = %s AND is_active ORDER BY name, id",
        (SITE,))]


def data_date(conn) -> Optional[date]:
    """На какую дату данные отелей: последний удачный импорт, по местному
    времени объекта (вечерний импорт по UTC — это уже завтра)."""
    from .capture import CAPTURE_TZ

    row = conn.execute(
        "SELECT max(finished_at) FROM hotel_import_run WHERE error IS NULL").fetchone()
    return row[0].astimezone(CAPTURE_TZ).date() if row and row[0] else None


# ─────────────────────────── привязка аккаунта ───────────────────────────

def log_attempt(conn, tg_id: int, person_id: Optional[int], typed: str, result: str) -> None:
    conn.execute("INSERT INTO tg_link_attempt (telegram_id, person_id, typed, result)"
                 " VALUES (%s, %s, %s, %s)", (tg_id, person_id, typed[:200], result))


def person_link_blocked(conn, person_id: int) -> bool:
    """Имя замораживается на сутки после трёх промахов с отелем со всех
    аккаунтов вместе: иначе отель подбирают с нескольких аккаунтов по очереди."""
    return conn.execute(
        "SELECT count(*) FROM tg_link_attempt WHERE person_id = %s AND result = 'wrong_hotel'"
        " AND created_at > now() - interval '24 hours'", (person_id,)).fetchone()[0] \
        >= PERSON_MISSES_PER_DAY


def link_blocked(conn, tg_id: int) -> bool:
    """Сутки паузы после двух промахов с отелем или трёх разных имён
    (имя считается, как только бот показал по нему выбор отеля)."""
    misses, names = conn.execute(
        "SELECT count(*) FILTER (WHERE result = 'wrong_hotel'),"
        "       count(DISTINCT person_id) FILTER (WHERE person_id IS NOT NULL)"
        " FROM tg_link_attempt WHERE telegram_id = %s"
        "   AND created_at > now() - interval '24 hours'", (tg_id,)).fetchone()
    return misses >= LINK_MISSES_PER_DAY or names >= NAME_TRIES_PER_DAY


def link_owner(conn, person_id: int) -> Optional[int]:
    """Чей аккаунт уже стоит за человеком: водительский или привязанный."""
    row = conn.execute(
        "SELECT telegram_id FROM person WHERE id = %s AND telegram_id IS NOT NULL"
        " UNION ALL SELECT telegram_id FROM tg_link"
        " WHERE person_id = %s AND revoked_at IS NULL LIMIT 1",
        (person_id, person_id)).fetchone()
    return int(row[0]) if row else None


def link(conn, tg_id: int, person_id: int, method: str = "hotel_check") -> bool:
    """Привязать аккаунт к человеку. False — один из них уже привязан.
    Аккаунт водителя к чужому имени не привязывается: иначе водитель
    «становится» своим пассажиром и сам себе гасит «🙅 Я с ним не езжу»."""
    owner = link_owner(conn, person_id)
    if owner is not None:
        return owner == tg_id
    taken = conn.execute("SELECT 1 FROM tg_link WHERE telegram_id = %s AND revoked_at IS NULL"
                         " UNION ALL SELECT 1 FROM person WHERE telegram_id = %s",
                         (tg_id, tg_id)).fetchone()
    if taken:
        return False
    conn.execute("INSERT INTO tg_link (telegram_id, person_id, method, confirmed_by)"
                 " VALUES (%s, %s, %s, %s)", (tg_id, person_id, method, f"bot:{tg_id}"))
    log_attempt(conn, tg_id, person_id, "", "confirmed")
    conn.execute("INSERT INTO audit_log (actor, action, subject, details)"
                 " VALUES (%s, 'tg_link', %s, jsonb_build_object('method', %s::text))",
                 (f"bot:{tg_id}", str(person_id), method))
    return True


def revoke_link(conn, typed: str, by: str) -> Optional[tuple[str, int]]:
    """Снять привязку по имени (админ: «это не я», назвался чужим).
    → (имя, telegram_id) снятой привязки или None, если её не было."""
    row = conn.execute(
        "UPDATE tg_link l SET revoked_at = now(), revoked_by = %s FROM person p"
        " WHERE p.id = l.person_id AND p.name_key = %s AND l.revoked_at IS NULL"
        " RETURNING p.full_name, l.telegram_id", (by, name_key(typed))).fetchone()
    if row:
        conn.execute("INSERT INTO audit_log (actor, action, subject, details)"
                     " VALUES (%s, 'tg_unlink', %s, jsonb_build_object('telegram_id', %s::bigint))",
                     (by, row[0], row[1]))
        # Запросы, отправленные с этого аккаунта, больше не его: водитель не
        # должен добавить человека по просьбе того, кто им назвался.
        conn.execute("UPDATE ride_request SET status = 'canceled', answered_at = now()"
                     " WHERE passenger_tg = %s AND status = 'pending'", (row[1],))
    return (row[0], int(row[1])) if row else None


def link_since(conn, tg_id: int) -> Optional[datetime]:
    row = conn.execute("SELECT confirmed_at FROM tg_link WHERE telegram_id = %s"
                       " AND revoked_at IS NULL", (tg_id,)).fetchone()
    return row[0] if row else None


def linked_accounts(conn, names: list[str]) -> dict[str, int]:
    """{имя: telegram_id} привязанных пассажиров — им бот пишет «тебя добавил»."""
    keys = {name_key(n): n for n in names}
    rows = conn.execute(
        "SELECT p.name_key, l.telegram_id FROM tg_link l JOIN person p ON p.id = l.person_id"
        " WHERE l.revoked_at IS NULL AND p.name_key = ANY(%s)", (list(keys),)).fetchall()
    return {keys[k]: int(tg) for k, tg in rows}


# ─────────────────────────── кого предложить ───────────────────────────

@dataclass
class Candidate:
    person_id: int
    full_name: str
    hotel_name: str
    roommate: bool         # та же бронь
    new: bool              # заехал недавно и ещё без отметок
    taken_by: str          # у какого водителя уже едет ('' — ни у кого)


# Отметки меряются от последнего загруженного дня табеля, а не от сегодня:
# табели грузятся раз в неделю-две (как в п.8 и п.21).
CANDIDATES_SQL = """
WITH ref AS (SELECT max(work_date) AS d FROM presence),
me AS (SELECT shift FROM person WHERE id = %(me)s)
SELECT n.person_id, n.full_name, h.name, n.rank,
       last.d AS last_mark, st.check_in,
       COALESCE(d.full_name, '') AS taken_by, c.driver_id
FROM hotel_neighbors(%(me)s, %(day)s) n
JOIN person p ON p.id = n.person_id
JOIN hotel h ON h.id = n.hotel_id
CROSS JOIN ref CROSS JOIN me
LEFT JOIN LATERAL (SELECT max(work_date) AS d FROM presence pr
                   WHERE pr.person_id = n.person_id) last ON true
LEFT JOIN LATERAL (SELECT s.check_in FROM person_stay(n.person_id, %(day)s) s) st ON true
LEFT JOIN carpool c ON c.passenger_id = n.person_id AND c.ride_date = %(day)s
LEFT JOIN person d ON d.id = c.driver_id
WHERE p.is_active AND p.shift = me.shift AND me.shift <> 'unknown'
  AND n.rank = ANY(%(ranks)s)
  AND NOT EXISTS (SELECT 1 FROM passenger_block b WHERE b.name_key = p.name_key)
  AND NOT EXISTS (SELECT 1 FROM unlink_hold u
                  WHERE u.driver_tg = %(tg)s AND u.name_key = p.name_key)
ORDER BY n.rank, n.full_name
"""


def _fresh(last_mark: Optional[date], ref: Optional[date]) -> bool:
    return last_mark is not None and ref is not None and last_mark >= ref - timedelta(days=STALE_DAYS)


def driver_candidates(conn, driver_id: int, driver_tg: int, day: date,
                      area: bool = False) -> list[Candidate]:
    """Свободные люди смены водителя: из его отеля (area=False) или из
    соседних отелей района (area=True). Скрыты: запрет, открепление админом
    от этого водителя, уже едущие с ним самим и «пропавшие» — без отметок
    14 дней при заезде раньше 14 дней назад (новичков оставляем с 🆕)."""
    ref = conn.execute("SELECT max(work_date) FROM presence").fetchone()[0]
    rows = conn.execute(CANDIDATES_SQL, {
        "me": driver_id, "day": day, "tg": driver_tg,
        "ranks": [3] if area else [1, 2]}).fetchall()
    out = []
    for pid, name, hotel_name, rank, last_mark, check_in, taken_by, carpool_driver in rows:
        if carpool_driver == driver_id:
            continue
        fresh = _fresh(last_mark, ref)
        recent = check_in is not None and check_in >= day - timedelta(days=STALE_DAYS)
        if not fresh and not recent:
            continue
        out.append(Candidate(pid, name, hotel_name, rank == 1, not fresh and recent, taken_by))
    return out


@dataclass
class DriverHit:
    person_id: int
    full_name: str
    telegram_id: int
    hotel_name: str
    same_hotel: bool


DRIVERS_SQL = """
WITH ref AS (SELECT max(work_date) AS d FROM presence),
me AS (SELECT shift FROM person WHERE id = %(me)s)
SELECT n.person_id, n.full_name, p.telegram_id, h.name, n.rank <= 2
FROM hotel_neighbors(%(me)s, %(day)s) n
JOIN person p ON p.id = n.person_id
JOIN hotel h ON h.id = n.hotel_id
CROSS JOIN ref CROSS JOIN me
WHERE p.is_active AND p.telegram_id IS NOT NULL
  AND p.shift = me.shift AND me.shift <> 'unknown'
  AND EXISTS (SELECT 1 FROM presence pr WHERE pr.person_id = p.id
              AND pr.work_date >= ref.d - %(stale)s)
ORDER BY n.rank, n.full_name
"""


def hotel_drivers(conn, person_id: int, day: date) -> list[DriverHit]:
    """Водители смены человека из его отеля, потом из района, с отметками за
    14 дней. Активен ли водитель в листе drivers, проверяет бот: лист — истина."""
    return [DriverHit(pid, name, int(tg), hotel_name, bool(same))
            for pid, name, tg, hotel_name, same in conn.execute(
                DRIVERS_SQL, {"me": person_id, "day": day, "stale": STALE_DAYS})]


# ─────────────────────────── лимит добавлений из отеля ───────────────────────────

def hotel_adds_used(conn, driver_tg: int) -> int:
    return conn.execute(
        "SELECT count(*) FROM audit_log WHERE action = 'hotel_add'"
        " AND (details->>'driver_tg')::bigint = %s"
        " AND happened_at > now() - interval '7 days'", (driver_tg,)).fetchone()[0]


def log_hotel_add(conn, driver_tg: int, driver_name: str, names: list[str],
                  via: str = "list") -> None:
    """via: list — галочками, typed — вписан руками после показа в списке,
    request — принят по «🙋 Попроситься». Лимит недели считает все три."""
    for n in names:
        conn.execute(
            "INSERT INTO audit_log (actor, action, subject, details)"
            " VALUES (%s, 'hotel_add', %s, jsonb_build_object("
            "   'driver_tg', %s::bigint, 'driver', %s::text, 'via', %s::text))",
            (f"bot:{driver_tg}", n, driver_tg, driver_name, via))


def log_list_shown(conn, driver_tg: int, names: list[str]) -> None:
    """Кого бот показал водителю в списке отеля: вписанный потом руками
    человек из этого списка — тоже добавление из отеля (ревью 12/29)."""
    if names:
        conn.execute(
            "INSERT INTO audit_log (actor, action, subject, details)"
            " VALUES (%s, 'hotel_list_shown', '', jsonb_build_object("
            "   'driver_tg', %s::bigint, 'names', %s::jsonb))",
            (f"bot:{driver_tg}", driver_tg, json.dumps(names, ensure_ascii=False)))


def shown_recently(conn, driver_tg: int, names: list[str]) -> list[str]:
    """Какие из имён бот показывал этому водителю в списке отеля за 7 дней."""
    rows = conn.execute(
        "SELECT DISTINCT jsonb_array_elements_text(details->'names') FROM audit_log"
        " WHERE action = 'hotel_list_shown' AND (details->>'driver_tg')::bigint = %s"
        "   AND happened_at > now() - %s", (driver_tg, timedelta(days=SHOWN_DAYS))).fetchall()
    shown = {name_key(r[0]) for r in rows}
    return [n for n in names if name_key(n) in shown]


# ─────────────────────────── «🙋 Попроситься» ───────────────────────────

@dataclass
class Request:
    id: int
    passenger_id: int
    passenger_name: str
    passenger_tg: int
    driver_id: int
    driver_name: str
    driver_tg: int
    status: str
    created_at: datetime
    driver_message_id: Optional[int]


REQUEST_SQL = """
SELECT r.id, r.passenger_id, pp.full_name, r.passenger_tg,
       r.driver_id, dp.full_name, r.driver_tg, r.status, r.created_at, r.driver_message_id
FROM ride_request r
JOIN person pp ON pp.id = r.passenger_id
JOIN person dp ON dp.id = r.driver_id
"""


def request_refusal(conn, passenger_id: int, driver_id: int) -> Optional[str]:
    """Почему нельзя попроситься сейчас, или None. Коды — ключи локали."""
    same, pending, day, declined = conn.execute(
        "SELECT count(*) FILTER (WHERE status = 'pending' AND driver_id = %(d)s),"
        "       count(*) FILTER (WHERE status = 'pending'),"
        "       count(*) FILTER (WHERE created_at > now() - interval '24 hours'),"
        "       count(*) FILTER (WHERE status = 'declined' AND driver_id = %(d)s"
        "                        AND answered_at > now() - %(cool)s)"
        " FROM ride_request WHERE passenger_id = %(p)s",
        {"p": passenger_id, "d": driver_id, "cool": REQ_DECLINE_COOLDOWN}).fetchone()
    if same:
        return "hreq.already_sent"
    if declined:
        return "hreq.declined_recently"
    if pending >= REQ_PENDING_MAX:
        return "hreq.too_many_pending"
    if day >= REQ_PER_DAY:
        return "hreq.too_many_today"
    return None


def request_create(conn, passenger_id: int, passenger_tg: int,
                   driver_id: int, driver_tg: int) -> int:
    return conn.execute(
        "INSERT INTO ride_request (passenger_id, passenger_tg, driver_id, driver_tg)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (passenger_id, passenger_tg, driver_id, driver_tg)).fetchone()[0]


def request_get(conn, req_id: int) -> Optional[Request]:
    row = conn.execute(REQUEST_SQL + " WHERE r.id = %s", (req_id,)).fetchone()
    return Request(*row) if row else None


def request_close(conn, req_id: int, status: str, *, from_status: str = "pending") -> bool:
    """Перевести запрос из ожидания. False — его уже закрыли (второе нажатие,
    истёк, ответили с другого устройства): так ответ не сработает дважды."""
    row = conn.execute(
        "UPDATE ride_request SET status = %s, answered_at = now()"
        " WHERE id = %s AND status = %s RETURNING id", (status, req_id, from_status)).fetchone()
    return row is not None


def request_cancel_others(conn, passenger_id: int, except_id: int) -> list[Request]:
    """Пассажира взял один водитель — остальные его запросы закрываются,
    чтобы другим водителям не пришло напоминание о том, кто уже едет."""
    ids = [r[0] for r in conn.execute(
        "UPDATE ride_request SET status = 'canceled', answered_at = now()"
        " WHERE passenger_id = %s AND status = 'pending' AND id <> %s RETURNING id",
        (passenger_id, except_id))]
    return [request_get(conn, i) for i in ids]


def request_set_message(conn, req_id: int, message_id: int) -> None:
    conn.execute("UPDATE ride_request SET driver_message_id = %s WHERE id = %s",
                 (message_id, req_id))


def requests_due(conn) -> tuple[list[Request], list[Request]]:
    """(напомнить водителю, истекли). Каждый запрос попадает в список один раз:
    напоминание помечается здесь же, истёкший закрывается здесь же."""
    remind_ids = [r[0] for r in conn.execute(
        "UPDATE ride_request SET reminded_at = now()"
        " WHERE status = 'pending' AND reminded_at IS NULL"
        "   AND created_at <= now() - %s AND created_at > now() - %s RETURNING id",
        (REQ_REMIND_AFTER, REQ_TTL))]
    expired_ids = [r[0] for r in conn.execute(
        "UPDATE ride_request SET status = 'expired', answered_at = now()"
        " WHERE status = 'pending' AND created_at <= now() - %s RETURNING id", (REQ_TTL,))]
    fetch = lambda ids: [request_get(conn, i) for i in ids]
    return fetch(remind_ids), fetch(expired_ids)
