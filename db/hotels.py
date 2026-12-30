"""Отели в боте: кто пишет, где живёт, каких водителей ему показать.

Слой SQL для поиска по отелям (решения 12/29, проект — backups/2026-12-29_hotels):
• опознание: водитель — по person.telegram_id, остальные — по tg_link после
  проверки отелем;
• пассажиру — водители его смены из его отеля и района;
• «🙋» — уведомление водителю (ride_request с лимитами). Выбор пассажиров
  водителем из списка отеля убран 12/30: вписывают по имени, как раньше.

Каждая функция берёт открытое соединение: так её проверяют тесты на настоящем
Postgres, а бот зовёт через run() в отдельном потоке. Работает только для
Brownsville: в других объектах отелей в базе нет.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Optional, TypeVar

from .importer import name_key

logger = logging.getLogger(__name__)

SITE = "BROWNSVILLE"
# Объекты, которые бот предлагает на вопрос «где работаешь»: поиск водителей
# есть только в первом, на остальные бот отвечает «пока только Brownsville».
SITE_CHOICES = (("BROWNSVILLE", "Brownsville"), ("CHILDRESS", "Childress"),
                ("TULANE", "Tulane"))

STALE_DAYS = 14            # без отметок дольше — в списке не показываем
LINK_MISSES_PER_DAY = 2    # промахи с отелем, после которых привязка ждёт сутки
NAME_TRIES_PER_DAY = 3     # разные имена с одного аккаунта за сутки
PERSON_MISSES_PER_DAY = 3  # промахи по одному имени со всех аккаунтов — имя замораживается

REQ_PENDING_MAX = 2        # открытых «🙋» у пассажира (открыт сутки)
REQ_PER_DAY = 5
REQ_TTL = timedelta(hours=24)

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


_LABEL_TAIL = re.compile(r"\s+[-–—]\s+.*$|,.*$")         # «Lone Star Inn - …», «Motel 6 Harlingen, TX»
_LABEL_BY = re.compile(r"\s+by\s+\S+(?:\s+\S+)?$", re.I)   # «… By IHG», «… by Radisson»
_LABEL_FILLER = re.compile(r"\s*(?:&|\band)\s+suites\b|\s+suites\b|\s+(?:beach\s+)?hotel\b|\s*&\s*spa\b",
                           re.I)
_CITY_SHORT = {"south padre island": "South Padre"}
# Одно такое слово — не подпись: «The Hotel Harlingen» не должен стать «The».
_LABEL_GENERIC = {"the", "inn", "hotel", "motel", "suites", "island", "beach", "resort",
                  "lodge", "sea", "spa", "grand"}


def default_label(name: str, city: str) -> str:
    """Короткая подпись кнопки: «Candlewood · Harlingen» вместо
    «Candlewood Suites Harlingen By IHG». Город в конце — чтобы два отеля
    одной сети («Americas Best Value Inn» в Harlingen и в San Benito)
    различались не хвостом длинного названия, который телефон обрежет."""
    full = " ".join((name or "").split())
    town = " ".join((city or "").split())
    if town and full.casefold().startswith(town.casefold()):
        return full                                   # «South Padre Island Inn»
    cut = _LABEL_TAIL.sub("", full)
    n = _LABEL_BY.sub("", cut)
    if town:
        n = re.sub(rf"\b{re.escape(town)}\b", " ", n, flags=re.I)
    # Сначала самая короткая; если от названия осталось пустое или общее
    # слово — откатываемся к более длинной («Inn by the Sea» — не «Inn»).
    n = next((c for c in (" ".join(_LABEL_FILLER.sub("", n).split()), " ".join(n.split()),
                          " ".join(cut.split()))
              if c and c.casefold() not in _LABEL_GENERIC), full)
    short = _CITY_SHORT.get(town.casefold(), town)
    return f"{n} · {short}" if short else n


def site_hotels(conn) -> list[tuple[int, str, str, str, str]]:
    """(id, название, город, подпись кнопки, адрес) отелей объекта — для
    кнопок выбора отеля. Подпись — hotel.label или default_label."""
    return [(hid, name, city, (label or "").strip() or default_label(name, city), address)
            for hid, name, city, label, address in conn.execute(
                "SELECT id, name, city, label, address FROM hotel"
                " WHERE site_id = %s AND is_active ORDER BY name, id", (SITE,))]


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
    «становится» своим пассажиром и просится в машины от его имени.
    Водителя без person.telegram_id отсекает _hotel_identify_start по листу."""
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


# ─────────────────────────── водители для пассажира ───────────────────────────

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


@dataclass(frozen=True)
class SiteHit:
    person_id: int
    full_name: str
    telegram_id: int
    area: str          # города района его отеля через « / »; '' — брони нет


SITE_DRIVERS_SQL = """
WITH ref AS (SELECT max(work_date) AS d FROM presence),
me AS (SELECT shift FROM person WHERE id = %(me)s)
SELECT p.id, p.full_name, p.telegram_id, coalesce(st.area, '')
FROM person p CROSS JOIN ref CROSS JOIN me
LEFT JOIN LATERAL (
    -- Район, а не город: в Port Isabel один отель, и заголовок назвал бы
    -- отель водителя (ревью 12/30). Подпись — города всех отелей района.
    SELECT coalesce((SELECT string_agg(DISTINCT h2.city, ' / ' ORDER BY h2.city)
                     FROM hotel h2
                     WHERE h.area <> '' AND h2.site_id = h.site_id
                       AND h2.area = h.area AND h2.city <> ''), h.city) AS area
    FROM person_stay(p.id, %(day)s) s JOIN hotel h ON h.id = s.hotel_id
    WHERE h.site_id = %(site)s) st ON true
WHERE p.is_active AND p.telegram_id IS NOT NULL AND p.id <> %(me)s
  AND p.current_site_id = %(site)s
  AND p.shift = me.shift AND me.shift <> 'unknown'
  AND EXISTS (SELECT 1 FROM presence pr WHERE pr.person_id = p.id
              AND pr.work_date >= ref.d - %(stale)s)
ORDER BY p.full_name
"""


def site_drivers(conn, person_id: int, day: date) -> list[SiteHit]:
    """Все водители смены человека на объекте, с отметками за 14 дней, — для
    тех, у кого брони нет (12/30: поиск по городу и штату убран). Район — по
    отелю водителя, чтобы длинный список делился на части."""
    return [SiteHit(pid, name, int(tg), area)
            for pid, name, tg, area in conn.execute(
                SITE_DRIVERS_SQL, {"me": person_id, "day": day, "site": SITE,
                                   "stale": STALE_DAYS})]


# ─────────────────────────── «🙋» — уведомление водителю ───────────────────────────

def request_refusal(conn, passenger_id: int, driver_id: int) -> Optional[str]:
    """Почему нельзя написать водителю сейчас, или None. Коды — ключи локали."""
    same, pending, day = conn.execute(
        "SELECT count(*) FILTER (WHERE status = 'pending' AND driver_id = %(d)s),"
        "       count(*) FILTER (WHERE status = 'pending'),"
        "       count(*) FILTER (WHERE created_at > now() - interval '24 hours'"
        "                        AND status <> 'failed')"
        " FROM ride_request WHERE passenger_id = %(p)s",
        {"p": passenger_id, "d": driver_id}).fetchone()
    if same:
        return "hreq.already_sent"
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


def request_close(conn, req_id: int, status: str, *, from_status: str = "pending") -> bool:
    """Перевести запрос из ожидания. False — его уже закрыли (второе нажатие,
    истёк, ответили с другого устройства): так ответ не сработает дважды."""
    row = conn.execute(
        "UPDATE ride_request SET status = %s, answered_at = now()"
        " WHERE id = %s AND status = %s RETURNING id", (status, req_id, from_status)).fetchone()
    return row is not None


def requests_expire(conn) -> int:
    """Закрыть «🙋» старше суток: пока запрос открыт, второй тому же водителю
    не отправить. Сообщений никому не шлём — водителю отвечать нечем."""
    return len(conn.execute(
        "UPDATE ride_request SET status = 'expired', answered_at = now()"
        " WHERE status = 'pending' AND created_at <= now() - %s RETURNING id", (REQ_TTL,)).fetchall())
