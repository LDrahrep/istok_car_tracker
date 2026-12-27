"""Сценарии водителя: еженедельная проверка, подсказки, регистрация.

Каждый тест — случай из поддержки 20–24.10:
• правка списка вместо «Да» → через 2 часа список стирался вместе с новыми
  людьми;
• «Нет» на проверке стирал весь список, хотя водитель имел в виду «поменялся
  один»;
• «Нет» в диалоге «Перестать быть водителем» перехватывался проверкой и тоже
  стирал список;
• ночную смену спрашивали днём — спящий водитель терял список через 2 часа;
• после подсказки диалог закрывался, и подсказанное имя уходило в «не понял»;
• водитель регистрировался под именем своего пассажира.

Google и Telegram подменяются: проверяется логика обработчиков.
"""
from __future__ import annotations

import asyncio
import time
from datetime import date
from types import SimpleNamespace

import pytest

import handlers as H
import persistence
import weekly
from i18n import t
from locales import LOCALES
from models import Driver, DriverPassengers, Employee, Reason

DRIVER_ID = 111


@pytest.fixture
def state(tmp_path, monkeypatch):
    path = str(tmp_path / "state.json")
    monkeypatch.setattr(persistence, "_state_mgr", None)
    mgr = persistence.get_state_manager(path)
    yield path, mgr
    monkeypatch.setattr(persistence, "_state_mgr", None)


class _Sheets(SimpleNamespace):
    """Заглушка таблиц: любая запись, которой тест не ждал, — ошибка."""

    def upsert_driver_passengers(self, dp):
        raise AssertionError(f"неожиданная запись карточки: {dp}")


def _bot(state_path, sheets):
    h = H.BotHandlers.__new__(H.BotHandlers)
    h.config = SimpleNamespace(ADMIN_USER_IDS=[], ADMIN_CHAT_ID=0,
                               STATE_FILE=state_path)
    h._role_cache = {}
    h.sheets = sheets
    replies: list[tuple[str, object]] = []
    admin: list[tuple[str, str]] = []

    async def _reply(update, text, **kw):
        replies.append((text, kw.get("reply_markup")))

    async def _log(context, title, text="", update=None):
        admin.append((title, text))

    h._reply = _reply
    h.log_admin = _log
    return h, replies, admin


def _update(text, uid=DRIVER_ID):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, username="u"),
        effective_message=SimpleNamespace(text=text),
    )


def _ctx():
    sent = []

    async def send_message(chat_id, text, **kw):
        sent.append((chat_id, text))

    return SimpleNamespace(user_data={}, bot=SimpleNamespace(send_message=send_message),
                           application=SimpleNamespace(bot_data={}), sent=sent)


def _keyboard_texts(markup) -> list[str]:
    if markup is None:
        return []
    return [str(getattr(b, "text", b)) for row in markup.keyboard for b in row]


DRIVER = Driver(name="Aldar Rakshaev", tg_id=DRIVER_ID, shift="Day")


# ─────────────────────── подсказки ───────────────────────

def test_suggestion_keeps_the_dialog_open_with_buttons(state):
    path, _ = state
    suggest = Reason("passenger_warning.not_found_suggest", {
        "name": "Abdurahimov Dzhamshed", "suggestions": "Dzhamshed Abdurakhimov",
        "options": ["Dzhamshed Abdurakhimov"]})
    sheets = _Sheets(validate_passengers=lambda tg, names: (
        [], [Reason("validate.nobody_added")], [suggest]))
    h, replies, _ = _bot(path, sheets)

    nxt = asyncio.run(h.add_passengers_input(_update("Abdurahimov Dzhamshed"), _ctx()))

    assert nxt == H.ST_ADD_PASSENGERS, "диалог должен ждать выбора, а не закрываться"
    assert "Dzhamshed Abdurakhimov" in _keyboard_texts(replies[-1][1])


def test_refusals_reach_the_admin_chat(state):
    """О том, что водитель не может добавить человека, мы узнавали из жалоб."""
    path, _ = state
    sheets = _Sheets(validate_passengers=lambda tg, names: (
        [], [Reason("validate.nobody_added")],
        [Reason("passenger_warning.not_found", {"name": "Brenda Neary"})]))
    h, _, admin = _bot(path, sheets)

    asyncio.run(h.add_passengers_input(_update("Brenda Neary"), _ctx()))

    assert any("Brenda Neary" in text for _, text in admin)


def _capture_refusals(monkeypatch):
    from db import mirror
    saved = []
    monkeypatch.setattr(mirror, "log_refusal",
                        lambda tg, name, names, reasons: saved.append(
                            (tg, name, list(names), [r.code for r in reasons])) or True)
    return saved


def test_refusals_are_saved_for_later_lookup(state, monkeypatch):
    """П.16: отказ остаётся в audit_log — когда человека внесут в список,
    одним запросом найдём водителей, которым он был нужен."""
    path, _ = state
    saved = _capture_refusals(monkeypatch)
    sheets = _Sheets(get_driver=lambda tg: DRIVER, validate_passengers=lambda tg, names: (
        [], [Reason("validate.nobody_added")],
        [Reason("passenger_warning.not_found", {"name": "Brenda Neary"})]))
    h, _, _ = _bot(path, sheets)

    asyncio.run(h.add_passengers_input(_update("Brenda Neary"), _ctx()))

    assert saved == [(DRIVER_ID, "Aldar Rakshaev", ["Brenda Neary"],
                      ["passenger_warning.not_found"])]


def test_refusal_is_answered_even_if_the_driver_name_is_unreadable(state, monkeypatch):
    path, _ = state
    saved = _capture_refusals(monkeypatch)

    def broken(tg):
        raise RuntimeError("sheets down")
    sheets = _Sheets(get_driver=broken, validate_passengers=lambda tg, names: (
        [], [Reason("validate.nobody_added")],
        [Reason("passenger_warning.not_found", {"name": "Brenda Neary"})]))
    h, replies, _ = _bot(path, sheets)

    asyncio.run(h.add_passengers_input(_update("Brenda Neary"), _ctx()))

    assert saved and saved[0][1] == "" and replies, "отказ сохранён, водителю ответили"


def test_accepted_passengers_leave_no_refusal_record(state, monkeypatch):
    path, _ = state
    saved = _capture_refusals(monkeypatch)
    writes = []
    h, _, _ = _bot(path, _saving_sheets(writes))

    asyncio.run(h.add_passengers_input(_update("Ivan Ivanov"), _ctx()))

    assert saved == []


# ───────────── правка списка засчитывается как ответ ─────────────

def _saving_sheets(writes):
    return _Sheets(
        validate_passengers=lambda tg, names: ([Employee(name="Badma Matsakov", shift="Day")], [], []),
        get_driver=lambda tg: DRIVER,
        get_driver_passengers=lambda tg: DriverPassengers("Aldar Rakshaev", DRIVER_ID, ["Old One"]),
        upsert_driver_passengers=lambda dp: writes.append(list(dp.passengers)),
        assign_passengers_to_driver=lambda **kw: None,
        unlink_passenger_everywhere=lambda name, except_tgid: None,
    )


def test_saving_passengers_answers_the_weekly_check(state):
    path, mgr = state
    mgr.add_pending(DRIVER_ID, "day")
    writes = []
    h, _, _ = _bot(path, _saving_sheets(writes))

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    assert writes, "список должен сохраниться"
    assert not mgr.is_pending(DRIVER_ID), "правка списка = список актуален"


def test_stale_passenger_is_added_with_a_note_not_a_refusal(state):
    """П.8: пассажир вписан, но давно без отметок — это подсказка, а не отказ."""
    path, _ = state
    writes = []
    stale = Reason("passenger_warning.stale_suggest", {
        "name": "Badma Matsakov", "since": "11/20", "suggestions": "Badma Matsakova"})
    sheets = _saving_sheets(writes)
    sheets.validate_passengers = lambda tg, names: (
        [Employee(name="Badma Matsakov", shift="Day")], [], [stale])
    h, replies, admin = _bot(path, sheets)

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    text = replies[-1][0]
    assert writes, "пассажир должен сохраниться"
    assert t("passenger_warning.stale_suggest", tg_id=DRIVER_ID, **stale.params) in text
    assert t("passengers.skipped", tg_id=DRIVER_ID, names="").strip() not in text
    assert not any(title == "Passengers refused" for title, _ in admin)


def test_card_holds_six_and_reports_the_seventh(state):
    """12/11: в Suburban пятеро и больше. Шесть мест, седьмой — «не помещается»."""
    path, _ = state
    writes = []
    sheets = _saving_sheets(writes)
    sheets.get_driver_passengers = lambda tg: DriverPassengers(
        "Aldar Rakshaev", DRIVER_ID, ["P1", "P2", "P3", "P4", "P5"])
    sheets.validate_passengers = lambda tg, names: (
        [Employee(name="P6", shift="Day"), Employee(name="P7", shift="Day")], [], [])
    h, replies, _ = _bot(path, sheets)

    asyncio.run(h.add_passengers_input(_update("P6\nP7"), _ctx()))

    assert writes == [["P1", "P2", "P3", "P4", "P5", "P6"]]
    assert t("passengers.max_reached", tg_id=DRIVER_ID, name="P7") in replies[-1][0]

def test_removing_a_passenger_answers_the_weekly_check(state):
    path, mgr = state
    mgr.add_pending(DRIVER_ID, "day")
    writes = []
    sheets = _Sheets(
        get_driver_passengers=lambda tg: DriverPassengers("Aldar Rakshaev", DRIVER_ID,
                                                          ["Old One", "Badma Matsakov"]),
        upsert_driver_passengers=lambda dp: writes.append(list(dp.passengers)),
        clear_rides_with=lambda names: None,
    )
    h, _, _ = _bot(path, sheets)

    asyncio.run(h.remove_passenger_input(_update("Old One"), _ctx()))

    assert writes == [["Badma Matsakov"]]
    assert not mgr.is_pending(DRIVER_ID)


# ───────────────────── ответ на проверку ─────────────────────

def test_no_on_weekly_check_keeps_the_list(state):
    """«Нет» — «что-то поменялось», а не «сотри всех»."""
    path, mgr = state
    mgr.add_pending(DRIVER_ID, "day")
    sheets = _Sheets(get_driver_passengers=lambda tg: DriverPassengers(
        "Aldar Rakshaev", DRIVER_ID, ["A A", "B B"]))
    h, replies, _ = _bot(path, sheets)

    asyncio.run(h.weekly_answer(_update("Нет"), _ctx()))

    assert not mgr.is_pending(DRIVER_ID)
    assert replies[-1][0] == t("weekly.no_answer", tg_id=DRIVER_ID,
                               add_button=H.button("btn.add_passengers", DRIVER_ID),
                               remove_button=H.button("btn.remove_passenger", DRIVER_ID))


def test_weekly_check_does_not_hijack_the_stop_driving_question(state):
    """«Нет» на «Точно перестать быть водителем?» стирал список пассажиров."""
    path, mgr = state
    mgr.add_pending(DRIVER_ID, "day")
    sheets = _Sheets(get_driver=lambda tg: DRIVER)
    h, _, _ = _bot(path, sheets)
    ctx = _ctx()

    asyncio.run(h.stop_being_driver_start(_update("🛑"), ctx))
    taken = asyncio.run(h.weekly_answer_priority(_update("Нет"), ctx))

    assert taken is False, "ответ принадлежит диалогу, а не проверке"
    assert mgr.is_pending(DRIVER_ID)


def test_weekly_answer_is_taken_when_no_other_question_is_open(state):
    path, mgr = state
    mgr.add_pending(DRIVER_ID, "day")
    h, _, _ = _bot(path, _Sheets())

    taken = asyncio.run(h.weekly_answer_priority(_update("Да"), _ctx()))

    assert taken is True
    assert not mgr.is_pending(DRIVER_ID)


# ─────────────────── молчание: напомнить и ждать «Да» ───────────────────

class _ExpireSheets(SimpleNamespace):
    def __init__(self, passengers):
        super().__init__(writes=[], cleared=[])
        self._passengers = passengers

    def get_driver_passengers(self, tg):
        return DriverPassengers("Aldar Rakshaev", tg, list(self._passengers))

    def upsert_driver_passengers(self, dp):
        self.writes.append(list(dp.passengers))

    def clear_rides_with(self, names):
        self.cleared.append(set(names))


def _age(mgr, hours):
    entry = mgr.state.pending_confirmations[str(DRIVER_ID)]
    entry["sent_at"] = time.time() - hours * 3600


def test_two_hours_of_silence_brings_a_reminder_not_a_wipe(state):
    path, mgr = state
    mgr.add_pending(DRIVER_ID, "night")
    _age(mgr, 3)
    sheets = _ExpireSheets(["A A", "B B"])
    h, _, _ = _bot(path, sheets)
    ctx = _ctx()

    asyncio.run(h.weekly_reminder_job(ctx))

    assert sheets.writes == [], "через 2 часа список не трогаем"
    assert mgr.is_pending(DRIVER_ID)
    assert [chat for chat, _ in ctx.sent] == [DRIVER_ID], "напоминание водителю"

    asyncio.run(h.weekly_reminder_job(ctx))
    assert len(ctx.sent) == 1, "напоминание одно, а не каждые 15 минут"


def test_silence_never_clears_the_list_the_bot_waits_for_yes(state):
    """24.11 Habibullo Mahmudjoni дважды терял пассажиров: не ответил за сутки,
    список очищался, а «✅ Да», нажатое через полтора дня, бот уже не понимал.
    Решение пользователя: бот дожидается ответа и сам список не чистит."""
    path, mgr = state
    mgr.add_pending(DRIVER_ID, "night")
    _age(mgr, 6 * 24)
    sheets = _ExpireSheets(["A A", "B B"])
    sheets.get_driver = lambda tg: DRIVER
    h, replies, _ = _bot(path, sheets)
    ctx = _ctx()

    asyncio.run(h.weekly_reminder_job(ctx))

    assert sheets.writes == [] and sheets.cleared == [], "список на месте"
    assert mgr.is_pending(DRIVER_ID), "проверка ждёт ответа"

    asyncio.run(h.weekly_answer(_update("✅ Да"), ctx))

    assert not mgr.is_pending(DRIVER_ID)
    assert replies[-1][0] == t("weekly.yes_answer", tg_id=DRIVER_ID)
    assert sheets.writes == [], "«Да» оставляет список как есть"


# ─────────────────────── регистрация водителя ───────────────────────

def test_registration_asks_to_confirm_the_name_and_warns_about_a_passenger(state):
    """Mustafo записался под именем своего пассажира Akbar — бот должен был
    переспросить и сказать, что Akbar сейчас чей-то пассажир."""
    path, _ = state
    sheets = _Sheets(
        get_employee_by_name=lambda n: Employee(name="Akbar Azizmamadov", shift="Night"),
        is_name_taken_by_other_driver=lambda name, tg: False,
        find_driver_for_passenger=lambda name: (999, "Mustafo Aidarmamadov"),
    )
    h, replies, _ = _bot(path, sheets)
    ctx = _ctx()

    nxt = asyncio.run(h.become_driver_name(_update("Akbar Azizmamadov"), ctx))

    assert nxt == H.ST_DRIVER_NAME_CONFIRM
    assert "Mustafo Aidarmamadov" in replies[-1][0]
    assert "driver_name" not in ctx.user_data, "имя не принято до подтверждения"


def test_registration_yes_moves_on_to_the_car(state):
    path, _ = state
    sheets = _Sheets(
        get_employee_by_name=lambda n: Employee(name="Mustafo Aidarmamadov", shift="Night"),
        is_name_taken_by_other_driver=lambda name, tg: False,
        find_driver_for_passenger=lambda name: None,
    )
    h, _, _ = _bot(path, sheets)
    ctx = _ctx()
    asyncio.run(h.become_driver_name(_update("Mustafo Aidarmamadov"), ctx))

    nxt = asyncio.run(h.become_driver_name_confirm(_update("Да"), ctx))

    assert nxt == H.ST_DRIVER_CAR
    assert ctx.user_data["driver_name"] == "Mustafo Aidarmamadov"


def test_registration_no_asks_for_the_name_again(state):
    path, _ = state
    sheets = _Sheets(
        get_employee_by_name=lambda n: Employee(name="Akbar Azizmamadov", shift="Night"),
        is_name_taken_by_other_driver=lambda name, tg: False,
        find_driver_for_passenger=lambda name: None,
    )
    h, _, _ = _bot(path, sheets)
    ctx = _ctx()
    asyncio.run(h.become_driver_name(_update("Akbar Azizmamadov"), ctx))

    nxt = asyncio.run(h.become_driver_name_confirm(_update("Нет"), ctx))

    assert nxt == H.ST_DRIVER_NAME
    assert "driver_name" not in ctx.user_data


def test_registration_suggestions_keep_the_dialog_open(state):
    path, _ = state
    sheets = _Sheets(
        get_employee_by_name=lambda n: None,
        get_all_employees=lambda: [Employee(name="Mustafo Aidarmamadov", shift="Night")],
    )
    h, replies, _ = _bot(path, sheets)

    nxt = asyncio.run(h.become_driver_name(_update("Mustafo Aidarmamadof"), _ctx()))

    assert nxt == H.ST_DRIVER_NAME
    assert "Mustafo Aidarmamadov" in _keyboard_texts(replies[-1][1])


def test_self_warning_does_not_push_towards_stop_being_a_driver():
    """«Перестать быть водителем» удаляет карточку — советовать её за то, что
    водитель вписал себя, опасно."""
    for lang in ("ru", "en"):
        text = t("passenger_warning.self", lang=lang)
        assert "🛑" not in text


def test_registration_unknown_name_waits_for_another_try(state):
    """Текст говорит «напиши так же» — значит, бот должен ждать новый ввод,
    а не закрывать диалог."""
    path, _ = state
    sheets = _Sheets(get_employee_by_name=lambda n: None, get_all_employees=lambda: [])
    h, _, _ = _bot(path, sheets)

    nxt = asyncio.run(h.become_driver_name(_update("Совсем Неизвестный"), _ctx()))

    assert nxt == H.ST_DRIVER_NAME


# ───────────── водитель узнаёт о каждом откреплении ─────────────
#
# Решение пользователя 24.10: если пассажира открепили не руками водителя,
# водитель получает сообщение — и видит, кто у него остался, чтобы сразу
# понять, хватает ли пассажиров на доплату. Ручные правки в таблице — без
# уведомлений (бот их не видит, и пользователь решил их не ловить).

ADMIN_ID = 900
OTHER_DRIVER = 222


def _unlink_sheets(remaining):
    return _Sheets(
        unlink_passenger_everywhere=lambda name, except_tgid: (OTHER_DRIVER, "Boris Mandzhiev"),
        get_driver_passengers=lambda tg: (
            DriverPassengers("Boris Mandzhiev", OTHER_DRIVER, list(remaining))
            if tg == OTHER_DRIVER else None),
    )


def _admin_ctx(*args):
    ctx = _ctx()
    ctx.args = list(args)
    return ctx


def test_admin_unlink_notifies_the_driver(state):
    path, _ = state
    h, replies, _ = _bot(path, _unlink_sheets(["Aa Aa"]))
    h.config.ADMIN_USER_IDS = [ADMIN_ID]
    ctx = _admin_ctx("Bator", "Tcyrenzhapov")

    asyncio.run(h.unlink_command(_update("/unlink Bator Tcyrenzhapov", uid=ADMIN_ID), ctx))

    (chat, text), = ctx.sent
    assert chat == OTHER_DRIVER
    assert "Bator Tcyrenzhapov" in text
    assert "Aa Aa" in text, "водитель видит, кто у него остался"
    assert "отправлено" in replies[-1][0], "администратор знает, что водитель в курсе"


def test_admin_learns_when_the_driver_was_not_reached(state):
    """Водитель мог заблокировать бота — тогда предупредить его надо самим."""
    path, _ = state
    h, replies, _ = _bot(path, _unlink_sheets(["Aa Aa"]))
    h.config.ADMIN_USER_IDS = [ADMIN_ID]
    ctx = _admin_ctx("Bator", "Tcyrenzhapov")

    async def blocked(chat_id, text, **kw):
        raise RuntimeError("Forbidden: bot was blocked by the user")

    ctx.bot.send_message = blocked
    asyncio.run(h.unlink_command(_update("/unlink Bator Tcyrenzhapov", uid=ADMIN_ID), ctx))

    assert "не удалось" in replies[-1][0]


def test_driver_notice_says_when_nobody_is_left(state):
    path, _ = state
    h, _, _ = _bot(path, _unlink_sheets([]))
    h.config.ADMIN_USER_IDS = [ADMIN_ID]
    ctx = _admin_ctx("Bator", "Tcyrenzhapov")

    asyncio.run(h.unlink_command(_update("/unlink Bator Tcyrenzhapov", uid=ADMIN_ID), ctx))

    (_, text), = ctx.sent
    assert t("unlink.nobody_left", tg_id=OTHER_DRIVER,
             button=H.button("btn.add_passengers", OTHER_DRIVER)) in text


def test_passenger_leaving_shows_the_driver_who_is_left(state):
    path, _ = state
    h, _, _ = _bot(path, _unlink_sheets(["Aa Aa", "Bb Bb"]))
    ctx = _ctx()
    ctx.user_data.update(leave_name="Bator Tcyrenzhapov", leave_driver_tgid=OTHER_DRIVER,
                         leave_driver_name="Boris Mandzhiev")

    asyncio.run(h.leave_carpool_confirm(_update("Да", uid=333), ctx))

    (chat, text), = ctx.sent
    assert chat == OTHER_DRIVER
    assert "Bator Tcyrenzhapov" in text
    assert "Aa Aa" in text and "Bb Bb" in text


def test_passenger_leaving_hears_the_truth_when_nothing_was_removed(state):
    """08.11 Kamol Azizov получил «Готово», а в карточке остался. Если
    вычеркнуть не вышло, пассажир должен это узнать, а водитель — не получать
    уведомление об откреплении, которого не было."""
    path, _ = state
    sheets = _unlink_sheets(["Aa Aa"])
    sheets.unlink_passenger_everywhere = lambda name, except_tgid: None
    h, replies, _ = _bot(path, sheets)
    ctx = _ctx()
    ctx.user_data.update(leave_name="Bator Tcyrenzhapov", leave_driver_tgid=OTHER_DRIVER,
                         leave_driver_name="Boris Mandzhiev")

    asyncio.run(h.leave_carpool_confirm(_update("Да", uid=333), ctx))

    assert ctx.sent == []
    assert replies[-1][0] == t("leave.error", tg_id=333)


def test_passenger_who_became_a_driver_shows_the_old_driver_who_is_left(state):
    path, _ = state
    writes = []
    sheets = _saving_sheets(writes)
    sheets.unlink_passenger_everywhere = lambda name, except_tgid: (OTHER_DRIVER, "Boris Mandzhiev")
    own = sheets.get_driver_passengers
    sheets.get_driver_passengers = lambda tg: (
        DriverPassengers("Boris Mandzhiev", OTHER_DRIVER, ["Cc Cc"])
        if tg == OTHER_DRIVER else own(tg))
    h, _, _ = _bot(path, sheets)
    ctx = _ctx()

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), ctx))

    (chat, text), = ctx.sent
    assert chat == OTHER_DRIVER
    assert "Aldar Rakshaev" in text and "Cc Cc" in text


# ─────────── «с даты засчитываются водительские дни» (12/03) ───────────
# Водители вписывали пассажиров с опозданием и узнавали о потерянных днях
# из сводки. Теперь в момент, когда набран порог объекта, бот называет дату
# и просит написать администратору, если людей возили и раньше.

NOTICE_DAY = date(2026, 12, 3)


def _threshold(h, value):
    async def fake(tg_id, name):
        return value, NOTICE_DAY
    h._driver_threshold = fake


def _notices(replies):
    return [text for text, _ in replies if "засчитываются" in text]


def test_reaching_the_threshold_tells_the_driver_the_date(state):
    path, _ = state
    h, replies, _ = _bot(path, _saving_sheets([]))
    _threshold(h, 2)

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    expected = t("passengers.threshold_reached", tg_id=DRIVER_ID, count=2, date="12/03",
          button=t("btn.add_passengers", tg_id=DRIVER_ID))
    assert replies[-1][0] == expected
    assert "@ldrahrep" in expected and "12/03" in expected
    assert t("passengers.saved", tg_id=DRIVER_ID) in replies[-2][0]


def test_threshold_notice_says_more_passengers_can_be_added(state):
    """«В машине 2 — засчитываются» водитель принял за потолок и спросил,
    почему нельзя третьего (Saidmirzoev Eraj 12/13). Сообщение должно
    сказать, что добавить можно ещё и как."""
    path, _ = state
    h, replies, _ = _bot(path, _saving_sheets([]))
    _threshold(h, 2)

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    notice = _notices(replies)[0]
    assert t("btn.add_passengers", tg_id=DRIVER_ID) in notice
    assert "6" in notice


@pytest.mark.parametrize("lang", sorted(LOCALES))
def test_threshold_notice_reads_right_in_every_language(lang):
    button = t("btn.add_passengers", lang=lang)
    for count in (2, 3, 5, 6):
        text = t("passengers.threshold_reached", lang=lang, count=count,
                 date="12/03", button=button)
        assert button in text and "12/03" in text and str(count) in text
        assert "{" not in text and "@ldrahrep" in text
    five = t("passengers.threshold_reached", lang="ru", count=5, date="12/03", button="b")
    assert "5 пассажира" not in five, "число не склоняем: «Пассажиров в машине: 5»"


def test_no_notice_when_the_threshold_was_already_reached(state):
    path, _ = state
    sheets = _saving_sheets([])
    sheets.get_driver_passengers = lambda tg: DriverPassengers(
        "Aldar Rakshaev", DRIVER_ID, ["Old One", "Old Two"])
    h, replies, _ = _bot(path, sheets)
    _threshold(h, 2)

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    assert not _notices(replies)


def test_no_notice_below_the_threshold(state):
    path, _ = state
    h, replies, _ = _bot(path, _saving_sheets([]))
    _threshold(h, 3)

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    assert not _notices(replies)


def test_no_notice_without_a_threshold(state):
    path, _ = state
    h, replies, _ = _bot(path, _saving_sheets([]))
    _threshold(h, None)

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    assert not _notices(replies)
    assert any(t("passengers.saved", tg_id=DRIVER_ID) in text for text, _ in replies)


def test_threshold_failure_does_not_break_saving(state, monkeypatch):
    from db import read as db_read

    def boom(*a, **kw):
        raise RuntimeError("база не ответила")

    monkeypatch.setattr(db_read, "driver_threshold", boom)
    path, _ = state
    h, replies, _ = _bot(path, _saving_sheets([]))

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    assert any(t("passengers.saved", tg_id=DRIVER_ID) in text for text, _ in replies)
    assert not _notices(replies)


def test_notice_also_comes_with_a_name_suggestion(state):
    path, _ = state
    suggest = Reason("passenger_warning.not_found_suggest", {
        "name": "Abdurahimov Dzhamshed", "suggestions": "Dzhamshed Abdurakhimov",
        "options": ["Dzhamshed Abdurakhimov"]})
    sheets = _saving_sheets([])
    sheets.validate_passengers = lambda tg, names: (
        [Employee(name="Badma Matsakov", shift="Day")], [], [suggest])
    h, replies, _ = _bot(path, sheets)
    _threshold(h, 2)

    nxt = asyncio.run(h.add_passengers_input(
        _update("Badma Matsakov\nAbdurahimov Dzhamshed"), _ctx()))

    assert nxt == H.ST_ADD_PASSENGERS, "подсказка имени держит диалог открытым"
    assert _notices(replies) == [
        t("passengers.threshold_reached", tg_id=DRIVER_ID, count=2, date="12/03",
          button=t("btn.add_passengers", tg_id=DRIVER_ID))]


def test_saved_reply_does_not_wait_for_the_database(state):
    """Запрос порога идёт уже после «Пассажиры сохранены»: зависшая база не
    должна держать ни водителя, ни весь бот (обновления идут по одному)."""
    path, _ = state
    h, replies, _ = _bot(path, _saving_sheets([]))
    seen_before_lookup = []

    async def lookup(tg_id, name):
        seen_before_lookup.extend(text for text, _ in replies)
        return 2, NOTICE_DAY

    h._driver_threshold = lookup

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    assert any(t("passengers.saved", tg_id=DRIVER_ID) in text for text in seen_before_lookup)


def test_failed_notice_still_closes_the_dialog(state):
    """Не ушло второе сообщение — диалог всё равно закрыт, иначе следующий
    текст водителя бот примет за имена пассажиров."""
    path, _ = state
    h, replies, admin = _bot(path, _saving_sheets([]))
    _threshold(h, 2)
    sent = h._reply

    async def flaky(update, text, **kw):
        if "засчитываются" in text:
            raise RuntimeError("Telegram 429")
        await sent(update, text, **kw)

    h._reply = flaky

    nxt = asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    assert nxt == H.ConversationHandler.END
    assert not any("водителю сообщено" in text for _, text in admin)


def test_admin_hears_when_the_notice_went_out(state):
    path, _ = state
    h, _, admin = _bot(path, _saving_sheets([]))
    _threshold(h, 2)

    asyncio.run(h.add_passengers_input(_update("Badma Matsakov"), _ctx()))

    assert any("Порог 2 набран — водителю сообщено" in text for _, text in admin)


# ───────────────────────── выбор языка кнопкой ─────────────────────────

ALL_LANGS = ("ru", "en", "es", "tg", "uz")


def _lang_update(data, uid=DRIVER_ID):
    calls = []

    async def answer():
        calls.append("answer")

    async def edit_message_reply_markup(reply_markup=None):
        calls.append(("edit_markup", reply_markup))

    query = SimpleNamespace(data=data, answer=answer,
                            edit_message_reply_markup=edit_message_reply_markup)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, username="u"),
        effective_message=SimpleNamespace(text=None),
        callback_query=query,
    )
    return update, calls


def _labels(markup):
    return [b.text for row in markup.keyboard for b in row]


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_language_button_offers_every_language(state):
    h, replies, _ = _bot(state[0], _Sheets())

    asyncio.run(h.language_menu(_update("🌐 Язык"), _ctx()))

    assert _callbacks(replies[-1][1]) == [f"lang:{c}" for c in ALL_LANGS]


def test_language_buttons_fit_a_phone_screen(state):
    """«Русский» и «Oʻzbekcha» в одном ряду ещё читаются, пять в ряд — уже нет."""
    h, _, _ = _bot(state[0], _Sheets())
    assert max(len(row) for row in h.kb_languages().inline_keyboard) <= 2


def test_choosing_spanish_saves_it_and_redraws_the_menu(state):
    path, mgr = state
    h, replies, _ = _bot(path, _Sheets())
    update, calls = _lang_update("lang:es")

    asyncio.run(h.language_chosen(update, _ctx()))

    assert mgr.get_language(DRIVER_ID) == "es"
    assert "answer" in calls, "без answer() кнопка в Telegram крутится вечно"
    assert ("edit_markup", None) in calls, "старые кнопки выбора убираем"
    text, kb = replies[-1]
    assert text == t("lang.switched", lang="es")
    assert t("btn.add_passengers", lang="es") in _labels(kb)
    assert t("btn.add_passengers", lang="ru") not in _labels(kb)


def test_language_is_saved_even_if_old_buttons_cannot_be_removed(state):
    """Сообщение старое — Telegram откажет в правке. Выбор от этого не зависит."""
    path, mgr = state
    h, replies, _ = _bot(path, _Sheets())
    update, _ = _lang_update("lang:en")

    async def refuse(reply_markup=None):
        raise H.TelegramError("Message can't be edited")

    update.callback_query.edit_message_reply_markup = refuse

    asyncio.run(h.language_chosen(update, _ctx()))

    assert mgr.get_language(DRIVER_ID) == "en"
    assert replies[-1][0] == t("lang.switched", lang="en")


def _start_bot(path):
    h, replies, _ = _bot(path, _Sheets())
    h.remember_role_and_check = lambda uid: True
    return h, replies


def test_first_start_asks_for_a_language(state):
    h, replies = _start_bot(state[0])

    asyncio.run(h.start(_update("/start"), _ctx()))

    assert replies[-1][0] == t("lang.choose", lang="ru")
    assert _callbacks(replies[-1][1]) == [f"lang:{c}" for c in ALL_LANGS]


def test_start_does_not_ask_again_once_chosen(state):
    path, mgr = state
    mgr.set_language(DRIVER_ID, "es")
    h, replies = _start_bot(path)

    asyncio.run(h.start(_update("/start"), _ctx()))

    assert len(replies) == 1
    assert t("btn.help", lang="es") in replies[0][0]


@pytest.mark.parametrize("text,mode", [
    ("ciudad", "city"), ("por estado", "state"),
    ("шаҳр", "city"), ("шахр", "city"), ("shahar", "city"), ("shtat", "state"),
])
def test_driver_search_understands_typed_words(state, text, mode):
    h, _, _ = _bot(state[0], _Sheets())
    ctx = _ctx()

    asyncio.run(h.search_mode(_update(text), ctx))

    assert ctx.user_data["search_mode"] == mode


def test_name_confirmation_shows_the_shift_in_the_readers_language(state):
    path, mgr = state
    mgr.set_language(DRIVER_ID, "es")
    employee = Employee(name="Juan Perez", shift="Night", rides_with="", tg_id=None)
    sheets = _Sheets(
        get_employee_by_name=lambda name: employee,
        is_name_taken_by_other_driver=lambda name, tg_id: False,
        find_driver_for_passenger=lambda name: None,
    )
    h, replies, _ = _bot(path, sheets)

    asyncio.run(h.become_driver_name(_update("Juan Perez"), _ctx()))

    assert t("shift.night", lang="es") in replies[-1][0]
    assert "Night" not in replies[-1][0]


# ─────────────── «Я больше не еду с водителем»: имя водителя и имя из Telegram ───────────────
# 24.11 Shohrukh Alikhonzoda на «напиши своё имя» ввёл имя своего водителя и
# получил «откреплять нечего»: диалог закрылся без объяснения. Подписан в
# Telegram он ровно как в табеле — бот мог узнать его сам.

PASSENGER_ID = 444
HIS_DRIVER = Driver(name="Makhmudzhon Mirzoev", tg_id=OTHER_DRIVER, shift="Day")


def _leave_sheets(employees, carpools, drivers):
    """employees: имя→Employee; carpools: имя пассажира→(tg, водитель); drivers: имя→Driver."""
    return _Sheets(
        get_employee_by_name=lambda name: employees.get(name),
        find_driver_for_passenger=lambda name: carpools.get(name),
        get_driver_by_name=lambda name: drivers.get(name),
    )


def _named_update(text, full_name, uid=PASSENGER_ID):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, username="u", full_name=full_name),
        effective_message=SimpleNamespace(text=text),
    )


def test_leave_typed_driver_name_explains_and_waits_for_own_name(state):
    path, _ = state
    sheets = _leave_sheets({"Makhmudzhon Mirzoev": Employee(name="Makhmudzhon Mirzoev")}, {},
                           {"Makhmudzhon Mirzoev": HIS_DRIVER})
    h, replies, _ = _bot(path, sheets)

    nxt = asyncio.run(h.leave_carpool_name(_update("Makhmudzhon Mirzoev", uid=PASSENGER_ID), _ctx()))

    assert nxt == H.ST_LEAVE_NAME, "диалог ждёт его собственное имя, а не закрывается"
    assert replies[-1][0] == t("leave.typed_driver", tg_id=PASSENGER_ID, name="Makhmudzhon Mirzoev")


def test_leave_driver_typing_own_name_still_hears_nothing_to_unlink(state):
    """Водитель, который сам нажал кнопку и ввёл своё имя, — это не ошибка ввода."""
    path, _ = state
    me = Driver(name="Makhmudzhon Mirzoev", tg_id=PASSENGER_ID, shift="Day")
    sheets = _leave_sheets({"Makhmudzhon Mirzoev": Employee(name="Makhmudzhon Mirzoev")}, {},
                           {"Makhmudzhon Mirzoev": me})
    h, replies, _ = _bot(path, sheets)

    nxt = asyncio.run(h.leave_carpool_name(_update("Makhmudzhon Mirzoev", uid=PASSENGER_ID), _ctx()))

    assert nxt == H.ConversationHandler.END
    assert replies[-1][0] == t("leave.not_in_carpool", tg_id=PASSENGER_ID)


def test_leave_unknown_name_lets_type_again(state):
    path, _ = state
    h, replies, _ = _bot(path, _leave_sheets({}, {}, {}))

    nxt = asyncio.run(h.leave_carpool_name(_update("Shohruh Alikhonzod", uid=PASSENGER_ID), _ctx()))

    assert nxt == H.ST_LEAVE_NAME, "опечатку можно исправить, не начиная заново"
    assert replies[-1][0] == t("leave.not_employee", tg_id=PASSENGER_ID)


def test_leave_start_recognizes_passenger_by_telegram_name(state):
    path, _ = state
    sheets = _leave_sheets({"Shohrukh Alikhonzoda": Employee(name="Shohrukh Alikhonzoda")},
                           {"Shohrukh Alikhonzoda": (OTHER_DRIVER, "Makhmudzhon Mirzoev")}, {})
    h, replies, _ = _bot(path, sheets)
    ctx = _ctx()

    nxt = asyncio.run(h.leave_carpool_start(_named_update("🚶", "Shohrukh Alikhonzoda"), ctx))

    assert nxt == H.ST_LEAVE_CONFIRM
    assert replies[-1][0] == t("leave.confirm_guess", tg_id=PASSENGER_ID, name="Shohrukh Alikhonzoda",
                               driver="Makhmudzhon Mirzoev", no=H.button("btn.no", PASSENGER_ID))
    assert ctx.user_data["leave_name"] == "Shohrukh Alikhonzoda"
    assert ctx.user_data["leave_driver_tgid"] == OTHER_DRIVER


def test_leave_wrong_guess_no_asks_for_name_instead_of_cancelling(state):
    path, _ = state
    h, replies, _ = _bot(path, _leave_sheets({}, {}, {}))
    ctx = _ctx()
    ctx.user_data.update(leave_name="Shohrukh Alikhonzoda", leave_driver_tgid=OTHER_DRIVER,
                         leave_driver_name="Makhmudzhon Mirzoev", leave_guess=True)

    nxt = asyncio.run(h.leave_carpool_confirm(_update("Нет", uid=PASSENGER_ID), ctx))

    assert nxt == H.ST_LEAVE_NAME
    assert replies[-1][0] == t("leave.ask_name", tg_id=PASSENGER_ID)
    assert "leave_name" not in ctx.user_data and "leave_guess" not in ctx.user_data


def test_leave_start_without_telegram_match_asks_name(state):
    path, _ = state
    h, replies, _ = _bot(path, _leave_sheets({}, {}, {}))

    nxt = asyncio.run(h.leave_carpool_start(_named_update("🚶", "Shohrukh"), _ctx()))

    assert nxt == H.ST_LEAVE_NAME
    assert replies[-1][0] == t("leave.ask_name", tg_id=PASSENGER_ID)


# ───────────── отказ по смене: не брать однофамильца (п.17) ─────────────
# 12/16 Abdusalomi Jumazoda получил отказ «другая смена» на своих настоящих
# пассажиров и через минуту вписал ночных однофамильцев (Khalim Ibragimov,
# Manuchekhr Nuraliev) — дни ушли бы чужим людям.
SAME_SURNAME = {"ru": "однофамил", "en": "same surname", "es": "mismo apellido",
                "uz": "familiyadosh", "tg": "ҳамфамилия"}


@pytest.mark.parametrize("lang", sorted(LOCALES))
def test_wrong_shift_refusal_warns_against_a_namesake(lang):
    text = t("passenger_warning.wrong_shift", lang=lang, name="Emomali Nuraliev",
             driver_shift="Night", passenger_shift="Day")
    assert SAME_SURNAME[lang] in text.lower(), text
    assert "@ldrahrep" in text and "Emomali Nuraliev" in text and "{" not in text
