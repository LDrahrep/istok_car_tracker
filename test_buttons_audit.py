"""Кнопки, которые обрезаются, путаются с ответом или оставляют без выхода.

Аудит 12/30: длинная подпись на телефоне обрезается с конца, поэтому всё,
что отличает кнопки, должно стоять в начале; нажатая кнопка не должна
читаться как «нет»; на каждом шаге должна быть «Отмена».
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import bot as bot_module  # noqa: E402
import handlers as H  # noqa: E402
import persistence  # noqa: E402
from locales import en, es, ru, tg, uz  # noqa: E402

UID = 501


@pytest.fixture
def pending(tmp_path, monkeypatch):
    path = str(tmp_path / "state.json")
    monkeypatch.setattr(persistence, "_state_mgr", None)
    persistence.get_state_manager(path).add_pending(UID, "Day")
    yield path
    monkeypatch.setattr(persistence, "_state_mgr", None)


def _msg(text):
    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=UID))


def test_menu_buttons_are_not_a_no_to_the_weekly_check(pending):
    f = bot_module._WeeklyYesNoFilter(pending)
    pressed = [ru.STRINGS["btn.remove_passenger"], en.STRINGS["btn.remove_passenger"],
               es.STRINGS["btn.remove_passenger"], en.STRINGS["btn.leave_carpool"],
               uz.STRINGS["btn.leave_carpool"], es.STRINGS["btn.leave_carpool"],
               uz.STRINGS["btn.site_other"]]
    for text in pressed:
        assert not f.filter(_msg(text)), f"кнопка «{text}» принята за ответ на проверку"


def test_plain_yes_and_no_still_answer_the_weekly_check(pending):
    f = bot_module._WeeklyYesNoFilter(pending)
    for text in ("Да", "нет", ru.STRINGS["btn.yes"], ru.STRINGS["btn.no"], tg.STRINGS["btn.no"]):
        assert f.filter(_msg(text)), text


def test_stale_buttons_do_not_close_the_weekly_check(pending):
    """Второй фильтр (свободный ответ на проверку) знал 13 кнопок; узб.
    «Boshqa obyekt» вне диалога закрывала проверку ответом «Нет»."""
    f = bot_module._PendingWeeklyFilter(pending)
    for text in (uz.STRINGS["btn.site_other"], ru.STRINGS["btn.leave_carpool"],
                 en.STRINGS["btn.find_driver"], es.STRINGS["btn.remove_passenger"]):
        assert not f.filter(_msg(text)), f"кнопка «{text}» ушла в ответ на проверку"
    for text in ("Пока да", "Всё актуально", ru.STRINGS["btn.yes"], ru.STRINGS["btn.no"]):
        assert f.filter(_msg(text)), text


def test_request_button_starts_with_the_driver_name():
    for loc in (ru, en, es, tg, uz):
        assert loc.STRINGS["btn.hreq_ask"] == "🙋 {name}"


# ─────────────────────────── клавиатуры ───────────────────────────

def _bot():
    h = H.BotHandlers.__new__(H.BotHandlers)
    h.config = SimpleNamespace(ADMIN_USER_IDS=[UID], ADMIN_CHAT_ID=0, STATE_FILE="")
    h._role_cache = {}
    h.sheets = SimpleNamespace(_values=lambda *a: pytest.fail("рассылка без выбора смены"))
    replies = []

    async def _reply(update, text, **kw):
        replies.append((text, kw.get("reply_markup")))

    h._reply = _reply
    return h, replies


def _upd(text):
    return SimpleNamespace(effective_user=SimpleNamespace(id=UID, username="u"),
                           effective_message=SimpleNamespace(text=text))


def _ctx():
    return SimpleNamespace(user_data={}, application=SimpleNamespace(bot_data={}))


def _texts(markup):
    return [str(getattr(b, "text", b)) for row in markup.keyboard for b in row]


def test_admin_shift_asks_again_instead_of_mailing_day_drivers():
    h, replies = _bot()
    assert asyncio.run(h.admin_shift(_upd("отмена"), _ctx())) == H.ST_ADMIN_SHIFT
    assert ru.STRINGS["btn.cancel"] in _texts(replies[-1][1])


def test_admin_shift_keyboard_has_cancel():
    h, replies = _bot()
    assert asyncio.run(h.admin_mode(_upd(ru.STRINGS["btn.admin_mode_shift"]), _ctx())) == H.ST_ADMIN_SHIFT
    assert ru.STRINGS["btn.cancel"] in _texts(replies[-1][1])


@pytest.mark.parametrize("key", ["btn.by_city", "btn.by_state"])
def test_search_question_hides_the_mode_buttons(key):
    h, replies = _bot()
    asyncio.run(h.search_mode(_upd(ru.STRINGS[key]), _ctx()))
    assert _texts(replies[-1][1]) == [ru.STRINGS["btn.cancel"]]


def test_phone_step_has_cancel():
    h, replies = _bot()
    assert asyncio.run(h.become_driver_phone(_upd("12"), _ctx())) == H.ST_DRIVER_PHONE
    shown = _texts(replies[-1][1])
    assert ru.STRINGS["btn.skip"] in shown and ru.STRINGS["btn.cancel"] in shown


def test_leave_button_has_its_own_row_in_every_menu():
    h, _ = _bot()
    for role in (True, False, None):
        kb = h.kb_main(user_id=UID, is_driver=role)
        for row in kb.keyboard:
            texts = [str(getattr(b, "text", b)) for b in row]
            if ru.STRINGS["btn.leave_carpool"] in texts:
                assert len(texts) == 1, f"«Больше не еду» делит строку: {texts}"
