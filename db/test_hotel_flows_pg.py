"""Сценарии отелей в боте целиком: настоящий Postgres, поддельные таблицы и
Telegram. Проверяется то, что увидит человек, и то, что останется в базе."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

import handlers as H
import hotel_handlers as HH
import persistence
from db import hotels as HD
from i18n import t
from models import Driver, DriverPassengers, Employee, Reason

psycopg = pytest.importorskip("psycopg")

DAY = date(2026, 12, 29)
DRIVER_TG, DRIVER2_TG, PASS_TG, STRANGER_TG = 5001, 5002, 7001, 7002

PEOPLE = [  # имя, смена, telegram_id
    ("Maksim Zosimov", "day", DRIVER_TG),      # 1 — водитель, Candlewood
    ("Andrii Pylka", "day", None),             # 2 — его сосед по комнате
    ("Sadonsho Davlatshoev", "day", None),     # 3 — Candlewood
    ("Firuz Rasulov", "night", None),          # 4 — Candlewood, ночь
    ("Umar Mukharamov", "day", DRIVER2_TG),    # 5 — водитель, Candlewood
    ("Afsona Bovarova", "day", None),          # 6 — Best Western (тот же район)
    ("Biloljon Yusupov", "day", None),         # 7 — Candlewood
]


# ─────────────────────────── окружение ───────────────────────────

@pytest.fixture
def db(pg, monkeypatch):
    with psycopg.connect(pg, autocommit=True) as c:
        c.execute("TRUNCATE ride_request, hotel_stay, hotel_name_map, hotel_import_run, hotel,"
                  " tg_link, tg_link_attempt, passenger_block, unlink_hold, presence, carpool,"
                  " audit_log, person RESTART IDENTITY CASCADE")
        c.execute("INSERT INTO site (id, name) VALUES ('BROWNSVILLE', 'Brownsville')"
                  " ON CONFLICT DO NOTHING")
        c.execute("INSERT INTO hotel (site_id, name, area) VALUES"
                  " ('BROWNSVILLE', 'Candlewood', 'south'), ('BROWNSVILLE', 'Best Western', 'south'),"
                  " ('BROWNSVILLE', 'La Copa', 'island')")
        for name, shift, tg in PEOPLE:
            c.execute("INSERT INTO person (full_name, name_key, shift, telegram_id, current_site_id)"
                      " VALUES (%s, %s, %s, %s, 'BROWNSVILLE')",
                      (name, " ".join(sorted(name.lower().split())), shift, tg))
        for pid, hotel, ref in [(1, 1, "AF2"), (2, 1, "AF2"), (3, 1, "R3"), (4, 1, "R4"),
                                (5, 1, "R5"), (6, 2, "R6"), (7, 1, "R7")]:
            c.execute("INSERT INTO hotel_stay (hotel_id, raw_name, name_key, person_id,"
                      " match_method, dates_raw, check_in, check_out, status, booking_ref)"
                      " SELECT %s, full_name, name_key, id, 'key', '12/20-01/20',"
                      " '2026-12-20', '2027-01-20', 'active', %s FROM person WHERE id = %s",
                      (hotel, ref, pid))
            c.execute("INSERT INTO presence (person_id, work_date, site_id, source)"
                      " VALUES (%s, %s, 'BROWNSVILLE', 'test')", (pid, DAY - timedelta(days=1)))
        c.execute("INSERT INTO hotel_import_run (source, finished_at) VALUES ('test', now())")

        monkeypatch.setattr(HD, "run", lambda fn, *a, **k: fn(c, *a, **k))
        monkeypatch.setattr(HD, "enabled", lambda: True)
        monkeypatch.setattr(HH, "_today", lambda: DAY)
        monkeypatch.delenv("HOTEL_SEARCH", raising=False)
        from db import mirror
        monkeypatch.setattr(mirror, "log_refusal", lambda *a, **k: True)
        yield c


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(persistence, "_state_mgr", None)
    path = str(tmp_path / "state.json")
    persistence.get_state_manager(path)
    yield path
    monkeypatch.setattr(persistence, "_state_mgr", None)


class Sheets:
    """Лист drivers и карточки — в памяти. validate_passengers пропускает всех."""

    def __init__(self):
        self.drivers = {DRIVER_TG: Driver("Maksim Zosimov", DRIVER_TG, username="maksim",
                                          phone="7187152475", car="Camry", shift="Day"),
                        DRIVER2_TG: Driver("Umar Mukharamov", DRIVER2_TG, car="Sienna",
                                           shift="Day")}
        self.cards: dict[int, list[str]] = {DRIVER_TG: [], DRIVER2_TG: []}
        self.validated: list[tuple[int, list[str]]] = []
        self.refuse: set[str] = set()

    def get_driver(self, tg):
        return self.drivers.get(int(tg))

    def all_active_drivers(self):
        return list(self.drivers.values())

    def get_driver_passengers(self, tg):
        return DriverPassengers(self.drivers[tg].name, tg, list(self.cards.get(tg, [])))

    def carpool_counts(self):
        return {tg: len(p) for tg, p in self.cards.items()}

    def find_driver_for_passenger(self, name):
        for tg, names in self.cards.items():
            if name in names:
                return tg, self.drivers[tg].name
        return None

    def validate_passengers(self, tg, names):
        self.validated.append((tg, list(names)))
        ok = [Employee(n, shift="Day") for n in names if n not in self.refuse]
        bad = [Reason("passenger_warning.not_found", {"name": n}) for n in names if n in self.refuse]
        return ok, ([Reason("validate.nobody_added")] if not ok else []), bad

    def upsert_driver_passengers(self, dp):
        self.cards[dp.driver_tgid] = list(dp.passengers)

    def assign_passengers_to_driver(self, **kw):
        pass

    def unlink_passenger_everywhere(self, name, except_tgid):
        hit = self.find_driver_for_passenger(name)
        if not hit or hit[0] == except_tgid:
            return None
        self.cards[hit[0]].remove(name)
        return hit

    def get_employee_by_name(self, name):
        key = " ".join(sorted(name.lower().split()))
        for n, shift, _ in PEOPLE:
            if " ".join(sorted(n.lower().split())) == key:
                return Employee(n, shift=shift)
        return None

    def enforce_shift_consistency(self, tg):
        return []


class Bot:
    def __init__(self, state_path, sheets):
        h = H.BotHandlers.__new__(H.BotHandlers)
        h.config = SimpleNamespace(ADMIN_USER_IDS=[], ADMIN_CHAT_ID=0, STATE_FILE=state_path)
        h._role_cache = {}
        h.sheets = sheets
        self.h, self.replies, self.admin, self.sent = h, [], [], []
        self.user_data: dict[int, dict] = {}
        self.bot_data: dict = {}

        async def _reply(update, text, **kw):
            self.replies.append((update.effective_user.id, text, kw.get("reply_markup")))

        async def _log(context, title, text="", update=None):
            self.admin.append((title, text))

        h._reply, h.log_admin = _reply, _log

    def ctx(self, uid):
        sent = self.sent

        class _B:
            async def send_message(self, chat_id, text, reply_markup=None, **kw):
                sent.append((chat_id, text, reply_markup))
                return SimpleNamespace(message_id=900 + len(sent))

            async def edit_message_reply_markup(self, **kw):
                pass

        return SimpleNamespace(user_data=self.user_data.setdefault(uid, {}), bot=_B(),
                               bot_data=self.bot_data,
                               application=SimpleNamespace(bot_data=self.bot_data))

    def text(self, method, uid, text=""):
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=uid, username="u", full_name=""),
                              effective_message=SimpleNamespace(text=text), callback_query=None)
        return asyncio.run(getattr(self.h, method)(upd, self.ctx(uid)))

    def press(self, uid, data):
        q = Query(uid, data)
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=uid, username="u", full_name=""),
                              effective_message=SimpleNamespace(text=""), callback_query=q)
        asyncio.run(self.h.hotel_callback(upd, self.ctx(uid)))
        return q

    def last(self, uid=None):
        rows = [r for r in self.replies if uid is None or r[0] == uid]
        return rows[-1]


class Query:
    def __init__(self, uid, data):
        self.from_user = SimpleNamespace(id=uid)
        self.data = data
        self.alerts, self.edits = [], []

    async def answer(self, text=None, show_alert=False):
        if text:
            self.alerts.append(text)

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append((text, reply_markup))

    async def edit_message_reply_markup(self, reply_markup=None):
        pass


def buttons(markup) -> list[tuple[str, str]]:
    if markup is None:
        return []
    return [(b.text, getattr(b, "callback_data", None) or "")
            for row in (getattr(markup, "inline_keyboard", None) or markup.keyboard) for b in row]


def labels(markup) -> list[str]:
    return [str(text) for text, _ in buttons(markup)]


@pytest.fixture
def bot(db, state):
    return Bot(state, Sheets())


# ─────────────────────────── водитель ───────────────────────────

def test_driver_in_hotel_gets_the_pick_button(bot):
    assert bot.text("add_passengers_start", DRIVER_TG) == H.ST_ADD_PASSENGERS
    assert ("🏨 Выбрать из отеля", "hp:open") in buttons(bot.last()[2])


def test_no_button_until_hotels_are_imported(bot, db):
    db.execute("DELETE FROM hotel_import_run")
    bot.text("add_passengers_start", DRIVER_TG)
    assert bot.last()[2] is None


def test_kill_switch_turns_hotels_off(bot, monkeypatch):
    monkeypatch.setenv("HOTEL_SEARCH", "off")
    bot.text("add_passengers_start", DRIVER_TG)
    assert bot.last()[2] is None


def _open_list(bot):
    bot.text("add_passengers_start", DRIVER_TG)
    bot.press(DRIVER_TG, "hp:open")
    return bot.user_data[DRIVER_TG]["hp"]


def _tick(bot, uid, name_or_i):
    st = bot.user_data[uid]["hp"]
    i = st["names"].index(name_or_i) if isinstance(name_or_i, str) else name_or_i
    return bot.press(uid, f"hp:t:{st['ver']}:{i}")


def test_list_has_own_shift_roommate_first_no_drivers(bot):
    st = _open_list(bot)
    assert st["names"][0] == "Andrii Pylka" and st["flags"][0] == "🛏"
    assert "Firuz Rasulov" not in st["names"], "ночная смена"
    assert "Umar Mukharamov" not in st["names"], "водителей в пассажиры не предлагаем"
    assert "Afsona Bovarova" not in st["names"], "соседний отель — отдельной кнопкой"
    text = bot.last()[1]
    assert "Candlewood" in text and "208" not in text


def test_pick_two_confirm_and_write_through_the_usual_path(bot, db):
    _open_list(bot)
    st = bot.user_data[DRIVER_TG]["hp"]
    _tick(bot, DRIVER_TG, "Andrii Pylka")
    _tick(bot, DRIVER_TG, "Sadonsho Davlatshoev")
    q = _tick(bot, DRIVER_TG, "Biloljon Yusupov")
    assert q.alerts and "2" in q.alerts[0], "лимит 2 из отеля в неделю — третий не отмечается"
    assert st["chosen"] == ["Andrii Pylka", "Sadonsho Davlatshoev"]

    q = bot.press(DRIVER_TG, "hp:done")
    assert "Andrii Pylka" in q.edits[-1][0]
    q = bot.press(DRIVER_TG, "hp:ok")
    assert "⏳" not in q.edits[-1][0] and "Andrii Pylka" in q.edits[-1][0]

    assert bot.h.sheets.validated[-1] == (DRIVER_TG, ["Andrii Pylka", "Sadonsho Davlatshoev"])
    assert bot.h.sheets.cards[DRIVER_TG] == ["Andrii Pylka", "Sadonsho Davlatshoev"]
    assert HD.hotel_adds_used(db, DRIVER_TG) == 2
    assert any("🏨" in title for title, _ in bot.admin)
    # Приглашение закрыто: следующий текст — не имена пассажиров.
    bot.text("add_passengers_input", DRIVER_TG, "спасибо")
    assert bot.h.sheets.validated[-1][1] != ["спасибо"]


def test_weekly_limit_blocks_the_list(bot, db):
    HD.log_hotel_add(db, DRIVER_TG, "Maksim Zosimov", ["A B", "C D"])
    bot.text("add_passengers_start", DRIVER_TG)
    bot.press(DRIVER_TG, "hp:open")
    assert "hp" not in bot.user_data[DRIVER_TG]
    assert "7" in bot.last()[1] and "лимит" in bot.last()[1]


def test_linked_passenger_is_told_and_can_say_no(bot, db):
    HD.link(db, PASS_TG, 2)
    _open_list(bot)
    _tick(bot, DRIVER_TG, "Andrii Pylka")
    bot.press(DRIVER_TG, "hp:done")
    bot.press(DRIVER_TG, "hp:ok")
    notice = [s for s in bot.sent if s[0] == PASS_TG]
    assert notice and ("🙅 Я с ним не езжу", f"hn:{DRIVER_TG}") in buttons(notice[0][2])

    q = bot.press(PASS_TG, f"hn:{DRIVER_TG}")
    assert bot.h.sheets.cards[DRIVER_TG] == []
    assert "Maksim Zosimov" in q.edits[-1][0]
    assert any(s[0] == DRIVER_TG for s in bot.sent), "водитель узнаёт об откреплении"


def test_someone_elses_list_is_stale(bot):
    _open_list(bot)
    bot.user_data[DRIVER2_TG] = bot.user_data[DRIVER_TG]
    q = _tick(bot, DRIVER2_TG, 0)
    assert q.alerts and bot.user_data[DRIVER_TG]["hp"]["chosen"] == []


# ─────────────────────────── пассажир: опознание ───────────────────────────

def _identify(bot, uid, name="Sadonsho Davlatshoev"):
    assert bot.text("find_driver_start", uid) == H.ST_SEARCH_NAME
    assert bot.text("search_name", uid, name) == HH.ST_HOTEL_SITE
    assert "Brownsville" in labels(bot.last()[2])
    assert bot.text("hotel_site", uid, "Brownsville") == HH.ST_HOTEL_PICK
    assert "Candlewood" in labels(bot.last()[2])


def test_stranger_names_site_and_hotel_then_sees_drivers(bot, db):
    _identify(bot, STRANGER_TG)
    assert bot.text("hotel_pick", STRANGER_TG, "Candlewood") == H.ST_SEARCH_MODE
    assert HD.whoami(db, STRANGER_TG).full_name == "Sadonsho Davlatshoev"
    results = [r for r in bot.replies if r[0] == STRANGER_TG and "🏨" in r[1]][-1]
    assert "Maksim Zosimov" in results[1] and "Umar Mukharamov" in results[1]
    from phones import normalize
    assert normalize("7187152475") not in results[1], "телефон в выдаче по отелю не показываем"
    assert "📞" not in results[1]
    assert ("🙋 Попроситься к Maksim Zosimov", "rq:1") in buttons(results[2])
    assert any("🔗" in title for title, _ in bot.admin)


def test_wrong_hotel_twice_pauses_linking(bot, db):
    _identify(bot, STRANGER_TG)
    assert bot.text("hotel_pick", STRANGER_TG, "La Copa") == HH.ST_HOTEL_PICK
    assert bot.text("hotel_pick", STRANGER_TG, "Best Western") == H.ST_SEARCH_MODE
    assert HD.whoami(db, STRANGER_TG) is None
    assert any("Промахи" in title for title, _ in bot.admin)


def test_other_site_goes_to_the_old_search(bot):
    bot.text("find_driver_start", STRANGER_TG)
    bot.text("search_name", STRANGER_TG, "Sadonsho Davlatshoev")
    assert bot.text("hotel_site", STRANGER_TG, "Childress") == H.ST_SEARCH_MODE
    assert "🏙 По городу" in labels(bot.last()[2])


def test_name_taken_by_another_account(bot, db):
    HD.link(db, PASS_TG, 3)
    # Чужая привязка видна только тому, кто угадал отель: иначе по ответу
    # бота проверяли бы, привязан ли человек.
    _identify(bot, STRANGER_TG)
    assert not any("чужим именем" in title for title, _ in bot.admin)
    assert bot.text("hotel_pick", STRANGER_TG, "Candlewood") == H.ST_SEARCH_MODE
    assert "другому аккаунту" in bot.last()[1]
    assert any("чужим именем" in title for title, _ in bot.admin)
    assert not any("tg=0" in text for _, text in bot.admin)
    # Повтор с того же аккаунта админа не заваливает.
    n = sum("чужим именем" in title for title, _ in bot.admin)
    bot.text("find_driver_start", STRANGER_TG)
    bot.text("search_name", STRANGER_TG, "Sadonsho Davlatshoev")
    bot.text("hotel_site", STRANGER_TG, "Brownsville")
    bot.text("hotel_pick", STRANGER_TG, "Candlewood")
    assert sum("чужим именем" in title for title, _ in bot.admin) == n


def test_known_passenger_sees_drivers_at_once(bot, db):
    HD.link(db, PASS_TG, 3)
    assert bot.text("find_driver_start", PASS_TG) == H.ST_SEARCH_MODE
    assert any("Maksim Zosimov" in r[1] for r in bot.replies if r[0] == PASS_TG)


def test_riding_passenger_gets_no_request_buttons(bot, db):
    HD.link(db, PASS_TG, 3)
    bot.h.sheets.cards[DRIVER2_TG] = ["Sadonsho Davlatshoev"]
    bot.text("find_driver_start", PASS_TG)
    results = [r for r in bot.replies if r[0] == PASS_TG and "🏨" in r[1]][-1]
    assert "Umar Mukharamov" in results[1] and results[2] is None
    assert "🚶" in results[1]


# ─────────────────────────── «🙋 Попроситься» ───────────────────────────

def _ask(bot, db, driver_pid=1):
    HD.link(db, PASS_TG, 3)
    bot.press(PASS_TG, f"rq:{driver_pid}")
    return db.execute("SELECT id, status FROM ride_request ORDER BY id DESC LIMIT 1").fetchone()


def test_request_reaches_driver_and_yes_adds(bot, db):
    rid, status = _ask(bot, db)
    assert status == "pending"
    to_driver = [s for s in bot.sent if s[0] == DRIVER_TG][-1]
    assert "Sadonsho Davlatshoev" in to_driver[1] and "Candlewood" in to_driver[1]
    assert (f"ra:{rid}:y" in [d for _, d in buttons(to_driver[2])])

    q = bot.press(DRIVER2_TG, f"ra:{rid}:y")
    assert q.alerts, "чужой запрос не принять"
    bot.press(DRIVER_TG, f"ra:{rid}:y")
    assert bot.h.sheets.cards[DRIVER_TG] == ["Sadonsho Davlatshoev"]
    assert HD.request_get(db, rid).status == "accepted"
    assert any(s[0] == PASS_TG and "Maksim Zosimov" in s[1] for s in bot.sent)
    q = bot.press(DRIVER_TG, f"ra:{rid}:y")
    assert q.alerts and bot.h.sheets.cards[DRIVER_TG] == ["Sadonsho Davlatshoev"], "дважды не добавить"


def test_decline_tells_passenger_and_cools_down(bot, db):
    rid, _ = _ask(bot, db)
    bot.press(DRIVER_TG, f"ra:{rid}:n")
    assert HD.request_get(db, rid).status == "declined"
    assert any(s[0] == PASS_TG and "не может" in s[1] for s in bot.sent)
    bot.press(PASS_TG, "rq:1")
    assert "недавно отказал" in bot.last(PASS_TG)[1]


def test_failed_add_is_reported_to_passenger(bot, db):
    rid, _ = _ask(bot, db)
    bot.h.sheets.refuse.add("Sadonsho Davlatshoev")
    bot.press(DRIVER_TG, f"ra:{rid}:y")
    assert HD.request_get(db, rid).status == "failed"
    assert any(s[0] == PASS_TG and "не получилось" in s[1] for s in bot.sent)


def test_forged_request_to_driver_outside_the_hotel(bot, db):
    db.execute("UPDATE hotel_stay SET hotel_id = 3 WHERE person_id = 1")  # водитель на острове
    HD.link(db, PASS_TG, 3)
    bot.press(PASS_TG, "rq:1")
    assert db.execute("SELECT count(*) FROM ride_request").fetchone()[0] == 0
    assert "нельзя" in bot.last(PASS_TG)[1]


def test_driver_cannot_ask_another_driver(bot, db):
    bot.press(DRIVER2_TG, "rq:1")
    assert "водитель" in bot.last(DRIVER2_TG)[1]


def test_job_reminds_then_expires(bot, db):
    rid, _ = _ask(bot, db)
    db.execute("UPDATE ride_request SET created_at = now() - interval '7 hours'")
    asyncio.run(bot.h.hotel_requests_job(bot.ctx(0)))
    assert any(s[0] == DRIVER_TG and "⏰" in s[1] for s in bot.sent)
    db.execute("UPDATE ride_request SET created_at = now() - interval '25 hours'")
    asyncio.run(bot.h.hotel_requests_job(bot.ctx(0)))
    assert HD.request_get(db, rid).status == "expired"
    assert any(s[0] == PASS_TG and "не ответил" in s[1] for s in bot.sent)


def test_help_mentions_hotels_only_when_loaded(bot, db):
    bot.text("help_command", PASS_TG)
    assert t("btn.hotel_pick") in bot.last()[1]
    db.execute("DELETE FROM hotel_import_run")
    bot.h._hotels_cache = None
    bot.text("help_command", PASS_TG)
    assert t("btn.hotel_pick") not in bot.last()[1]


def test_known_person_without_hotel_gets_no_hotel_button(bot, db):
    db.execute("DELETE FROM hotel_stay WHERE person_id = 1")
    assert bot.text("find_driver_start", DRIVER_TG) == H.ST_SEARCH_MODE
    assert "🏨 По отелю" not in labels(bot.last()[2])
    assert bot.text("find_driver_start", STRANGER_TG) == H.ST_SEARCH_NAME
    bot.bot_data["verified_searchers"].add(STRANGER_TG)
    bot.text("find_driver_start", STRANGER_TG)
    assert "🏨 По отелю" in labels(bot.last()[2])


# ─────────────────────────── правки по ревью 12/29 ───────────────────────────

def test_typed_name_from_the_shown_list_counts_as_a_hotel_add(bot, db):
    """Открыл список, закрыл и вписал руками — всё равно добавление из отеля."""
    HD.link(db, PASS_TG, 2)
    _open_list(bot)
    bot.press(DRIVER_TG, "hp:x")
    bot.text("add_passengers_start", DRIVER_TG)
    bot.text("add_passengers_input", DRIVER_TG, "Andrii Pylka")
    assert bot.h.sheets.cards[DRIVER_TG] == ["Andrii Pylka"]
    assert HD.hotel_adds_used(db, DRIVER_TG) == 1
    assert any("руками" in title for title, _ in bot.admin)
    assert any(s[0] == PASS_TG and f"hn:{DRIVER_TG}" in [d for _, d in buttons(s[2])]
               for s in bot.sent), "привязанный узнаёт и может сказать «не езжу»"


def test_typed_name_never_shown_is_an_ordinary_add(bot, db):
    bot.text("add_passengers_start", DRIVER_TG)
    bot.text("add_passengers_input", DRIVER_TG, "Biloljon Yusupov")
    assert bot.h.sheets.cards[DRIVER_TG] == ["Biloljon Yusupov"]
    assert HD.hotel_adds_used(db, DRIVER_TG) == 0


def test_old_list_message_cannot_tick_a_new_list(bot):
    st = _open_list(bot)
    old_ver = st["ver"]
    bot.press(DRIVER_TG, "hp:area")           # список собран заново
    assert bot.user_data[DRIVER_TG]["hp"]["ver"] != old_ver
    q = bot.press(DRIVER_TG, f"hp:t:{old_ver}:0")
    assert q.alerts and bot.user_data[DRIVER_TG]["hp"]["chosen"] == []


def test_expired_list_is_stale(bot):
    _open_list(bot)
    bot.user_data[DRIVER_TG]["hp"]["at"] -= HH._STATE_TTL + 1
    q = _tick(bot, DRIVER_TG, 0)
    assert q.alerts


def test_double_press_on_the_same_page_is_not_an_error(bot, monkeypatch):
    from telegram.error import BadRequest
    _open_list(bot)

    async def same(self, text, reply_markup=None):
        raise BadRequest("Message is not modified: specified new message content is the same")
    monkeypatch.setattr(Query, "edit_message_text", same)
    n = len(bot.replies)
    bot.press(DRIVER_TG, "hp:back")
    assert len(bot.replies) == n, "без «что-то пошло не так»"


def test_list_shown_is_logged(bot, db):
    _open_list(bot)
    assert HD.shown_recently(db, DRIVER_TG, ["Andrii Pylka", "Firuz Rasulov"]) == ["Andrii Pylka"]


def test_not_riding_holds_the_pair(bot, db, monkeypatch):
    from db import holds
    held = []
    monkeypatch.setattr(holds, "add", lambda tg, name, **kw: held.append((tg, name, kw["by"])))
    HD.link(db, PASS_TG, 2)
    _open_list(bot)
    _tick(bot, DRIVER_TG, "Andrii Pylka")
    bot.press(DRIVER_TG, "hp:done")
    bot.press(DRIVER_TG, "hp:ok")
    bot.press(PASS_TG, f"hn:{DRIVER_TG}")
    assert held == [(DRIVER_TG, "Andrii Pylka", f"passenger:{PASS_TG}")]


def test_known_account_cannot_take_a_second_name(bot, db):
    """Водитель не назовётся своим пассажиром: ни кнопкой, ни вводом имени."""
    bot.text("find_driver_start", DRIVER_TG)
    assert bot.text("search_mode", DRIVER_TG, "🏨 По отелю") == H.ST_SEARCH_MODE
    assert bot.text("search_name", DRIVER_TG, "Andrii Pylka") == H.ST_SEARCH_MODE
    assert HD.link_owner(db, 2) is None


def test_hotel_button_typed_without_offer_is_ignored(bot):
    bot.bot_data.setdefault("verified_searchers", set()).add(STRANGER_TG)
    bot.text("find_driver_start", STRANGER_TG)          # кнопка показана
    assert bot.text("search_mode", STRANGER_TG, "🏨 По отелю") == H.ST_SEARCH_NAME
    bot.text("search_name", STRANGER_TG, "Nobody Here")  # не сотрудник
    assert bot.text("search_mode", STRANGER_TG, "🏨 По отелю") == H.ST_SEARCH_MODE


def test_no_booking_looks_the_same_as_a_wrong_hotel(bot, db):
    """По ответу бота не узнать, живёт ли человек в отеле."""
    db.execute("DELETE FROM hotel_stay WHERE person_id = 7")
    _identify(bot, STRANGER_TG, "Biloljon Yusupov")
    assert bot.text("hotel_pick", STRANGER_TG, "Candlewood") == HH.ST_HOTEL_PICK
    assert "нет" in bot.last()[1]
    assert HD.whoami(db, STRANGER_TG) is None


def test_name_freezes_after_misses_from_several_accounts(bot, db):
    for uid in (7101, 7102, 7103):
        _identify(bot, uid)
        bot.text("hotel_pick", uid, "La Copa")
    assert HD.person_link_blocked(db, 3)
    bot.text("find_driver_start", 7104)
    assert bot.text("search_name", 7104, "Sadonsho Davlatshoev") == H.ST_SEARCH_MODE
    assert "попыток" in bot.last()[1]


def test_neighbour_hotel_name_is_not_shown(bot, db):
    db.execute("UPDATE hotel_stay SET hotel_id = 2 WHERE person_id = 5")  # Umar → Best Western
    _identify(bot, STRANGER_TG)
    bot.text("hotel_pick", STRANGER_TG, "Candlewood")
    results = [r for r in bot.replies if r[0] == STRANGER_TG and "Umar Mukharamov" in r[1]][-1]
    assert "📍 соседний отель" in results[1] and "Best Western" not in results[1]


def test_district_list_shows_no_hotel_names(bot):
    _open_list(bot)
    bot.press(DRIVER_TG, "hp:area")
    st = bot.user_data[DRIVER_TG]["hp"]
    assert "Afsona Bovarova" in st["names"]
    assert all("Best Western" not in f for f in st["flags"])


def test_long_car_field_is_trimmed(bot, db):
    bot.h.sheets.drivers[DRIVER_TG].car = "Camry " * 100
    HD.link(db, PASS_TG, 3)
    bot.text("find_driver_start", PASS_TG)
    results = [r for r in bot.replies if r[0] == PASS_TG and "Maksim Zosimov" in r[1]][-1]
    assert len(results[1]) < 1000


def test_results_failure_falls_back_to_the_old_search(bot, db, monkeypatch):
    HD.link(db, PASS_TG, 3)
    monkeypatch.setattr(HD, "hotel_drivers", lambda *a, **k: 1 / 0)
    assert bot.text("find_driver_start", PASS_TG) == H.ST_SEARCH_MODE
    assert "🏙 По городу" in labels(bot.last()[2])


def test_accept_closes_the_other_requests(bot, db):
    HD.link(db, PASS_TG, 3)
    bot.press(PASS_TG, "rq:1")
    bot.press(PASS_TG, "rq:5")
    r1, r5 = [r[0] for r in db.execute("SELECT id FROM ride_request ORDER BY id")]
    bot.press(DRIVER_TG, f"ra:{r1}:y")
    assert HD.request_get(db, r1).status == "accepted"
    assert HD.request_get(db, r5).status == "canceled"
    db.execute("UPDATE ride_request SET created_at = now() - interval '7 hours'")
    asyncio.run(bot.h.hotel_requests_job(bot.ctx(0)))
    assert not any(s[0] == DRIVER2_TG and "⏰" in s[1] for s in bot.sent)


def test_accept_when_already_riding_with_someone(bot, db):
    rid, _ = _ask(bot, db)
    bot.h.sheets.cards[DRIVER2_TG] = ["Sadonsho Davlatshoev"]
    bot.press(DRIVER_TG, f"ra:{rid}:y")
    assert HD.request_get(db, rid).status == "canceled"
    assert bot.h.sheets.cards[DRIVER_TG] == []
    assert "уже едет" in bot.last(DRIVER_TG)[1]


def test_unlinked_request_cannot_be_accepted(bot, db):
    rid, _ = _ask(bot, db)
    HD.revoke_link(db, "Sadonsho Davlatshoev", "admin:1")
    q = bot.press(DRIVER_TG, f"ra:{rid}:y")
    assert q.alerts and bot.h.sheets.cards[DRIVER_TG] == []


def test_crash_while_adding_marks_the_request_failed(bot, db, monkeypatch):
    rid, _ = _ask(bot, db)

    def boom(*a, **k):
        raise RuntimeError("sheets down")
    monkeypatch.setattr(bot.h.sheets, "validate_passengers", boom)
    bot.press(DRIVER_TG, f"ra:{rid}:y")
    assert HD.request_get(db, rid).status == "failed"
    assert any(s[0] == PASS_TG and "не получилось" in s[1] for s in bot.sent)


def test_request_counts_toward_the_weekly_limit(bot, db):
    rid, _ = _ask(bot, db)
    bot.press(DRIVER_TG, f"ra:{rid}:y")
    assert HD.hotel_adds_used(db, DRIVER_TG) == 1


def test_kill_switch_stops_old_buttons(bot, db, monkeypatch):
    HD.link(db, PASS_TG, 3)
    monkeypatch.setenv("HOTEL_SEARCH", "off")
    q = bot.press(PASS_TG, "rq:1")
    assert q.alerts and "выключен" in q.alerts[0]
    assert db.execute("SELECT count(*) FROM ride_request").fetchone()[0] == 0


def test_requests_expire_even_when_switched_off(bot, db, monkeypatch):
    rid, _ = _ask(bot, db)
    monkeypatch.setenv("HOTEL_SEARCH", "off")
    db.execute("UPDATE ride_request SET created_at = now() - interval '7 hours'")
    asyncio.run(bot.h.hotel_requests_job(bot.ctx(0)))
    assert not any(s[0] == DRIVER_TG and "⏰" in s[1] for s in bot.sent)
    db.execute("UPDATE ride_request SET created_at = now() - interval '25 hours'")
    asyncio.run(bot.h.hotel_requests_job(bot.ctx(0)))
    assert HD.request_get(db, rid).status == "expired"


def test_job_skips_reminder_for_someone_already_riding(bot, db):
    rid, _ = _ask(bot, db)
    bot.h.sheets.cards[DRIVER2_TG] = ["Sadonsho Davlatshoev"]
    db.execute("UPDATE ride_request SET created_at = now() - interval '7 hours'")
    asyncio.run(bot.h.hotel_requests_job(bot.ctx(0)))
    assert HD.request_get(db, rid).status == "canceled"
    assert not any(s[0] == DRIVER_TG and "⏰" in s[1] for s in bot.sent)


def test_linked_person_cannot_be_unlinked_from_another_account(bot, db):
    HD.link(db, PASS_TG, 3)
    bot.h.sheets.cards[DRIVER_TG] = ["Sadonsho Davlatshoev"]
    assert bot.text("leave_carpool_name", STRANGER_TG,
                    "Sadonsho Davlatshoev") == H.ConversationHandler.END
    assert "другому аккаунту" in bot.last(STRANGER_TG)[1]
    assert bot.h.sheets.cards[DRIVER_TG] == ["Sadonsho Davlatshoev"]
    # Сам человек — может.
    assert bot.text("leave_carpool_name", PASS_TG, "Sadonsho Davlatshoev") == H.ST_LEAVE_CONFIRM


def test_same_named_hotels_get_distinct_buttons(bot, db):
    db.execute("UPDATE hotel SET city = 'Harlingen' WHERE id = 1")
    db.execute("INSERT INTO hotel (site_id, name, address, city, area) VALUES"
               " ('BROWNSVILLE', 'Candlewood', '1 Main St', 'San Benito', 'san-benito')")
    bot.text("find_driver_start", STRANGER_TG)
    bot.text("search_name", STRANGER_TG, "Sadonsho Davlatshoev")
    bot.text("hotel_site", STRANGER_TG, "Brownsville")
    shown = labels(bot.last()[2])
    assert "Candlewood (Harlingen)" in shown and "Candlewood (San Benito)" in shown
    assert bot.text("hotel_pick", STRANGER_TG, "Candlewood (Harlingen)") == H.ST_SEARCH_MODE
    assert HD.whoami(db, STRANGER_TG).full_name == "Sadonsho Davlatshoev"
