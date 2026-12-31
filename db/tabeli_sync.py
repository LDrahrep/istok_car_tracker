"""Новички из Табеля в базу бота (решение 12/31/2026).

Car Bot остаётся источником имени, смены и объекта для тех, кто в нём есть.
Табель даёт только то, чего Car Bot не знает: новых людей (они появляются
в Табеле на день-два раньше) и номер сотрудника, по которому связь
переживает переименования по FIXED NAMES.

Смену Табеля здесь не берём: сверка 12/31 дала 31 расхождение с базой, и
отметки подтвердили Табель 5 раз, а базу 7. Новичку смена ставится по его
отметкам прихода — это факт, а не запись в таблице.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional
from zoneinfo import ZoneInfo

from db.importer import name_key, name_similarity

TZ = ZoneInfo("America/Chicago")
MARK_DAYS = 7
LOCATION_SITE = {"brownsville": "BROWNSVILLE", "childress": "CHILDRESS"}
LOOK_ALIKE = 0.80
_LOWER_WORDS = {"uulu", "kyzy"}


@dataclass(frozen=True)
class TabeliMark:
    employee_id: str
    at: datetime
    action: str          # "in" | "out"
    location: str


def _fold(raw: str) -> str:
    s = unicodedata.normalize("NFKD", raw or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def _plain(raw: str) -> str:
    return re.sub(r"[-‐]", " ", _fold(raw))


def match_key(raw: str) -> str:
    """Ключ сопоставления с Табелем: без диакритики, дефис = пробел."""
    return name_key(_plain(raw))


def display_name(raw: str) -> str:
    """Имя из Табеля в виде, принятом в базе: «ANATOLII FEDOROV» → «Anatolii Fedorov»."""
    def part(p: str) -> str:
        return p.lower() if p.lower() in _LOWER_WORDS else p[:1].upper() + p[1:].lower()

    words = unicodedata.normalize("NFKC", raw or "").split()
    return " ".join("-".join(part(p) for p in w.split("-")) for w in words)


def _tokens(raw: str) -> list[str]:
    return [t for t in match_key(raw).split() if len(t) > 1]


def looks_like(a: str, b: str) -> bool:
    """Похоже ли имя из Табеля на уже записанного человека.

    Два способа, потому что ошибки бывают двух видов: опечатка в слове
    («Ahamad» / «Ahmad») и усечённое или дописанное слово
    («Faqiri Sami» / «Samiuddin Faqiri», «Jesus Calderon» / «Jesus Calderon Gutierrez»).
    """
    if name_similarity(_fold(a), _fold(b)) >= LOOK_ALIKE:
        return True
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb or not set(ta) & set(tb):
        return False
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return all(any(s == t or s.startswith(t) or t.startswith(s) for t in long_) for s in short)


def shift_from_marks(marks: list[TabeliMark]) -> Optional[str]:
    """Смена по большинству отметок прихода; ничья или нет приходов — None."""
    votes: Counter = Counter()
    for m in marks:
        if m.action != "in":
            continue
        h = m.at.astimezone(TZ).hour
        if 4 <= h <= 12:
            votes["day"] += 1
        elif 15 <= h <= 23:
            votes["night"] += 1
    if not votes or votes["day"] == votes["night"]:
        return None
    return votes.most_common(1)[0][0]


def site_from_marks(marks: list[TabeliMark]) -> Optional[tuple[str, date]]:
    """Объект последней отметки и дата самой ранней отметки на нём."""
    if not marks:
        return None
    last = max(marks, key=lambda m: m.at)
    site = LOCATION_SITE.get((last.location or "").lower())
    if not site:
        return None
    first = min(m.at for m in marks if (m.location or "").lower() == last.location.lower())
    return site, first.astimezone(TZ).date()


# ─────────────────────────── план синхронизации ───────────────────────────

@dataclass(frozen=True)
class TabeliEmployee:
    id: str              # "EMP-…"
    name: str
    shift: str           # "day" | "night" | ""
    active: bool


@dataclass(frozen=True)
class PersonRow:
    id: int
    full_name: str
    emp_uuid: Optional[str]


@dataclass(frozen=True)
class NewPerson:
    emp_uuid: str
    full_name: str
    name_key: str
    shift: str
    site_id: str
    site_since: date


@dataclass(frozen=True)
class Held:
    emp_uuid: str
    name: str
    reason: str          # "look_alike" | "tabeli_dup"
    candidates: tuple[str, ...]


@dataclass
class SyncPlan:
    links: list[tuple[int, str]]
    adds: list[NewPerson]
    held: list[Held]


def plan_sync(employees: list[TabeliEmployee], marks: list[TabeliMark],
              persons: list[PersonRow], decisions: dict[str, str]) -> SyncPlan:
    """Что сделать с базой: кого связать по номеру, кого добавить, кого отложить.

    Существующих людей план не меняет, кроме пустого номера сотрудника.
    `decisions` — решения админа по отложенным: `add` | `skip`.
    """
    linked = {p.emp_uuid for p in persons if p.emp_uuid}
    by_key: dict[str, list[PersonRow]] = {}
    for p in persons:
        by_key.setdefault(match_key(p.full_name), []).append(p)
    active = [e for e in employees if e.active]
    emp_keys = Counter(match_key(e.name) for e in active)
    emp_names: dict[str, list[str]] = {}
    for e in active:
        emp_names.setdefault(match_key(e.name), []).append(e.name)
    marks_by_emp: dict[str, list[TabeliMark]] = {}
    for m in marks:
        marks_by_emp.setdefault(m.employee_id, []).append(m)

    plan = SyncPlan([], [], [])
    for e in active:
        if e.id in linked:
            continue
        key = match_key(e.name)
        same = by_key.get(key, [])
        if same:
            # Тот же человек уже есть — только связь, и только однозначная.
            if len(same) == 1 and emp_keys[key] == 1 and same[0].emp_uuid is None:
                plan.links.append((same[0].id, e.id))
                linked.add(e.id)
            continue
        decision = decisions.get(e.id)
        if decision == "skip":
            continue
        own = marks_by_emp.get(e.id)
        site = site_from_marks(own) if own else None
        if not site:
            continue
        if decision != "add":
            if emp_keys[key] > 1:
                others = tuple(n for n in emp_names[key] if n != e.name)
                plan.held.append(Held(e.id, e.name, "tabeli_dup", others))
                continue
            alike = tuple(p.full_name for p in persons if looks_like(e.name, p.full_name))
            if alike:
                plan.held.append(Held(e.id, e.name, "look_alike", alike))
                continue
        # Имя без диакритики и дефисов: так его пишет Car Bot (на проде 6 пар
        # из 7), и строка Car Bot ляжет на эту же запись по name_key, а не
        # заведёт второго человека.
        full = display_name(_plain(e.name))
        shift = shift_from_marks(own) or (e.shift if e.shift in ("day", "night") else "unknown")
        plan.adds.append(NewPerson(e.id, full, name_key(full), shift, site[0], site[1]))
    return plan


# ─────────────────────────── запись в базу ───────────────────────────

def load_persons(conn) -> list[PersonRow]:
    return [PersonRow(*r) for r in conn.execute(
        "SELECT id, full_name, emp_uuid FROM person ORDER BY id").fetchall()]


def load_decisions(conn) -> dict[str, str]:
    return dict(conn.execute(
        "SELECT emp_uuid, decision FROM tabeli_hold WHERE decision IS NOT NULL").fetchall())


def apply_sync(conn, plan: SyncPlan) -> dict:
    """Записать план одной транзакцией. Возвращает, что реально изменилось.

    `held_new` — отложенные, о которых админ ещё не узнал: и впервые
    отложенные, и те, чьё сообщение в прошлый раз не ушло. Отметку об
    отправке ставит `mark_notified` после успешной отправки.
    """
    from psycopg.types.json import Jsonb

    added: list[NewPerson] = []
    added_rows: list[list] = []
    first_time: list[Held] = []
    with conn.transaction():
        linked = 0
        for person_id, emp in plan.links:
            cur = conn.execute("UPDATE person SET emp_uuid = %s, updated_at = now()"
                               " WHERE id = %s AND emp_uuid IS NULL", (emp, person_id))
            linked += cur.rowcount
        for p in plan.adds:
            # Без цели у ON CONFLICT: занятый номер сотрудника, как и занятое
            # имя, пропускает строку, а не роняет весь прогон.
            row = conn.execute(
                "INSERT INTO person (full_name, name_key, shift, current_site_id, site_since, emp_uuid)"
                " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
                (p.full_name, p.name_key, p.shift, p.site_id, p.site_since, p.emp_uuid)).fetchone()
            if row:
                added.append(p)
                added_rows.append([row[0], p.full_name, p.site_id, p.shift])
        # Удаляем только решённых. Кто выпал из плана на час (Табель ответил
        # пустым списком, неделя без отметок), остаётся — иначе следующий
        # час объявил бы его заново.
        resolved = [e for _, e in plan.links] + [p.emp_uuid for p in added]
        conn.execute("DELETE FROM tabeli_hold WHERE emp_uuid = ANY(%s)", (resolved,))
        for h in plan.held:
            row = conn.execute(
                "INSERT INTO tabeli_hold (emp_uuid, name, reason, candidates)"
                " VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (emp_uuid) DO UPDATE SET name = EXCLUDED.name,"
                " reason = EXCLUDED.reason, candidates = EXCLUDED.candidates"
                " RETURNING (xmax = 0)",
                (h.emp_uuid, h.name, h.reason, list(h.candidates))).fetchone()
            if row[0]:            # вставка, а не обновление: человек отложен впервые
                first_time.append(h)
        if linked or added or first_time:
            conn.execute(
                "INSERT INTO audit_log (actor, action, subject, details)"
                " VALUES ('tabeli', 'tabeli_sync', %s, %s)",
                (f"Табель: связей {linked}, новых {len(added)}, отложено {len(first_time)}",
                 Jsonb({"linked": linked, "added": added_rows,
                        "held": [h.name for h in first_time]})))
        held_new = [Held(r[0], r[1], r[2], tuple(r[3] or ())) for r in conn.execute(
            "SELECT emp_uuid, name, reason, candidates FROM tabeli_hold"
            " WHERE decision IS NULL AND notified_at IS NULL ORDER BY first_seen, emp_uuid")]
    return {"linked": linked, "added": added, "held_new": held_new}


def mark_notified(conn, emp_uuids: list[str]) -> None:
    """Отметить отложенных, о которых сообщение в админ-чат ушло."""
    if not emp_uuids:
        return
    with conn.transaction():
        conn.execute("UPDATE tabeli_hold SET notified_at = now()"
                     " WHERE emp_uuid = ANY(%s) AND notified_at IS NULL", (list(emp_uuids),))


# ─────────────────────────── прогон и сообщение ───────────────────────────

_TG_LIMIT = 4000
_SHIFT_RU = {"day": "день", "night": "ночь"}


def run(api: "TabeliAPI", conn, now: datetime, *, apply: bool = True) -> dict:  # noqa: F821
    """Один прогон: Табель → план → база. apply=False ничего не пишет."""
    from datetime import timedelta

    employees = api.employees()
    marks = api.marks(now - timedelta(days=MARK_DAYS), now)
    plan = plan_sync(employees, marks, load_persons(conn), load_decisions(conn))
    if not apply:
        return {"plan": plan}
    return apply_sync(conn, plan)


def report_text(info: dict) -> Optional[str]:
    """Сообщение в админ-чат; None, если ничего нового."""
    added, held = info.get("added") or [], info.get("held_new") or []
    if not added and not held:
        return None
    lines: list[str] = []
    if added:
        lines.append(f"🆕 Из Табеля добавлены в бота: {len(added)}")
        lines += [f"• {p.full_name} — {p.site_id.title()}, {_SHIFT_RU.get(p.shift, 'смена неизвестна')}"
                  for p in added]
        lines.append("Если кто-то из них водитель, ему пока нужна строка в Car Bot.")
    alike = [h for h in held if h.reason == "look_alike"]
    dups = [h for h in held if h.reason != "look_alike"]
    if alike:
        lines += ["", f"⚠️ Не добавлены, похожи на уже записанных: {len(alike)}"]
        lines += [f"• {h.name} ≈ {', '.join(h.candidates)}" for h in alike]
    if dups:
        lines += ["", f"⚠️ Не добавлены, в Табеле несколько активных с одним именем: {len(dups)}"]
        lines += [f"• {h.name}" for h in dups]
    return "\n".join(lines)


def split_message(text: str, limit: int = _TG_LIMIT) -> list[str]:
    """Разбить сообщение на части не длиннее limit по границам строк."""
    parts: list[str] = []
    buf: list[str] = []
    size = -1                                 # длина "\n".join(buf)
    for line in text.split("\n"):
        while len(line) > limit:              # строка длиннее лимита — режем её
            if buf:
                parts.append("\n".join(buf))
                buf, size = [], -1
            parts.append(line[:limit])
            line = line[limit:]
        if buf and size + 1 + len(line) > limit:
            parts.append("\n".join(buf))
            buf, size = [], -1
        buf.append(line)
        size += 1 + len(line)
    if buf:
        parts.append("\n".join(buf))
    return parts

if __name__ == "__main__":
    import os
    import sys

    import psycopg

    if sys.argv[1:] != ["--dry"]:
        sys.exit("usage: python -m db.tabeli_sync --dry")
    from db import tabeli_sync as ts          # тот же модуль, что видит tabeli_api
    from db.tabeli_api import TabeliAPI

    api = TabeliAPI(os.environ.get("TABELI_URL", "https://tabeli.istokgroup.com"),
                    os.environ["TABELI_PASSWORD"])
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10) as conn:
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        plan = ts.run(api, conn, datetime.now(ts.TZ), apply=False)["plan"]
    print(f"связей: {len(plan.links)}")
    print(f"новых: {len(plan.adds)}")
    for p in plan.adds:
        print(f"  + {p.full_name} | {p.site_id} | {p.shift} | с {p.site_since} | {p.emp_uuid}")
    print(f"отложено: {len(plan.held)}")
    for h in plan.held:
        print(f"  ? {h.name} | {h.reason} | {', '.join(h.candidates)} | {h.emp_uuid}")

