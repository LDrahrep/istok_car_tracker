"""Каждая запись карточки водителя оставляет след в журнале.

12/01/2026 открепление Dodarbek Khudopanoev (16:37:59) и его повторное
вписывание водителем (17:08:26) случились между часовыми чтениями журнала
карточек в :37 — по журналу выглядело, будто открепление не сработало.
Запись идёт из единственной точки, через которую проходят все изменения,
поэтому проверяем именно SheetManager, а не обработчики.
"""
from types import SimpleNamespace

import pytest

import sheets as S
from db import mirror

HEAD = ["Name", "telegramID", "Phone", "Shift", "Passenger1", "Passenger2",
        "Passenger3", "Passenger4"]


class _Ws:
    def __init__(self):
        self.calls = []

    def batch_update(self, updates):
        self.calls.append(("batch_update", updates))

    def append_row(self, row, value_input_option=None):
        self.calls.append(("append_row", row))

    def delete_rows(self, i):
        self.calls.append(("delete_rows", i))


@pytest.fixture
def sm(monkeypatch):
    m = S.SheetManager.__new__(S.SheetManager)
    m.config = SimpleNamespace(DRIVERS_PASSENGERS_SHEET="drivers_passengers")
    m._ws_cache, m._op_cache = {}, {}
    rows = [HEAD, ["Alibek Kurchabekov", "2125218134", "", "Day",
                   "Farozdzhon Sultonshoev", "Dodarbek Khudopanoev", "", ""]]
    m._values = lambda name: rows
    m._ws = lambda name: _Ws()
    m._mirror_carpool = lambda *a, **k: None
    m.traced = []
    monkeypatch.setattr(mirror, "log_card_write",
                        lambda tg, name, before, after, actor="bot":
                        m.traced.append((tg, name, list(before), list(after), actor)))
    return m


def _dp(passengers, tg=2125218134, name="Alibek Kurchabekov"):
    return S.DriverPassengers(driver_name=name, driver_tgid=tg, passengers=passengers)


def test_update_logs_before_and_after(sm):
    sm.upsert_driver_passengers(_dp(["Farozdzhon Sultonshoev"]))
    assert sm.traced == [(2125218134, "Alibek Kurchabekov",
                          ["Farozdzhon Sultonshoev", "Dodarbek Khudopanoev"],
                          ["Farozdzhon Sultonshoev"], "bot")]


def test_new_card_logs_empty_before(sm):
    sm.upsert_driver_passengers(_dp(["Ivan Ivanov"], tg=777, name="New Driver"))
    assert sm.traced == [(777, "New Driver", [], ["Ivan Ivanov"], "bot")]


def test_deleted_card_logs_empty_after(sm):
    assert sm.delete_driver_passengers(2125218134) is True
    assert sm.traced == [(2125218134, "Alibek Kurchabekov",
                          ["Farozdzhon Sultonshoev", "Dodarbek Khudopanoev"], [], "bot")]


def test_scripts_sign_their_writes(sm):
    sm.actor = "admin:claude"
    sm.upsert_driver_passengers(_dp(["Farozdzhon Sultonshoev"]))
    assert sm.traced[0][-1] == "admin:claude"


def test_trace_failure_does_not_break_the_write(sm, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(mirror, "log_card_write", boom)
    sm.upsert_driver_passengers(_dp(["Farozdzhon Sultonshoev"]))  # не падает
