"""Клиент Табеля без сети: фейковый opener (план 2026-12-31-tabeli-sync)."""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.tabeli_api import TabeliAPI, TabeliError, parse_employees, parse_marks  # noqa: E402
from db.tabeli_sync import TabeliEmployee, TabeliMark  # noqa: E402

TZ = ZoneInfo("America/Chicago")
# 12/31/2026 07:08 CST = 13:08 UTC
TS = int(datetime(2026, 12, 31, 7, 8, tzinfo=TZ).timestamp() * 1000)


def test_parse_employees():
    raw = [{"id": "EMP-1", "name": "ANATOLII FEDOROV", "shift": "day", "active": 1, "removed": 0},
           {"id": "EMP-2", "name": "Old One", "shift": "night", "active": 0, "removed": 0},
           {"id": "EMP-3", "name": "Gone", "shift": "day", "active": 1, "removed": 1},
           {"id": "EMP-4", "name": "No Shift", "shift": None, "active": True, "removed": 0}]
    assert parse_employees(raw) == [
        TabeliEmployee("EMP-1", "ANATOLII FEDOROV", "day", True),
        TabeliEmployee("EMP-2", "Old One", "night", False),
        TabeliEmployee("EMP-3", "Gone", "day", False),
        TabeliEmployee("EMP-4", "No Shift", "", True),
    ]


def test_parse_marks_both_shapes():
    rec = {"employee_id": "EMP-1", "timestamp": TS, "action": "in", "location": "brownsville"}
    want = [TabeliMark("EMP-1", datetime(2026, 12, 31, 7, 8, tzinfo=TZ), "in", "brownsville")]
    assert parse_marks({"records": [rec]}) == want
    assert parse_marks([rec, {"timestamp": TS, "action": "out"}]) == want
    assert parse_marks([rec])[0].at.utcoffset() == datetime(2026, 12, 31, tzinfo=TZ).utcoffset()


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(url, code):
    return urllib.error.HTTPError(url, code, "err", {}, None)


def test_relogin_once_on_401():
    calls = {"login": 0, "emp": 0}

    def opener(req, timeout=None):
        url = req.full_url
        if url.endswith("/api/auth/login"):
            calls["login"] += 1
            return _Resp(json.dumps({"token": f"t{calls['login']}"}).encode())
        calls["emp"] += 1
        if req.get_header("Authorization") == "Bearer t1":
            raise _http_error(url, 401)
        return _Resp(json.dumps([{"id": "EMP-1", "name": "A B", "shift": "day",
                                  "active": 1, "removed": 0}]).encode())

    api = TabeliAPI("https://t.example", "secret", opener=opener)
    assert [e.id for e in api.employees()] == ["EMP-1"]
    assert calls == {"login": 2, "emp": 2}


def test_error_hides_password():
    def opener(req, timeout=None):
        if req.full_url.endswith("/api/auth/login"):
            return _Resp(json.dumps({"token": "tok"}).encode())
        raise _http_error(req.full_url, 500)

    api = TabeliAPI("https://t.example", "secret", opener=opener)
    with pytest.raises(TabeliError) as exc:
        api.marks(datetime(2026, 12, 24, tzinfo=TZ), datetime(2026, 12, 31, tzinfo=TZ))
    assert "secret" not in str(exc.value) and "tok" not in str(exc.value)
    assert "500" in str(exc.value)
