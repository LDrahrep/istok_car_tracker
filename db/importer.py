"""Импорт людей, объектов и присутствия из Google Sheets в Postgres.

Направление одностороннее: Sheets → БД, только чтение. Это соответствует
правилу «у каждой сущности ровно один владелец»: справочник сотрудников и
табели пока ведёт HR в таблице, поэтому БД их импортирует и не трогает.

Почему объект берётся из присутствия, а не из отдельной колонки: колонку
пришлось бы заполнять руками на каждого человека и поддерживать при каждом
переезде. Табели и так заполняются — значит объект уже known, его надо
только прочитать.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby
from typing import Iterable, Optional, Sequence

MAX_PASSENGERS = 6  # = models.MAX_PASSENGERS (12/11/2026)

# Суффикс в имени листа-табеля → канонический объект. Опечатки реальны:
# в таблице встречались и MELTEH, и MILTECH.
SITE_ALIASES = {
    "AMAZON": "AMAZON", "AMZN": "AMAZON",
    "MELTECH": "MELTECH", "MELTEH": "MELTECH", "MILTECH": "MELTECH", "MLT": "MELTECH",
    "COLUMBUS": "COLUMBUS", "CLMB": "COLUMBUS", "CBUS": "COLUMBUS",
    "BUFFALO": "BUFFALO", "BUFF": "BUFFALO", "BUF": "BUFFALO", "BFLO": "BUFFALO",
}
def _site_re(aliases: dict[str, str], anchored: bool) -> re.Pattern:
    """Регексп поиска объекта по списку псевдонимов.

    Строится из переданного словаря, а не из констант: справочник объектов
    живёт в таблице `site`, иначе новый объект — это правка кода и деплой.
    Длинные псевдонимы идут первыми, чтобы «FLUIDSTACK TX» не схлопнулся
    в «FLUIDSTACK».
    """
    body = "|".join(re.escape(a) for a in sorted(aliases, key=len, reverse=True))
    tail = r")\s*$" if anchored else r")\b"
    return re.compile(r"\b(" + body + tail, re.I)


SITE_SUFFIX_RE = _site_re(SITE_ALIASES, anchored=True)
# Диапазон недели в имени листа. Разделители внутри дат бывают любые
# («09142026-09202026», «8/17/2026-8/23/2026»), поэтому ловим весь кусок
# целиком и разбираем его цифрами, а не группами регекспа — см. _split_range.
WEEK_RANGE_RE = re.compile(r"\d[\d/.\-]{7,24}\d")
# Тот же диапазон с разделителями: «12/1/2026-12/7/2026». Разделители
# снимают неоднозначность «1212026» (12/1 или 1/21), поэтому читаем как есть.
SLASHED_RANGE_RE = re.compile(
    r"(\d{1,2})[/.](\d{1,2})[/.](\d{4})\s*-\s*\d{1,2}[/.]\d{1,2}[/.]\d{4}")

# Листы, которые заканчиваются на название объекта, но табелями не являются.
NOT_TIMESHEETS = {"drivers", "drivers_passengers", "employees",
                  "svodka columbus", "svodka buffalo", "svodka amazon"}


@dataclass
class PresenceRow:
    name: str
    work_date: date
    site_id: str
    hours: Optional[float] = None


def name_key(raw: str) -> str:
    """Ключ сопоставления: отсортированные токены в нижнем регистре.

    Берёт на себя главную беду этих данных — перестановку имени и фамилии
    («Khushmamadov Khushmamad» против «Khushmamad Khushmamadov») и разницу
    регистра (9 человек записаны капсом). NFKC убирает невидимые символы,
    которых в выгрузках хватает.
    """
    s = unicodedata.normalize("NFKC", raw or "")
    s = s.replace(" ", " ").replace("​", "").replace("﻿", "")
    tokens = [t for t in s.casefold().split() if t]
    return " ".join(sorted(tokens))


def split_shift_and_site(raw_shift: str) -> tuple[str, Optional[str]]:
    """«Meltech Day» → ('day', 'MELTECH'), «Night» → ('night', None).

    Объект сидел внутри значения смены — из-за этого Meltech был случайно
    отделён от Amazon, а Columbus и Buffalo не были отделены ничем.
    Здесь это разводится на два независимых поля.
    """
    s = (raw_shift or "").replace(" ", " ").strip().casefold()
    if not s:
        return "unknown", None
    site = None
    if "meltech" in s or "meltch" in s:
        site = "MELTECH"
        s = s.replace("meltech", "").replace("meltch", "").strip()
    if "night" in s:
        return "night", site
    if "day" in s:
        return "day", site
    # Голый «Meltech» исторически означал дневную смену.
    return ("day", site) if site else ("unknown", None)


def site_from_sheet_name(sheet_name: str,
                        aliases: Optional[dict[str, str]] = None) -> Optional[str]:
    """Объект из имени листа.

    Сначала ищем в конце — так названы листы основной таблицы
    («09/14/2026-09/20/2026 AMAZON»). Если не нашли, ищем где угодно: в
    документах, которые ведут подрядчики, объект стоит в начале
    («Tulane 9/28/2026-10/4/2026»). Суффикс проверяется первым, чтобы
    поведение на уже работающих именах не изменилось ни на шаг.
    """
    name = (sheet_name or "").strip()
    if name.casefold() in NOT_TIMESHEETS:
        return None
    table = aliases or SITE_ALIASES
    for anchored in (True, False):
        pattern = (SITE_SUFFIX_RE if anchored and table is SITE_ALIASES
                   else _site_re(table, anchored))
        m = pattern.search(name)
        if m:
            return table[m.group(1).upper()]
    return None


def _month_day_candidates(token: str) -> list[tuple[int, int, int]]:
    """Разборы токена вида MDDYYYY/MMDDYYYY в порядке предпочтения.

    Формат неоднозначен: «8242026» — это и 8/24/2026, и 82/4/2026. Регекспу
    такое решать нельзя, он отдаёт первый разбор по жадности и на реальном
    имени листа выбирал месяц 82. Поэтому варианты перечисляются явно, а
    отбор идёт по валидности даты.

    Порядок предпочтения — «день записан двумя цифрами». Он взят из живых
    имён: «09142026» padding и у месяца, и у дня, а «8242026» теряет ноль
    только у месяца. Значит три цифры до года читаются как M + DD.
    """
    if not 6 <= len(token) <= 8:
        return []
    year, rest = int(token[-4:]), token[:-4]
    if len(rest) == 2:
        splits = [(rest[0], rest[1])]
    elif len(rest) == 3:
        splits = [(rest[0], rest[1:]), (rest[:2], rest[2])]
    elif len(rest) == 4:
        splits = [(rest[:2], rest[2:])]
    else:
        return []
    return [(year, int(m), int(d)) for m, d in splits]


def _valid(parts: tuple[int, int, int]) -> Optional[date]:
    try:
        return date(*parts)
    except ValueError:
        return None


def _split_range(digits: str) -> list[tuple[str, str]]:
    """Делит цифры диапазона на начальный и конечный токен.

    Обе даты записаны одинаково, поэтому основной вариант — ровно посередине.
    Неравные половины («8242026-09202026») встречаются, поэтому рядом
    пробуются сдвиги на одну цифру.
    """
    n = len(digits)
    cuts = []
    if n % 2 == 0:
        cuts.append(n // 2)
    for cut in (n - 6, n - 7, n - 8):
        if 6 <= cut <= 8 and cut not in cuts:
            cuts.append(cut)
    return [(digits[:c], digits[c:]) for c in cuts]


def week_dates_from_name(sheet_name: str, today: Optional[date] = None) -> Optional[list[date]]:
    """Семь дат из имени листа вида 09142026-09202026 или 12/1/2026-12/7/2026.

    Имя приоритетнее строки 1: шапки часто копируют с чужой недели, и тогда
    даты в них врут. Конечная дата диапазона используется как проверка —
    если она ровно на шесть дней позже начальной, разбор почти наверняка
    верный; это снимает часть неоднозначности формата.

    Со слэшами (точками) даты читаются как записаны. Из одних цифр бывает
    несколько равноправных разборов («1012026» — 10/1 или 1/1); тогда берётся
    ближайший к `today`: табель импортируют вскоре после недели.
    """
    name = str(sheet_name or "")
    m = SLASHED_RANGE_RE.search(name)
    if m:
        start = _valid((int(m.group(3)), int(m.group(1)), int(m.group(2))))
        if start:
            return [start + timedelta(days=i) for i in range(7)]
    m = WEEK_RANGE_RE.search(name)
    if not m:
        return None
    digits = re.sub(r"\D", "", m.group(0))

    matched: list[date] = []
    fallback: Optional[date] = None
    for start_tok, end_tok in _split_range(digits):
        starts = [d for d in map(_valid, _month_day_candidates(start_tok)) if d]
        ends = [d for d in map(_valid, _month_day_candidates(end_tok)) if d]
        for start in starts:
            if any((end - start).days == 6 for end in ends) and start not in matched:
                matched.append(start)
        if fallback is None and starts:
            fallback = starts[0]

    if matched:
        ref = today or date.today()
        best = min(matched, key=lambda d: abs((d - ref).days))
        return [best + timedelta(days=i) for i in range(7)]
    if fallback is None:
        return None
    return [fallback + timedelta(days=i) for i in range(7)]


def _as_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", str(value or "").strip())
    if m:
        try:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


def parse_hours(cell: object) -> Optional[float]:
    """Часы из ячейки табеля или None, если это не число.

    None — не отсутствие на работе, а «был, часы не разобрались». Живой
    случай: Google превратил введённое в дату «1/10/1900». Факт выхода
    из-за этого терять нельзя, поэтому присутствие считается отдельно.

    Больше суток в сутках не бывает — такое значение тоже отбрасывается,
    это опечатка, а не рекорд.
    """
    raw = str(cell if cell is not None else "").strip().replace(",", ".")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if 0 < value <= 24 else None


def is_no_mark(cell: object) -> bool:
    """Пустая ячейка или ноль — человек в этот день не работал.

    Ноль — выходной, а не «был, часы неизвестны»: так в табеле отмечают
    дни, когда смены нет (Childress 12/04–12/06/2026 — 0 у всех, решение
    пользователя 12/07). Сравнивается число, а не текст: «0», «0.0», «0,0».
    """
    raw = str(cell if cell is not None else "").strip().replace(",", ".")
    if not raw:
        return True
    try:
        return float(raw) == 0
    except ValueError:
        return False


def header_geometry(header: Sequence[object]) -> tuple[Optional[int], list[date]]:
    """С какой колонки идут даты и сколько их.

    Геометрию нельзя предполагать. В основной таблице имена в колонке B,
    даты с C; в листе «09/28/2026-10/03/2026 COLUMBUS» имена в D, даты с E,
    и дней шесть, а не семь. При жёстком расчёте имя читалось бы из пустой
    колонки, и весь лист пропускался бы молча — без единой ошибки в отчёте.

    Ряд дат считается законченным на первой непустой ячейке, которая датой
    не является: дальше идут «Total hours» и прочие итоги.
    """
    first: Optional[int] = None
    dates: list[date] = []
    for i, cell in enumerate(header):
        parsed = _as_date(cell)
        if parsed is not None:
            if first is None:
                first = i
            dates.append(parsed)
        elif first is not None and str(cell or "").strip():
            break
    return first, dates


def parse_timesheet(values: Sequence[Sequence[object]], sheet_name: str,
                    aliases: Optional[dict[str, str]] = None) -> list[PresenceRow]:
    """Табель → список фактов присутствия.

    Геометрия берётся из шапки: где начинаются даты, там и колонки дней,
    а имя — в колонке слева от них. Это верно для обоих встреченных
    раскладок и не ломается от вставленной колонки.

    Сами ДАТЫ предпочитаются из имени листа: шапки копируют с чужой недели,
    и тогда они врут. Из шапки берётся только количество дней — лист может
    быть и шестидневным.

    Присутствием считается любая непустая ячейка, кроме нуля: часы, крестик,
    инициалы — значение не разбирается. Ноль — выходной (см. is_no_mark).
    """
    site = site_from_sheet_name(sheet_name, aliases)
    if not site or len(values) < 3:
        return []

    first_col, header_dates = header_geometry(values[0])
    if first_col is None:
        # Шапка без дат — старая раскладка: имена в B, дни с C.
        first_col, span = 2, 7
    else:
        span = min(len(header_dates), 7)
    name_col = max(first_col - 1, 0)

    from_name = week_dates_from_name(sheet_name)
    dates = (from_name[:span] if from_name else header_dates[:span])
    if not any(dates):
        return []

    out: list[PresenceRow] = []
    for row in values[2:]:
        name = (str(row[name_col]).strip()
                if len(row) > name_col and row[name_col] is not None else "")
        if not name:
            continue
        for i in range(span):
            day = dates[i] if i < len(dates) else None
            cell = row[first_col + i] if first_col + i < len(row) else None
            if day and not is_no_mark(cell):
                out.append(PresenceRow(name=name, work_date=day, site_id=site,
                                       hours=parse_hours(cell)))
    return out


def latest_mark_by_person(rows: Iterable[PresenceRow]) -> dict[str, tuple[date, str]]:
    """name_key -> (дата, объект) самой свежей отметки."""
    best: dict[str, tuple[date, str]] = {}
    for r in rows:
        key = name_key(r.name)
        prev = best.get(key)
        if prev is None or r.work_date > prev[0]:
            best[key] = (r.work_date, r.site_id)
    return best


def latest_site_by_person(rows: Iterable[PresenceRow]) -> dict[str, str]:
    """Текущий объект = объект самой свежей отметки.

    Отсюда и берётся current_site_id: вести его руками не нужно, переезд
    человека виден из табеля на следующий же день. Но только если отметка
    свежее даты, с которой объект известен (person.site_since, п.2).
    """
    return {k: v[1] for k, v in latest_mark_by_person(rows).items()}


# ─────────────────── имена из табеля, которых нет в employees ───────────────────

# Порог подобран на живых данных 12/07/2026: восемь опечаток, которые правились
# в копиях табелей руками, дают 0.75 и выше против всего Car Bot (1902 имени),
# а самые похожие РАЗНЫЕ люди — не выше 0.67. Запас в обе стороны.
SUGGEST_CUTOFF = 0.72


def _name_tokens(name: str) -> list[str]:
    # Дефис — тот же разделитель: «Tumen Bair» и «Tumen-Bair» один человек.
    # Однобуквенные инициалы («Omar A Farfan») не сравниваются.
    return [t for t in re.split(r"[\s\-]+", name_key(name)) if len(t) > 1]


def name_similarity(a: str, b: str) -> float:
    """Насколько похожи два имени: по худшему из сопоставленных слов.

    Средняя похожесть целой строки не годится: у разных людей с одинаковым
    именем («Davit Vardanyan» и «Davit Sahakyan») она высокая. Похоже
    должно быть КАЖДОЕ слово, порядок слов не важен.
    """
    from difflib import SequenceMatcher

    ta, tb = _name_tokens(a), _name_tokens(b)
    if not ta or not tb:
        return 0.0
    short, free = (ta, list(tb)) if len(ta) <= len(tb) else (tb, list(ta))
    worst = 1.0
    for tok in short:
        ratio, j = max((SequenceMatcher(None, tok, other).ratio(), j)
                       for j, other in enumerate(free))
        free.pop(j)
        worst = min(worst, ratio)
    return worst


def suggest_known_name(name: str, known: Iterable[str],
                       cutoff: float = SUGGEST_CUTOFF) -> Optional[str]:
    """Самое похожее имя из справочника или None, если похожего нет."""
    best, best_score = None, cutoff
    key = name_key(name)
    for candidate in known:
        if not candidate or name_key(candidate) == key:
            continue
        score = name_similarity(name, candidate)
        if score >= best_score:
            best, best_score = candidate, score
    return best


def unknown_timesheet_names(
    rows: Iterable[PresenceRow], known_names: Iterable[str],
) -> list[tuple[str, tuple[str, ...], Optional[str]]]:
    """Люди из табеля, которых нет в employees: (имя, объекты, подсказка).

    Такое имя импорт не теряет — build_people заводит по нему человека. Но
    если это опечатка, в базе появляется второй человек, а его дни не
    доходят до сводки. Раньше такие имена искали глазами перед импортом.
    """
    known = [n for n in known_names if n]
    known_keys = {name_key(n) for n in known}
    seen: dict[str, tuple[str, set[str]]] = {}
    for r in rows:
        key = name_key(r.name)
        if not key or key in known_keys:
            continue
        name, sites = seen.setdefault(key, (r.name.strip(), set()))
        sites.add(r.site_id)
    out = [(name, tuple(sorted(sites)), suggest_known_name(name, known))
           for name, sites in seen.values()]
    return sorted(out, key=lambda x: x[0].casefold())


# ──────────────────────── сборка ростера (чистая часть) ────────────────────────

@dataclass
class PersonRow:
    full_name: str
    name_key: str
    shift: str
    telegram_id: Optional[int]
    current_site_id: Optional[str]
    # Дата отметки, по которой взят объект; None — объект не из табеля.
    site_since: Optional[date] = None


def build_people(
    employees: Iterable[tuple[str, str]],
    driver_tgids: dict[str, int],
    presence: Iterable[PresenceRow],
) -> list[PersonRow]:
    """Ростер из трёх источников, склеенный по name_key.

    `employees` — пары (имя, сырая смена) из листа employees: это канонический
    справочник HR, поэтому его написание имени побеждает.
    `driver_tgids` — name_key → собственный telegram_id, ТОЛЬКО из листа
    drivers. Брать его из employees нельзя: там колонка DriverTGID означает
    «ID водителя, с которым едет сотрудник», и такой импорт присвоил бы
    пассажирам ID их водителя (см. models.Driver/Employee).
    `presence` — факты из табелей; дают людей, которых в employees нет, и
    текущий объект.

    Объединение, а не пересечение: имя, которое есть в табеле и отсутствует в
    employees, — это реальная рассинхронизация, и её надо видеть в админке,
    а не терять на импорте.
    """
    presence = list(presence)
    latest = latest_mark_by_person(presence)
    by_key: dict[str, PersonRow] = {}

    def site_of(key: str, site: Optional[str]) -> tuple[Optional[str], Optional[date]]:
        if key in latest:
            return latest[key][1], latest[key][0]
        return site, None

    def merge(full_name: str, shift: str, site: Optional[str]) -> None:
        key = name_key(full_name)
        if not key:
            return
        cur = by_key.get(key)
        if cur is None:
            sid, since = site_of(key, site)
            by_key[key] = PersonRow(
                full_name=full_name.strip(), name_key=key, shift=shift,
                telegram_id=driver_tgids.get(key),
                current_site_id=sid, site_since=since,
            )
            return
        # Первое написание (из employees) не перезаписываем: HR-справочник
        # пишет имена аккуратнее, чем табели.
        if cur.shift == "unknown" and shift != "unknown":
            cur.shift = shift
        if cur.current_site_id is None:
            cur.current_site_id, cur.site_since = site_of(key, site)

    for raw_name, raw_shift in employees:
        shift, site = split_shift_and_site(raw_shift)
        merge(raw_name, shift, site)

    for row in presence:
        merge(row.name, "unknown", row.site_id)

    return list(by_key.values())


def resolve_telegram_conflicts(
    people: list[PersonRow],
) -> tuple[list[PersonRow], list[tuple[str, str, int]]]:
    """Один telegram_id не может принадлежать двум людям — так объявлен UNIQUE.

    Живой случай: водителя переименовали, в листе drivers осталась старая
    строка, и один и тот же ID претендует на два name_key. Без разрешения
    конфликта вся вставка падает целиком, причём на середине пачки.
    Оставляем ID первому, у остальных снимаем и возвращаем список, чтобы
    администратор увидел пару имён и починил источник.
    """
    seen: dict[int, str] = {}
    conflicts: list[tuple[str, str, int]] = []
    for p in people:
        if p.telegram_id is None:
            continue
        owner = seen.get(p.telegram_id)
        if owner is None:
            seen[p.telegram_id] = p.name_key
        else:
            conflicts.append((owner, p.name_key, p.telegram_id))
            p.telegram_id = None
    return people, conflicts


def sites_referenced(
    people: Iterable[PersonRow], presence: Iterable[PresenceRow]
) -> list[str]:
    """Все объекты, на которые кто-то ссылается.

    Нужны раньше person и presence: там обе колонки — REFERENCES site(id),
    и вставка без справочника объектов упала бы по внешнему ключу.
    """
    ids = {p.current_site_id for p in people if p.current_site_id}
    ids |= {r.site_id for r in presence if r.site_id}
    return sorted(ids)


def is_timesheet(sheet_name: str,
                 aliases: Optional[dict[str, str]] = None) -> bool:
    """Лист-табель = опознанный объект И разбираемый диапазон дат в имени.

    Второе условие отсеивает листы вроде «PHASE 5 AMAZON»: объект в имени
    есть, а к какой неделе относятся колонки — неизвестно.
    """
    return (site_from_sheet_name(sheet_name, aliases) is not None
            and week_dates_from_name(sheet_name) is not None)


# ──────────────────── связь «кто кого вёз» (чистая часть) ────────────────────

@dataclass
class CarpoolLink:
    ride_date: date
    driver_id: int
    passenger_id: int
    seat: int


# Сколько дней снимков смотреть назад, чтобы понять, кто вписал пассажира
# позже. Нужна только непрерывная полоса до спорного дня; двух месяцев
# с запасом хватает, а весь архив гонять ради одного дня незачем.
HISTORY_DAYS = 60


def build_carpool(
    snapshots: Iterable[tuple],
    person_by_key: dict[str, int],
    person_by_tgid: dict[int, int],
) -> tuple[list[CarpoolLink], dict[str, list]]:
    """Снапшоты (сырой слой) → связи между людьми (нормализованный слой).

    `snapshots` — кортежи (дата, telegram_id водителя, имя водителя, список
    имён пассажиров) прямо из `carpool_snapshot`.

    Разрешать имена здесь, а не в запросах потом, — весь смысл таблицы:
    нечёткое сопоставление делается один раз, а не заново при каждом вопросе
    «а был ли он в тот день на объекте».

    Всё, что не разрешилось, не выбрасывается молча, а возвращается во
    второй половине ответа: невидимая потеря строк на импорте — ровно та
    беда, из-за которой всё это и затевалось.
    """
    rows: list[CarpoolLink] = []
    bad: dict[str, list] = {"driver": [], "passenger": [], "self": [], "taken": []}

    # Сначала имена → люди, по дням в прежнем порядке (дата, telegram_id).
    cards: list[tuple[date, int, list[tuple[str, int]]]] = []
    for ride_date, tg_id, driver_name, passengers in sorted(
        snapshots, key=lambda s: (s[0], s[1])
    ):
        driver_id = None
        if tg_id is not None:
            driver_id = person_by_tgid.get(int(tg_id))
        if driver_id is None:
            driver_id = person_by_key.get(name_key(driver_name or ""))
        if driver_id is None:
            bad["driver"].append((ride_date, driver_name))
            continue

        resolved = []
        for raw in passengers or []:
            pid = person_by_key.get(name_key(raw))
            if pid is None:
                bad["passenger"].append((ride_date, raw))
                continue
            if pid == driver_id:
                bad["self"].append((ride_date, driver_name))
                continue
            resolved.append((raw, pid))
        cards.append((ride_date, driver_id, resolved))

    # С какого дня пассажир стоит в карточке водителя без перерыва. Нужно,
    # чтобы решить спор, когда он записан у двух водителей в один день.
    since: dict[tuple[date, int, int], date] = {}
    previous: dict[int, dict[int, date]] = {}  # карточка на прошлую дату водителя
    current: dict[int, tuple[date, dict[int, date]]] = {}
    for ride_date, driver_id, resolved in cards:
        day, card = current.get(driver_id, (None, {}))
        if day != ride_date:
            if day is not None:
                previous[driver_id] = card
            card = {}
            current[driver_id] = (ride_date, card)
        before = previous.get(driver_id, {})
        for _, pid in resolved:
            card[pid] = since[(ride_date, driver_id, pid)] = before.get(pid, ride_date)

    # (дата, пассажир) → водитель. Второй водитель на ту же пару нарушил бы
    # первичный ключ и уронил всю пачку, поэтому решаем здесь и сообщаем.
    # Достаётся тому, кто вписал позже: старая запись остаётся от водителя,
    # который больше его не возит, а новую человек сделал сам. При равенстве
    # прежний порядок — первый по telegram_id.
    seen: dict[tuple[date, int], int] = {}
    for ride_date, day_cards in groupby(cards, key=lambda c: c[0]):
        day_cards = list(day_cards)
        claims: dict[int, list[int]] = {}
        for _, driver_id, resolved in day_cards:
            for _, pid in resolved:
                drivers = claims.setdefault(pid, [])
                if driver_id not in drivers:
                    drivers.append(driver_id)
        owner = {
            pid: max(drivers, key=lambda d: (since[(ride_date, d, pid)], -drivers.index(d)))
            for pid, drivers in claims.items()
        }

        for _, driver_id, resolved in day_cards:
            seat = 0
            for raw, pid in resolved:
                key = (ride_date, pid)
                if owner[pid] != driver_id or key in seen:
                    bad["taken"].append((ride_date, raw, seen.get(key, owner[pid]), driver_id))
                    continue
                seat += 1
                if seat > MAX_PASSENGERS:
                    bad["taken"].append((ride_date, raw, driver_id, None))
                    continue
                seen[key] = driver_id
                rows.append(CarpoolLink(ride_date, driver_id, pid, seat))

    return rows, bad


# С какой даты связь на занятом месте пересаживается на свободное (п.19).
# Раньше такая связь молча пропадала. Пересборка идёт по всей истории, и без
# границы пересадка задним числом поменяла бы оплаченные периоды и уже
# записанную сводку 12/21–12/27 (ревью 12/29) — старые дни остаются как были.
RESEAT_FROM = date(2026, 12, 28)


def place_links(
    links: Iterable[CarpoolLink],
    *,
    occupied: dict[tuple[date, int], set[int]],
    taken: set[tuple[date, int]],
    excluded: set[tuple[date, int, int]],
    reseat_from: Optional[date] = None,
) -> tuple[list[CarpoolLink], dict[str, list]]:
    """Раскладывает собранные связи по местам с учётом того, что уже в базе.

    `occupied` — занятые места (дата, водитель) → {места} строками bot/admin,
    `taken` — (дата, пассажир) с такими строками, `excluded` — поездки
    (дата, пассажир, водитель), которые админ снял и пересборка не должна
    возвращать (п.18).

    Раньше конфликт решал голый ON CONFLICT DO NOTHING: связь, упёршаяся в
    занятое место, пропадала без следа (п.19). Теперь она садится на
    следующее свободное место, а в отчёт попадает каждый такой случай —
    но только с `reseat_from` (по умолчанию RESEAT_FROM). Раньше этой даты
    конфликт решается по-старому: связь не пишется (отчёт «old_conflict»).
    """
    cutoff = RESEAT_FROM if reseat_from is None else reseat_from
    report: dict[str, list] = {"excluded": [], "manual": [], "reseated": [], "no_seat": [],
                               "old_conflict": []}
    seats = {k: set(v) for k, v in occupied.items()}
    placed: set[tuple[date, int]] = set(taken)
    rows: list[CarpoolLink] = []
    for link in links:
        key = (link.ride_date, link.passenger_id)
        if (link.ride_date, link.passenger_id, link.driver_id) in excluded:
            report["excluded"].append((link.ride_date, link.passenger_id, link.driver_id))
            continue
        if key in placed:
            report["manual"].append((link.ride_date, link.passenger_id, link.driver_id))
            continue
        used = seats.setdefault((link.ride_date, link.driver_id), set())
        seat = link.seat
        if seat in used and link.ride_date < cutoff:
            report["old_conflict"].append((link.ride_date, link.passenger_id, link.driver_id))
            continue
        if seat in used:
            free = [n for n in range(1, MAX_PASSENGERS + 1) if n not in used]
            if not free:
                report["no_seat"].append((link.ride_date, link.passenger_id, link.driver_id))
                continue
            report["reseated"].append(
                (link.ride_date, link.passenger_id, link.driver_id, seat, free[0]))
            seat = free[0]
        used.add(seat)
        placed.add(key)
        rows.append(CarpoolLink(link.ride_date, link.driver_id, link.passenger_id, seat))
    return rows, report


def suspicious_sheets(titles: Iterable[str],
                      aliases: Optional[dict[str, str]] = None) -> list[tuple[str, str]]:
    """Листы, похожие на табель, но не прошедшие отбор, — с причиной.

    Молчаливый пропуск здесь дорого стоит: если табель за неделю назван
    непривычно, присутствие за эту неделю просто не появится, и доплаты
    по ней посчитать будет нечем. Отличить «лист не табель» от «табель,
    который я не узнал» можно только назвав причину.

    Листы, где нет ни признака объекта, ни диапазона дат, не возвращаются:
    это заведомо не табели (employees, drivers, Svodka).
    """
    out: list[tuple[str, str]] = []
    for title in titles:
        if is_timesheet(title, aliases):
            continue
        site = site_from_sheet_name(title, aliases)
        dates = week_dates_from_name(title)
        if site is None and dates is None:
            continue
        reason = "объект в имени не опознан" if site is None else "не разобран диапазон дат"
        out.append((title, reason))
    return out
