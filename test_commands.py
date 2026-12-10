"""Дымовые тесты админских команд.

Повод: /db_report падал с «name 'strict' is not defined» — осталась ссылка
на переменную, переименованную при смене правила. test_attrs такое не
ловит: он сверяет обращения к self.X, а это обычная локальная переменная,
и ошибка возникает только при вызове.

Поэтому здесь команды действительно вызываются. Внешние зависимости
подменяются, проверяется не результат, а то, что обработчик доходит
до конца и ничего не роняет.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import handlers as H

ROOT = Path(__file__).parent
ADMIN_ID = 7


class _Cfg:
    ADMIN_USER_IDS = [ADMIN_ID]
    ADMIN_CHAT_ID = 0
    DRIVERS_SHEET = "drivers"
    EMPLOYEES_SHEET = "employees"
    DRIVERS_PASSENGERS_SHEET = "drivers_passengers"


def _bot(sheets=None):
    h = H.BotHandlers.__new__(H.BotHandlers)
    h.config = _Cfg()
    h._role_cache = {}
    h.sheets = sheets or SimpleNamespace()
    sent: list[str] = []

    async def _reply(update, text, **kw):
        sent.append(text)

    async def _log(*a, **k):
        return None

    h._reply = _reply
    h.log_admin = _log
    return h, sent


def _update():
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=ADMIN_ID, username="admin"),
        effective_message=SimpleNamespace(text=""),
    )


def _ctx(*args):
    return SimpleNamespace(args=list(args), bot=SimpleNamespace())


# Команды, которые без аргументов обязаны показать подсказку и выйти,
# не трогая ни Google, ни базу.
NO_ARG_USAGE = ["db_report", "db_merge", "db_site_rename", "whois", "unlink",
                "block", "allow"]


@pytest.mark.parametrize("name", NO_ARG_USAGE)
def test_usage_branch_does_not_crash(name):
    h, sent = _bot()
    asyncio.run(getattr(h, f"{name}_command")(_update(), _ctx()))
    assert sent, f"/{name} без аргументов ничего не ответил"


def test_admin_index_renders():
    h, sent = _bot()
    asyncio.run(h.admin_command(_update(), _ctx()))
    assert sent and "/whois" in sent[0]


def test_non_admin_gets_no_answer():
    """Админская команда для чужого — молчание, а не отказ."""
    h, sent = _bot()
    upd = _update()
    upd.effective_user.id = 999999
    asyncio.run(h.admin_command(upd, _ctx()))
    assert not sent


@pytest.mark.parametrize("хвост,ожидание", [
    ([], "fair"),
    (["строго"], "strict"),
    (["табель"], "timesheet"),
])
def test_report_picks_the_rule_and_runs(monkeypatch, хвост, ожидание):
    """Ровно тот путь, на котором падало: разбор слова и вызов расчёта."""
    from db import svodka

    увидено = {}

    def fake_export(sheets, start, end, *, mode="fair"):
        увидено["mode"] = mode
        return {"enabled": True, "weeks": ["09/28 - 10/04"], "written": {},
                "unmarked": [], "mode": mode}

    monkeypatch.setattr(svodka, "export", fake_export)
    h, sent = _bot()
    asyncio.run(h.db_report_command(
        _update(), _ctx("2026-09-28", "2026-10-04", *хвост)))

    assert увидено.get("mode") == ожидание
    assert any("Сводка" in t for t in sent)


def test_report_names_days_dropped_by_the_one_driver_rule(monkeypatch):
    """Снятые правилом «одна поездка — один водитель, тот же город» дни видны в
    ответе: если снят весь период, водителя нет и в листе сводки."""
    from datetime import date
    from db import svodka

    def fake_export(sheets, start, end, *, mode="fair"):
        return {"enabled": True, "weeks": ["11/30 - 12/06"], "written": {}, "unmarked": [],
                "mode": mode,
                "dropped": [("FARRUKHJON Muminov", date(2026, 12, 2), "JAMSHED OLIMOV",
                             "работал в Brownsville"),
                            ("FARRUKHJON Muminov", date(2026, 12, 3), "JAMSHED OLIMOV",
                             "работал в Brownsville")]}

    monkeypatch.setattr(svodka, "export", fake_export)
    h, sent = _bot()
    asyncio.run(h.db_report_command(_update(), _ctx("2026-11-30", "2026-12-06")))

    report = sent[-1]
    assert "Сняты дни: 2" in report
    assert "FARRUKHJON Muminov 12/02: JAMSHED OLIMOV работал в Brownsville" in report


def test_report_rejects_bad_dates():
    h, sent = _bot()
    asyncio.run(h.db_report_command(_update(), _ctx("вчера", "сегодня")))
    assert any("ГГГГ-ММ-ДД" in t for t in sent)


def test_every_command_handler_exists():
    """Регистрация ссылается на существующий метод."""
    src = (ROOT / "bot.py").read_text(encoding="utf-8")
    for name in re.findall(r"handlers\.([a-z_]+_command)", src):
        assert hasattr(H.BotHandlers, name), f"bot.py зовёт несуществующий {name}"


# ─────────────────────── /block и /allow ───────────────────────

def test_block_names_the_current_driver_and_how_to_unlink(monkeypatch):
    """Запрет не открепляет: админ должен увидеть, что человек ещё в карточке."""
    from db import blocks

    seen = {}

    def fake_add(name, *, reason="", by="admin"):
        seen.update(name=name, reason=reason, by=by)
        return "Ali Shonazarov"

    monkeypatch.setattr(blocks, "add", fake_add)
    h, sent = _bot(SimpleNamespace(
        find_driver_for_passenger=lambda n: (5, "Maliken Niezmamadov")))
    asyncio.run(h.block_command(_update(), _ctx("shonazarov", "ali", "|", "не", "работает")))

    assert seen == {"name": "shonazarov ali", "reason": "не работает", "by": f"admin:{ADMIN_ID}"}
    assert "Ali Shonazarov" in sent[0] and "Maliken Niezmamadov" in sent[0]
    assert "/unlink Ali Shonazarov" in sent[0]


def test_block_unknown_name_says_so(monkeypatch):
    from db import blocks

    monkeypatch.setattr(blocks, "add", lambda *a, **k: None)
    h, sent = _bot(SimpleNamespace(find_driver_for_passenger=lambda n: None))
    asyncio.run(h.block_command(_update(), _ctx("Нет", "Такого")))
    assert "Не нашёл" in sent[0]


def test_block_without_args_lists_current_blocks(monkeypatch):
    from datetime import datetime

    from db import blocks

    monkeypatch.setattr(blocks, "listing", lambda: [
        ("Ali Shonazarov", "призрак", datetime(2026, 11, 27, 22, 0))])
    h, sent = _bot()
    asyncio.run(h.block_command(_update(), _ctx()))
    assert "Ali Shonazarov" in sent[0] and "призрак" in sent[0]


def test_allow_lifts_and_reports(monkeypatch):
    from db import blocks, holds

    monkeypatch.setattr(blocks, "remove", lambda name, by="admin": "Ali Shonazarov")
    monkeypatch.setattr(holds, "release", lambda name, by="admin": 0)
    h, sent = _bot()
    asyncio.run(h.allow_command(_update(), _ctx("Ali", "Shonazarov")))
    assert "Ali Shonazarov" in sent[0] and "можно" in sent[0]


def test_allow_when_nothing_was_blocked(monkeypatch):
    from db import blocks, holds

    monkeypatch.setattr(blocks, "remove", lambda name, by="admin": None)
    monkeypatch.setattr(holds, "release", lambda name, by="admin": 0)
    h, sent = _bot()
    asyncio.run(h.allow_command(_update(), _ctx("Ali", "Shonazarov")))
    assert "не было" in sent[0]


def test_block_is_admin_only(monkeypatch):
    from db import blocks

    called = []
    monkeypatch.setattr(blocks, "add", lambda *a, **k: called.append(a))
    h, sent = _bot()
    upd = _update()
    upd.effective_user.id = 999999
    asyncio.run(h.block_command(upd, _ctx("Ali", "Shonazarov")))
    assert not sent and not called


# ─────────────── /db_import: имена из табеля, которых нет в employees ───────────────

def test_import_report_names_unknown_timesheet_people_with_hint():
    lines = H._unknown_names_lines([
        ("Maria Farfan", ("OPENCOLO",), None),
        ("Viktor Iliin", ("MELTECH", "TULANE"), "Viktor Ilin"),
    ])
    text = "\n".join(lines)
    assert "нет в employees: 2" in text
    assert "Viktor Iliin (MELTECH, TULANE) → похоже на «Viktor Ilin»" in text
    assert "Maria Farfan (OPENCOLO)" in text and "Maria Farfan (OPENCOLO) →" not in text
    assert "/db_merge" in text


def test_import_report_is_silent_when_all_names_known():
    assert H._unknown_names_lines([]) == []


def test_import_report_caps_the_list():
    many = [(f"Person {i:02d}", ("TULANE",), None) for i in range(15)]
    text = "\n".join(H._unknown_names_lines(many))
    assert "Person 09" in text and "Person 10" not in text
    assert "ещё 5" in text


# ─────────────────────── /unlink держит пару до /allow (п.5) ───────────────────────

def test_unlink_remembers_the_driver_until_allow(monkeypatch):
    from db import holds

    seen = {}
    monkeypatch.setattr(holds, "add", lambda tg, name, *, by="admin", driver="": seen.update(
        tg=tg, name=name, by=by, driver=driver))
    h, sent = _bot(SimpleNamespace(
        unlink_passenger_everywhere=lambda name, except_tgid: (555, "Vadzim Papko")))

    async def _notify(*a, **k):
        return True

    h._notify_driver_unlinked = _notify
    asyncio.run(h.unlink_command(_update(), _ctx("Saifullin", "Timur")))
    assert seen == {"tg": 555, "name": "Saifullin Timur", "by": f"admin:{ADMIN_ID}", "driver": "Vadzim Papko"}
    assert "/allow Saifullin Timur" in sent[0]


def test_allow_releases_unlink_holds(monkeypatch):
    from db import blocks, holds

    monkeypatch.setattr(blocks, "remove", lambda name, by="admin": None)
    monkeypatch.setattr(holds, "release", lambda name, by="admin": 2)
    h, sent = _bot()
    asyncio.run(h.allow_command(_update(), _ctx("Saifullin", "Timur")))
    assert "не было" not in sent[0] and "2" in sent[0]
