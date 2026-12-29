"""Поиск по отелям в боте (Brownsville, решения 12/29).

Три сценария поверх обычных:
• водитель в «👥 Добавить пассажиров» жмёт «🏨 Выбрать из отеля» и отмечает
  галочками людей своей смены из своего отеля или района — запись идёт тем же
  путём, что ручной ввод (validate_passengers и всё остальное);
• пассажир в «🔍 Найти водителя» видит водителей своей смены из своего отеля
  и района и может «🙋 Попроситься» — водитель отвечает одним нажатием;
• кто не водитель, тот один раз называет себя, объект и свой отель — совпал
  отель с бронью, аккаунт привязан (tg_link), больше не спрашиваем.

Миксин к BotHandlers: состояние — в context.user_data (переживает перезапуск
через PicklePersistence), данные — в db/hotels.py. Любой сбой базы молча
возвращает человека в старый поиск: отели — подсказка, а не обязательный путь.

Номер комнаты никому не показываем. Остров и материк — разные районы.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.ext import ConversationHandler

from i18n import button, is_button, t
from models import MAX_PASSENGERS, ShiftType, normalize_sorted

logger = logging.getLogger(__name__)

# Продолжают нумерацию состояний handlers.py (там range(20, 38)).
ST_HOTEL_SITE, ST_HOTEL_PICK = 38, 39

PAGE = 8            # галочек на страницу: дальше сообщение не помещается на экран
MAX_CARDS = 12      # карточек водителей в выдаче пассажиру
TAKEN_SHOWN = 10    # «уже ездят с другими» — дальше только число
_READY_TTL = 300    # как часто перепроверять, загружены ли отели


def _today() -> date:
    from db.capture import today_in_business_tz

    return today_in_business_tz()


def _ib(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data)


class HotelMixin:
    # ─────────────────────────── общее ───────────────────────────

    async def _hdb(self, fn, *args, **kwargs):
        from db import hotels

        return await asyncio.to_thread(hotels.run, fn, *args, **kwargs)

    async def _hotels_ready(self) -> bool:
        """Отели загружены и не выключены. Пока импорта не было, бот ведёт
        себя по-старому: вопрос «на каком объекте» без данных был бы лишним."""
        if os.getenv("HOTEL_SEARCH", "").strip().lower() in ("0", "off", "false", "no"):
            return False
        from db import hotels

        if not hotels.enabled():
            return False
        cached = getattr(self, "_hotels_cache", None)
        if cached and time.time() - cached[0] < _READY_TTL:
            return cached[1] is not None
        try:
            day = await self._hdb(hotels.data_date)
        except Exception:  # noqa: BLE001
            logger.warning("отели: дата данных не прочиталась", exc_info=True)
            day = None
        self._hotels_cache = (time.time(), day)
        return day is not None

    def _hotels_date_line(self, tg_id: int) -> str:
        cached = getattr(self, "_hotels_cache", None)
        day = cached[1] if cached else None
        return t("hotel.data_date", tg_id=tg_id, date=day.strftime("%m/%d")) if day else ""

    def _person_shift_label(self, shift: str, uid: int) -> str:
        return self._shift_label(ShiftType.from_string(shift or ""), uid)

    async def _hotel_note_site(self, context, update, name: str, in_db: Optional[str],
                               said: str) -> None:
        """Объект в базе не совпал с отелем или с ответом — админу, раз в сутки."""
        if in_db == said or not self._throttle(context, f"hsite:{name}", 24 * 3600):
            return
        await self.log_admin(context, "🏨 Объект не совпал",
                             f"{name}: в базе {in_db or '—'}, по отелю/ответу {said}", update)

    # ─────────────────────────── водитель: выбрать из отеля ───────────────────────────

    async def _driver_hotel_offer(self, tg_id: int) -> Optional[InlineKeyboardMarkup]:
        """Кнопка «🏨 Выбрать из отеля» под приглашением ввести имена — если
        водитель живёт в отеле Brownsville. Иначе None, и всё как раньше."""
        if not await self._hotels_ready():
            return None
        from db import hotels as HD

        try:
            me = await self._hdb(HD.whoami, tg_id)
            if not me or me.via != "driver":
                return None
            if await self._hdb(HD.stay_of, me.person_id, _today()) is None:
                return None
        except Exception:  # noqa: BLE001
            logger.warning("отели: предложение водителю не собралось", exc_info=True)
            return None
        return InlineKeyboardMarkup([[_ib(t("btn.hotel_pick", tg_id=tg_id), "hp:open")]])

    async def _hp_load(self, update, context, area: bool) -> None:
        q = update.callback_query
        tg = q.from_user.id
        from db import hotels as HD

        day = _today()
        me = await self._hdb(HD.whoami, tg)
        driver = await asyncio.to_thread(self.sheets.get_driver, tg)
        stay = (await self._hdb(HD.stay_of, me.person_id, day)
                if me and me.via == "driver" else None)
        if not (me and driver and stay):
            await self._reply(update, t("hotel.only_drivers", tg_id=tg))
            return

        dp = await asyncio.to_thread(self.sheets.get_driver_passengers, tg)
        have = list(dp.passengers) if dp else []
        free = MAX_PASSENGERS - len(have)
        left = HD.HOTEL_ADDS_PER_WEEK - await self._hdb(HD.hotel_adds_used, tg)
        if free <= 0:
            await self._reply(update, t("hotel.car_full", tg_id=tg, max=MAX_PASSENGERS))
            return
        if left <= 0:
            await self._reply(update, t("hotel.limit_reached", tg_id=tg,
                                        limit=HD.HOTEL_ADDS_PER_WEEK))
            return

        cands = await self._hdb(HD.driver_candidates, me.person_id, tg, day, area=area)
        # Водителей в пассажиры не предлагаем; уже вписанных — тоже.
        drivers = await asyncio.to_thread(self.sheets.all_active_drivers)
        skip = {normalize_sorted(d.name) for d in drivers} | {normalize_sorted(n) for n in have}
        cands = [c for c in cands if normalize_sorted(c.full_name) not in skip]

        old = context.user_data.get("hp") or {}
        context.user_data["hp"] = {
            "names": [c.full_name for c in cands if not c.taken_by],
            "flags": ["🛏" if c.roommate else "🆕" if c.new else ""
                      for c in cands if not c.taken_by],
            "hotels": [c.hotel_name for c in cands if not c.taken_by],
            "taken": [[c.full_name, c.taken_by] for c in cands if c.taken_by],
            "chosen": list(old.get("chosen", [])) if old.get("driver") == tg else [],
            "page": 0,
            "cap": min(free, left),
            "area": area,
            "hotel": stay.hotel_name,
            "shift": me.shift,
            "driver": tg,
        }

    def _hp_view(self, tg: int, st: dict):
        names, chosen = st["names"], st["chosen"]
        left = st["cap"] - len(chosen)
        head = t("hotel.area_header" if st["area"] else "hotel.pick_header", tg_id=tg,
                 hotel=st["hotel"], shift=self._person_shift_label(st["shift"], tg), cap=left)
        parts = [head]
        if not names:
            parts.append(t("hotel.empty", tg_id=tg))
        if st["taken"]:
            shown = [f"• {n} — {d}" for n, d in st["taken"][:TAKEN_SHOWN]]
            if len(st["taken"]) > TAKEN_SHOWN:
                shown.append(f"… +{len(st['taken']) - TAKEN_SHOWN}")
            parts.append(t("hotel.taken", tg_id=tg, names="\n".join(shown),
                           button=button("btn.leave_carpool", tg)))
        date_line = self._hotels_date_line(tg)
        if date_line:
            parts.append(date_line)

        rows = []
        start = st["page"] * PAGE
        for i in range(start, min(start + PAGE, len(names))):
            label = ("☑️ " if names[i] in chosen else "⬜️ ") + names[i]
            if st["flags"][i]:
                label += " " + st["flags"][i]
            if st["area"]:
                label += " · " + st["hotels"][i]
            rows.append([_ib(label, f"hp:t:{i}")])
        nav = []
        if st["page"] > 0:
            nav.append(_ib("◀️", f"hp:pg:{st['page'] - 1}"))
        if start + PAGE < len(names):
            nav.append(_ib("▶️", f"hp:pg:{st['page'] + 1}"))
        if nav:
            rows.append(nav)
        rows.append([_ib(t("btn.hotel_own", tg_id=tg), "hp:hotel") if st["area"]
                     else _ib(t("btn.hotel_area", tg_id=tg), "hp:area")])
        rows.append([_ib(t("btn.hotel_done", tg_id=tg, n=len(chosen)), "hp:done"),
                     _ib(t("btn.hotel_cancel", tg_id=tg), "hp:x")])
        return "\n\n".join(parts), InlineKeyboardMarkup(rows)

    async def _hp_show(self, update, context, *, new_message: bool = False) -> None:
        q = update.callback_query
        st = context.user_data.get("hp")
        if not st:
            return
        text, markup = self._hp_view(q.from_user.id, st)
        if new_message:
            await self._reply(update, text, reply_markup=markup)
        else:
            await q.edit_message_text(text, reply_markup=markup)

    async def _hp_callback(self, update, context, parts: list[str]) -> None:
        q = update.callback_query
        tg = q.from_user.id
        action = parts[1] if len(parts) > 1 else ""
        st = context.user_data.get("hp")

        if action == "open":
            await q.answer()
            # Кнопку под приглашением убираем: список приходит отдельным
            # сообщением, а вписать имена руками по-прежнему можно.
            try:
                await q.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            context.user_data.pop("hp", None)
            await self._hp_load(update, context, area=False)
            await self._hp_show(update, context, new_message=True)
            return

        if not st or st.get("driver") != tg:
            await q.answer(t("hotel.stale", tg_id=tg, button=button("btn.add_passengers", tg)),
                           show_alert=True)
            return

        if action in ("area", "hotel"):
            await q.answer()
            await self._hp_load(update, context, area=(action == "area"))
            await self._hp_show(update, context)
        elif action == "pg":
            await q.answer()
            st["page"] = max(0, int(parts[2]))
            await self._hp_show(update, context)
        elif action == "t":
            i = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            if not 0 <= i < len(st["names"]):
                await q.answer()
                return
            name = st["names"][i]
            if name in st["chosen"]:
                st["chosen"].remove(name)
            elif len(st["chosen"]) >= st["cap"]:
                await q.answer(t("hotel.cap_reached", tg_id=tg, cap=st["cap"]), show_alert=True)
                return
            else:
                st["chosen"].append(name)
            await q.answer()
            await self._hp_show(update, context)
        elif action == "done":
            if not st["chosen"]:
                await q.answer(t("hotel.nobody_chosen", tg_id=tg), show_alert=True)
                return
            await q.answer()
            await q.edit_message_text(
                t("hotel.confirm", tg_id=tg, names="\n".join(f"• {n}" for n in st["chosen"])),
                reply_markup=InlineKeyboardMarkup([[
                    _ib(t("btn.hotel_confirm", tg_id=tg), "hp:ok"),
                    _ib(t("btn.hotel_back", tg_id=tg), "hp:back")]]))
        elif action == "back":
            await q.answer()
            await self._hp_show(update, context)
        elif action == "x":
            await q.answer()
            context.user_data.pop("hp", None)
            await q.edit_message_text(t("hotel.cancelled", tg_id=tg))
        elif action == "ok":
            await q.answer()
            await self._hp_commit(update, context, st)
        else:
            await q.answer()

    async def _hp_commit(self, update, context, st: dict) -> None:
        q = update.callback_query
        tg = q.from_user.id
        from db import hotels as HD

        context.user_data.pop("hp", None)
        # Лимит перепроверяем: список мог висеть открытым, пока водитель
        # добавлял людей из второго окна.
        left = HD.HOTEL_ADDS_PER_WEEK - await self._hdb(HD.hotel_adds_used, tg)
        names = st["chosen"][:max(0, left)]
        if not names:
            await q.edit_message_text(t("hotel.limit_reached", tg_id=tg,
                                        limit=HD.HOTEL_ADDS_PER_WEEK))
            return
        await q.edit_message_text(t("hotel.adding", tg_id=tg))

        nxt, added, driver_name = await self._add_names(update, context, tg, names,
                                                        source="hotel")
        if nxt == ConversationHandler.END:
            # Приглашение «впиши имена» закрыто выбором из отеля: следующий
            # текст водителя — не имена пассажиров.
            context.user_data["ap_open"] = False
        if not added:
            return
        try:
            await self._hdb(HD.log_hotel_add, tg, driver_name or "", added)
            links = await self._hdb(HD.linked_accounts, added)
        except Exception:  # noqa: BLE001
            logger.exception("отели: добавление не записалось в журнал")
            links = {}
        for name, ptg in links.items():
            if ptg == tg:
                continue
            try:
                await context.bot.send_message(
                    chat_id=ptg,
                    text=t("hotel.added_notice", tg_id=ptg, driver=driver_name),
                    reply_markup=InlineKeyboardMarkup(
                        [[_ib(t("btn.not_riding", tg_id=ptg), f"hn:{tg}")]]))
            except Exception:  # noqa: BLE001
                logger.info("отели: пассажир %s не получил уведомление", name)

    # ─────────────────────────── пассажир: опознание ───────────────────────────

    def _site_keyboard(self, uid: int) -> ReplyKeyboardMarkup:
        from db.hotels import SITE_CHOICES

        labels = [label for _, label in SITE_CHOICES] + [button("btn.site_other", uid)]
        rows = [labels[i:i + 2] for i in range(0, len(labels), 2)]
        return ReplyKeyboardMarkup(rows + [[button("btn.cancel", uid)]],
                                   resize_keyboard=True, one_time_keyboard=True)

    def _hotel_keyboard(self, uid: int, names: list[str]) -> ReplyKeyboardMarkup:
        rows = [names[i:i + 2] for i in range(0, len(names), 2)]
        return ReplyKeyboardMarkup(
            rows + [[button("btn.hotel_none", uid)], [button("btn.cancel", uid)]],
            resize_keyboard=True, one_time_keyboard=True)

    async def _hotel_search_known(self, update, context) -> tuple[Optional[int], bool]:
        """Водитель или привязанный: объект и отель уже известны — сразу
        выдача. → (состояние или None, знаем ли человека). None — дальше
        по-старому; кого знаем, тому кнопка «🏨 По отелю» не нужна."""
        uid = update.effective_user.id
        from db import hotels as HD

        try:
            me = await self._hdb(HD.whoami, uid)
            stay = await self._hdb(HD.stay_of, me.person_id, _today()) if me else None
        except Exception:  # noqa: BLE001
            logger.warning("отели: опознание не удалось", exc_info=True)
            return None, False
        if not me:
            return None, False
        # Кого знаем по базе, тот сотрудник: имя для старого поиска не нужно.
        context.bot_data.setdefault("verified_searchers", set()).add(uid)
        if not stay:
            return None, True
        await self._hotel_note_site(context, update, me.full_name, me.site, HD.SITE)
        await self._hotel_results(update, context, me.person_id, me.full_name, stay)
        return await self._search_ask_mode(
            update, context, text=t("hsearch.or_city", tg_id=uid)), True

    async def _hotel_identify_start(self, update, context, name: str) -> Optional[int]:
        """После имени — вопрос об объекте. None — человека нет в базе."""
        uid = update.effective_user.id
        from db import hotels as HD

        try:
            person = await self._hdb(HD.person_by_name, name)
            blocked = await self._hdb(HD.link_blocked, uid) if person else False
        except Exception:  # noqa: BLE001
            logger.warning("отели: имя не проверилось", exc_info=True)
            return None
        if not person:
            return None
        if blocked:
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.blocked", tg_id=uid))
        context.user_data["hs"] = {"pid": person.person_id, "name": person.full_name,
                                   "site": person.site}
        await self._reply(update, t("hsearch.ask_site", tg_id=uid),
                          reply_markup=self._site_keyboard(uid))
        return ST_HOTEL_SITE

    async def hotel_site(self, update, context):
        uid = update.effective_user.id
        txt = (update.effective_message.text or "").strip()
        st = context.user_data.get("hs")
        if not st:
            return await self._search_ask_mode(update, context)
        from db import hotels as HD

        site = next((sid for sid, label in HD.SITE_CHOICES
                     if txt.casefold() == label.casefold()), None)
        if site is None and not is_button(txt, "btn.site_other"):
            await self._reply(update, t("hsearch.site_again", tg_id=uid),
                              reply_markup=self._site_keyboard(uid))
            return ST_HOTEL_SITE
        if site != HD.SITE:
            context.user_data.pop("hs", None)
            if site and st.get("site") == HD.SITE:
                await self._hotel_note_site(context, update, st["name"], st.get("site"), site)
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.other_site", tg_id=uid))

        try:
            owner = await self._hdb(HD.link_owner, st["pid"])
            stay = await self._hdb(HD.stay_of, st["pid"], _today())
            hotels = await self._hdb(HD.site_hotels)
        except Exception:  # noqa: BLE001
            logger.warning("отели: проверка объекта не удалась", exc_info=True)
            context.user_data.pop("hs", None)
            return await self._search_ask_mode(update, context)

        if owner is not None and owner != uid:
            await self._hotel_conflict(update, context, st, owner)
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.conflict", tg_id=uid))
        if not stay:
            context.user_data.pop("hs", None)
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.no_stay", tg_id=uid))
        await self._hotel_note_site(context, update, st["name"], st.get("site"), HD.SITE)
        st["hotels"] = {name: hid for hid, name in hotels}
        await self._reply(update, t("hsearch.ask_hotel", tg_id=uid),
                          reply_markup=self._hotel_keyboard(uid, [n for _, n in hotels]))
        return ST_HOTEL_PICK

    async def _hotel_conflict(self, update, context, st: dict, owner: int) -> None:
        from db import hotels as HD

        try:
            await self._hdb(HD.log_attempt, update.effective_user.id, st["pid"],
                            st["name"], "conflict")
        except Exception:  # noqa: BLE001
            logger.warning("отели: попытка не записалась", exc_info=True)
        await self.log_admin(context, "⚠️ Назвался чужим именем",
                             f"{st['name']} уже привязан к tg={owner}", update)
        context.user_data.pop("hs", None)

    async def hotel_pick(self, update, context):
        uid = update.effective_user.id
        txt = (update.effective_message.text or "").strip()
        st = context.user_data.get("hs")
        if not st or "hotels" not in st:
            return await self._search_ask_mode(update, context)
        from db import hotels as HD

        names = list(st["hotels"])
        if is_button(txt, "btn.hotel_none"):
            context.user_data.pop("hs", None)
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.not_listed", tg_id=uid))
        hid = next((h for n, h in st["hotels"].items() if n.casefold() == txt.casefold()), None)
        if hid is None:
            await self._reply(update, t("hsearch.pick_hotel_again", tg_id=uid),
                              reply_markup=self._hotel_keyboard(uid, names))
            return ST_HOTEL_PICK

        try:
            if await self._hdb(HD.link_blocked, uid):
                context.user_data.pop("hs", None)
                return await self._search_ask_mode(update, context,
                                                   text=t("hsearch.blocked", tg_id=uid))
            stay = await self._hdb(HD.stay_of, st["pid"], _today())
            if stay and stay.hotel_id == hid:
                linked = await self._hdb(HD.link, uid, st["pid"])
            else:
                linked = None
                await self._hdb(HD.log_attempt, uid, st["pid"], st["name"], "wrong_hotel")
                blocked = await self._hdb(HD.link_blocked, uid)
        except Exception:  # noqa: BLE001
            logger.warning("отели: проверка отеля не удалась", exc_info=True)
            context.user_data.pop("hs", None)
            return await self._search_ask_mode(update, context)

        if linked is None:
            if blocked:
                context.user_data.pop("hs", None)
                await self.log_admin(context, "⚠️ Промахи с отелем",
                                     f"назвался {st['name']}, два раза не тот отель", update)
                return await self._search_ask_mode(update, context,
                                                   text=t("hsearch.blocked", tg_id=uid))
            await self._reply(update, t("hsearch.wrong_hotel", tg_id=uid),
                              reply_markup=self._hotel_keyboard(uid, names))
            return ST_HOTEL_PICK
        if not linked:
            owner = await self._hdb(HD.link_owner, st["pid"])
            await self._hotel_conflict(update, context, st, owner or 0)
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.conflict", tg_id=uid))

        context.user_data.pop("hs", None)
        await self.log_admin(context, "🔗 Аккаунт привязан",
                             f"{st['name']} — {stay.hotel_name}", update)
        await self._reply(update, t("hsearch.linked", tg_id=uid, name=st["name"]))
        await self._hotel_results(update, context, st["pid"], st["name"], stay)
        return await self._search_ask_mode(update, context, text=t("hsearch.or_city", tg_id=uid))

    # ─────────────────────────── пассажир: выдача ───────────────────────────

    async def _hotel_results(self, update, context, person_id: int, name: str, stay) -> None:
        uid = update.effective_user.id
        from db import hotels as HD

        hits = await self._hdb(HD.hotel_drivers, person_id, _today())
        active = {int(d.tg_id): d for d in
                  await asyncio.to_thread(self.sheets.all_active_drivers) if d.tg_id}
        try:
            counts = await asyncio.to_thread(self.sheets.carpool_counts)
        except Exception:  # noqa: BLE001
            counts = {}
        viewer_drives = uid in active
        riding = (None if viewer_drives else
                  await asyncio.to_thread(self.sheets.find_driver_for_passenger, name))

        cards = []
        for h in hits:
            d = active.get(h.telegram_id)
            if d is None or h.telegram_id == uid:
                continue
            taken = counts.get(h.telegram_id, 0)
            card = self._driver_card(d, viewer_id=uid, taken=taken, show_phone=False)
            if not h.same_hotel:
                card += f"\n📍 {h.hotel_name}"
            cards.append((not h.same_hotel, taken >= MAX_PASSENGERS, card, h, d))
        cards.sort(key=lambda c: (c[0], c[1]))
        cards = cards[:MAX_CARDS]

        if not cards:
            await self._reply(update, t("hsearch.none", tg_id=uid))
            return

        parts = [t("hsearch.header", tg_id=uid, hotel=stay.hotel_name),
                 "\n\n".join(c[2] for c in cards)]
        buttons = []
        if riding:
            parts.append(t("hsearch.riding", tg_id=uid, driver=riding[1],
                           button=button("btn.leave_carpool", uid)))
        elif not viewer_drives:
            buttons = [[_ib(t("btn.hreq_ask", tg_id=uid, name=d.name), f"rq:{h.person_id}")]
                       for _, full, _, h, d in cards if not full]
            if buttons:
                parts.append(t("hsearch.request_hint", tg_id=uid))
        date_line = self._hotels_date_line(uid)
        if date_line:
            parts.append(date_line)
        await self._reply(update, "\n\n".join(parts),
                          reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)

    # ─────────────────────────── «🙋 Попроситься» ───────────────────────────

    async def _rq_callback(self, update, context, parts: list[str]) -> None:
        q = update.callback_query
        uid = q.from_user.id
        await q.answer()
        if len(parts) < 2 or not parts[1].isdigit():
            return
        driver_pid = int(parts[1])
        from db import hotels as HD

        me = await self._hdb(HD.whoami, uid)
        if not me:
            await self._reply(update, t("hreq.need_link", tg_id=uid,
                                        button=button("btn.find_driver", uid)))
            return
        if await asyncio.to_thread(self.sheets.get_driver, uid):
            await self._reply(update, t("hreq.you_drive", tg_id=uid))
            return
        day = _today()
        stay = await self._hdb(HD.stay_of, me.person_id, day)
        # Кнопку можно подделать: водителя сверяем с выдачей заново.
        hit = next((h for h in (await self._hdb(HD.hotel_drivers, me.person_id, day)
                                if stay else [])
                    if h.person_id == driver_pid), None)
        driver = await asyncio.to_thread(self.sheets.get_driver, hit.telegram_id) if hit else None
        if driver is None:
            await self._reply(update, t("hreq.not_available", tg_id=uid))
            return
        riding = await asyncio.to_thread(self.sheets.find_driver_for_passenger, me.full_name)
        if riding:
            await self._reply(update, t("hsearch.riding", tg_id=uid, driver=riding[1],
                                        button=button("btn.leave_carpool", uid)))
            return
        refusal = await self._hdb(HD.request_refusal, me.person_id, driver_pid)
        if refusal:
            await self._reply(update, t(refusal, tg_id=uid))
            return

        dtg = hit.telegram_id
        rid = await self._hdb(HD.request_create, me.person_id, uid, driver_pid, dtg)
        try:
            msg = await context.bot.send_message(
                chat_id=dtg,
                text=t("hreq.to_driver", tg_id=dtg, passenger=me.full_name,
                       shift=self._person_shift_label(me.shift, dtg), hotel=stay.hotel_name),
                reply_markup=self._rq_driver_keyboard(dtg, rid))
            await self._hdb(HD.request_set_message, rid, msg.message_id)
        except Exception:  # noqa: BLE001
            logger.info("отели: запрос %s не доставлен водителю %s", rid, dtg)
            await self._hdb(HD.request_close, rid, "failed")
            await self._reply(update, t("hreq.failed_delivery", tg_id=uid))
            return
        await self._reply(update, t("hreq.sent", tg_id=uid, driver=driver.name))
        await self.log_admin(context, "🙋 Просится в машину",
                             f"{me.full_name} → {driver.name} ({stay.hotel_name})", update)

    def _rq_driver_keyboard(self, dtg: int, rid: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[
            _ib(t("btn.hotel_confirm", tg_id=dtg), f"ra:{rid}:y"),
            _ib(t("btn.hreq_no", tg_id=dtg), f"ra:{rid}:n")]])

    async def _ra_callback(self, update, context, parts: list[str]) -> None:
        q = update.callback_query
        uid = q.from_user.id
        if len(parts) < 3 or not parts[1].isdigit() or parts[2] not in ("y", "n"):
            await q.answer()
            return
        rid, yes = int(parts[1]), parts[2] == "y"
        from db import hotels as HD

        req = await self._hdb(HD.request_get, rid)
        if req is None or req.driver_tg != uid:
            await q.answer(t("hreq.not_yours", tg_id=uid), show_alert=True)
            return
        # Закрываем до записи: второе нажатие (или ответ с другого устройства)
        # найдёт запрос уже закрытым и ничего не добавит дважды.
        if not await self._hdb(HD.request_close, rid, "accepted" if yes else "declined"):
            await q.answer(t("hreq.closed", tg_id=uid), show_alert=True)
            try:
                await q.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return
        await q.answer()
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception:  # noqa: BLE001
            pass

        ptg = req.passenger_tg
        if not yes:
            await self._reply(update, t("hreq.declined_done", tg_id=uid,
                                        passenger=req.passenger_name))
            await self._send_quiet(context, ptg, t("hreq.declined", tg_id=ptg,
                                                   driver=req.driver_name,
                                                   button=button("btn.find_driver", ptg)))
            await self.log_admin(context, "🙋 Отказ", f"{req.driver_name} ✗ {req.passenger_name}",
                                 update)
            return

        _, added, driver_name = await self._add_names(update, context, uid,
                                                      [req.passenger_name], source="request")
        if added:
            await self._send_quiet(context, ptg, t("hreq.accepted", tg_id=ptg,
                                                   driver=driver_name or req.driver_name))
        else:
            await self._hdb(HD.request_close, rid, "failed", from_status="accepted")
            await self._send_quiet(context, ptg, t("hreq.add_failed", tg_id=ptg,
                                                   driver=req.driver_name))

    async def _send_quiet(self, context, chat_id: int, text: str, **kwargs) -> bool:
        try:
            await context.bot.send_message(chat_id=chat_id, text=text, **kwargs)
            return True
        except Exception:  # noqa: BLE001
            logger.info("отели: сообщение %s не доставлено", chat_id)
            return False

    async def hotel_requests_job(self, context) -> None:
        """Раз в 15 минут: напомнить водителю через 6 часов, закрыть через сутки."""
        if not await self._hotels_ready():
            return
        from db import hotels as HD

        try:
            remind, expired = await self._hdb(HD.requests_due)
        except Exception:  # noqa: BLE001
            logger.exception("отели: запросы не проверились")
            return
        for r in remind:
            await self._send_quiet(context, r.driver_tg,
                                   t("hreq.reminder", tg_id=r.driver_tg, passenger=r.passenger_name),
                                   reply_markup=self._rq_driver_keyboard(r.driver_tg, r.id))
        for r in expired:
            await self._send_quiet(context, r.passenger_tg,
                                   t("hreq.expired", tg_id=r.passenger_tg, driver=r.driver_name))
            if r.driver_message_id:
                try:
                    await context.bot.edit_message_reply_markup(
                        chat_id=r.driver_tg, message_id=r.driver_message_id, reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass

    # ─────────────────────────── «🙅 Я с ним не езжу» ───────────────────────────

    async def _hn_callback(self, update, context, parts: list[str]) -> None:
        q = update.callback_query
        uid = q.from_user.id
        await q.answer()
        if len(parts) < 2 or not parts[1].isdigit():
            return
        driver_tg = int(parts[1])
        from db import hotels as HD

        me = await self._hdb(HD.whoami, uid)
        found = (await asyncio.to_thread(self.sheets.find_driver_for_passenger, me.full_name)
                 if me else None)
        if not found or int(found[0]) != driver_tg:
            await q.edit_message_text(t("hotel.not_riding_stale", tg_id=uid))
            return
        hit = await asyncio.to_thread(self.sheets.unlink_passenger_everywhere,
                                      me.full_name, except_tgid=0)
        if hit is None:
            await q.edit_message_text(t("hotel.not_riding_stale", tg_id=uid))
            return
        await q.edit_message_text(t("hotel.not_riding_done", tg_id=uid, driver=found[1]))
        await self._notify_driver_unlinked(context, driver_tg, "leave.driver_notice",
                                           passenger=me.full_name)
        await self.log_admin(context, "🙅 Не ездит с водителем",
                             f"{me.full_name} ← {found[1]} (добавлен из отеля)", update)

    # ─────────────────────────── админ ───────────────────────────

    async def tg_unlink_command(self, update, context) -> None:
        """Снять привязку аккаунта к имени. /tg_unlink <имя>"""
        uid = update.effective_user.id
        if uid not in self.config.ADMIN_USER_IDS:
            return
        name = " ".join(context.args or []).strip()
        if not name:
            await self._reply(update, "/tg_unlink <имя>\n\nСнимает привязку Telegram-аккаунта"
                                      " к человеку (поиск по отелям). Человек сможет назваться"
                                      " заново, проверившись своим отелем.")
            return
        from db import hotels as HD

        try:
            hit = await self._hdb(HD.revoke_link, name, f"admin:{uid}")
        except Exception as e:  # noqa: BLE001
            logger.exception("tg_unlink failed")
            await self._reply(update, f"❌ Ошибка: {e}")
            return
        if not hit:
            await self._reply(update, f"У «{name}» привязки нет.")
            return
        await self.log_admin(context, "🔗 Привязка снята", f"{hit[0]} (tg={hit[1]})", update)
        await self._reply(update, f"✅ Привязка «{hit[0]}» к tg={hit[1]} снята.")

    # ─────────────────────────── маршрутизация ───────────────────────────

    async def hotel_callback(self, update, context) -> None:
        """Все инлайн-кнопки отелей: hp — выбор водителем, rq — попроситься,
        ra — ответ водителя, hn — «я с ним не езжу»."""
        q = update.callback_query
        parts = (q.data or "").split(":")
        route = {"hp": self._hp_callback, "rq": self._rq_callback,
                 "ra": self._ra_callback, "hn": self._hn_callback}.get(parts[0])
        if route is None:
            await q.answer()
            return
        try:
            await route(update, context, parts)
        except Exception:
            logger.exception("отели: кнопка %s упала", q.data)
            try:
                await q.answer()
            except Exception:  # noqa: BLE001
                pass
            await self._reply(update, t("generic.error", tg_id=q.from_user.id))
