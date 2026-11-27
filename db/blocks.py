"""Запрет админа: кого водителям нельзя вписывать пассажиром.

Повод — разбор логов 11/27. Водители держали в карточках людей, которые не
работают («призраков»), а после открепления вписывали их снова через
несколько минут. Открепление без запрета ничего не решало.

Проверка стоит на пути добавления пассажира, поэтому сбой базы не должен его
ронять: без базы или при ошибке запретов нет (fail open), ошибка в журнале.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Optional

from .importer import name_key
from .store import _connect, enabled

logger = logging.getLogger(__name__)

# За одно сообщение водителя ключи спрашивают один раз, но водителей много.
_CACHE_TTL = 5.0
_cache: dict[str, tuple[float, set[str]]] = {}


def invalidate() -> None:
    _cache.pop("keys", None)


def keys() -> set[str]:
    """name_key всех, кого вписывать нельзя."""
    if not enabled():
        return set()
    hit = _cache.get("keys")
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return set(hit[1])
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT name_key FROM passenger_block")
            out = {r[0] for r in cur.fetchall()}
    except Exception as exc:  # noqa: BLE001 — добавление пассажиров важнее
        logger.error("Запреты не прочитаны, проверка пропущена: %s", exc)
        return set()
    _cache["keys"] = (time.time(), out)
    return set(out)


def listing() -> list[tuple[str, str, datetime]]:
    """(имя, причина, когда) — для /block без аргументов."""
    if not enabled():
        return []
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT full_name, reason, blocked_at FROM passenger_block"
                    " ORDER BY full_name")
        return [tuple(r) for r in cur.fetchall()]


def _audit(cur, by: str, action: str, subject: str, details: dict) -> None:
    cur.execute("INSERT INTO audit_log (actor, action, subject, details)"
                " VALUES (%s, %s, %s, %s::jsonb)",
                (by, action, subject, json.dumps(details, ensure_ascii=False)))


def add(name: str, *, reason: str = "", by: str = "admin") -> Optional[str]:
    """Запретить. Возвращает имя как в справочнике или None, если такого нет.

    Только по справочнику: опечатка в команде иначе молча запретила бы
    несуществующего человека, а настоящий остался бы свободен.
    """
    if not enabled():
        raise RuntimeError("база не подключена")
    key = name_key(name)
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT full_name FROM person WHERE name_key = %s", (key,))
        row = cur.fetchone()
        if not row:
            return None
        full = row[0]
        cur.execute(
            "INSERT INTO passenger_block (name_key, full_name, reason, blocked_by)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (name_key) DO UPDATE SET"
            " reason = EXCLUDED.reason, blocked_by = EXCLUDED.blocked_by",
            (key, full, reason, by))
        _audit(cur, by, "passenger_block", full, {"reason": reason})
        conn.commit()
    invalidate()
    return full


def remove(name: str, *, by: str = "admin") -> Optional[str]:
    """Разрешить снова. Возвращает имя или None, если запрета не было."""
    if not enabled():
        raise RuntimeError("база не подключена")
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM passenger_block WHERE name_key = %s RETURNING full_name",
                    (name_key(name),))
        row = cur.fetchone()
        if not row:
            return None
        _audit(cur, by, "passenger_allow", row[0], {})
        conn.commit()
    invalidate()
    return row[0]
