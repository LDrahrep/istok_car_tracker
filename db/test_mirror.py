"""Тесты сверки таблицы и базы."""
from __future__ import annotations

import os
import sys

# Импорт пакетом, а не плоско: mirror.py пользуется относительными
# импортами, и как модуль верхнего уровня он не соберётся.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import mirror  # noqa: E402
from db.mirror import card_change, diff_states  # noqa: E402


def test_identical_states_give_no_difference():
    state = {1: ["Ivan Ivanov", "Petr Petrov"]}
    assert diff_states(state, dict(state)) == {
        "only_sheet": [], "only_db": [], "differs": []}


def test_reversed_name_is_not_a_difference():
    """«Akmal Shah» и «Shah Akmal» — один человек, а не расхождение."""
    assert diff_states({1: ["Akmal Shah"]}, {1: ["Shah Akmal"]})["differs"] == []


def test_case_and_spacing_ignored():
    assert diff_states({1: ["BOBO  RAHMONZODA"]},
                       {1: ["Bobo Rahmonzoda"]})["differs"] == []


def test_missing_in_db_is_reported():
    d = diff_states({1: ["Ivan Ivanov"]}, {})
    assert d["only_sheet"] == [(1, ["Ivan Ivanov"])]


def test_extra_in_db_is_reported():
    """Лишнее в базе опаснее недостающего: значит зеркало что-то выдумало."""
    d = diff_states({}, {1: ["Ivan Ivanov"]})
    assert d["only_db"] == [(1, ["Ivan Ivanov"])]


def test_different_passengers_are_reported():
    d = diff_states({1: ["Ivan Ivanov"]}, {1: ["Petr Petrov"]})
    assert len(d["differs"]) == 1


def test_empty_list_both_sides_is_not_a_difference():
    assert diff_states({1: []}, {1: []})["differs"] == []


def test_empty_strings_do_not_count_as_passengers():
    assert diff_states({1: ["", "  "]}, {1: []})["differs"] == []


def test_empty_day_is_not_a_pile_of_differences():
    """День без снимка — отсутствие данных, а не рассогласование.

    Сверка честно выдавала бы сотни «только в таблице» просто потому,
    что за сегодня в базе ещё ничего нет. Путать это с настоящим
    расхождением нельзя: в одном случае надо разбираться, в другом —
    просто снять снимок.
    """
    d = diff_states({1: ["A A"], 2: ["B B"]}, {})
    assert len(d["only_sheet"]) == 2, "сам diff честен — различия есть"
    # Отличает их вызывающий: признак пустого дня считается в compare,
    # и обработчик показывает подсказку вместо списка.


# ─────────────────── след каждой записи карточки (card_write) ───────────────────
# 12/01/2026 открепление Dodarbek в 16:37:59 и его повторное вписывание в 17:08
# прошли между часовыми чтениями в :37 — журнал карточек не увидел ни того,
# ни другого. Каждая запись карточки должна оставлять строку с составом до/после.

def test_card_change_names_added_and_removed():
    assert card_change(["Farozdzhon Sultonshoev", "Dodarbek Khudopanoev"],
                       ["Farozdzhon Sultonshoev"]) == {
        "before": ["Farozdzhon Sultonshoev", "Dodarbek Khudopanoev"],
        "after": ["Farozdzhon Sultonshoev"],
        "added": [],
        "removed": ["Dodarbek Khudopanoev"],
    }


def test_card_change_ignores_order_case_and_empty_cells():
    assert card_change(["Akmal Shah", "Ivan Ivanov", ""],
                       ["ivanov ivan", "Shah Akmal"]) is None


def test_new_and_deleted_cards_are_changes():
    assert card_change([], ["Ivan Ivanov"])["added"] == ["Ivan Ivanov"]
    assert card_change(["Ivan Ivanov"], [])["removed"] == ["Ivan Ivanov"]


class _Cur:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), params))


class _Conn:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _Cur(self.log)

    def commit(self):
        self.log.append(("commit", None))


def _fake_db(monkeypatch):
    import json

    from db import store
    log = []
    monkeypatch.setattr(store, "enabled", lambda: True)
    monkeypatch.setattr(store, "_connect", lambda: _Conn(log))
    return log, json


def test_log_card_write_records_actor_card_and_change(monkeypatch):
    log, json = _fake_db(monkeypatch)
    assert mirror.log_card_write(2125218134, "Alibek Kurchabekov",
                                 ["Farozdzhon Sultonshoev"],
                                 ["Farozdzhon Sultonshoev", "Dodarbek Khudopanoev"],
                                 actor="bot") is True
    sql, params = log[0]
    assert sql.startswith("INSERT INTO audit_log") and "'card_write'" in sql
    actor, subject, details = params
    assert (actor, subject) == ("bot", "Alibek Kurchabekov")
    d = json.loads(details)
    assert d["telegram_id"] == 2125218134 and d["added"] == ["Dodarbek Khudopanoev"]
    assert log[-1] == ("commit", None)


def test_log_card_write_skips_unchanged_card(monkeypatch):
    log, _ = _fake_db(monkeypatch)
    assert mirror.log_card_write(1, "X", ["Ivan Ivanov"], ["ivanov ivan"]) is False
    assert log == []


def test_log_card_write_never_raises(monkeypatch):
    from db import store

    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(store, "enabled", lambda: True)
    monkeypatch.setattr(store, "_connect", boom)
    assert mirror.log_card_write(1, "X", [], ["Ivan Ivanov"]) is False


# ─────────────────── отказы при добавлении пассажиров (п.16) ───────────────────
# 12/13 после внесения 36 новых Brownsville нельзя было найти, кому из водителей
# написать «теперь можно добавить»: отказы уходили только в админ-чат Telegram.

def _reasons():
    from models import Reason
    return [Reason("passenger_warning.not_found", {"name": "Brenda Neary"}),
            Reason("passenger_warning.not_found_suggest",
                   {"name": "Alijon Kiyobekov", "suggestions": "Alijon Akhmedov",
                    "options": ["Alijon Akhmedov"]})]


def test_log_refusal_records_driver_input_and_reasons(monkeypatch):
    log, json = _fake_db(monkeypatch)
    assert mirror.log_refusal(7245013987, "Bakhtier Kalandarov",
                              ["Brenda Neary", "Alijon Kiyobekov"], _reasons()) is True
    sql, params = log[0]
    assert sql.startswith("INSERT INTO audit_log") and "'passengers_refused'" in sql
    actor, subject, details = params
    assert (actor, subject) == ("bot", "Bakhtier Kalandarov")
    d = json.loads(details)
    assert d["telegram_id"] == 7245013987
    assert d["input"] == ["Brenda Neary", "Alijon Kiyobekov"]
    assert d["reasons"] == [
        {"code": "passenger_warning.not_found", "params": {"name": "Brenda Neary"}},
        {"code": "passenger_warning.not_found_suggest",
         "params": {"name": "Alijon Kiyobekov", "suggestions": "Alijon Akhmedov",
                    "options": ["Alijon Akhmedov"]}}]
    assert log[-1] == ("commit", None)


def test_log_refusal_without_driver_name_keeps_telegram_id(monkeypatch):
    log, _ = _fake_db(monkeypatch)
    assert mirror.log_refusal(42, "", ["Brenda Neary"], _reasons()[:1]) is True
    assert log[0][1][1] == "42"


def test_log_refusal_skips_when_nothing_was_refused(monkeypatch):
    log, _ = _fake_db(monkeypatch)
    assert mirror.log_refusal(42, "X", ["Ivan Ivanov"], []) is False
    assert log == []


def test_log_refusal_never_raises(monkeypatch):
    from db import store

    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(store, "enabled", lambda: True)
    monkeypatch.setattr(store, "_connect", boom)
    assert mirror.log_refusal(42, "X", ["Brenda Neary"], _reasons()[:1]) is False
