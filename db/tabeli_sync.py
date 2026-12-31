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


def match_key(raw: str) -> str:
    """Ключ сопоставления с Табелем: без диакритики, дефис = пробел."""
    return name_key(re.sub(r"[-‐]", " ", _fold(raw)))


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
