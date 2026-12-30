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
        self.blocked: set[str] = set()                 # name_key
        self.held: dict[int, set[str]] = {}            # driver_tg → name_key

    def blocked_passenger_keys(self):
        return set(self.blocked)

    def held_passenger_keys(self, tg):
        return set(self.held.get(int(tg), ()))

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
        self.unreachable: set[int] = set()   # заблокировали бота

        async def _reply(update, text, **kw):
            self.replies.append((update.effective_user.id, text, kw.get("reply_markup")))

        async def _log(context, title, text="", update=None):
            self.admin.append((title, text))

        h._reply, h.log_admin = _reply, _log

    def ctx(self, uid):
        sent, unreachable = self.sent, self.unreachable

        class _B:
            async def send_message(self, chat_id, text, reply_markup=None, **kw):
                if chat_id in unreachable:
                    from telegram.error import Forbidden
                    raise Forbidden("bot was blocked by the user")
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
        self.alerts, self.edits, self.markups = [], [], []

    async def answer(self, text=None, show_alert=False):
        if text:
            self.alerts.append(text)

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append((text, reply_markup))

    async def edit_message_reply_markup(self, reply_markup=None):
        self.markups.append(reply_markup)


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

def test_driver_in_hotel_gets_no_pick_button(bot):
    """Выбор пассажиров из отеля убран 12/30: имена вписывают как раньше."""
    assert bot.text("add_passengers_start", DRIVER_TG) == H.ST_ADD_PASSENGERS
    assert bot.last()[2] is None


def test_kill_switch_turns_hotels_off(bot, db, monkeypatch):
    HD.link(db, PASS_TG, 3)
    monkeypatch.setenv("HOTEL_SEARCH", "off")
    q = bot.press(PASS_TG, "rq:1")
    assert q.alerts == [t("hotel.unavailable")]
    assert db.execute("SELECT count(*) FROM ride_request").fetchone()[0] == 0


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
    assert ("🙋 Maksim Zosimov", "rq:1") in buttons(results[2])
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


def _status(db, rid):
    return db.execute("SELECT status FROM ride_request WHERE id = %s", (rid,)).fetchone()[0]


def test_request_notifies_driver_without_buttons(bot, db):
    rid, status = _ask(bot, db)
    assert status == "pending"
    to_driver = [s for s in bot.sent if s[0] == DRIVER_TG][-1]
    assert "Sadonsho Davlatshoev" in to_driver[1] and "Candlewood" in to_driver[1]
    assert t("btn.add_passengers") in to_driver[1], "водителю — как вписать самому"
    assert to_driver[2] is None, "кнопки «добавить» у водителя нет"
    assert "уведомление" in bot.last(PASS_TG)[1]
    assert bot.h.sheets.cards[DRIVER_TG] == [], "сам запрос никого не вписывает"
    bot.press(PASS_TG, "rq:1")
    assert "уже писал" in bot.last(PASS_TG)[1]
    assert db.execute("SELECT count(*) FROM ride_request").fetchone()[0] == 1


def test_old_pick_and_answer_buttons_are_gone(bot, db):
    rid, _ = _ask(bot, db)
    gone = t("hotel.gone", button=t("btn.add_passengers"))
    q = bot.press(DRIVER_TG, f"ra:{rid}:y")
    assert q.alerts == [gone], "водителю — как вписать самому, а не «закрыт»"
    assert q.markups == [None], "старые кнопки снимаются"
    assert bot.h.sheets.cards[DRIVER_TG] == [] and _status(db, rid) == "pending"
    q = bot.press(DRIVER_TG, "hp:open")
    assert q.alerts == [gone] and q.markups == [None]
    q = bot.press(DRIVER_TG, "hp:t:1:0")
    assert q.alerts and bot.h.sheets.cards[DRIVER_TG] == []


def test_forged_request_to_driver_outside_the_hotel(bot, db):
    db.execute("UPDATE hotel_stay SET hotel_id = 3 WHERE person_id = 1")  # водитель на острове
    HD.link(db, PASS_TG, 3)
    bot.press(PASS_TG, "rq:1")
    assert db.execute("SELECT count(*) FROM ride_request").fetchone()[0] == 0
    assert "нельзя" in bot.last(PASS_TG)[1]


def test_driver_cannot_ask_another_driver(bot, db):
    bot.press(DRIVER2_TG, "rq:1")
    assert "водитель" in bot.last(DRIVER2_TG)[1]


def _forbid_full(bot):
    bot.h.sheets.cards[DRIVER_TG] = [f"P{i}" for i in range(6)]


def _forbid_inactive(bot):
    bot.h.sheets.drivers[DRIVER_TG].is_active = False


def _forbid_blocked(bot):
    bot.h.sheets.blocked.add("davlatshoev sadonsho")


def _forbid_held(bot):
    bot.h.sheets.held[DRIVER_TG] = {"davlatshoev sadonsho"}


@pytest.mark.parametrize("forbid", [_forbid_full, _forbid_inactive, _forbid_blocked, _forbid_held])
def test_forged_request_meets_the_same_checks_as_the_list(bot, db, forbid):
    """Кнопку «🙋» можно подделать: полная машина, неактивный водитель,
    запрет админа и открепление от этого водителя — уведомления нет."""
    forbid(bot)
    HD.link(db, PASS_TG, 3)
    bot.press(PASS_TG, "rq:1")
    assert db.execute("SELECT count(*) FROM ride_request").fetchone()[0] == 0
    assert not [s for s in bot.sent if s[0] == DRIVER_TG]
    assert bot.last(PASS_TG)[1] == t("hreq.not_available")


def test_odd_digits_in_a_button_are_ignored(bot, db):
    HD.link(db, PASS_TG, 3)
    n = len(bot.replies)
    bot.press(PASS_TG, "rq:\u00b2")
    assert len(bot.replies) == n and not bot.sent


def test_failed_delivery_does_not_use_up_the_day(bot, db):
    """Водитель заблокировал бота: запрос 'failed', пассажиру — «напиши
    сам», и суточный лимит такие запросы не тратят."""
    HD.link(db, PASS_TG, 3)
    bot.unreachable.add(DRIVER_TG)
    for _ in range(HD.REQ_PER_DAY + 1):
        bot.press(PASS_TG, "rq:1")
        assert bot.last(PASS_TG)[1] == t("hreq.failed_delivery")
    assert {r[0] for r in db.execute("SELECT status FROM ride_request")} == {"failed"}
    bot.unreachable.clear()
    bot.press(PASS_TG, "rq:1")
    assert "уведомление" in bot.last(PASS_TG)[1]


def test_neighbour_driver_is_not_told_the_hotel(bot, db):
    """Название отеля — проверка личности: водителю из соседнего отеля его
    не пишем, своему — пишем (ему по пути)."""
    db.execute("UPDATE hotel_stay SET hotel_id = 2 WHERE person_id = 5")  # Umar → Best Western
    HD.link(db, PASS_TG, 3)
    bot.press(PASS_TG, "rq:5")
    to_umar = [s for s in bot.sent if s[0] == DRIVER2_TG][-1][1]
    assert "Sadonsho Davlatshoev" in to_umar
    assert t("hsearch.nearby") in to_umar and "Candlewood" not in to_umar


def test_driver_without_account_in_db_cannot_take_a_name(bot, db):
    """Водитель из листа, у которого в базе ещё нет telegram_id, не
    назовётся пассажиром через поиск по отелю (ревью 12/30)."""
    db.execute("UPDATE person SET telegram_id = NULL WHERE id = 5")
    bot.text("find_driver_start", DRIVER2_TG)
    assert bot.text("search_name", DRIVER2_TG, "Andrii Pylka") != HH.ST_HOTEL_SITE
    assert HD.link_owner(db, 2) is None


def test_job_expires_quietly(bot, db):
    rid, _ = _ask(bot, db)
    sent = len(bot.sent)
    db.execute("UPDATE ride_request SET created_at = now() - interval '7 hours'")
    asyncio.run(bot.h.hotel_requests_job(bot.ctx(0)))
    assert _status(db, rid) == "pending" and len(bot.sent) == sent, "напоминаний нет"
    db.execute("UPDATE ride_request SET created_at = now() - interval '25 hours'")
    asyncio.run(bot.h.hotel_requests_job(bot.ctx(0)))
    assert _status(db, rid) == "expired" and len(bot.sent) == sent, "и сообщений об истечении"
    bot.press(PASS_TG, "rq:1")
    assert "уведомление" in bot.last(PASS_TG)[1], "через сутки можно написать снова"


def test_help_mentions_hotels_only_when_loaded(bot, db):
    bot.text("help_command", PASS_TG)
    assert t("help.hotels") in bot.last()[1]
    assert "Выбрать из отеля" not in bot.last()[1]
    db.execute("DELETE FROM hotel_import_run")
    bot.h._hotels_cache = None
    bot.text("help_command", PASS_TG)
    assert t("help.hotels") not in bot.last()[1]


def test_known_person_without_hotel_gets_no_hotel_button(bot, db):
    db.execute("DELETE FROM hotel_stay WHERE person_id = 1")
    assert bot.text("find_driver_start", DRIVER_TG) == H.ST_SEARCH_MODE
    assert "🏨 По отелю" not in labels(bot.last()[2])
    assert bot.text("find_driver_start", STRANGER_TG) == H.ST_SEARCH_NAME
    bot.bot_data["verified_searchers"].add(STRANGER_TG)
    bot.text("find_driver_start", STRANGER_TG)
    assert "🏨 По отелю" in labels(bot.last()[2])


# ─────────────────────────── правки по ревью 12/29 ───────────────────────────


def test_old_not_riding_button_changes_nothing(bot, db, monkeypatch):
    """«🙅» снимала пассажира и ставила запрет на пару по одному нажатию:
    поддельным нажатием конкурент уводил чужого пассажира (ревью 12/30)."""
    from db import holds
    held = []
    monkeypatch.setattr(holds, "add", lambda *a, **kw: held.append(a))
    HD.link(db, PASS_TG, 2)
    bot.h.sheets.cards[DRIVER_TG] = ["Andrii Pylka"]
    q = bot.press(PASS_TG, f"hn:{DRIVER_TG}")
    assert held == [] and bot.h.sheets.cards[DRIVER_TG] == ["Andrii Pylka"]
    assert q.alerts == [t("hotel.gone_leave", button=t("btn.leave_carpool"))]
    assert q.markups == [None] and not bot.admin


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


def test_kill_switch_stops_old_buttons(bot, db, monkeypatch):
    HD.link(db, PASS_TG, 3)
    monkeypatch.setenv("HOTEL_SEARCH", "off")
    q = bot.press(PASS_TG, "rq:1")
    assert q.alerts and "выключен" in q.alerts[0]
    assert db.execute("SELECT count(*) FROM ride_request").fetchone()[0] == 0


def test_requests_expire_even_when_switched_off(bot, db, monkeypatch):
    rid, _ = _ask(bot, db)
    monkeypatch.setenv("HOTEL_SEARCH", "off")
    db.execute("UPDATE ride_request SET created_at = now() - interval '25 hours'")
    asyncio.run(bot.h.hotel_requests_job(bot.ctx(0)))
    assert _status(db, rid) == "expired"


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
    assert "Candlewood · Harlingen" in shown and "Candlewood · San Benito" in shown
    assert bot.text("hotel_pick", STRANGER_TG, "Candlewood · Harlingen") == H.ST_SEARCH_MODE
    assert HD.whoami(db, STRANGER_TG).full_name == "Sadonsho Davlatshoev"


def test_same_label_hotels_differ_by_street_and_one_per_row(bot, db):
    db.execute("UPDATE hotel SET city = 'Harlingen', address = '4319 S Expressway 83, Harlingen'"
               " WHERE id = 1")
    db.execute("INSERT INTO hotel (site_id, name, address, city, area) VALUES"
               " ('BROWNSVILLE', 'Candlewood', '205 US-77 Frontage Rd, Harlingen', 'Harlingen', 'south')")
    bot.text("find_driver_start", STRANGER_TG)
    bot.text("search_name", STRANGER_TG, "Sadonsho Davlatshoev")
    bot.text("hotel_site", STRANGER_TG, "Brownsville")
    kb = bot.last()[2].keyboard
    assert all(len(row) == 1 for row in kb), "по одному отелю в строке"
    shown = labels(bot.last()[2])
    assert "Candlewood · Harlingen (4319 S Expressway 83)" in shown
    assert "Candlewood · Harlingen (205 US-77 Frontage Rd)" in shown
    assert bot.text("hotel_pick", STRANGER_TG,
                    "Candlewood · Harlingen (4319 S Expressway 83)") == H.ST_SEARCH_MODE
    assert HD.whoami(db, STRANGER_TG).full_name == "Sadonsho Davlatshoev"


def test_typed_full_name_and_padded_label(bot, db):
    """Набранное руками полное название тоже принимается, а пробелы вокруг
    ручной подписи не делают кнопку ненажимаемой."""
    db.execute("UPDATE hotel SET label = '  Кэндлвуд ' WHERE id = 1")
    bot.text("find_driver_start", STRANGER_TG)
    bot.text("search_name", STRANGER_TG, "Sadonsho Davlatshoev")
    bot.text("hotel_site", STRANGER_TG, "Brownsville")
    assert "Кэндлвуд" in labels(bot.last()[2])
    assert bot.text("hotel_pick", STRANGER_TG, "  candlewood ") == H.ST_SEARCH_MODE
    assert HD.whoami(db, STRANGER_TG).full_name == "Sadonsho Davlatshoev"


def test_labels_differing_only_by_case_are_told_apart():
    hotels = [(1, "Motel 6", "Harlingen", "Motel 6 · Harlingen", "1 A St, Harlingen"),
              (2, "MOTEL 6", "Harlingen", "MOTEL 6 · Harlingen", "2 B St, Harlingen")]
    assert H.BotHandlers._hotel_labels(hotels) == {"Motel 6 · Harlingen (1 A St)": 1,
                                                   "MOTEL 6 · Harlingen (2 B St)": 2}
    assert H.BotHandlers._hotel_names(hotels) == {}, "одинаковое название — неоднозначно"
    same_street = [h[:4] + ("1 A St",) for h in hotels]
    out = H.BotHandlers._hotel_labels(same_street)
    assert len({k.casefold() for k in out}) == 2 and sorted(out.values()) == [1, 2]


def test_manual_label_wins(bot, db):
    db.execute("UPDATE hotel SET label = 'Кэндлвуд' WHERE id = 1")
    bot.text("find_driver_start", STRANGER_TG)
    bot.text("search_name", STRANGER_TG, "Sadonsho Davlatshoev")
    bot.text("hotel_site", STRANGER_TG, "Brownsville")
    shown = labels(bot.last()[2])
    assert "Кэндлвуд" in shown and "Candlewood" not in shown
    assert bot.text("hotel_pick", STRANGER_TG, "кэндлвуд") == H.ST_SEARCH_MODE
