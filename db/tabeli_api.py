"""Чтение Табеля (tabeli.istokgroup.com) для синхронизации новичков.

Только чтение: сотрудники и отметки. Пароль и токен не попадают ни в лог, ни
в текст исключения — TabeliError несёт только код HTTP или имя исключения.
"""
from __future__ import annotations

import json
import unicodedata
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from db.tabeli_sync import TabeliEmployee, TabeliMark

TZ = ZoneInfo("America/Chicago")


class TabeliError(Exception):
    """Табель недоступен или ответил ошибкой. Текст — только код или тип."""


NAME_MAX = 100


def clean_name(raw) -> str:
    """Имя одной строкой: без управляющих и невидимых символов, не длиннее NAME_MAX.

    Имя из Табеля уходит в базу и в админ-чат. Перевод строки в нём рисовал
    бы в сообщении поддельные строки, U+202E переворачивал бы текст, а
    \\x00 Postgres не принимает вовсе — и весь прогон падал бы каждый час.
    """
    out = []
    for ch in str(raw or ""):
        cat = unicodedata.category(ch)
        if cat == "Cf":                      # невидимые: U+200B, U+202E, BOM
            continue
        out.append(" " if cat in ("Cc", "Zl", "Zp") else ch)
    return " ".join("".join(out).split())[:NAME_MAX].strip()


def parse_employees(raw) -> list[TabeliEmployee]:
    """Сотрудники Табеля; кривые записи пропускаются, а не роняют прогон.

    Номер, встретившийся дважды, пропускается целиком: какая из двух записей
    настоящая, отсюда не понять, а две записи с одним номером сломали бы
    уникальность person.emp_uuid.
    """
    rows = [e for e in (raw if isinstance(raw, list) else []) if isinstance(e, dict)]
    seen = Counter(str(e.get("id") or "").strip() for e in rows)
    out = []
    for e in rows:
        emp_id, name = str(e.get("id") or "").strip(), clean_name(e.get("name"))
        if not emp_id or seen[emp_id] > 1 or not name:
            continue
        shift = e.get("shift") if e.get("shift") in ("day", "night") else ""
        active = e.get("active") in (1, True) and not e.get("removed")
        out.append(TabeliEmployee(emp_id, name, shift, active))
    return out


def parse_marks(raw) -> list[TabeliMark]:
    records = raw.get("records") if isinstance(raw, dict) else raw
    out = []
    for r in records if isinstance(records, list) else []:
        if not isinstance(r, dict):
            continue
        emp = r.get("employee_id")
        ts = r.get("timestamp")
        if not emp or ts is None:
            continue
        try:
            at = datetime.fromtimestamp(int(ts) / 1000, TZ)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        action = "in" if str(r.get("action") or "").lower().startswith("i") else "out"
        out.append(TabeliMark(str(emp), at, action, str(r.get("location") or "")))
    return out


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Редирект не выполняется: urllib перенёс бы заголовок Authorization
    на чужой адрес или на http, а вместе с ним токен админа Табеля."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def build_opener(*handlers) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(NoRedirect(), *handlers)


class TabeliAPI:
    def __init__(self, base_url: str, password: str,
                 opener: Optional[Callable] = None, timeout: float = 60):
        if not base_url.lower().startswith("https://"):
            # По http пароль ушёл бы открытым текстом, и так 24 раза в сутки.
            raise TabeliError("TABELI_URL не https")
        self._base = base_url.rstrip("/")
        self._password = password
        self._open = opener or build_opener().open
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
