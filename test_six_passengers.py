"""Шесть пассажиров в машине (12/11/2026).

Водители возят по пять-шесть человек: у Farogat Mamadsaidov в Suburban пятеро,
у Ibragim Gergiev шестеро. Бот брал четверых, пятый получал «не помещается» и
оставался в базе ничьим. Лимит один на весь бот: лист drivers_passengers
(Passenger5 и Passenger6 стоят после site, J:K), проверка ввода, зеркало в
carpool, снимок, выгрузка и импорт.
"""
from types import SimpleNamespace

import pytest

import handlers
import models
import sheets as S
from db import capture, export, importer, mirror
from locales import en, es, ru, tg, uz

HEAD6 = (["Name", "telegramID", "Phone Number", "Shift"]
         + [f"Passenger{i}" for i in range(1, 5)] + ["site", "Passenger5", "Passenger6"])
SIX = ["Sharaf Zaidullokhonov", "Eronshoeva Zamira", "Farrukh Khushdilov",
       "Dilnoza Yusupova", "Langarova Davlatsulton", "Pass Six"]


def test_limit_is_six_everywhere():
    assert models.MAX_PASSENGERS == 6
    assert models.PASSENGER_KEYS == tuple(f"Passenger{i}" for i in range(1, 7))
    assert handlers.MAX_PASSENGERS == 6
    for mod in (capture, export, importer, mirror):
        assert mod.MAX_PASSENGERS == 6, mod.__name__


def test_card_row_reads_six_passengers():
    row = {"Name": "Farogat Mamadsaidov", "telegramID": "6284828554",
           **{f"Passenger{i}": SIX[i - 1] for i in range(1, 7)}}
    assert models.DriverPassengers.from_row(row).passengers == SIX


class _Ws:
    def __init__(self):
        self.calls = []

    def batch_update(self, updates):
        self.calls.append(("batch_update", updates))

    def append_row(self, row, value_input_option=None):
        self.calls.append(("append_row", row))


def _sm(rows):
    m = S.SheetManager.__new__(S.SheetManager)
    m.config = SimpleNamespace(DRIVERS_PASSENGERS_SHEET="drivers_passengers")
    m._ws_cache, m._op_cache = {}, {}
    m.ws = _Ws()
    m._values = lambda name: rows
    m._ws = lambda name: m.ws
    m._mirror_carpool = lambda *a, **k: None
    m._trace_card = lambda *a, **k: None
    return m


def _dp(passengers):
    return S.DriverPassengers(driver_name="Farogat Mamadsaidov", driver_tgid=6284828554,
                              passengers=passengers)


def test_card_update_writes_fifth_and_sixth_after_site():
    sm = _sm([HEAD6, ["Farogat Mamadsaidov", "6284828554", "", "Day",
                      *SIX[:4], "", "", ""]])
    sm.upsert_driver_passengers(_dp(SIX))
    (kind, updates), = sm.ws.calls
    cells = {u["range"]: u["values"][0][0] for u in updates}
    assert cells["J2"] == "Langarova Davlatsulton"
    assert cells["K2"] == "Pass Six"
    assert "I2" not in cells, "колонку site бот не трогает"


def test_new_card_gets_six_passengers():
    sm = _sm([HEAD6])
    sm.upsert_driver_passengers(_dp(SIX))
    (kind, row), = sm.ws.calls
    assert kind == "append_row"
    assert row[9:11] == ["Langarova Davlatsulton", "Pass Six"]


def test_card_reading_sees_fifth_and_sixth():
    row = ["Farogat Mamadsaidov", "6284828554", "", "Day", *SIX[:4], "tn", *SIX[4:]]
    sm = _sm([HEAD6, row])
    assert sm._card_passengers(HEAD6, row) == SIX
    assert sm.carpool_counts() == {6284828554: 6}
    assert sm.find_driver_for_passenger("Pass Six") == (6284828554, "Farogat Mamadsaidov")


@pytest.mark.parametrize("lang", [ru, en, es, uz, tg], ids=lambda m: m.__name__)
@pytest.mark.parametrize("key", ["help.driver", "passengers.enter",
                                 "passengers.max_reached", "passenger_warning.too_many"])
def test_texts_promise_six_not_four(lang, key):
    text = lang.STRINGS[key]
    assert "6" in text and "4" not in text, text
