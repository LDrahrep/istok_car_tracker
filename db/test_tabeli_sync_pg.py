"""Новички из Табеля: запись в базу на настоящем Postgres (план 2026-12-31-tabeli-sync)."""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

psycopg = pytest.importorskip("psycopg")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.importer import name_key  # noqa: E402
from db.roster import PERSON_UPSERT  # noqa: E402
from db import roster, tabeli_api, store  # noqa: E402
from db.tabeli_sync import (  # noqa: E402
    TZ, Held, NewPerson, SyncPlan, TabeliEmployee, TabeliMark, apply_sync, load_decisions,
    load_persons, mark_notified, report_text, run,
)

FEDOROV = NewPerson("EMP-9", "Anatolii Fedorov", "anatolii fedorov", "day",
                    "BROWNSVILLE", date(2026, 12, 30))
HAJEZY = Held("EMP-5", "Ahamad Farid Hajezy", "look_alike", ("Ahmad Farid Hajezy",))


@pytest.fixture
def db(pg):
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute("TRUNCATE tabeli_hold, audit_log, person RESTART IDENTITY CASCADE")
        conn.execute("INSERT INTO site (id, name) VALUES ('BROWNSVILLE', 'Brownsville'),"
                     " ('CHILDRESS', 'Childress') ON CONFLICT DO NOTHING")
        conn.execute("INSERT INTO person (full_name, name_key, shift, current_site_id)"
                     " VALUES ('Eraj Saidmirzoev', 'eraj saidmirzoev', 'day', 'BROWNSVILLE')")
        yield conn


def _audit(conn):
    return conn.execute("SELECT actor, action, details FROM audit_log").fetchall()


def test_apply_links_and_adds(db):
    info = apply_sync(db, SyncPlan([(1, "EMP-1")], [FEDOROV], []))
    assert info["linked"] == 1 and info["added"] == [FEDOROV]
    assert db.execute("SELECT emp_uuid FROM person WHERE id = 1").fetchone() == ("EMP-1",)
    row = db.execute("SELECT full_name, name_key, shift, current_site_id, site_since, emp_uuid"
                     " FROM person WHERE emp_uuid = 'EMP-9'").fetchone()
    assert row == ("Anatolii Fedorov", "anatolii fedorov", "day", "BROWNSVILLE",
                   date(2026, 12, 30), "EMP-9")
    audit = _audit(db)
    assert len(audit) == 1 and audit[0][:2] == ("tabeli", "tabeli_sync")
    assert audit[0][2]["linked"] == 1 and audit[0][2]["added"][0][1] == "Anatolii Fedorov"


def test_existing_person_fields_untouched(db):
    apply_sync(db, SyncPlan([(1, "EMP-1")], [], []))
    assert db.execute("SELECT full_name, shift, current_site_id FROM person WHERE id = 1"
                      ).fetchone() == ("Eraj Saidmirzoev", "day", "BROWNSVILLE")


def test_car_bot_upsert_keeps_link(db):
    apply_sync(db, SyncPlan([], [FEDOROV], []))
    db.execute(PERSON_UPSERT, ("Anatolii Fedorov", "anatolii fedorov", "night", None, None, None))
    rows = db.execute("SELECT shift, emp_uuid FROM person WHERE name_key = 'anatolii fedorov'"
                      ).fetchall()
    assert rows == [("night", "EMP-9")]


def test_held_notified_once(db):
    first = apply_sync(db, SyncPlan([], [], [HAJEZY]))
    mark_notified(db, [h.emp_uuid for h in first["held_new"]])
    second = apply_sync(db, SyncPlan([], [], [HAJEZY]))
    assert first["held_new"] == [HAJEZY]
    assert second["held_new"] == []
    assert len(_audit(db)) == 1


def test_unsent_hold_is_reported_again(db):
    # Финальное ревью: notified_at ставился до отправки, и при сбое Telegram
    # отложенный пропадал навсегда.
    assert apply_sync(db, SyncPlan([], [], [HAJEZY]))["held_new"] == [HAJEZY]
    assert apply_sync(db, SyncPlan([], [], [HAJEZY]))["held_new"] == [HAJEZY]
    assert len(_audit(db)) == 1                      # в журнал — один раз


def test_hold_survives_an_hour_out_of_plan(db):
    # Финальное ревью: пустой ответ Табеля на час удалял всех отложенных,
    # и следующий час объявлял их заново.
    mark_notified(db, [h.emp_uuid for h in apply_sync(db, SyncPlan([], [], [HAJEZY]))["held_new"]])
    apply_sync(db, SyncPlan([], [], []))
    assert apply_sync(db, SyncPlan([], [], [HAJEZY]))["held_new"] == []


def test_add_with_taken_number_does_not_break_the_run(db):
    twin = NewPerson("EMP-9", "Anatolii Fedorovv", "anatolii fedorovv", "day",
                     "BROWNSVILLE", date(2026, 12, 30))
    info = apply_sync(db, SyncPlan([], [FEDOROV, twin], []))
    assert info["added"] == [FEDOROV]


def test_car_bot_ascii_spelling_lands_on_tabeli_row(db):
    class AccentAPI(FakeAPI):
        def employees(self):
            return [TabeliEmployee("EMP-9", "MARILÚ GARCÍA-PÉREZ", "day", True)]

    run(AccentAPI(), db, NOW)
    db.execute(PERSON_UPSERT, ("Marilu Garcia Perez", name_key("Marilu Garcia Perez"),
                               "day", None, None, None))
    assert db.execute("SELECT full_name, emp_uuid FROM person WHERE full_name LIKE 'Mar%'"
                      ).fetchall() == [("Marilu Garcia Perez", "EMP-9")]


def test_merge_carries_tabeli_number(db, monkeypatch):
    # Финальное ревью: /merge удалял старую запись вместе с номером, и через
    # час Табель заводил слитого человека заново.
    monkeypatch.setattr(roster, "_connect", lambda: psycopg.connect(db.info.dsn))
    apply_sync(db, SyncPlan([(1, "EMP-1")], [], []))
    db.execute(PERSON_UPSERT, ("Eraj Saidmirzoyev", "eraj saidmirzoyev", "day", None, None, None))
    assert roster.merge_people("Eraj Saidmirzoev", "Eraj Saidmirzoyev")["ok"]
    assert db.execute("SELECT full_name, emp_uuid FROM person").fetchall() == [
        ("Eraj Saidmirzoyev", "EMP-1")]
    plan = run(OneAPI("EMP-1", "ERAJ SAIDMIRZOEV"), db, NOW, apply=False)["plan"]
    assert (plan.links, plan.adds, plan.held) == ([], [], [])


def test_merge_of_two_numbers_parks_the_old_one(db, monkeypatch):
    monkeypatch.setattr(roster, "_connect", lambda: psycopg.connect(db.info.dsn))
    db.execute(PERSON_UPSERT, ("Eraj Saidmirzoyev", "eraj saidmirzoyev", "day", None, None, None))
    apply_sync(db, SyncPlan([(1, "EMP-1"), (2, "EMP-2")], [], []))
    assert roster.merge_people("Eraj Saidmirzoev", "Eraj Saidmirzoyev")["ok"]
    assert db.execute("SELECT emp_uuid FROM person").fetchall() == [("EMP-2",)]
    assert load_decisions(db) == {"EMP-1": "skip"}
    plan = run(OneAPI("EMP-1", "ERAJ SAIDMIRZOEV"), db, NOW, apply=False)["plan"]
    assert (plan.links, plan.adds, plan.held) == ([], [], [])


def test_resolved_hold_row_disappears(db):
    apply_sync(db, SyncPlan([], [], [HAJEZY]))
    db.execute("INSERT INTO tabeli_hold (emp_uuid, name, reason, decision)"
               " VALUES ('EMP-7', 'X Y', 'look_alike', 'skip')")
    apply_sync(db, SyncPlan([(1, "EMP-5")], [], []))
    assert db.execute("SELECT emp_uuid FROM tabeli_hold ORDER BY 1").fetchall() == [("EMP-7",)]
    assert load_decisions(db) == {"EMP-7": "skip"}


def test_nothing_changed_writes_no_audit(db):
    info = apply_sync(db, SyncPlan([], [], []))
    assert info == {"linked": 0, "added": [], "held_new": []}
    assert _audit(db) == []


def test_load_persons(db):
    apply_sync(db, SyncPlan([(1, "EMP-1")], [], []))
    persons = load_persons(db)
    assert [(p.id, p.full_name, p.emp_uuid) for p in persons] == [(1, "Eraj Saidmirzoev", "EMP-1")]


# ─────────────────────────── прогон и задача раз в час ───────────────────────────

NOW = datetime(2026, 12, 31, 8, 30, tzinfo=TZ)


class FakeAPI:
    def __init__(self, *a, **k):
        self.windows = []

    def employees(self):
        return [TabeliEmployee("EMP-9", "ANATOLII FEDOROV", "day", True),
                TabeliEmployee("EMP-5", "Eraj Saidmirzoevv", "day", True)]

    def marks(self, since, until):
        self.windows.append((since, until))
        return [TabeliMark("EMP-9", datetime(2026, 12, 30, 18, 47, tzinfo=TZ), "out", "brownsville"),
                TabeliMark("EMP-9", datetime(2026, 12, 31, 7, 8, tzinfo=TZ), "in", "brownsville"),
                TabeliMark("EMP-5", datetime(2026, 12, 31, 7, 0, tzinfo=TZ), "in", "brownsville")]


class DownAPI(FakeAPI):
    def employees(self):
        raise tabeli_api.TabeliError("HTTP 502")


class OneAPI(FakeAPI):
    def __init__(self, emp_id, name):
        super().__init__()
        self.emp = TabeliEmployee(emp_id, name, "day", True)

    def employees(self):
        return [self.emp]

    def marks(self, since, until):
        return [TabeliMark(self.emp.id, datetime(2026, 12, 31, 7, 0, tzinfo=TZ), "in", "brownsville")]


def _counts(conn):
    return (conn.execute("SELECT count(*) FROM person").fetchone()[0],
            conn.execute("SELECT count(*) FROM tabeli_hold").fetchone()[0])


def test_run_end_to_end(db):
    api = FakeAPI()
    info = run(api, db, NOW)
    assert api.windows == [(NOW - timedelta(days=7), NOW)]
    assert [p.full_name for p in info["added"]] == ["Anatolii Fedorov"]
    text = report_text(info)
    assert "Anatolii Fedorov — Brownsville, день" in text
    assert "Eraj Saidmirzoevv ≈ Eraj Saidmirzoev" in text


def test_run_dry_writes_nothing(db):
    before = _counts(db)
    info = run(FakeAPI(), db, NOW, apply=False)
    assert [p.full_name for p in info["plan"].adds] == ["Anatolii Fedorov"]
    assert _counts(db) == before
    assert _audit(db) == []


def _handler(db, monkeypatch, api_cls, password="x", fail_sends=0):
    """Обработчик и контекст задачи; send_message падает первые fail_sends раз."""
    import handlers as H
    from telegram.error import TelegramError

    monkeypatch.setattr(store, "enabled", lambda: True)
    monkeypatch.setattr(store, "_connect", lambda: psycopg.connect(
        db.info.dsn, autocommit=True))
    monkeypatch.setattr(tabeli_api, "TabeliAPI", api_cls)
    h = H.BotHandlers.__new__(H.BotHandlers)
    h.config = SimpleNamespace(TABELI_SYNC=True, TABELI_PASSWORD=password,
                               TABELI_URL="https://t.example", ADMIN_CHAT_ID=100)
    sent = []
    fails = [fail_sends]

    async def send_message(chat_id, text, **kw):
        if fails[0]:
            fails[0] -= 1
            raise TelegramError("network")
        sent.append((chat_id, text))

    ctx = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    return h, ctx, sent


def _job(db, monkeypatch, api_cls, password="x"):
    h, ctx, sent = _handler(db, monkeypatch, api_cls, password)
    asyncio.run(h.db_tabeli_job(ctx))
    return sent


CONSTRUCTED: list = []


class SpyAPI(FakeAPI):
    def __init__(self, *a, **k):
        CONSTRUCTED.append(a)       # задача глотает исключения — считаем вызовы
        super().__init__()


def test_job_off_without_password(db, monkeypatch):
    CONSTRUCTED.clear()
    before = _counts(db)
    assert _job(db, monkeypatch, SpyAPI, password="") == []
    assert CONSTRUCTED == [] and _counts(db) == before


def test_job_api_down_sends_nothing(db, monkeypatch):
    before = _counts(db)
    assert _job(db, monkeypatch, DownAPI) == []
    assert _counts(db) == before


def test_job_reports_newcomer(db, monkeypatch):
    sent = _job(db, monkeypatch, FakeAPI)
    assert len(sent) == 1 and sent[0][0] == 100
    assert "Anatolii Fedorov — Brownsville, день" in sent[0][1]
    assert _job(db, monkeypatch, FakeAPI) == []          # второй час: ничего нового


def test_job_failed_send_is_retried_next_hour(db, monkeypatch):
    h, ctx, sent = _handler(db, monkeypatch, FakeAPI, fail_sends=1)
    asyncio.run(h.db_tabeli_job(ctx))                 # Telegram упал
    assert sent == []
    asyncio.run(h.db_tabeli_job(ctx))                 # следующий час
    assert len(sent) == 1 and "Eraj Saidmirzoevv ≈ Eraj Saidmirzoev" in sent[0][1]
    asyncio.run(h.db_tabeli_job(ctx))
    assert len(sent) == 1


def test_job_alerts_once_after_three_failed_runs(db, monkeypatch):
    h, ctx, sent = _handler(db, monkeypatch, DownAPI)
    for _ in range(2):
        asyncio.run(h.db_tabeli_job(ctx))
    assert sent == []
    asyncio.run(h.db_tabeli_job(ctx))
    assert len(sent) == 1 and "Табел" in sent[0][1] and "3" in sent[0][1]
    asyncio.run(h.db_tabeli_job(ctx))
    assert len(sent) == 1                             # не каждый час
