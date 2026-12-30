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

Номер комнаты никому не показываем, названия чужих отелей — тоже (по ним
проходят проверку личности). Остров и материк — разные районы.

Защита от «призраков» (ревью 12/29) привязана к данным, а не к экрану: кого
бот показал водителю в списке, тот и вписанный руками считается добавлением
из отеля — лимит недели, пометка 🏨 админу, «🙅 Я с ним не езжу» пассажиру.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date, datetime, timezone
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.error import BadRequest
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
_STATE_TTL = 2 * 3600  # список галочек и опознание старше — устарели
_TG_LIMIT = 4000    # Telegram режет сообщения на 4096


def _today() -> date:
    from db.capture import today_in_business_tz

    return today_in_business_tz()


def _ib(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data)


def _fresh(state: Optional[dict]) -> bool:
    return bool(state) and time.time() - state.get("at", 0) < _STATE_TTL


async def _safe_edit(q, text: Optional[str] = None, markup=None) -> None:
    """Правка сообщения с кнопкой. «Message is not modified» (двойное нажатие,
    та же страница) — не ошибка: Telegram отвечает так на правку без изменений."""
    try:
        if text is None:
            await q.edit_message_reply_markup(reply_markup=markup)
        else:
            await q.edit_message_text(text, reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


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
        """Объект в базе не совпал с проверенным отелем — админу, раз в сутки.
        Зовётся только для опознанных: слова анонима фактом не считаем."""
        if in_db == said or not self._throttle(context, f"hsite:{name}", 24 * 3600):
            return
        await self.log_admin(context, "🏨 Объект не совпал",
                             f"{name}: в базе {in_db or '—'}, живёт в отеле {said}", update)

    async def _linked_elsewhere(self, name: str, uid: int) -> bool:
        """Имя привязано к другому аккаунту — открепить его отсюда нельзя
        (поток «🚶»: раньше любого можно было открепить, назвав его имя)."""
        if not await self._hotels_ready():
            return False
        from db import hotels as HD

        try:
            person = await self._hdb(HD.person_by_name, name)
            owner = await self._hdb(HD.link_owner, person.person_id) if person else None
        except Exception:  # noqa: BLE001
            logger.warning("отели: проверка привязки не удалась", exc_info=True)
            return False
        return owner is not None and owner != uid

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

    async def _hp_load(self, update, context, area: bool) -> bool:
        """Собрать список заново. False — показывать нечего, человеку уже ответили."""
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
            return False

        dp = await asyncio.to_thread(self.sheets.get_driver_passengers, tg)
        have = list(dp.passengers) if dp else []
        free = MAX_PASSENGERS - len(have)
        left = HD.HOTEL_ADDS_PER_WEEK - await self._hdb(HD.hotel_adds_used, tg)
        if free <= 0:
            await self._reply(update, t("hotel.car_full", tg_id=tg, max=MAX_PASSENGERS))
            return False
        if left <= 0:
            await self._reply(update, t("hotel.limit_reached", tg_id=tg,
                                        limit=HD.HOTEL_ADDS_PER_WEEK))
            return False

        cands = await self._hdb(HD.driver_candidates, me.person_id, tg, day, area=area)
        # Водителей в пассажиры не предлагаем; уже вписанных — тоже.
        drivers = await asyncio.to_thread(self.sheets.all_active_drivers)
        skip = {normalize_sorted(d.name) for d in drivers} | {normalize_sorted(n) for n in have}
        cands = [c for c in cands if normalize_sorted(c.full_name) not in skip]
        await self._hdb(HD.log_list_shown, tg, [c.full_name for c in cands])

        old = context.user_data.get("hp") or {}
        free_c = [c for c in cands if not c.taken_by]
        context.user_data["hp"] = {
            "names": [c.full_name for c in free_c],
            "flags": ["🛏" if c.roommate else "🆕" if c.new else "" for c in free_c],
            "taken": [[c.full_name, c.taken_by] for c in cands if c.taken_by],
            "chosen": list(old.get("chosen", [])) if old.get("driver") == tg else [],
            "page": 0,
            "cap": min(free, left),
            "area": area,
            "hotel": stay.hotel_name,
            "shift": me.shift,
            "driver": tg,
            # Номер версии в каждой кнопке: галочка из старого сообщения не
            # отметит того, кто теперь стоит на этом месте в новом списке.
            "ver": (old.get("ver", 0) + 1) % 1000,
            "at": time.time(),
        }
        return True

    def _hp_view(self, tg: int, st: dict):
        names, chosen, v = st["names"], st["chosen"], st["ver"]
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
            rows.append([_ib(label, f"hp:t:{v}:{i}")])
        nav = []
        if st["page"] > 0:
            nav.append(_ib("◀️", f"hp:pg:{v}:{st['page'] - 1}"))
        if start + PAGE < len(names):
            nav.append(_ib("▶️", f"hp:pg:{v}:{st['page'] + 1}"))
        if nav:
            rows.append(nav)
        rows.append([_ib(t("btn.hotel_own", tg_id=tg), "hp:hotel") if st["area"]
                     else _ib(t("btn.hotel_area", tg_id=tg), "hp:area")])
        rows.append([_ib(t("btn.hotel_done", tg_id=tg, n=len(chosen)), "hp:done"),
                     _ib(t("btn.hotel_cancel", tg_id=tg), "hp:x")])
        return "\n\n".join(parts)[:_TG_LIMIT], InlineKeyboardMarkup(rows)

    async def _hp_show(self, update, context, *, new_message: bool = False) -> None:
        q = update.callback_query
        st = context.user_data.get("hp")
        if not st:
            return
        text, markup = self._hp_view(q.from_user.id, st)
        if new_message:
            await self._reply(update, text, reply_markup=markup)
        else:
            await _safe_edit(q, text, markup)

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
                await _safe_edit(q, None, None)
            except Exception:  # noqa: BLE001
                pass
            context.user_data.pop("hp", None)
            if await self._hp_load(update, context, area=False):
                await self._hp_show(update, context, new_message=True)
            return

        stale = not _fresh(st) or st.get("driver") != tg
        if not stale and action in ("t", "pg"):
            stale = len(parts) < 4 or parts[2] != str(st["ver"]) or not parts[3].isdigit()
        if stale:
            await q.answer(t("hotel.stale", tg_id=tg, button=button("btn.add_passengers", tg)),
                           show_alert=True)
            return

        if action in ("area", "hotel"):
            await q.answer()
            if await self._hp_load(update, context, area=(action == "area")):
                await self._hp_show(update, context)
        elif action == "pg":
            await q.answer()
            page = int(parts[3])
            if page * PAGE < max(1, len(st["names"])):
                st["page"] = page
                await self._hp_show(update, context)
        elif action == "t":
            i = int(parts[3])
            if not i < len(st["names"]):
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
            await _safe_edit(
                q, t("hotel.confirm", tg_id=tg, names="\n".join(f"• {n}" for n in st["chosen"])),
                InlineKeyboardMarkup([[
                    _ib(t("btn.hotel_confirm", tg_id=tg), "hp:ok"),
                    _ib(t("btn.hotel_back", tg_id=tg), "hp:back")]]))
        elif action == "back":
            await q.answer()
            await self._hp_show(update, context)
        elif action == "x":
            await q.answer()
            context.user_data.pop("hp", None)
            await _safe_edit(q, t("hotel.cancelled", tg_id=tg))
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
            await _safe_edit(q, t("hotel.limit_reached", tg_id=tg, limit=HD.HOTEL_ADDS_PER_WEEK))
            return
        await _safe_edit(q, t("hotel.adding", tg_id=tg))
        try:
            nxt, _added, _driver = await self._add_names(update, context, tg, names,
                                                         source="hotel")
        finally:
            # «⏳ Добавляю…» не остаётся висеть: в сообщении — кого отправили,
            # итог (кого добавили, кого нет и почему) — ответом ниже.
            await _safe_edit(q, "\n".join(f"• {n}" for n in names))
        if nxt == ConversationHandler.END:
            # Приглашение «впиши имена» закрыто выбором из отеля: следующий
            # текст водителя — не имена пассажиров.
            context.user_data["ap_open"] = False
        if len(names) < len(st["chosen"]):
            await self._reply(update, t("hotel.limit_reached", tg_id=tg,
                                        limit=HD.HOTEL_ADDS_PER_WEEK))

    async def _hotel_after_add(self, context, update, tg: int, driver_name: str,
                               added: list[str], source: str) -> None:
        """После любой записи пассажиров: что из этого — добавления из отеля.

        list — отмечены галочками; text — вписаны руками, но бот показывал их
        этому водителю в списке отеля за 7 дней; request — приняты по «🙋».
        Все три идут в лимит недели и с пометкой 🏨 к админу; привязанному
        пассажиру из списка — «тебя добавил X» с «🙅 Я с ним не езжу».
        """
        if not added or source not in ("hotel", "text", "request"):
            return
        if not await self._hotels_ready():
            return
        from db import hotels as HD

        via = {"hotel": "list", "text": "typed", "request": "request"}[source]
        try:
            names = (await self._hdb(HD.shown_recently, tg, added)
                     if via == "typed" else list(added))
            if not names:
                return
            await self._hdb(HD.log_hotel_add, tg, driver_name or "", names, via)
            links = await self._hdb(HD.linked_accounts, names)
        except Exception:  # noqa: BLE001
            logger.exception("отели: добавление не записалось в журнал")
            return
        if via == "typed":
            await self.log_admin(context, "🏨 Вписаны из списка отеля руками",
                                 f"{driver_name}: {', '.join(names)}", update)
        for name, ptg in links.items():
            if ptg == tg:
                await self.log_admin(context, "⚠️ Водитель привязан к пассажиру",
                                     f"{driver_name} (tg={tg}) привязан как {name}", update)
                continue
            if via == "request":
                continue          # просил сам — уведомление о принятии уходит отдельно
            await self._send_quiet(
                context, ptg, t("hotel.added_notice", tg_id=ptg, driver=driver_name),
                reply_markup=InlineKeyboardMarkup(
                    [[_ib(t("btn.not_riding", tg_id=ptg), f"hn:{tg}")]]))

    # ─────────────────────────── пассажир: опознание ───────────────────────────

    def _site_keyboard(self, uid: int) -> ReplyKeyboardMarkup:
        from db.hotels import SITE_CHOICES

        labels = [label for _, label in SITE_CHOICES] + [button("btn.site_other", uid)]
        rows = [labels[i:i + 2] for i in range(0, len(labels), 2)]
        return ReplyKeyboardMarkup(rows + [[button("btn.cancel", uid)]],
                                   resize_keyboard=True, one_time_keyboard=True)

    def _hotel_keyboard(self, uid: int, labels: list[str]) -> ReplyKeyboardMarkup:
        rows = [labels[i:i + 2] for i in range(0, len(labels), 2)]
        return ReplyKeyboardMarkup(
            rows + [[button("btn.hotel_none", uid)], [button("btn.cancel", uid)]],
            resize_keyboard=True, one_time_keyboard=True)

    @staticmethod
    def _hotel_labels(hotels: list[tuple]) -> dict[str, int]:
        """Подпись кнопки → id. Одинаковые названия различаются городом,
        иначе жилец «скрытого» отеля не прошёл бы проверку никогда."""
        names = [h[1] for h in hotels]
        out: dict[str, int] = {}
        for hid, name, city in hotels:
            label = name if names.count(name) == 1 else f"{name} ({city or hid})"
            while label in out:
                label += " ·"
            out[label] = hid
        return out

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
        await self._hotel_results_safe(update, context, me.person_id, me.full_name, stay)
        return await self._search_ask_mode(
            update, context, text=t("hsearch.or_city", tg_id=uid)), True

    async def _hotel_identify_start(self, update, context, name: str) -> Optional[int]:
        """После имени — вопрос об объекте. None — дальше обычный поиск:
        человека нет в базе или аккаунт уже знаем (водитель, привязан) —
        второй личности у аккаунта не бывает."""
        uid = update.effective_user.id
        from db import hotels as HD

        try:
            if await self._hdb(HD.whoami, uid):
                return None
            person = await self._hdb(HD.person_by_name, name)
            blocked = person is not None and (
                await self._hdb(HD.link_blocked, uid)
                or await self._hdb(HD.person_link_blocked, person.person_id))
        except Exception:  # noqa: BLE001
            logger.warning("отели: имя не проверилось", exc_info=True)
            return None
        if not person:
            return None
        if blocked:
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.blocked", tg_id=uid))
        context.user_data["hs"] = {"pid": person.person_id, "name": person.full_name,
                                   "site": person.site, "at": time.time()}
        await self._reply(update, t("hsearch.ask_site", tg_id=uid),
                          reply_markup=self._site_keyboard(uid))
        return ST_HOTEL_SITE

    async def hotel_site(self, update, context):
        uid = update.effective_user.id
        txt = (update.effective_message.text or "").strip()
        st = context.user_data.get("hs")
        if not _fresh(st):
            context.user_data.pop("hs", None)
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
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.other_site", tg_id=uid))

        # Выбор отеля показываем всем одинаково — есть у имени бронь или нет:
        # по ответу бота нельзя узнать, живёт ли человек в отеле. Само имя
        # считается попыткой: больше трёх разных имён за сутки — пауза.
        try:
            hotels = await self._hdb(HD.site_hotels)
            await self._hdb(HD.log_attempt, uid, st["pid"], st["name"], "shown")
        except Exception:  # noqa: BLE001
            logger.warning("отели: список отелей не прочитался", exc_info=True)
            context.user_data.pop("hs", None)
            return await self._search_ask_mode(update, context)
        st["hotels"] = self._hotel_labels(hotels)
        await self._reply(update, t("hsearch.ask_hotel", tg_id=uid),
                          reply_markup=self._hotel_keyboard(uid, list(st["hotels"])))
        return ST_HOTEL_PICK

    async def _hotel_conflict(self, update, context, st: dict, detail: str) -> None:
        from db import hotels as HD

        uid = update.effective_user.id
        try:
            await self._hdb(HD.log_attempt, uid, st["pid"], st["name"], "conflict")
        except Exception:  # noqa: BLE001
            logger.warning("отели: попытка не записалась", exc_info=True)
        if self._throttle(context, f"hconf:{uid}:{st['pid']}", 24 * 3600):
            await self.log_admin(context, "⚠️ Назвался чужим именем",
                                 f"{st['name']}: {detail}", update)
        context.user_data.pop("hs", None)

    async def hotel_pick(self, update, context):
        uid = update.effective_user.id
        txt = (update.effective_message.text or "").strip()
        st = context.user_data.get("hs")
        if not _fresh(st) or "hotels" not in st:
            context.user_data.pop("hs", None)
            return await self._search_ask_mode(update, context)
        from db import hotels as HD

        labels = list(st["hotels"])
        if is_button(txt, "btn.hotel_none"):
            context.user_data.pop("hs", None)
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.not_listed", tg_id=uid))
        hid = next((h for n, h in st["hotels"].items() if n.casefold() == txt.casefold()), None)
        if hid is None:
            await self._reply(update, t("hsearch.pick_hotel_again", tg_id=uid),
                              reply_markup=self._hotel_keyboard(uid, labels))
            return ST_HOTEL_PICK

        pid = st["pid"]
        try:
            if (await self._hdb(HD.link_blocked, uid)
                    or await self._hdb(HD.person_link_blocked, pid)):
                context.user_data.pop("hs", None)
                return await self._search_ask_mode(update, context,
                                                   text=t("hsearch.blocked", tg_id=uid))
            stay = await self._hdb(HD.stay_of, pid, _today())
            right = stay is not None and stay.hotel_id == hid
            owner = await self._hdb(HD.link_owner, pid) if right else None
            if right and owner is not None and owner != uid:
                linked = None
            elif right:
                linked = await self._hdb(HD.link, uid, pid)
            else:
                await self._hdb(HD.log_attempt, uid, pid, st["name"], "wrong_hotel")
                acc_blocked = await self._hdb(HD.link_blocked, uid)
                name_blocked = await self._hdb(HD.person_link_blocked, pid)
        except Exception:  # noqa: BLE001
            logger.warning("отели: проверка отеля не удалась", exc_info=True)
            context.user_data.pop("hs", None)
            return await self._search_ask_mode(update, context)

        if not right:
            if acc_blocked or name_blocked:
                context.user_data.pop("hs", None)
                await self.log_admin(
                    context, "⚠️ Промахи с отелем",
                    f"назвался {st['name']}: не тот отель"
                    + (" — имя заморожено на сутки (промахи с разных аккаунтов)"
                       if name_blocked else ""), update)
                return await self._search_ask_mode(update, context,
                                                   text=t("hsearch.blocked", tg_id=uid))
            await self._reply(update, t("hsearch.wrong_hotel", tg_id=uid),
                              reply_markup=self._hotel_keyboard(uid, labels))
            return ST_HOTEL_PICK
        if not linked:
            # Отель угадан, а имя уже за другим аккаунтом (или этот аккаунт
            # уже чей-то) — сильный сигнал, админу.
            detail = (f"уже привязан к tg={owner}" if owner is not None
                      else "этот аккаунт уже привязан к другому человеку")
            await self._hotel_conflict(update, context, st, detail)
            return await self._search_ask_mode(update, context,
                                               text=t("hsearch.conflict", tg_id=uid))

        context.user_data.pop("hs", None)
        await self.log_admin(context, "🔗 Аккаунт привязан", st["name"], update)
        await self._hotel_note_site(context, update, st["name"], st.get("site"), HD.SITE)
        await self._reply(update, t("hsearch.linked", tg_id=uid, name=st["name"]))
        await self._hotel_results_safe(update, context, pid, st["name"], stay)
        return await self._search_ask_mode(update, context, text=t("hsearch.or_city", tg_id=uid))

    # ─────────────────────────── пассажир: выдача ───────────────────────────

    async def _hotel_results_safe(self, update, context, person_id, name, stay) -> None:
        """Выдача не должна оставить человека без ответа: сбой — и дальше
        обычный поиск по городу и штату."""
        try:
            await self._hotel_results(update, context, person_id, name, stay)
        except Exception:  # noqa: BLE001
            logger.exception("отели: выдача водителей не собралась")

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
                # Какой именно отель — не пишем: по названиям отелей проходят
                # проверку личности (ревью 12/29).
                card += "\n📍 " + t("hsearch.nearby", tg_id=uid)
            cards.append((not h.same_hotel, taken >= MAX_PASSENGERS, card, h, d))
        cards.sort(key=lambda c: (c[0], c[1]))
        cards = cards[:MAX_CARDS]

        if not cards:
            await self._reply(update, t("hsearch.none", tg_id=uid))
            return

        tail = []
        buttons = []
        if riding:
            tail.append(t("hsearch.riding", tg_id=uid, driver=riding[1],
                          button=button("btn.leave_carpool", uid)))
        elif not viewer_drives:
            buttons = [[_ib(t("btn.hreq_ask", tg_id=uid, name=d.name), f"rq:{h.person_id}")]
                       for _, full, _, h, d in cards if not full]
            if buttons:
                tail.append(t("hsearch.request_hint", tg_id=uid))
        date_line = self._hotels_date_line(uid)
        if date_line:
            tail.append(date_line)

        # Карточки — пачками до лимита Telegram, кнопки — под последней.
        chunks, cur = [], t("hsearch.header", tg_id=uid, hotel=stay.hotel_name)
        for block in [c[2] for c in cards] + tail:
            if len(cur) + 2 + len(block) > _TG_LIMIT:
                chunks.append(cur)
                cur = block[:_TG_LIMIT]
            else:
                cur += "\n\n" + block
        chunks.append(cur)
        for i, chunk in enumerate(chunks):
            last = i == len(chunks) - 1
            await self._reply(update, chunk, reply_markup=(
                InlineKeyboardMarkup(buttons) if last and buttons else None))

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
                             f"{me.full_name} → {driver.name}", update)

    def _rq_driver_keyboard(self, dtg: int, rid: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[
            _ib(t("btn.hotel_confirm", tg_id=dtg), f"ra:{rid}:y"),
            _ib(t("btn.hreq_no", tg_id=dtg), f"ra:{rid}:n")]])

    async def _drop_request_buttons(self, context, reqs) -> None:
        for r in reqs:
            if r and r.driver_message_id:
                try:
                    await context.bot.edit_message_reply_markup(
                        chat_id=r.driver_tg, message_id=r.driver_message_id, reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass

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

        async def closed() -> None:
            await q.answer(t("hreq.closed", tg_id=uid), show_alert=True)
            try:
                await _safe_edit(q, None, None)
            except Exception:  # noqa: BLE001
                pass

        if req.status != "pending":
            await closed()
            return
        ptg = req.passenger_tg

        if yes:
            # Просил ли ещё тот, за кого просили: привязку могли снять.
            me = await self._hdb(HD.whoami, ptg)
            if me is None or me.person_id != req.passenger_id:
                await self._hdb(HD.request_close, rid, "canceled")
                await closed()
                return
            riding = await asyncio.to_thread(self.sheets.find_driver_for_passenger,
                                             req.passenger_name)
            if riding:
                if await self._hdb(HD.request_close, rid, "canceled"):
                    await q.answer()
                    await _safe_edit(q, None, None)
                    await self._reply(update, t("hreq.already_riding", tg_id=uid,
                                                passenger=req.passenger_name, driver=riding[1]))
                else:
                    await closed()
                return

        # Закрываем до записи: второе нажатие (или ответ с другого устройства)
        # найдёт запрос уже закрытым и ничего не добавит дважды.
        if not await self._hdb(HD.request_close, rid, "accepted" if yes else "declined"):
            await closed()
            return
        await q.answer()
        try:
            await _safe_edit(q, None, None)
        except Exception:  # noqa: BLE001
            pass

        if not yes:
            await self._reply(update, t("hreq.declined_done", tg_id=uid,
                                        passenger=req.passenger_name))
            await self._send_quiet(context, ptg, t("hreq.declined", tg_id=ptg,
                                                   driver=req.driver_name,
                                                   button=button("btn.find_driver", ptg)))
            await self.log_admin(context, "🙋 Отказ", f"{req.driver_name} ✗ {req.passenger_name}",
                                 update)
            return

        try:
            _, added, driver_name = await self._add_names(update, context, uid,
                                                          [req.passenger_name], source="request")
        except Exception:
            logger.exception("отели: запрос %s не записался", rid)
            added, driver_name = [], None
            await self._reply(update, t("generic.error", tg_id=uid))
        if not added:
            await self._hdb(HD.request_close, rid, "failed", from_status="accepted")
            await self._send_quiet(context, ptg, t("hreq.add_failed", tg_id=ptg,
                                                   driver=req.driver_name))
            return
        await self._send_quiet(context, ptg, t("hreq.accepted", tg_id=ptg,
                                               driver=driver_name or req.driver_name))
        others = await self._hdb(HD.request_cancel_others, req.passenger_id, rid)
        await self._drop_request_buttons(context, others)
        since = await self._hdb(HD.link_since, ptg)
        if since is not None and datetime.now(timezone.utc) - since < HD.YOUNG_LINK:
            hours = int((datetime.now(timezone.utc) - since).total_seconds() // 3600)
            await self.log_admin(context, "🙋 Принят по запросу со свежей привязкой",
                                 f"{req.passenger_name} → {req.driver_name}: привязан {hours} ч назад",
                                 update)

    async def _send_quiet(self, context, chat_id: int, text: str, **kwargs) -> bool:
        try:
            await context.bot.send_message(chat_id=chat_id, text=text, **kwargs)
            return True
        except Exception:  # noqa: BLE001
            logger.info("отели: сообщение %s не доставлено", chat_id)
            return False

    async def hotel_requests_job(self, context) -> None:
        """Раз в 15 минут: напомнить водителю через 6 часов, закрыть через сутки.
        Истечение работает и при выключенном поиске: запрос не должен висеть
        неделями и стать принятым, когда поиск включат снова."""
        from db import hotels as HD

        if not HD.enabled():
            return
        try:
            remind, expired = await self._hdb(HD.requests_due)
        except Exception:  # noqa: BLE001
            logger.exception("отели: запросы не проверились")
            return
        on = await self._hotels_ready()
        for r in remind:
            if not on:
                continue
            try:
                riding = await asyncio.to_thread(self.sheets.find_driver_for_passenger,
                                                 r.passenger_name)
            except Exception:  # noqa: BLE001
                riding = None
            if riding:
                # Уже едет с кем-то — напоминать водителю не о чем.
                await self._hdb(HD.request_close, r.id, "canceled")
                await self._drop_request_buttons(context, [r])
                continue
            await self._send_quiet(context, r.driver_tg,
                                   t("hreq.reminder", tg_id=r.driver_tg, passenger=r.passenger_name),
                                   reply_markup=self._rq_driver_keyboard(r.driver_tg, r.id))
        for r in expired:
            await self._send_quiet(context, r.passenger_tg,
                                   t("hreq.expired", tg_id=r.passenger_tg, driver=r.driver_name))
        await self._drop_request_buttons(context, expired)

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
            await _safe_edit(q, t("hotel.not_riding_stale", tg_id=uid))
            return
        hit = await asyncio.to_thread(self.sheets.unlink_passenger_everywhere,
                                      me.full_name, except_tgid=0)
        if hit is None:
            await _safe_edit(q, t("hotel.not_riding_stale", tg_id=uid))
            return
        # Как открепление админом: этот водитель не впишет его обратно ни
        # галочкой, ни руками, пока админ не разрешит (/allow).
        try:
            from db import holds

            await asyncio.to_thread(holds.add, driver_tg, me.full_name,
                                    by=f"passenger:{uid}", driver=found[1])
        except Exception:  # noqa: BLE001
            logger.exception("отели: открепление не запомнилось")
        await _safe_edit(q, t("hotel.not_riding_done", tg_id=uid, driver=found[1]))
        await self._notify_driver_unlinked(context, driver_tg, "leave.driver_notice",
                                           passenger=me.full_name)
        await self.log_admin(context, "🙅 Не ездит с водителем",
                             f"{me.full_name} ← {found[1]} (добавлен из отеля); вписать"
                             f" обратно — после /allow", update)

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
                                      " заново, проверившись своим отелем. Его открытые"
                                      " запросы «🙋» закрываются.")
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
        # Выключатель HOTEL_SEARCH=off гасит и старые кнопки в чатах.
        if not await self._hotels_ready():
            await q.answer(t("hotel.unavailable", tg_id=q.from_user.id), show_alert=True)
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
