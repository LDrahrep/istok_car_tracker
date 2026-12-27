"""Снятые админом поездки, которые импорт не возвращает (п.18 недочётов).

Импорт табеля пересобирает строки source='snapshot' из карточек целиком,
поэтому простое удаление строки держалось до следующего импорта: 12/18
вернулись Illia Kotliar 12/14–12/15 и Sandzhi Erentsenov у Suren 12/14.
exclude() удаляет поездку и записывает исключение (дата, пассажир, водитель);
пересборка (db.importer.place_links) такие поездки пропускает. Строки admin
не трогаются: их ставит админ сам.
"""
from __future__ import annotations

import json
from datetime import date

from .store import _connect, enabled


def _audit(cur, by: str, action: str, details: dict) -> None:
    cur.execute("INSERT INTO audit_log (actor, action, subject, details)"
                " VALUES (%s, %s, %s, %s::jsonb)",
                (by, action, f"{details['ride_date']} пассажир {details['passenger_id']}"
                 f" водитель {details['driver_id']}",
                 json.dumps(details, ensure_ascii=False)))


def exclude(ride_date: date, *, passenger_id: int, driver_id: int,
            by: str, reason: str = "") -> int:
    """Снять поездку насовсем. Возвращает, сколько строк carpool удалено."""
    if not enabled():
        raise RuntimeError("база не подключена")
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO carpool_exclusion (ride_date, passenger_id, driver_id, excluded_by, reason)"
            " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (ride_date, passenger_id, driver_id)"
            " DO UPDATE SET excluded_by = EXCLUDED.excluded_by, reason = EXCLUDED.reason,"
            " excluded_at = now()",
            (ride_date, passenger_id, driver_id, by, reason))
        cur.execute(
            "DELETE FROM carpool WHERE ride_date = %s AND passenger_id = %s"
            " AND driver_id = %s AND source <> 'admin'",
            (ride_date, passenger_id, driver_id))
        removed = cur.rowcount
        _audit(cur, by, "carpool_exclude", {
            "ride_date": str(ride_date), "passenger_id": passenger_id,
            "driver_id": driver_id, "removed": removed, "reason": reason})
        conn.commit()
    return removed


def allow(ride_date: date, *, passenger_id: int, driver_id: int, by: str) -> bool:
    """Забыть исключение: следующий импорт снова соберёт поездку из карточек."""
    if not enabled():
        raise RuntimeError("база не подключена")
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM carpool_exclusion WHERE ride_date = %s AND passenger_id = %s"
            " AND driver_id = %s", (ride_date, passenger_id, driver_id))
        gone = cur.rowcount > 0
        if gone:
            _audit(cur, by, "carpool_exclude_release", {
                "ride_date": str(ride_date), "passenger_id": passenger_id,
                "driver_id": driver_id})
        conn.commit()
    return gone
