"""Чтение справочников из Postgres вместо Google Sheets.

Этап 2 перехода. Снимает основную нагрузку на квоту: сейчас каждое
нажатие кнопки читает лист `employees` на полторы тысячи строк, а квота
около 60 запросов в минуту почти выбирается еженедельной рассылкой.

Включается переменной USE_DB_READS. По умолчанию выключено: откат — одна
переменная окружения, без деплоя.

Условие, при котором это безопасно, проверено 08.10 измерением: смена
всех 1517 сотрудников совпадает в листе и в базе при разборе ровно тем
же `ShiftType.from_string`, которым пользуется бот. Поддерживается
ежедневной синхронизацией ростера в 20:45 — без неё база отстаёт
и читать из неё нельзя.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import date
from typing import Optional

logger = logging.getLogger(__name__)

# Короткий кэш: за одно действие пользователя справочник спрашивают
# несколько раз (проверка водителя, поиск пассажира, подсказки).
_CACHE_TTL = 5.0
_cache: dict[str, tuple[float, list]] = {}

EMPLOYEES_SQL = """
SELECT p.full_name,
       p.shift,
       COALESCE(d.full_name, '') AS rides_with,
       d.telegram_id
FROM person p
LEFT JOIN carpool c ON c.passenger_id = p.id AND c.ride_date = %s
LEFT JOIN person d ON d.id = c.driver_id
WHERE p.is_active
ORDER BY p.full_name
"""


def enabled() -> bool:
    return os.getenv("USE_DB_READS", "").strip().lower() in ("1", "true", "yes", "да")


def employees() -> Optional[list]:
    """Справочник сотрудников из базы в том же виде, что отдаёт лист.

    Возвращает None при любой неудаче — вызывающий откатывается на Sheets.
    Пустой список тоже считается неудачей: справочник не может быть пуст,
    а значит это сбой, а не факт.
    """
    from models import Employee

    from .capture import today_in_business_tz
    from .store import _connect, enabled as db_enabled

    if not db_enabled():
        return None

    hit = _cache.get("employees")
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]

    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(EMPLOYEES_SQL, (today_in_business_tz(),))
            rows = cur.fetchall()
    except Exception as exc:  # noqa: BLE001 — откат на Sheets важнее
        logger.error("Чтение справочника из БД не удалось: %s", exc)
        return None

    if not rows:
        logger.error("Справочник из БД пуст — откат на Sheets")
        return None

    out = [
        Employee(name=full_name, phone="", shift=shift or "",
                 rides_with=rides_with or "",
                 tg_id=int(tg) if tg is not None else None)
        for full_name, shift, rides_with, tg in rows
    ]
    _cache["employees"] = (time.time(), out)
    return out


def invalidate() -> None:
    """Сбросить кэш после записи, чтобы следующее чтение увидело изменение."""
    _cache.pop("employees", None)


WHOIS_SQL = """
SELECT p.id, p.full_name, p.shift, p.telegram_id, p.current_site_id,
       (SELECT max(pr.work_date) FROM presence pr WHERE pr.person_id = p.id),
       (SELECT count(*) FROM presence pr WHERE pr.person_id = p.id)
FROM person p
WHERE p.name_key = %s OR p.telegram_id = %s
LIMIT 1
"""

# Кого он возит сегодня и с кем едет сам — два разных вопроса,
# потому что один и тот же человек бывает и водителем, и пассажиром.
DRIVES_SQL = """
SELECT pass.full_name FROM carpool c JOIN person pass ON pass.id = c.passenger_id
WHERE c.driver_id = %s AND c.ride_date = %s ORDER BY c.seat
"""
RIDES_SQL = """
SELECT d.full_name, d.telegram_id FROM carpool c JOIN person d ON d.id = c.driver_id
WHERE c.passenger_id = %s AND c.ride_date = %s
"""
HISTORY_SQL = """
SELECT c.ride_date, d.full_name FROM carpool c JOIN person d ON d.id = c.driver_id
WHERE c.passenger_id = %s ORDER BY c.ride_date DESC LIMIT 7
"""


def whois(query: str) -> Optional[dict]:
    """Всё, что база знает о человеке: по имени или по telegram_id."""
    from .capture import today_in_business_tz
    from .importer import name_key
    from .store import _connect, enabled as db_enabled

    if not db_enabled():
        return None
    q = (query or "").strip()
    if not q:
        return None
    tg = int(q) if q.isdigit() else -1
    today = today_in_business_tz()

    with _connect() as conn, conn.cursor() as cur:
        cur.execute(WHOIS_SQL, (name_key(q), tg))
        row = cur.fetchone()
        if not row:
            return {"found": False, "query": q}
        pid, full_name, shift, tgid, site, last_seen, days = row
        cur.execute(DRIVES_SQL, (pid, today))
        drives = [r[0] for r in cur.fetchall()]
        cur.execute(RIDES_SQL, (pid, today))
        rides = cur.fetchone()
        cur.execute(HISTORY_SQL, (pid,))
        history = cur.fetchall()

    return {"found": True, "name": full_name, "shift": shift, "telegram_id": tgid,
            "site": site, "last_seen": last_seen, "presence_days": days,
            "drives": drives, "rides_with": rides, "history": history}


# Порог водителя — тем же правилом, что в сводке: min_passengers по его
# объекту. Сначала совпадение по telegram_id, потом по имени: новый водитель
# мог ещё не получить telegram_id в базе (его привязывает часовая пересборка).
THRESHOLD_SQL = """
SELECT min_passengers(p.current_site_id, %s)
FROM person p
WHERE p.telegram_id = %s OR p.name_key = %s
ORDER BY (p.telegram_id IS NOT DISTINCT FROM %s) DESC
LIMIT 1
"""


def driver_threshold(telegram_id: int, name: str, day: date) -> Optional[int]:
    """Сколько пассажиров нужно водителю, чтобы день засчитался.

    None — база выключена или водителя в ней нет: тогда бот молчит, а не
    обещает зачёт по порогу наугад. Ошибки соединения не ловит — их глотает
    вызывающий код, которому важно не сорвать ответ водителю.
    """
    from .importer import name_key
    from .store import _connect, enabled as db_enabled

    if not db_enabled():
        return None
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(THRESHOLD_SQL, (day, telegram_id, name_key(name or ""), telegram_id))
        row = cur.fetchone()
    return int(row[0]) if row else None


LAST_MARKS_SQL = """
SELECT (SELECT max(work_date) FROM presence),
       p.name_key, max(pr.work_date)
FROM person p JOIN presence pr ON pr.person_id = p.id
WHERE p.name_key = ANY(%s)
GROUP BY p.name_key
"""


def last_marks(keys: list[str]):
    """(последний день табеля в базе, {name_key: последняя отметка}) или None.

    Для предупреждения водителю (п.8): «давно без отметок» меряется от
    последнего загруженного дня, а не от сегодня — табели грузятся раз в
    неделю-две, и иначе предупреждали бы всех подряд.
    """
    from .store import _connect, enabled as db_enabled

    if not db_enabled() or not keys:
        return None
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT max(work_date) FROM presence")
        ref = cur.fetchone()[0]
        if ref is None:
            return None
        cur.execute(LAST_MARKS_SQL, (list(keys),))
        return ref, {k: d for _, k, d in cur.fetchall()}


SUGGESTION_FACTS_SQL = """
SELECT p.name_key, max(pr.work_date), site_city(p.current_site_id), p.created_at::date
FROM person p LEFT JOIN presence pr ON pr.person_id = p.id
GROUP BY p.id
"""


def suggestion_facts():
    """(последний день табеля, {name_key: (последняя отметка, город объекта,
    дата заведения)}) или None — для подсказок «Похожие» (п.21).

    Читаем всех сразу: запрос нужен, только когда водитель ошибся в имени,
    а кандидатов в подсказку заранее не знаем. Свежесть, как и в п.8,
    меряется от последнего загруженного дня табеля.
    """
    from .store import _connect, enabled as db_enabled

    if not db_enabled():
        return None
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT max(work_date) FROM presence")
        ref = cur.fetchone()[0]
        if ref is None:
            return None
        cur.execute(SUGGESTION_FACTS_SQL)
        return ref, {k: (last, city, created) for k, last, city, created in cur.fetchall()}
