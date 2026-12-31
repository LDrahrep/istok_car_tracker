"""Чтение Табеля (tabeli.istokgroup.com) для синхронизации новичков.

Только чтение: сотрудники и отметки. Пароль и токен не попадают ни в лог, ни
в текст исключения — TabeliError несёт только код HTTP или имя исключения.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from db.tabeli_sync import TabeliEmployee, TabeliMark

TZ = ZoneInfo("America/Chicago")


class TabeliError(Exception):
    """Табель недоступен или ответил ошибкой. Текст — только код или тип."""


def parse_employees(raw: list[dict]) -> list[TabeliEmployee]:
    out = []
    for e in raw or []:
        shift = e.get("shift") if e.get("shift") in ("day", "night") else ""
        active = e.get("active") in (1, True) and not e.get("removed")
        out.append(TabeliEmployee(str(e.get("id") or ""), str(e.get("name") or ""), shift, active))
    return out


def parse_marks(raw) -> list[TabeliMark]:
    records = raw.get("records", []) if isinstance(raw, dict) else (raw or [])
    out = []
    for r in records:
        emp = r.get("employee_id")
        ts = r.get("timestamp")
        if not emp or ts is None:
            continue
        action = "in" if str(r.get("action") or "").lower().startswith("i") else "out"
        at = datetime.fromtimestamp(int(ts) / 1000, TZ)
        out.append(TabeliMark(str(emp), at, action, str(r.get("location") or "")))
    return out


class TabeliAPI:
    def __init__(self, base_url: str, password: str,
                 opener: Callable = urllib.request.urlopen, timeout: float = 60):
        self._base = base_url.rstrip("/")
        self._password = password
        self._open = opener
        self._timeout = timeout
        self._token: Optional[str] = None

    def _call(self, method: str, path: str, body=None, token: Optional[str] = None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self._base + path, data=data, method=method, headers=headers)
        with self._open(req, timeout=self._timeout) as resp:
            return json.loads(resp.read())

    def _login(self) -> None:
        self._token = self._call("POST", "/api/auth/login", {"password": self._password})["token"]

    def _get(self, path: str):
        try:
            for attempt in (1, 2):
                if not self._token:
                    self._login()
                try:
                    return self._call("GET", path, token=self._token)
                except urllib.error.HTTPError as e:
                    if e.code == 401 and attempt == 1:
                        self._token = None      # токен истёк — один повторный вход
                        continue
                    raise
        except urllib.error.HTTPError as e:
            raise TabeliError(f"HTTP {e.code}") from None
        except Exception as e:  # noqa: BLE001 — сеть, JSON, нет токена в ответе
            raise TabeliError(type(e).__name__) from None

    def employees(self) -> list[TabeliEmployee]:
        return parse_employees(self._get("/api/employees?include_inactive=1"))

    def marks(self, since: datetime, until: datetime) -> list[TabeliMark]:
        f0, f1 = int(since.timestamp() * 1000), int(until.timestamp() * 1000)
        return parse_marks(self._get(f"/api/attendance?from={f0}&to={f1}"))
