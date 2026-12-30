"""Зеркалирование карпулов в Postgres в момент изменения.

Этап 1 перехода: источник истины по-прежнему Google Sheets, но каждое
изменение сразу повторяется в БД. Это даёт две вещи. Во-первых, картина в
базе перестаёт отставать на сутки — раньше изменения появлялись только
в снимке в 21:05. Во-вторых, накапливается материал для сверки: прежде чем
переключать чтение на базу, надо убедиться, что обе картины совпадают.

Любая ошибка здесь проглатывается. На этом этапе запись в Sheets уже
состоялась, и уронить ответ пользователю из-за недоступной базы значило бы
променять работающий сценарий на зеркало. Все отказы попадают в лог.
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Iterable, Optional

from .capture import MAX_PASSENGERS

logger = logging.getLogger(__name__)

# Человек, которого нет в ростере, заводится на лету — так же, как это
# делает импорт. Пропускать его нельзя: именно такие строки и теряются
# незаметно, а потом обнаруживаются как «пассажир не найден».
ENSURE_PERSON = """
INSERT INTO person (full_name, name_key, shift)
VALUES (%s, %s, 'unknown')
ON CONFLICT (name_key) DO UPDATE SET updated_at = now()
RETURNING id
"""

# Ручные строки админа (source='admin') — решение человека: правка карточки
# их не стирает (12/10/2026 так пропал Saifullin Timur у Vadzim Papko).
CLEAR_DAY = ("DELETE FROM carpool WHERE ride_date = %s AND driver_id = %s"
             " AND source <> 'admin'")

ADMIN_ROWS = ("SELECT passenger_id, seat FROM carpool"
              " WHERE ride_date = %s AND driver_id = %s AND source = 'admin'")

INSERT_LINK = """
INSERT INTO carpool (ride_date, driver_id, passenger_id, seat, source)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""


def _person_id(cur, full_name: str) -> Optional[int]:
    from .importer import name_key

    key = name_key(full_name)
    if not key:
        return None
    cur.execute(ENSURE_PERSON, (full_name.strip(), key))
    row = cur.fetchone()
    return row[0] if row else None


def sync_carpool(tg_id: int, driver_name: str, passengers: Iterable[str],
                 *, day: Optional[date] = None, actor: str = "bot",
                 source: str = "bot") -> dict:
    """Повторить в БД текущий состав карпула водителя на сегодня.

    Состояние переписывается целиком, а не дописывается: список в боте —
    это именно состояние, и «было двое, стал один» должно выглядеть так же
    и в базе. Поэтому день сначала очищается от строк этого водителя.
    """
    from .capture import today_in_business_tz
    from .store import _connect, enabled

    if not enabled():
        return {"enabled": False}

    passengers = [p.strip() for p in (passengers or []) if p and p.strip()]
    day = day or today_in_business_tz()
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM person WHERE telegram_id = %s", (tg_id,)
                )
                row = cur.fetchone()
                driver_id = row[0] if row else _person_id(cur, driver_name)
                if driver_id is None:
                    return {"enabled": True, "written": 0, "reason": "no_driver"}
                # Привязываем telegram_id к записи, если его там ещё нет —
                # иначе следующий вызов снова пойдёт искать по имени.
                cur.execute(
                    "UPDATE person SET telegram_id = %s, updated_at = now()"
                    " WHERE id = %s AND telegram_id IS NULL", (tg_id, driver_id),
                )

                cur.execute(CLEAR_DAY, (day, driver_id))
                cur.execute(ADMIN_ROWS, (day, driver_id))
                admin = dict(cur.fetchall())          # пассажир -> место
                taken = set(admin.values())
                written, skipped = 0, []
                for col, name in enumerate(passengers[:MAX_PASSENGERS], start=1):
                    pid = _person_id(cur, name)
                    if pid is None or pid == driver_id:
                        skipped.append(name)
                        continue
                    if pid in admin:                  # уже записан админом
                        continue
                    # Место = колонка PassengerN; занято ручной строкой — первое свободное.
                    seat = col if col not in taken else next(
                        (s for s in range(1, MAX_PASSENGERS + 1) if s not in taken), None)
                    if seat is None:
                        skipped.append(name)
                        continue
                    cur.execute(INSERT_LINK, (day, driver_id, pid, seat, source))
                    written += cur.rowcount
                    if cur.rowcount:
                        taken.add(seat)
                    else:
                        # Пассажира уже везёт кто-то другой в этот день:
                        # первичный ключ (дата, пассажир) не даст записать.
                        skipped.append(name)
            conn.commit()
        if skipped:
            logger.info("mirror: %s — не записаны %s", driver_name, skipped)
        return {"enabled": True, "written": written, "skipped": skipped,
                "day": day, "actor": actor}
    except Exception as exc:  # noqa: BLE001 — зеркало не должно ронять бота
        logger.error("mirror: не удалось отразить карпул %s: %s", driver_name, exc)
        return {"enabled": True, "error": str(exc)}


# ─────────────────── след каждой записи карточки ───────────────────
# Часовой журнал карточек (card_log) видит состав раз в час и только его:
# открепление в 16:37:59 и повторное вписывание в 17:08 (12/01/2026, Dodarbek
# Khudopanoev) прошли между чтениями и не оставили следа. Здесь пишется каждая
# запись карточки — в audit_log, а не в card_log: card_log участвует в зачёте
# дней, и пятиминутная запись не должна превращаться в оплаченный день.

CARD_WRITE_AUDIT = """
INSERT INTO audit_log (actor, action, subject, details)
VALUES (%s, 'card_write', %s, %s::jsonb)
"""


def card_change(before: Iterable[str], after: Iterable[str]) -> Optional[dict]:
    """Что изменилось в карточке, или None, если состав тот же.

    Сравнение как везде — по name_key: «Shah Akmal» и «Akmal Shah», регистр
    и пустые ячейки изменением не считаются.
    """
    from .importer import name_key

    b = [p.strip() for p in (before or []) if p and p.strip()]
    a = [p.strip() for p in (after or []) if p and p.strip()]
    bk = {name_key(p): p for p in b}
    ak = {name_key(p): p for p in a}
    if set(bk) == set(ak):
        return None
    return {"before": b, "after": a,
            "added": [p for k, p in ak.items() if k not in bk],
            "removed": [p for k, p in bk.items() if k not in ak]}


def log_card_write(tg_id: int, driver_name: str, before: Iterable[str],
                   after: Iterable[str], *, actor: str = "bot") -> bool:
    """Записать изменение карточки в audit_log. Ошибки проглатываются."""
    from . import store

    change = card_change(before, after)
    if change is None:
        return False
    try:
        if not store.enabled():
            return False
        with store._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(CARD_WRITE_AUDIT, (
                    actor, (driver_name or "").strip() or str(tg_id),
                    json.dumps({"telegram_id": tg_id, **change}, ensure_ascii=False),
                ))
            conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001 — след не должен ронять запись
        logger.error("card trace: %s — %s", driver_name, exc)
        return False


# ─────────────────── отказы при добавлении пассажиров (п.16) ───────────────────
# Отказ уходил только в админ-чат Telegram. 12/13 после внесения 36 новых
# Brownsville (Car Bot 2125–2160) нельзя было найти, кому из водителей написать
# «теперь можно добавить». В audit_log их находит один запрос по details->'input'.

REFUSAL_AUDIT = """
INSERT INTO audit_log (actor, action, subject, details)
VALUES (%s, 'passengers_refused', %s, %s::jsonb)
"""


def log_refusal(tg_id: int, driver_name: str, names: Iterable[str],
                reasons: Iterable, *, actor: str = "bot") -> bool:
    """Записать отказ в audit_log: ввод водителя и коды причин с подстановками.

    Ошибки проглатываются — след не должен мешать ответу водителю.
    """
    from . import store

    reasons = [{"code": r.code, "params": dict(r.params)} for r in reasons or []]
    if not reasons:
        return False
    try:
        if not store.enabled():
            return False
        with store._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(REFUSAL_AUDIT, (
                    actor, (driver_name or "").strip() or str(tg_id),
                    json.dumps({"telegram_id": tg_id, "input": list(names or []),
                                "reasons": reasons}, ensure_ascii=False),
                ))
            conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("refusal trace: %s — %s", driver_name or tg_id, exc)
        return False


def diff_states(sheet: dict[int, list[str]],
                db: dict[int, list[str]]) -> dict[str, list]:
    """Сравнить состав карпулов в таблице и в базе.

    Смысл этапа 1 — накопить доказательство, что обе картины совпадают,
    прежде чем переключать чтение на базу. Без такой сверки переключение
    было бы прыжком в темноте.

    Сравнение по нормализованному имени: в таблице «Akmal Shah», в базе
    может лежать «Shah Akmal» — это один человек, а не расхождение.
    """
    from .importer import name_key

    norm = lambda names: {name_key(n) for n in names if n and n.strip()}
    out: dict[str, list] = {"only_sheet": [], "only_db": [], "differs": []}

    for tg in set(sheet) | set(db):
        s, d = sheet.get(tg), db.get(tg)
        if d is None and s:
            out["only_sheet"].append((tg, s))
        elif s is None and d:
            out["only_db"].append((tg, d))
        elif s is not None and d is not None and norm(s) != norm(d):
            out["differs"].append((tg, s, d))
    return out


def compare(sheets, sheet_name: str, *, day: Optional[date] = None) -> dict:
    """Текущее состояние таблицы против состояния базы на тот же день."""
    from .capture import parse_sheet, today_in_business_tz
    from .store import _connect, enabled

    if not enabled():
        return {"enabled": False}

    day = day or today_in_business_tz()
    parsed = parse_sheet(sheets._values(sheet_name), fixed_date=day)
    sheet_state = {r.telegram_id: list(r.passengers) for r in parsed.rows}

    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT d.telegram_id, p.full_name FROM carpool c"
            " JOIN person d ON d.id = c.driver_id"
            " JOIN person p ON p.id = c.passenger_id"
            " WHERE c.ride_date = %s AND d.telegram_id IS NOT NULL",
            (day,),
        )
        db_state: dict[int, list[str]] = {}
        for tg, passenger in cur.fetchall():
            db_state.setdefault(int(tg), []).append(passenger)

    result = diff_states(sheet_state, db_state)
    result.update({
        "enabled": True, "day": day,
        "sheet_drivers": len(sheet_state), "db_drivers": len(db_state),
        # За день без снимка в базе нет НИ ОДНОЙ связи, и сверка честно
        # выдаёт сотни «расхождений». Это не рассогласование, а отсутствие
        # данных, и путать одно с другим нельзя: в первом случае надо
        # разбираться, во втором — просто снять снимок.
        "no_data_for_day": not db_state,
    })
    return result


def rebuild_day(day: Optional[date] = None) -> dict:
    """Пересобрать связи за день из снимка — одним соединением.

    Первая версия звала sync_carpool в цикле по водителям, а тот открывает
    соединение на каждый вызов: на 291 водителе это 291 подключение подряд,
    и команда висела минутами. Зеркало рассчитано на ОДНО изменение от
    человека; для пачки нужен пакетный путь.

    Удаляются только строки источника 'snapshot': то, что зеркало записало
    позже снимка, свежее — ON CONFLICT DO NOTHING оставит его на месте.
    """
    from .cardlog import day_cards
    from .importer import HISTORY_DAYS, build_carpool, name_key, place_links
    from .capture import today_in_business_tz
    from .store import _connect, enabled

    if not enabled():
        return {"enabled": False}
    day = day or today_in_business_tz()

    with _connect() as conn:
        with conn.cursor() as cur:
            # Прошлые дни нужны правилу «пассажир у того, кто вписал позже»:
            # по одному дню не видно, кто держит запись неделями. Журнал
            # карточек подмешан: за день засчитан любой час (решение 24.10).
            history = day_cards(cur, start=day - timedelta(days=HISTORY_DAYS), end=day)
            snapshots = [s for s in history if s[0] == day]
            if not snapshots:
                return {"enabled": True, "day": day, "drivers": 0, "written": 0}

            # Заводим всех разом: водителей и пассажиров, одним executemany,
            # а не отдельной вставкой на каждое имя.
            names: dict[str, str] = {}
            for _, _, driver_name, passengers in snapshots:
                for raw in [driver_name, *(passengers or [])]:
                    key = name_key(raw or "")
                    if key:
                        names.setdefault(key, (raw or "").strip())
            cur.executemany(
                "INSERT INTO person (full_name, name_key, shift)"
                " VALUES (%s, %s, 'unknown') ON CONFLICT (name_key) DO NOTHING",
                [(full, key) for key, full in names.items()],
            )

            # Привязываем telegram_id к карточке водителя. Без этого он
            # остаётся опознаваемым только по имени: переименуют — и
            # RENAME_BY_TGID его не узнает, появится второй человек
            # с расщеплённой историей.
            # NOT EXISTS защищает UNIQUE: если ID уже за кем-то закреплён,
            # это конфликт, и решать его должен человек, а не пересборка.
            привязка = [(int(tg), name_key(nm or ""))
                        for _, tg, nm, _ in snapshots if tg and nm]
            if привязка:
                cur.execute(
                    "UPDATE person p SET telegram_id = v.tg, updated_at = now()"
                    " FROM (SELECT unnest(%s::bigint[]) AS tg,"
                    "              unnest(%s::text[]) AS nk) v"
                    " WHERE p.name_key = v.nk AND p.telegram_id IS NULL"
                    "   AND NOT EXISTS (SELECT 1 FROM person q"
                    "                   WHERE q.telegram_id = v.tg)",
                    ([t for t, _ in привязка], [k for _, k in привязка]),
                )

            cur.execute("SELECT name_key, id FROM person")
            by_key = dict(cur.fetchall())
            cur.execute(
                "SELECT telegram_id, id FROM person WHERE telegram_id IS NOT NULL"
            )
            by_tgid = dict(cur.fetchall())

            links, problems = build_carpool(history, by_key, by_tgid)
            links = [l for l in links if l.ride_date == day]
            problems = {k: [p for p in v if p[0] == day] for k, v in problems.items()}

            cur.execute(
                "DELETE FROM carpool WHERE ride_date = %s AND source = 'snapshot'",
                (day,),
            )
            # Те же правила, что у часовой пересборки (пп. 18–19): снятые админом
            # поездки не возвращаются, связь на занятом месте пересаживается.
            # Без этого после 21:05 до следующего часа в базе были другие числа.
            cur.execute("SELECT driver_id, passenger_id, seat FROM carpool"
                        " WHERE ride_date = %s", (day,))
            occupied: dict = {}
            taken: set = set()
            for driver_id, passenger_id, seat in cur.fetchall():
                occupied.setdefault((day, driver_id), set()).add(seat)
                taken.add((day, passenger_id))
            cur.execute("SELECT ride_date, passenger_id, driver_id FROM carpool_exclusion"
                        " WHERE ride_date = %s", (day,))
            excluded = {tuple(r) for r in cur.fetchall()}
            links, placement = place_links(links, occupied=occupied, taken=taken,
                                           excluded=excluded)
            cur.executemany(
                "INSERT INTO carpool (ride_date, driver_id, passenger_id, seat,"
                " source) VALUES (%s, %s, %s, %s, 'snapshot')"
                " ON CONFLICT DO NOTHING",
                [(l.ride_date, l.driver_id, l.passenger_id, l.seat) for l in links],
            )
            cur.execute(
                "SELECT count(*) FROM carpool WHERE ride_date = %s", (day,)
            )
            total = cur.fetchone()[0]
        conn.commit()

    return {"enabled": True, "day": day, "drivers": len(snapshots),
            "written": len(links), "total": total,
            "unresolved": sum(len(v) for v in problems.values()),
            "excluded": len(placement["excluded"]), "reseated": len(placement["reseated"])}
