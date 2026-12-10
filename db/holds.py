"""Открепление админом: кого этому водителю нельзя вписать обратно.

Пункт 5 недочётов (12/10): водители вписывали открепленного админом пассажира
снова через 1–2 часа. Запрет действует на пару «водитель — пассажир» до
/allow; остальные водители вписывают человека как обычно.

Проверка стоит на пути добавления пассажира: без базы или при ошибке
ограничений нет (fail open), ошибка — в журнале, как у запретов (blocks).
"""
from __future__ import annotations

import json
import logging
import time

from .importer import name_key
from .store import _connect, enabled

logger = logging.getLogger(__name__)

_CACHE_TTL = 5.0
_cache: dict[int, tuple[float, set[str]]] = {}


def invalidate() -> None:
    _cache.clear()


def _audit(cur, by: str, action: str, subject: str, details: dict) -> None:
    cur.execute("INSERT INTO audit_log (actor, action, subject, details)"
                " VALUES (%s, %s, %s, %s::jsonb)",
                (by, action, subject, json.dumps(details, ensure_ascii=False)))


def keys_for(driver_tg: int) -> set[str]:
    """name_key пассажиров, которых админ открепил от этого водителя."""
    if not enabled():
        return set()
    hit = _cache.get(driver_tg)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return set(hit[1])
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT name_key FROM unlink_hold WHERE driver_tg = %s", (driver_tg,))
            out = {r[0] for r in cur.fetchall()}
    except Exception as exc:  # noqa: BLE001 — добавление пассажиров важнее
        logger.error("Открепления не прочитаны, проверка пропущена: %s", exc)
        return set()
    _cache[driver_tg] = (time.time(), out)
    return set(out)


def add(driver_tg: int, name: str, *, by: str = "admin", driver: str = "") -> None:
    """Запомнить открепление: этот водитель не вписывает человека обратно."""
    if not enabled():
        raise RuntimeError("база не подключена")
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO unlink_hold (driver_tg, name_key, full_name, held_by)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (driver_tg, name_key) DO UPDATE"
            " SET held_by = EXCLUDED.held_by, held_at = now()",
            (driver_tg, name_key(name), name.strip(), by))
        _audit(cur, by, "unlink_hold", name.strip(), {"telegram_id": driver_tg, "driver": driver})
        conn.commit()
    invalidate()


def release(name: str, *, by: str = "admin") -> int:
    """Разрешить снова всем водителям. Возвращает, сколько пар снято."""
    if not enabled():
        raise RuntimeError("база не подключена")
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM unlink_hold WHERE name_key = %s RETURNING driver_tg",
                    (name_key(name),))
        drivers = [r[0] for r in cur.fetchall()]
        if drivers:
            _audit(cur, by, "unlink_release", name.strip(), {"drivers_tg": drivers})
        conn.commit()
    invalidate()
    return len(drivers)
