"""Поиск по отелям в боте (Brownsville, решения 12/29–12/30).

• Пассажир в «🔍 Найти водителя» видит водителей своей смены из своего отеля
  и района и может нажать «🙋 Имя» — водителю приходит уведомление, что
  человек хочет ездить с ним. Кнопки «добавить» у водителя нет (12/30):
  берёт — вписывает его обычным «👥 Добавить пассажиров» со всеми проверками.
• Кто не водитель, тот один раз называет себя, объект и свой отель — совпал
  отель с бронью, аккаунт привязан (tg_link), больше не спрашиваем.
• Выбор пассажиров водителем из списка отеля убран 12/30. Его старые кнопки
  (hp:) и «✅ Добавить / ❌ Отказать» под запросами (ra:) в чатах остались —
  отвечаем, что их больше нет, и убираем.

Миксин к BotHandlers: состояние — в context.user_data (переживает перезапуск
через PicklePersistence), данные — в db/hotels.py. Поиск по городу и штату
убран 12/30: при сбое базы или выключенных отелях человек получает «поиск сейчас
не работает» и главное меню.

Номер комнаты никому не показываем, названия чужих отелей — тоже (по ним
проходят проверку личности). Остров и материк — разные районы.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import ConversationHandler

from db.importer import name_key
from i18n import button, is_button, t
from models import MAX_PASSENGERS, ShiftType

logger = logging.getLogger(__name__)

# Продолжают нумерацию состояний handlers.py (там range(20, 38)).
ST_HOTEL_SITE, ST_HOTEL_PICK = 38, 39

MAX_CARDS = 12      # карточек водителей в выдаче пассажиру
_READY_TTL = 300    # как часто перепроверять, загружены ли отели
_READY_RETRY = 30   # после сбоя чтения — быстрее: без отелей поиска нет вовсе
_STATE_TTL = 2 * 3600  # опознание старше — устарело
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
        """Отели загружены и не выключены. Иначе поиска водителей нет: с 12/30
        он работает только через отели Brownsville."""
        if os.getenv("HOTEL_SEARCH", "").strip().lower() in ("0", "off", "false", "no"):
            return False
        from db import hotels

        if not hotels.enabled():
            return False
        cached = getattr(self, "_hotels_cache", None)
        if cached and time.time() < cached[0]:
            return cached[1] is not None
        ttl = _READY_TTL
        try:
            day = await self._hdb(hotels.data_date)
        except Exception:  # noqa: BLE001
            logger.warning("отели: дата данных не прочиталась", exc_info=True)
            day, ttl = None, _READY_RETRY
        self._hotels_cache = (time.time() + ttl, day)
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

    # ─────────────────────────── пассажир: опознание ───────────────────────────

    def _site_keyboard(self, uid: int) -> ReplyKeyboardMarkup:
        from db.hotels import SITE_CHOICES

        labels = [label for _, label in SITE_CHOICES] + [button("btn.site_other", uid)]
        rows = [labels[i:i + 2] for i in range(0, len(labels), 2)]
        return ReplyKeyboardMarkup(rows + [[button("btn.cancel", uid)]],
                                   resize_keyboard=True, one_time_keyboard=True)

    def _hotel_keyboard(self, uid: int, labels: list[str]) -> ReplyKeyboardMarkup:
        # По одному в строке: два в ряд телефон обрезает до «Americas Best
        # Value…», и соседний отель легко нажать по ошибке — а это промах.
        rows = [[label] for label in labels]
        return ReplyKeyboardMarkup(
            rows + [[button("btn.hotel_none", uid)], [button("btn.cancel", uid)]],
            resize_keyboard=True, one_time_keyboard=True)

    @staticmethod
    def _hotel_labels(hotels: list[tuple]) -> dict[str, int]:
        """Подпись кнопки → id. Одинаковые подписи различаются улицей,
        иначе жилец «скрытого» отеля не прошёл бы проверку никогда."""
        base = [h[3] or h[1] for h in hotels]
        folded = [b.casefold() for b in base]
        out: dict[str, int] = {}
        seen: set[str] = set()
        for (hid, _name, city, _label, address), label, key in zip(hotels, base, folded):
            if folded.count(key) > 1:
                street = (address or "").split(",")[0].strip()
                label = f"{label} ({street or city or hid})"
            # hotel_pick сравнивает без регистра: «MOTEL 6» и «Motel 6» — одно.
            while label.casefold() in seen:
                label += " ·"
            seen.add(label.casefold())
            out[label] = hid
        return out

    @staticmethod
    def _hotel_names(hotels: list[tuple]) -> dict[str, int]:
        """Полное название (без регистра) → id: кто набрал название руками,
        а не нажал кнопку. Одинаковые названия не принимаем — неоднозначно."""
        keys = [" ".join((h[1] or "").split()).casefold() for h in hotels]
        return {k: h[0] for k, h in zip(keys, hotels) if k and keys.count(k) == 1}

    async def _hotel_search_known(self, update, context) -> Optional[int]:
        """Водитель или привязанный: объект и отель уже известны — сразу
        выдача. None — человека не знаем, дальше спросим имя."""
        uid = update.effective_user.id
        from db import hotels as HD

        try:
            me = await self._hdb(HD.whoami, uid)
            stay = await self._hdb(HD.stay_of, me.person_id, _today()) if me else None
        except Exception:  # noqa: BLE001
            logger.warning("отели: опознание не удалось", exc_info=True)
            return await self._search_end(update, context, t("search.unavailable", tg_id=uid))
        if not me:
            return None
        if stay is not None:
            await self._hotel_note_site(context, update, me.full_name, me.site, HD.SITE)
        return await self._search_for(update, context, me.person_id, me.full_name,
                                      me.site, stay)

    async def _search_for(self, update, context, person_id: int, name: str,
                          site: Optional[str], stay, prefix: str = "") -> int:
        """Выдача и конец поиска: бронь в отеле — водители отеля и соседних;
        работник Brownsville без брони — все водители смены; другой объект —
        поиска нет (12/30)."""
        from db import hotels as HD

        uid = update.effective_user.id
        if stay is not None:
            await self._hotel_results_safe(update, context, person_id, name, stay)
        elif site == HD.SITE:
            await self._site_results_safe(update, context, person_id, prefix)
        else:
            return await self._search_end(update, context, t("hsearch.other_site", tg_id=uid))
        context.user_data.pop("hs", None)
        return ConversationHandler.END

    async def _hotel_identify_start(self, update, context, name: str) -> int:
        """После имени — вопрос об объекте. Аккаунт, который уже знаем
        (водитель, привязан), второй личности не получает."""
        uid = update.effective_user.id
        from db import hotels as HD

        try:
            if await self._hdb(HD.whoami, uid):
                # Аккаунт опознали, пока человек вводил имя: выдача пришла бы
                # под клавиатурой «Отмена». Новое нажатие сразу покажет водителей.
                return await self._search_end(update, context, t(
                    "search.again", tg_id=uid, button=button("btn.find_driver", uid)))
            # Водитель из листа, у которого в базе ещё нет telegram_id, иначе
            # назвался бы своим пассажиром и просился от его имени. Список —
            # по его собственному имени: по чужим он узнавал бы объект и смену
            # любого человека (ревью 12/30).
            driver = await asyncio.to_thread(self.sheets.get_driver, uid)
            person = await self._hdb(HD.person_by_name, driver.name if driver else name)
            blocked = person is not None and not driver and (
                await self._hdb(HD.link_blocked, uid)
                or await self._hdb(HD.person_link_blocked, person.person_id))
        except Exception:  # noqa: BLE001
            logger.warning("отели: имя не проверилось", exc_info=True)
            return await self._search_end(update, context, t("search.unavailable", tg_id=uid))
        if not person:
            return await self._search_end(update, context, t("search.not_in_base", tg_id=uid))
        if driver:
            # Привязки нет — и кнопок «🙋» тоже: только список объекта.
            return await self._search_for(update, context, person.person_id,
                                          person.full_name, person.site, None)
        if blocked:
            # Блок закрывает привязку, а не список: список объекта и так
            # получает любой по «Моего отеля нет в списке» (ревью 12/30).
            return await self._search_for(update, context, person.person_id,
                                          person.full_name, person.site, None,
                                          prefix=t("hsearch.blocked", tg_id=uid))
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
            return await self._search_end(update, context, t(
                "search.again", tg_id=uid, button=button("btn.find_driver", uid)))
        from db import hotels as HD

        site = next((sid for sid, label in HD.SITE_CHOICES
                     if txt.casefold() == label.casefold()), None)
        if site is None and not is_button(txt, "btn.site_other"):
            await self._reply(update, t("hsearch.site_again", tg_id=uid),
                              reply_markup=self._site_keyboard(uid))
            return ST_HOTEL_SITE
        if site != HD.SITE:
            return await self._search_end(update, context, t("hsearch.other_site", tg_id=uid))

        # Выбор отеля показываем всем одинаково — есть у имени бронь или нет:
        # по ответу бота нельзя узнать, живёт ли человек в отеле. Само имя
        # считается попыткой: больше трёх разных имён за сутки — пауза.
        try:
            hotels = await self._hdb(HD.site_hotels)
            await self._hdb(HD.log_attempt, uid, st["pid"], st["name"], "shown")
        except Exception:  # noqa: BLE001
            logger.warning("отели: список отелей не прочитался", exc_info=True)
            return await self._search_end(update, context, t("search.unavailable", tg_id=uid))
        st["hotels"] = self._hotel_labels(hotels)
        st["names"] = self._hotel_names(hotels)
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
            return await self._search_end(update, context, t(
                "search.again", tg_id=uid, button=button("btn.find_driver", uid)))
        from db import hotels as HD

        labels = list(st["hotels"])
        if is_button(txt, "btn.hotel_none"):
            # Брони нет или отеля нет в списке — все водители смены на
            # объекте. По ответу бота не узнать, живёт ли человек в отеле.
            return await self._search_for(update, context, st["pid"], st["name"], HD.SITE,
                                          None, prefix=t("hsearch.not_listed", tg_id=uid))
        hid = next((h for n, h in st["hotels"].items() if n.casefold() == txt.casefold()), None)
        if hid is None:
            hid = st.get("names", {}).get(" ".join(txt.split()).casefold())
        if hid is None:
            await self._reply(update, t("hsearch.pick_hotel_again", tg_id=uid),
                              reply_markup=self._hotel_keyboard(uid, labels))
            return ST_HOTEL_PICK

        pid = st["pid"]
        try:
            if (await self._hdb(HD.link_blocked, uid)
                    or await self._hdb(HD.person_link_blocked, pid)):
                return await self._search_for(update, context, pid, st["name"], HD.SITE, None,
                                              prefix=t("hsearch.blocked", tg_id=uid))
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
            return await self._search_end(update, context, t("search.unavailable", tg_id=uid))

        if not right:
            if acc_blocked or name_blocked:
                context.user_data.pop("hs", None)
                await self.log_admin(
                    context, "⚠️ Промахи с отелем",
                    f"назвался {st['name']}: не тот отель"
                    + (" — имя заморожено на сутки (промахи с разных аккаунтов)"
                       if name_blocked else ""), update)
                return await self._search_for(update, context, pid, st["name"], HD.SITE, None,
                                              prefix=t("hsearch.blocked", tg_id=uid))
            await self._reply(update, t("hsearch.wrong_hotel", tg_id=uid),
                              reply_markup=self._hotel_keyboard(uid, labels))
            return ST_HOTEL_PICK
        if not linked:
            # Отель угадан, а имя уже за другим аккаунтом (или этот аккаунт
            # уже чей-то) — сильный сигнал, админу.
            detail = (f"уже привязан к tg={owner}" if owner is not None
                      else "этот аккаунт уже привязан к другому человеку")
            await self._hotel_conflict(update, context, st, detail)
            return await self._search_for(update, context, pid, st["name"], HD.SITE, None,
                                          prefix=t("hsearch.conflict", tg_id=uid))

        context.user_data.pop("hs", None)
        await self.log_admin(context, "🔗 Аккаунт привязан", st["name"], update)
        await self._hotel_note_site(context, update, st["name"], st.get("site"), HD.SITE)
        await self._hotel_results_safe(update, context, pid, st["name"], stay)
        # После выдачи — главное меню вместо клавиатуры с отелями.
        await self._reply(update, t("hsearch.linked", tg_id=uid, name=st["name"]),
                          reply_markup=self.kb_main(uid))
        return ConversationHandler.END

    # ─────────────────────────── пассажир: выдача ───────────────────────────

    async def _hotel_results_safe(self, update, context, person_id, name, stay) -> None:
        """Выдача не должна оставить человека без ответа."""
        try:
            await self._hotel_results(update, context, person_id, name, stay)
        except Exception:  # noqa: BLE001
            logger.exception("отели: выдача водителей не собралась")
            uid = update.effective_user.id
            await self._reply(update, t("search.unavailable", tg_id=uid),
                              reply_markup=self.kb_main(uid))

    async def _site_results_safe(self, update, context, person_id: int, prefix: str = "") -> None:
        try:
            await self._site_results(update, context, person_id, prefix)
        except Exception:  # noqa: BLE001
            logger.exception("отели: список водителей объекта не собрался")
            uid = update.effective_user.id
            await self._reply(update, t("search.unavailable", tg_id=uid),
                              reply_markup=self.kb_main(uid))

    def _driver_line(self, d, uid: int, taken: int) -> str:
        """Строка водителя в списке объекта: их там сотня, карточка в три
        строки растянула бы список на пять сообщений. Телефона нет, как и
        в выдаче по отелю (решение 12/29)."""
        bits = [f"👤 {d.name}"]
        # Машина — свободный текст водителя: перенос строки в нём нарисовал
        # бы в списке поддельную строку «👤 …» со ссылкой (ревью 12/30).
        car = " ".join(str(d.car or "").split())
        if car:
            bits.append(f"🚗 {car[:30] + '…' if len(car) > 30 else car}")
        bits.append(t("card.seats_free", tg_id=uid, free=max(0, MAX_PASSENGERS - taken),
                      total=MAX_PASSENGERS))
        bits.append(f"t.me/{d.username}" if d.username else t("card.no_contact", tg_id=uid))
        return " · ".join(bits)

    async def _site_results(self, update, context, person_id: int, prefix: str = "") -> None:
        """Все водители смены на Brownsville со свободными местами, по районам
        их отелей. Без кнопок «🙋»: их получает только тот, кого бот проверил
        по отелю (12/30)."""
        uid = update.effective_user.id
        from db import hotels as HD

        hits = await self._hdb(HD.site_drivers, person_id, _today())
        active = {int(d.tg_id): d for d in
                  await asyncio.to_thread(self.sheets.all_active_drivers) if d.tg_id}
        try:
            counts = await asyncio.to_thread(self.sheets.carpool_counts)
        except Exception:  # noqa: BLE001
            counts = {}
        groups: dict[str, list[tuple]] = {}
        for h in hits:
            d = active.get(h.telegram_id)
            taken = counts.get(h.telegram_id, 0)
            if d is None or h.telegram_id == uid or taken >= MAX_PASSENGERS:
                continue
            groups.setdefault(h.area, []).append((taken, d.name.casefold(),
                                                  self._driver_line(d, uid, taken)))

        head = (prefix + "\n\n") if prefix else ""
        if not groups:
            await self._reply(update, head + t("hsearch.site_none", tg_id=uid),
                              reply_markup=self.kb_main(uid))
            return

        # Части до лимита Telegram. Район, разрезанный между частями, повторяет
        # заголовок: иначе вторая часть начиналась бы с безымянных строк.
        chunks: list[str] = []
        cur = head + t("hsearch.site_header", tg_id=uid)

        def put(piece: str, sep: str, restart: str = "") -> None:
            nonlocal cur
            if len(cur) + len(sep) + len(piece) > _TG_LIMIT:
                chunks.append(cur)
                cur = (restart + "\n" + piece) if restart else piece
            else:
                cur += sep + piece

        # Районы по алфавиту, водители без брони — в конце.
        for area in sorted(groups, key=lambda a: (a == "", a.casefold())):
            title = "📍 " + (area or t("hsearch.city_unknown", tg_id=uid))
            rows = [line for *_, line in sorted(groups[area])]
            put(title + "\n" + rows[0], "\n\n")
            for line in rows[1:]:
                put(line, "\n", restart=title)
        put(t("hsearch.site_hint", tg_id=uid), "\n\n")
        date_line = self._hotels_date_line(uid)
        if date_line:
            put(date_line, "\n\n")
        chunks.append(cur)
        for i, chunk in enumerate(chunks):
            last = i == len(chunks) - 1
            await self._reply(update, chunk, reply_markup=self.kb_main(uid) if last else None)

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
            # В отеле и рядом никого — весь объект (дизайн 12/29: отель →
            # соседние → объект).
            await self._site_results(update, context, person_id,
                                     prefix=t("hsearch.none", tg_id=uid))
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

    # ─────────────────────────── «🙋 Имя» — уведомление водителю ───────────────────────────

    async def _rq_callback(self, update, context, parts: list[str]) -> None:
        """«🙋 Имя» — водителю уведомление, что человек хочет ездить с ним."""
        q = update.callback_query
        uid = q.from_user.id
        await q.answer()
        if len(parts) < 2 or not (parts[1].isascii() and parts[1].isdigit()):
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
        if driver is not None and driver.is_active:
            # Кнопки нет у полной машины, а запрет админа (блок или
            # открепление от этого водителя) значит: просить нечего.
            key = name_key(me.full_name)
            counts = await asyncio.to_thread(self.sheets.carpool_counts)
            if (counts.get(hit.telegram_id, 0) >= MAX_PASSENGERS
                    or key in await asyncio.to_thread(self.sheets.blocked_passenger_keys)
                    or key in await asyncio.to_thread(self.sheets.held_passenger_keys,
                                                      hit.telegram_id)):
                driver = None
        if driver is None or not driver.is_active:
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
            # Без кнопок (12/30): водитель вписывает человека сам, обычным
            # путём — с проверкой смены, имени и всего остального.
            await context.bot.send_message(
                chat_id=dtg,
                text=t("hreq.to_driver", tg_id=dtg, passenger=me.full_name,
                       shift=self._person_shift_label(me.shift, dtg),
                       # Название отеля — проверка личности: соседям не пишем.
                       hotel=(stay.hotel_name if hit.same_hotel
                              else t("hsearch.nearby", tg_id=dtg)),
                       button=button("btn.add_passengers", dtg)))
        except Exception:  # noqa: BLE001
            logger.info("отели: запрос %s не доставлен водителю %s", rid, dtg)
            await self._hdb(HD.request_close, rid, "failed")
            await self._reply(update, t("hreq.failed_delivery", tg_id=uid))
            return
        await self._reply(update, t("hreq.sent", tg_id=uid, driver=driver.name))
        await self.log_admin(context, "🙋 Просится в машину",
                             f"{me.full_name} → {driver.name}", update)

    async def _old_button(self, update, context, parts: list[str]) -> None:
        """Кнопки, которых больше нет (12/30): галочки «🏨 Выбрать из отеля»
        (hp:), «✅ Добавить / ❌ Отказать» под запросом (ra:) и «🙅 Я с ним
        не езжу» (hn:). Последняя снимала пассажира и ставила запрет на пару
        по одному нажатию — поддельным нажатием это делал бы кто угодно."""
        q = update.callback_query
        uid = q.from_user.id
        if parts[0] == "hn":
            text = t("hotel.gone_leave", tg_id=uid, button=button("btn.leave_carpool", uid))
        else:
            text = t("hotel.gone", tg_id=uid, button=button("btn.add_passengers", uid))
        await q.answer(text, show_alert=True)
        try:
            await _safe_edit(q, None, None)
        except Exception:  # noqa: BLE001
            pass

    async def hotel_requests_job(self, context) -> None:
        """Раз в 15 минут закрывает «🙋» старше суток. Работает и при
        выключенном поиске: открытый запрос мешает написать тому же водителю."""
        from db import hotels as HD

        if not HD.enabled():
            return
        try:
            await self._hdb(HD.requests_expire)
        except Exception:  # noqa: BLE001
            logger.exception("отели: запросы не проверились")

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
        """Все инлайн-кнопки отелей: rq — «🙋 Имя»; hp, ra и hn — кнопки,
        которых больше нет (остались в старых сообщениях)."""
        q = update.callback_query
        parts = (q.data or "").split(":")
        route = {"rq": self._rq_callback, "hn": self._old_button,
                 "hp": self._old_button, "ra": self._old_button}.get(parts[0])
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
