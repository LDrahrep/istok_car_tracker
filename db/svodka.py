"""Сводка по доплатам из базы.

Зачем из базы, а не из GAS: список объектов в GAS зашит в код
(`istok_unified_gas.gs:1347`), и каждый новый объект — правка платёжного
движка. За один день появилось два, и самый крупный из них GAS не видит
вовсе. Здесь объект это строка справочника, и сводка подхватывает его сама.

Правило то же, что было: день засчитывается, если водитель **отмечен
в табеле** и у него **не меньше двух пассажиров**. Присутствие пассажиров
не учитывается — решение пользователя от 06.10, — кроме отметки в другом
городе: такой пассажир ехать с водителем не мог (решение 12/09, см.
FAIR_CTE). Порог зависит от объекта
дня: Childress с 19.10.2026 требует троих (таблица payout_rule, функция
min_passengers в схеме).

Объект дня берётся из факта присутствия, а не из текущего объекта
человека: это решение гриля №4, присутствие — истина для доплат. Когда
человек отмечен в один день на двух объектах, тай-брейком служит его
`current_site_id` (решение №6).
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Iterable, Optional

HEADER_NAME = "Водитель"
HEADER_DROVE = "Возил дней"
HEADER_PRESENT = "В табеле"
HEADER_HOURS = "Часов"
HEADER_COMMENT = "Комментарий"

# Объект дня для каждой отметки: тай-брейк при отметке на двух объектах —
# текущий объект человека (решение №6), иначе первый по алфавиту. От объекта
# дня зависит и порог пассажиров, поэтому объект определяется ДО зачёта.
DAY_SITE_CTE = """
day_site AS (
    SELECT DISTINCT ON (pr.person_id, pr.work_date)
           pr.person_id, pr.work_date, pr.site_id
    FROM presence pr JOIN person p ON p.id = pr.person_id
    WHERE pr.work_date BETWEEN %(a)s AND %(b)s
    ORDER BY pr.person_id, pr.work_date,
             (pr.site_id = p.current_site_id) DESC NULLS LAST, pr.site_id
)"""

# Дни с записью о пассажирах. Два — нижняя планка для всех объектов; выше
# её поднимает только min_passengers(объект, день).
RIDES_CTE = """
rides AS (
    SELECT ride_date, driver_id, count(*) AS pax FROM carpool
    WHERE ride_date BETWEEN %(a)s AND %(b)s
    GROUP BY 1, 2 HAVING count(*) >= 2
)"""

# Третье правило — «справедливое». Строгое считает только записанные дни,
# но посуточный снимок фиксирует момент ВВОДА данных, а не факт поездки:
# люди заполняют список раз в неделю, когда бот спросит. Мягкое правило
# наоборот досчитывает дни тем, кто уже не водитель.
#
# Здесь спорный день (человек на работе, записи о поездке нет) засчитывается
# при двух условиях сразу:
#   • ни один из его постоянных пассажиров в этот день не ехал с ДРУГИМ
#     водителем — иначе везти их мог только тот другой;
#   • на работе были хотя бы столько из них, сколько требует объект
#     (двое, в Childress с 19.10 — трое) — иначе везти некого.
#
# На периоде 28.09–04.10 это разделило 351 спорный день как 180 к 171.
#
# Одна поездка — один водитель, тот же город (решения 12/07 и 12/09). Сводка
# 11/23–12/06 снимала руками дни, где пассажир:
#   • away  — отмечен в этот день только в другом городе, чем объект дня
#             водителя (Anbar Ghazalov: пассажиры в Buffalo). Касается и
#             записанных пассажиров, и пула; дни переезда не исключение.
#             Без отметки записанный пассажир по-прежнему засчитывается
#             (решение 06.10);
#   • drove — из пула, но в этот день сам вёз свою машину (Alier Shabolov ←
#             Vadim Nasilobekov). Его водительские дни остаются при нём;
#   • taken — из пула сразу двух водителей со спорным днём (Sarvinoz у Ruslan
#             Uzhakhov и Firdavs Ramonbekov). Достаётся тому, у кого записан
#             позже, — то же правило, что у конфликтов карточек.
FAIR_CTE = f"""
{DAY_SITE_CTE}, {RIDES_CTE},
seen AS (
    SELECT DISTINCT pr.person_id, pr.work_date, site_city(pr.site_id) AS city
    FROM presence pr WHERE pr.work_date BETWEEN %(a)s AND %(b)s
), pool AS (
    SELECT driver_id, passenger_id, max(ride_date) AS last_ride FROM carpool
    WHERE ride_date BETWEEN %(a)s AND %(b)s
    GROUP BY 1, 2
), rec AS (
    SELECT c.ride_date, c.driver_id, c.passenger_id, ds.site_id,
           CASE WHEN EXISTS (SELECT 1 FROM seen s WHERE s.person_id = c.passenger_id
                                                    AND s.work_date = c.ride_date)
                 AND NOT EXISTS (SELECT 1 FROM seen s
                                 WHERE s.person_id = c.passenger_id
                                   AND s.work_date = c.ride_date
                                   AND s.city = site_city(ds.site_id))
                THEN 'away' ELSE 'ok' END AS status
    FROM carpool c
    JOIN day_site ds ON ds.person_id = c.driver_id AND ds.work_date = c.ride_date
    WHERE c.ride_date BETWEEN %(a)s AND %(b)s
), strict AS (
    SELECT ride_date, driver_id, site_id, count(*) AS pax,
           count(*) FILTER (WHERE status = 'ok') AS ok,
           GREATEST(2, min_passengers(site_id, ride_date)) AS need
    FROM rec GROUP BY 1, 2, 3
), cand AS (
    SELECT ds.work_date, ds.person_id AS driver_id, ds.site_id FROM day_site ds
    WHERE ds.person_id IN (SELECT driver_id FROM rides)
      AND NOT EXISTS (SELECT 1 FROM rides r
                      WHERE r.driver_id = ds.person_id AND r.ride_date = ds.work_date)
      AND NOT EXISTS (
          SELECT 1 FROM pool p JOIN carpool c2 ON c2.passenger_id = p.passenger_id
          WHERE p.driver_id = ds.person_id AND c2.ride_date = ds.work_date
            AND c2.driver_id <> ds.person_id)
), claim AS (
    SELECT DISTINCT ON (k.work_date, p.passenger_id)
           k.work_date, p.passenger_id, k.driver_id AS owner_id
    FROM cand k JOIN pool p ON p.driver_id = k.driver_id
    ORDER BY k.work_date, p.passenger_id, p.last_ride DESC, k.driver_id DESC
), cand_pax AS (
    SELECT k.work_date, k.driver_id, k.site_id, p.passenger_id, cl.owner_id,
           CASE
             WHEN NOT EXISTS (SELECT 1 FROM seen s WHERE s.person_id = p.passenger_id
                                                     AND s.work_date = k.work_date)
                  THEN 'absent'
             WHEN NOT EXISTS (SELECT 1 FROM seen s
                              WHERE s.person_id = p.passenger_id
                                AND s.work_date = k.work_date
                                AND s.city = site_city(k.site_id))
                  THEN 'away'
             WHEN EXISTS (SELECT 1 FROM carpool c
                          WHERE c.driver_id = p.passenger_id AND c.ride_date = k.work_date)
                  THEN 'drove'
             WHEN cl.owner_id <> k.driver_id THEN 'taken'
             ELSE 'ok' END AS status
    FROM cand k
    JOIN pool p ON p.driver_id = k.driver_id
    JOIN claim cl ON cl.work_date = k.work_date AND cl.passenger_id = p.passenger_id
), disputed AS (
    SELECT work_date, driver_id, site_id,
           count(*) FILTER (WHERE status <> 'absent') AS at_work,
           count(*) FILTER (WHERE status = 'ok') AS ok,
           min_passengers(site_id, work_date) AS need
    FROM cand_pax GROUP BY 1, 2, 3
)"""

FAIR_SQL = f"""
WITH {FAIR_CTE}, credited AS (
    SELECT ride_date, driver_id, site_id FROM strict WHERE ok >= need
    UNION
    SELECT work_date, driver_id, site_id FROM disputed WHERE ok >= need
)
SELECT c.site_id, p.full_name, date_trunc('week', c.ride_date)::date AS week_start,
       count(*) AS days
FROM credited c JOIN person p ON p.id = c.driver_id
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
"""

# Дни, которые прошли бы по-старому и сняты только правилами выше, — с
# пассажиром и причиной. Молча снимать нельзя: водитель теряет деньги, и
# если снят весь период, его вовсе нет в листе сводки.
DROPPED_SQL = f"""
WITH {FAIR_CTE}, lost AS (
    SELECT 'strict' AS kind, ride_date AS day, driver_id FROM strict
    WHERE pax >= need AND ok < need
    UNION ALL
    SELECT 'disputed', work_date, driver_id FROM disputed
    WHERE at_work >= need AND ok < need
), why AS (
    SELECT 'strict' AS kind, ride_date AS day, driver_id, passenger_id, status,
           NULL::bigint AS owner_id
    FROM rec WHERE status <> 'ok'
    UNION ALL
    SELECT 'disputed', work_date, driver_id, passenger_id, status, owner_id
    FROM cand_pax WHERE status IN ('away', 'drove', 'taken')
)
SELECT d.full_name, w.day, p.full_name,
       CASE w.status
         WHEN 'away' THEN 'работал в ' || (
             SELECT string_agg(DISTINCT s.name, ', ') FROM presence pr
             JOIN site s ON s.id = pr.site_id
             WHERE pr.person_id = w.passenger_id AND pr.work_date = w.day)
         WHEN 'drove' THEN 'сам вёз свою машину'
         ELSE 'ехал у ' || o.full_name
       END AS reason
FROM lost l
JOIN why w ON w.kind = l.kind AND w.day = l.day AND w.driver_id = l.driver_id
JOIN person d ON d.id = l.driver_id
JOIN person p ON p.id = w.passenger_id
LEFT JOIN person o ON o.id = w.owner_id
ORDER BY 1, 2, 3
"""

# Составляющие зачёта по отдельности. Показывать их обязательно: число
# засчитанных дней — это пересечение двух условий, и без слагаемых его
# нельзя перепроверить глазами. Живой случай: водителю начислили 7 дней,
# хотя возил он 2, — увидеть это в одной колонке было невозможно.
# «Возил» — дни, где пассажиров хватает по правилу объекта; без отметки
# объект дня неизвестен, и порог берётся по текущему объекту человека.
TOTALS_SQL = f"""
WITH {DAY_SITE_CTE}, {RIDES_CTE}, qualified AS (
    SELECT r.ride_date, r.driver_id FROM rides r
    JOIN person p ON p.id = r.driver_id
    LEFT JOIN day_site ds ON ds.person_id = r.driver_id AND ds.work_date = r.ride_date
    WHERE r.pax >= min_passengers(COALESCE(ds.site_id, p.current_site_id), r.ride_date)
)
SELECT p.full_name,
       (SELECT count(*) FROM qualified q WHERE q.driver_id = p.id) AS drove,
       (SELECT count(DISTINCT pr.work_date) FROM presence pr
        WHERE pr.person_id = p.id AND pr.work_date BETWEEN %(a)s AND %(b)s) AS present,
       (SELECT sum(pr.hours) FROM presence pr
        WHERE pr.person_id = p.id AND pr.work_date BETWEEN %(a)s AND %(b)s) AS hours
FROM person p
WHERE p.id IN (SELECT driver_id FROM rides)
"""

# Второе правило — то, по которому фактически считает GAS: день засчитывается
# за ОТМЕТКУ В ТАБЕЛЕ, а список пассажиров проверяется один раз на период, а не
# на каждый день. Оно мягче и даёт больше дней: за неделю 14–20.09 — 809 против
# 718. Разница не в коде, а в политике выплат, поэтому выбор оставлен за
# администратором, а не зашит. Поездка, открывающая период, должна проходить
# порог того объекта, где стоит отметка.
BY_TIMESHEET_SQL = f"""
WITH {RIDES_CTE}
SELECT pr.site_id, p.full_name, date_trunc('week', pr.work_date)::date AS week_start,
       count(DISTINCT pr.work_date) AS days
FROM presence pr
JOIN person p ON p.id = pr.person_id
WHERE pr.work_date BETWEEN %(a)s AND %(b)s
  AND EXISTS (SELECT 1 FROM rides r
              WHERE r.driver_id = pr.person_id
                AND r.pax >= min_passengers(pr.site_id, r.ride_date))
GROUP BY 1, 2, 3
ORDER BY 1, 2, 3
"""

ROWS_SQL = f"""
WITH {DAY_SITE_CTE}, {RIDES_CTE}
SELECT ds.site_id, p.full_name, date_trunc('week', r.ride_date)::date AS week_start,
       count(*) AS days
FROM rides r
JOIN day_site ds ON ds.person_id = r.driver_id AND ds.work_date = r.ride_date
JOIN person p ON p.id = r.driver_id
WHERE r.pax >= min_passengers(ds.site_id, r.ride_date)
GROUP BY 1, 2, 3
ORDER BY 1, 2, 3
"""

# Водители, у которых есть дни с нужным числом пассажиров, но ни одной
# отметки в табеле. Их нельзя просто не показать: для человека это
# потерянные деньги, и причина должна быть названа. Объекта дня у них нет,
# поэтому порог — по текущему объекту.
UNMARKED_SQL = f"""
WITH {RIDES_CTE}
SELECT p.full_name, count(*) AS days
FROM rides r JOIN person p ON p.id = r.driver_id
WHERE NOT EXISTS (SELECT 1 FROM presence pr
                  WHERE pr.person_id = r.driver_id AND pr.work_date = r.ride_date)
  AND r.pax >= min_passengers(p.current_site_id, r.ride_date)
GROUP BY 1 ORDER BY 2 DESC, 1
"""


def week_label(week_start: date) -> str:
    """«09/14 - 09/20» — ровно как в нынешней Svodka."""
    return f"{week_start:%m/%d} - {week_start + timedelta(days=6):%m/%d}"


def weeks_in(start: date, end: date) -> list[date]:
    """Понедельники всех недель, задетых периодом."""
    first = start - timedelta(days=start.weekday())
    out, cursor = [], first
    while cursor <= end:
        out.append(cursor)
        cursor += timedelta(days=7)
    return out


def _hours(value) -> str:
    """Часы без лишнего хвоста: 77, а не 77.00."""
    if value in (None, ""):
        return ""
    number = float(value)
    return str(int(number)) if number == int(number) else f"{number:.1f}"


def _span(days: Iterable[date], fmt: str = "%d.%m") -> str:
    """«28.09–30.09», а с пропуском — «28.09, 30.09»."""
    days = sorted(set(days))
    parts, start, prev = [], days[0], days[0]
    for d in days[1:]:
        if (d - prev).days == 1:
            prev = d
            continue
        parts.append((start, prev))
        start = prev = d
    parts.append((start, prev))
    return ", ".join(format(a, fmt) if a == b else f"{a:{fmt}}–{b:{fmt}}" for a, b in parts)


def conflict_comments(taken: Iterable[tuple], names: dict[int, str]) -> dict[str, str]:
    """Пассажир в двух карточках в один день → пометка у обоих водителей.

    `taken` — то, что build_carpool отложил: (дата, имя, кому засчитан,
    у кого ещё стоял). Решает спор правило «у того, кто вписал позже», но
    молча этого делать нельзя: второй водитель теряет пассажира, и причина
    должна быть видна в сводке. Перебор мест (второго водителя нет) и
    повтор в собственной карточке — не конфликт.
    """
    groups: dict[tuple[str, int, int], list[date]] = {}
    for ride_date, raw, winner, loser in taken:
        if loser is None or winner == loser:
            continue
        groups.setdefault((raw, winner, loser), []).append(ride_date)

    notes: dict[str, list[str]] = {}
    for (raw, winner, loser), days in sorted(groups.items(), key=lambda kv: min(kv[1])):
        span = _span(days)
        w, l = names.get(winner, str(winner)), names.get(loser, str(loser))
        notes.setdefault(l, []).append(f"{raw} {span} также в карточке {w}, засчитан там")
        notes.setdefault(w, []).append(f"{raw} {span} также в карточке {l}, засчитан здесь")
    return {name: "; ".join(v) for name, v in notes.items()}


def dropped_comments(dropped: Iterable[tuple]) -> dict[str, str]:
    """Снятые дни → пометка у водителя: «снято 11/30–12/01: X работал в Brownsville».

    `dropped` — строки DROPPED_SQL: (водитель, день, пассажир, причина).
    Даты в американском виде: пометку читают рядом с колонками недель.
    """
    groups: dict[tuple[str, str, str], list[date]] = {}
    for driver, day, passenger, reason in dropped:
        groups.setdefault((driver, passenger, reason), []).append(day)
    notes: dict[str, list[str]] = {}
    for (driver, passenger, reason), days in sorted(groups.items(), key=lambda kv: min(kv[1])):
        notes.setdefault(driver, []).append(
            f"снято {_span(days, '%m/%d')}: {passenger} {reason}")
    return {name: "; ".join(v) for name, v in notes.items()}


def _merge(*parts: dict[str, str]) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    for part in parts:
        for name, text in part.items():
            out.setdefault(name, []).append(text)
    return {name: "; ".join(v) for name, v in out.items()}


def pivot(rows: Iterable[tuple], weeks: list[date],
          totals: Optional[dict[str, tuple[int, int]]] = None,
          comments: Optional[dict[str, str]] = None) -> dict[str, list[list[str]]]:
    """Строки (объект, водитель, неделя, дней) → таблица на каждый объект.

    Раскладка повторяет нынешнюю Svodka: имя, по колонке на неделю,
    «Комментарий». Сама выгрузка пишет туда только конфликты пассажиров
    (`conflict_comments`), остальное заполняют руками.
    """
    labels = [week_label(w) for w in weeks]
    totals = totals or {}
    comments = comments or {}
    by_site: dict[str, dict[str, dict[str, int]]] = {}
    for site_id, name, week_start, days in rows:
        by_site.setdefault(site_id, {}).setdefault(name, {})[week_label(week_start)] = days

    out: dict[str, list[list[str]]] = {}
    for site_id, drivers in sorted(by_site.items()):
        table = [[HEADER_NAME] + labels
                 + [HEADER_DROVE, HEADER_PRESENT, HEADER_HOURS, HEADER_COMMENT]]
        for name in sorted(drivers):
            cells = drivers[name]
            drove, present, hours = totals.get(name, ("", "", ""))
            table.append([name] + [str(cells.get(l, "")) for l in labels]
                         + [str(drove), str(present), _hours(hours),
                            comments.get(name, "")])
        out[site_id] = table
    return out


def sheet_title(site_id: str) -> str:
    """Лист выгрузки. Префикс обязателен — его проверяет replace_sheet."""
    return f"_db_svodka_{site_id.lower()}"


def build(start: date, end: date, *, mode: str = "fair") -> dict:
    """Считает сводку.

    `mode`:
      «fair» — строгие дни плюс спорные, прошедшие проверку по пассажирам;
      «strict» — только дни с записью о нужном числе пассажиров
                 (два, в Childress с 19.10 — три);
      «timesheet» — правило GAS: день за отметку, пассажиры раз на период.

    Разница не косметическая: за 28.09–04.10 это 1089, 909 и 1260 дней.
    Выбор — вопрос политики выплат, поэтому он параметр, а не решение кода.
    """
    from .store import _connect, enabled

    if not enabled():
        return {"enabled": False}

    weeks = weeks_in(start, end)
    sql = {"fair": FAIR_SQL, "timesheet": BY_TIMESHEET_SQL}.get(mode, ROWS_SQL)
    params = {"a": start, "b": end}
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(TOTALS_SQL, params)
        totals = {name: (drove, present, hours)
                  for name, drove, present, hours in cur.fetchall()}
        cur.execute(sql, params)
        credited = cur.fetchall()
        cur.execute(UNMARKED_SQL, params)
        unmarked = cur.fetchall()
        conflicts = _conflicts(cur, start, end)
        dropped = []
        if mode == "fair":
            cur.execute(DROPPED_SQL, params)
            dropped = cur.fetchall()

    comments = _merge(conflicts, dropped_comments(dropped))
    return {"enabled": True, "start": start, "end": end, "mode": mode,
            "weeks": [week_label(w) for w in weeks],
            "tables": pivot(credited, weeks, totals, comments),
            "unmarked": unmarked, "conflicts": conflicts, "dropped": dropped}


def _conflicts(cur, start: date, end: date) -> dict[str, str]:
    """Пометки о пассажирах, записанных у двух водителей за период.

    Разбор тот же, что у импорта (build_carpool), поэтому пометка совпадает
    с тем, кому пассажир на самом деле засчитан.
    """
    from .cardlog import day_cards
    from .importer import HISTORY_DAYS, build_carpool

    snapshots = day_cards(cur, start=start - timedelta(days=HISTORY_DAYS), end=end)
    cur.execute("SELECT id, name_key, telegram_id, full_name FROM person")
    people = cur.fetchall()
    by_key = {key: pid for pid, key, _, _ in people}
    by_tgid = {tg: pid for pid, _, tg, _ in people if tg is not None}
    names = {pid: full for pid, _, _, full in people}

    _, bad = build_carpool(snapshots, by_key, by_tgid)
    return conflict_comments(
        [t for t in bad["taken"] if start <= t[0] <= end], names)


def export(sheets, start: date, end: date, *, mode: str = "fair") -> dict:
    """Считает и кладёт по листу на объект."""
    info = build(start, end, mode=mode)
    if not info.get("enabled"):
        return info
    written = {}
    for site_id, table in info["tables"].items():
        title = sheet_title(site_id)
        sheets.replace_sheet(title, table)
        written[title] = len(table) - 1
    info["written"] = written
    return info


# Водители с живым списком, но без отметок в табеле. Еженедельная проверка
# ловит МОЛЧАНИЕ: не ответил за два часа — список чистится. Человека,
# который ушёл, но по привычке жмёт «Да», она не поймает никогда.
# Присутствие ловит: в табеле его нет, а список он подтверждает.
#
# Окно считается от последней даты, за которую вообще есть табели, а не от
# сегодня: табели заполняют с запозданием, и «нет отметок на этой неделе»
# означало бы почти всех.
STALE_SQL = """
WITH site_last AS (
    -- Последняя дата, за которую есть табель ПО ЭТОМУ объекту. Общий максимум
    -- не годится: у Fluidstack табель до 06.10, у остальных до 04.10, и окно
    -- от общего максимума отсекало бы людей с совершенно свежими отметками.
    SELECT site_id, max(work_date) AS d FROM presence GROUP BY site_id
), latest AS (SELECT max(snapshot_date) AS d FROM carpool_snapshot),
  active AS (
    SELECT s.driver_name, s.telegram_id, s.passengers,
           (SELECT p.id FROM person p WHERE p.telegram_id = s.telegram_id) AS person_id,
           (SELECT p.current_site_id FROM person p WHERE p.telegram_id = s.telegram_id) AS site_id
    FROM carpool_snapshot s, latest
    WHERE s.snapshot_date = latest.d AND cardinality(s.passengers) > 0
)
SELECT a.driver_name, a.telegram_id, a.passengers,
       (SELECT max(pr.work_date) FROM presence pr WHERE pr.person_id = a.person_id) AS last_seen,
       a.site_id,
       -- По какую дату вообще есть табель по его объекту. Без этого вывод
       -- обманчив: водитель может быть отмечен в табеле, который ещё не
       -- загрузили, и тогда это ложная тревога, а не ушедший человек.
       sl.d AS site_last
FROM active a
LEFT JOIN site_last sl ON sl.site_id = a.site_id
WHERE NOT EXISTS (
    SELECT 1 FROM presence pr
    WHERE pr.person_id = a.person_id
      AND pr.work_date > COALESCE(sl.d, (SELECT max(d) FROM site_last)) - %s::int
)
ORDER BY cardinality(a.passengers) DESC, a.driver_name
"""


def stale_drivers(days: int = 7) -> dict:
    """Кто держит пассажиров, не появляясь в табелях.

    Пассажир такого водителя заблокирован: действующий водитель получит
    «уже записан к другому водителю» и не сможет его взять.
    """
    from .store import _connect, enabled

    if not enabled():
        return {"enabled": False}
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(STALE_SQL, (days,))
        rows = cur.fetchall()
    return {"enabled": True, "days": days, "rows": rows,
            "blocked": sum(len(r[2] or []) for r in rows)}
