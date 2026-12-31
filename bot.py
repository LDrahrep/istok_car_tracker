from __future__ import annotations

import logging
import os

from admin_log import format_exception

from telegram import Update
from telegram.ext import ContextTypes
from telegram.request import HTTPXRequest

from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    filters,
)
from telegram.ext.filters import MessageFilter

from config import Config
from db.capture import CAPTURE_TZ
from i18n import all_button_texts, button_regex
from intent import parse_yes_no_intent
from locales import LOCALES
from persistence import get_state_manager
from sheets import SheetManager
from handlers import (
    BotHandlers,
    ST_DRIVER_NAME,
    ST_DRIVER_CAR,
    ST_DRIVER_PLATES,
    ST_ADD_PASSENGERS,
    ST_STOP_CONFIRM,
    ST_ADMIN_MODE,
    ST_ADMIN_TGID,
    ST_ADMIN_SHIFT,
    ST_REMOVE_PASSENGER,
    ST_BROADCAST_CONFIRM,
    ST_DRIVER_CITY,
    ST_SEARCH_NAME,
    ST_SEARCH_MODE,
    ST_SEARCH_VALUE,
    ST_LEAVE_NAME,
    ST_LEAVE_CONFIRM,
    ST_DRIVER_PHONE,
    ST_DRIVER_NAME_CONFIRM,
    ST_HOTEL_SITE,
    ST_HOTEL_PICK,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class _PendingWeeklyFilter(MessageFilter):
    """Matches text from a user with an open weekly-check, except main keyboard
    button presses (those keep going to their normal handlers).

    Lets weekly_answer process free-form replies like "Да", "Yes", "Пока да",
    "Всё актуально" instead of falling through to the unknown handler.
    """

    name = "PendingWeeklyFilter"

    def __init__(self, state_path: str):
        super().__init__()
        self._state_path = state_path
        # Все кнопки, кроме «Да/Нет»: список из 13 штук пропускал, например,
        # узб. «Boshqa obyekt», и устаревшее нажатие закрывало проверку «Нет».
        self._main_buttons = all_button_texts(exclude=("btn.yes", "btn.no"))

    def filter(self, message):
        if not message or not message.text or not message.from_user:
            return False
        if message.text.strip() in self._main_buttons:
            return False
        try:
            state = get_state_manager(self._state_path)
            return state.is_pending(message.from_user.id)
        except Exception:
            return False


class _WeeklyYesNoFilter(MessageFilter):
    """Matches an unambiguous yes/no from a user with an open weekly-check.

    Deliberately narrow: only a clear да/нет. Anything else — a passenger name,
    a car model, a plate — keeps flowing to whatever conversation the user is
    in, so this can never swallow real input.
    """

    name = "WeeklyYesNoFilter"

    def __init__(self, state_path: str):
        super().__init__()
        self._state_path = state_path
        # «🧑‍🤝‍🧑 Удалить пассажира», «🚶 I no longer ride…», узб. «Boshqa
        # obyekt» разбор понимает как «нет»: нажатая кнопка закрывала
        # проверку ответом «Нет», а её действие не открывалось.
        self._buttons = all_button_texts(exclude=("btn.yes", "btn.no"))

    def filter(self, message):
        if not message or not message.text or not message.from_user:
            return False
        if message.text.strip() in self._buttons:
            return False
        try:
            state = get_state_manager(self._state_path)
            if not state.is_pending(message.from_user.id):
                return False
        except Exception:
            return False
        return parse_yes_no_intent(message.text) in ("yes", "no")


def build_app():
    config = Config()

    if not config.TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN not set")

    sheets = SheetManager(config)
    handlers = BotHandlers(config, sheets)

    request = HTTPXRequest(
        connect_timeout=20.0,
        read_timeout=120.0,
        write_timeout=20.0,
        pool_timeout=20.0,
    )

    # Состояние диалогов переживает перезапуск. Без этого каждый деплой
    # обрывал тех, кто в этот момент вводил пассажиров: бот забывал, что
    # спрашивал, и присланный список приезжал как непонятая реплика.
    # Файл лежит рядом с bot_state.json, то есть на том же томе Railway —
    # иначе он исчезал бы вместе с контейнером и смысла не имел.
    builder = Application.builder().token(config.TELEGRAM_BOT_TOKEN).request(request)
    try:
        from telegram.ext import PicklePersistence

        state_dir = os.path.dirname(os.path.abspath(config.STATE_FILE))
        persistence_path = os.path.join(state_dir, "ptb_persistence.pickle")
        builder = builder.persistence(
            PicklePersistence(filepath=persistence_path, update_interval=30)
        )
        logger.info("Состояние диалогов сохраняется в %s", persistence_path)
    except Exception as exc:  # noqa: BLE001
        # Битый pickle не должен мешать боту подняться: работать без
        # персистентности хуже, чем не работать вовсе.
        logger.error("Персистентность недоступна (%s) — работаем без неё", exc)

    app = builder.build()

    async def on_error(update, context):
        if not config.ADMIN_CHAT_ID:
            return
        try:
            u = getattr(update, "effective_user", None)
            meta = ""
            if u:
                meta = f"\n(uid={u.id} @{u.username})" if u.username else f"\n(uid={u.id})"
            await context.bot.send_message(
                chat_id=config.ADMIN_CHAT_ID,
                text=(
                    "🧾 Exception" + meta + "\n" + format_exception(context.error)
                )[-3500:],
            )
        except Exception:
            pass

    app.add_error_handler(on_error)

    async def log_incoming_railway(update: Update, context: ContextTypes.DEFAULT_TYPE):
        u = update.effective_user
        c = update.effective_chat
        if not u:
            return

        payload = ""
        if update.effective_message and update.effective_message.text:
            payload = update.effective_message.text
        elif update.callback_query and update.callback_query.data:
            payload = f"[callback] {update.callback_query.data}"
        else:
            payload = "[non-text update]"
        # Выбранный отель — ответ на проверку личности: в логах Railway его
        # не держим (ревью 12/29).
        hs = (context.user_data or {}).get("hs") if context.user_data is not None else None
        if isinstance(hs, dict) and payload.strip().casefold() in {
                str(k).casefold() for k in (hs.get("hotels") or {})}:
            payload = "[hotel choice]"

        logger.info(
            "INCOMING uid=%s username=@%s name=%s chat_id=%s chat_type=%s payload=%r",
            u.id,
            u.username or "",
            u.full_name,
            c.id if c else None,
            c.type if c else None,
            payload,
        )

    # Логируем всё в самой ранней группе — она ничего не перехватывает.
    app.add_handler(MessageHandler(filters.ALL, log_incoming_railway), group=-2)

    # Ответ на еженедельную проверку разбираем ДО ConversationHandler.
    #
    # Иначе «Да» достаётся залипшему состоянию диалога (например
    # ST_ADD_PASSENGERS) и уходит в add_passengers_input как ИМЯ пассажира:
    # водитель видит «Никого не удалось добавить», проверка остаётся
    # неотвеченной, и раньше через сутки бот стирал ему весь список
    # пассажиров. Так терялись карпулы целыми неделями.
    weekly_yes_no_filter = _WeeklyYesNoFilter(config.STATE_FILE)

    async def weekly_answer_priority(update: Update, context: ContextTypes.DEFAULT_TYPE):
        # Если в диалоге открыт свой вопрос «Да/Нет» (перестать быть
        # водителем, открепиться, подтвердить имя), ответ — диалогу.
        if await handlers.weekly_answer_priority(update, context):
            # Диалог не должен увидеть этот ответ вторым обработчиком.
            raise ApplicationHandlerStop

    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & weekly_yes_no_filter,
        weekly_answer_priority,
    ), group=-1)

    # Regex patterns that match buttons in any supported language
    re_become_driver     = f"^({button_regex('btn.become_driver')})$"
    re_add_passengers    = f"^({button_regex('btn.add_passengers')})$"
    re_stop_being_driver = f"^({button_regex('btn.stop_being_driver')})$"
    re_remove_passenger  = f"^({button_regex('btn.remove_passenger')})$"
    re_admin_weekly      = f"^({button_regex('btn.admin_weekly_target')})$"
    re_cancel            = f"^({button_regex('btn.cancel')})$"
    re_my_record         = f"^({button_regex('btn.my_record')})$"
    re_help              = f"^({button_regex('btn.help')})$"
    re_language          = f"^({button_regex('btn.language')})$"
    re_leave_carpool     = f"^({button_regex('btn.leave_carpool')})$"
    re_find_driver       = f"^({button_regex('btn.find_driver')})$"
    re_yes_no            = f"^({button_regex('btn.yes', 'btn.no')})$"

    # Кнопки меню-действий: на текстовых шагах их НЕ глотаем как ввод, а даём
    # перехватить (entry_points перезапустят действие через allow_reentry,
    # «Моя запись»/«Отмена» уйдут своим обработчикам).
    re_menu = "^(" + button_regex(
        "btn.become_driver", "btn.add_passengers", "btn.my_record",
        "btn.stop_being_driver", "btn.remove_passenger", "btn.find_driver",
        "btn.admin_weekly_target", "btn.cancel",
        "btn.help", "btn.leave_carpool", "btn.language",
    ) + ")$"
    not_menu = ~filters.Regex(re_menu)

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", handlers.start),
            MessageHandler(filters.Regex(re_become_driver), handlers.become_driver_start),
            MessageHandler(filters.Regex(re_add_passengers), handlers.add_passengers_start),
            MessageHandler(filters.Regex(re_stop_being_driver), handlers.stop_being_driver_start),
            MessageHandler(filters.Regex(re_remove_passenger), handlers.remove_passenger_start),
            MessageHandler(filters.Regex(re_find_driver), handlers.find_driver_start),
            MessageHandler(filters.Regex(re_leave_carpool), handlers.leave_carpool_start),
            MessageHandler(filters.Regex(re_admin_weekly), handlers.admin_weekly_start),
            CommandHandler("broadcast", handlers.broadcast),
            MessageHandler(filters.Regex(re_cancel), handlers.cancel),
        ],
        states={
            ST_DRIVER_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.become_driver_name)
            ],
            ST_DRIVER_NAME_CONFIRM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.become_driver_name_confirm)
            ],
            ST_DRIVER_CAR: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.become_driver_car)
            ],
            ST_DRIVER_PLATES: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.become_driver_plates)
            ],
            ST_DRIVER_CITY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.become_driver_city)
            ],
            ST_SEARCH_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.search_name)
            ],
            # «По городу / по штату» убраны 12/30; диалог переживает рестарт —
            # застрявшие на этих шагах выходят в меню.
            ST_SEARCH_MODE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.search_gone)
            ],
            ST_SEARCH_VALUE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.search_gone)
            ],
            # Отели (Brownsville): объект, потом свой отель — проверка личности.
            ST_HOTEL_SITE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.hotel_site)
            ],
            ST_HOTEL_PICK: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.hotel_pick)
            ],
            ST_DRIVER_PHONE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.become_driver_phone)
            ],
            ST_LEAVE_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.leave_carpool_name)
            ],
            ST_LEAVE_CONFIRM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.leave_carpool_confirm)
            ],
            ST_ADD_PASSENGERS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.add_passengers_input)
            ],
            ST_STOP_CONFIRM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.stop_being_driver_confirm)
            ],
            ST_REMOVE_PASSENGER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.remove_passenger_input)
            ],
            ST_ADMIN_MODE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.admin_mode)
            ],
            ST_ADMIN_TGID: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.admin_tgid)
            ],
            ST_ADMIN_SHIFT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.admin_shift)
            ],
            ST_BROADCAST_CONFIRM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & not_menu, handlers.broadcast_confirm)
            ],
        },
        fallbacks=[
            MessageHandler(filters.Regex(re_cancel), handlers.cancel),
        ],
        allow_reentry=True,
        # Без таймаута брошенный диалог живёт вечно, и любой следующий текст
        # (в т.ч. ответ на еженедельную проверку) уходит в него.
        conversation_timeout=30 * 60,
        # Диалог переживает перезапуск. Размен осознанный: раньше деплой
        # случайно освобождал тех, кто застрял, — теперь не освобождает.
        # Главный риск закрыт иначе: ответ на еженедельную проверку
        # перехватывается обработчиком в группе -1 ДО диалога, независимо
        # от того, в каком состоянии человек застрял.
        persistent=True,
        name="main_conversation",
    )

    app.add_handler(conv)

    app.add_handler(MessageHandler(filters.Regex(re_my_record), handlers.my_record))
    app.add_handler(MessageHandler(filters.Regex(re_help), handlers.help_command))
    app.add_handler(CommandHandler("help", handlers.help_command))

    app.add_handler(CommandHandler("broadcast_keyboard", handlers.broadcast_keyboard))
    app.add_handler(CommandHandler("report", handlers.report_command))
    # block=False: эти команды ходят в Google и в Postgres и живут секунды,
    # а то и минуты. PTB по умолчанию обрабатывает апдейты ПОСЛЕДОВАТЕЛЬНО —
    # и пока админ собирал снимок на 291 водителя, бот не отвечал никому.
    # Пользовательские сценарии остаются последовательными: там важен
    # порядок шагов диалога.
    app.add_handler(CommandHandler("admin", handlers.admin_command))
    app.add_handler(CommandHandler("whois", handlers.whois_command, block=False))
    app.add_handler(CommandHandler("unlink", handlers.unlink_command, block=False))
    app.add_handler(CommandHandler("block", handlers.block_command, block=False))
    app.add_handler(CommandHandler("allow", handlers.allow_command, block=False))
    app.add_handler(CommandHandler("tg_unlink", handlers.tg_unlink_command, block=False))
    app.add_handler(CommandHandler("db_status", handlers.db_status_command, block=False))
    app.add_handler(CommandHandler("db_capture", handlers.db_capture_command, block=False))
    app.add_handler(CommandHandler("db_backfill", handlers.db_backfill_command, block=False))
    app.add_handler(CommandHandler("db_import", handlers.db_import_command, block=False))
    app.add_handler(CommandHandler("db_export", handlers.db_export_command, block=False))
    app.add_handler(CommandHandler("db_merge", handlers.db_merge_command, block=False))
    app.add_handler(CommandHandler("db_sheets", handlers.db_sheets_command, block=False))
    app.add_handler(CommandHandler("db_site_rename", handlers.db_site_rename_command, block=False))
    app.add_handler(CommandHandler("db_report", handlers.db_report_command, block=False))
    app.add_handler(CommandHandler("db_stale", handlers.db_stale_command, block=False))
    app.add_handler(CommandHandler("db_restore", handlers.db_restore_command, block=False))
    app.add_handler(CommandHandler("db_diff", handlers.db_diff_command, block=False))
    # Инлайн-кнопки вне диалога: выбор языка не сбивает незаконченный ввод.
    app.add_handler(MessageHandler(filters.Regex(re_language), handlers.language_menu))
    app.add_handler(CallbackQueryHandler(
        handlers.language_chosen, pattern=f"^lang:({'|'.join(LOCALES)})$",
    ))
    # Инлайн-кнопки отелей: «🙋 Имя» (rq), «🙅 Я с ним не езжу» (hn); hp и ra —
    # кнопки, убранные 12/30 (остались в старых сообщениях, отвечают «их нет»).
    # Вне диалога: кнопка работает и после того, как диалог закрылся или истёк.
    app.add_handler(CallbackQueryHandler(handlers.hotel_callback, pattern=r"^(hp|rq|ra|hn):"))

    pending_weekly_filter = _PendingWeeklyFilter(config.STATE_FILE)
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & pending_weekly_filter,
        handlers.weekly_answer,
    ))

    app.add_handler(MessageHandler(filters.ALL, handlers.unknown))

    app.job_queue.run_repeating(
        handlers.weekly_reminder_job,
        interval=15 * 60,
        first=60,
        name="remind_unanswered_weekly_checks",
    )

    # Параллельный захват снапшотов в Postgres.
    #
    # Схему накатываем на старте: Postgres на Railway виден только изнутри
    # приватной сети, снаружи миграцию не применить. Схема идемпотентна.
    # Время совпадает со снапшотом GAS, чтобы данные были сопоставимы.
    from db import store

    if store.apply_schema():
        import datetime as _dt

        app.job_queue.run_daily(
            handlers.db_capture_job,
            time=store.CAPTURE_AT.replace(tzinfo=CAPTURE_TZ),
            name="daily_carpool_snapshot",
        )
        logger.info("Ежедневный захват снапшотов включён (%s %s)",
                    store.CAPTURE_AT.strftime("%H:%M"), CAPTURE_TZ)
        # Задача по расписанию пропущенный запуск не догоняет: выкладка
        # около 21:05 оставила бы день без снимка. Проверяем после старта.
        app.job_queue.run_once(
            handlers.db_capture_catchup,
            when=_dt.timedelta(seconds=90),
            name="carpool_snapshot_catchup",
        )

        # Журнал карточек раз в час: снимок 21:05 видит одну фотографию
        # в сутки, а по решению 24.10 за день засчитан любой час. За три
        # минуты до синхронизации ростера — она и пересобирает поездки.
        app.job_queue.run_repeating(
            handlers.db_card_log_job,
            interval=_dt.timedelta(hours=1),
            first=_dt.timedelta(minutes=2),
            name="hourly_card_log",
        )
        logger.info("Журнал карточек включён (каждый час)")

        # Ростер синхронизируется ДО снимка: HR меняет смены и добавляет
        # людей каждый день, и снимок должен ложиться на свежие имена.
        # Сверка 08.10 дала 50 расхождений из 1517 — все от того, что
        # импорт запускали руками.
        # Раз в час, а не раз в сутки. Причина живая: 09.10 водителю
        # отказали в добавлении пассажира «сотрудник в другой смене» —
        # смену в employees уже поправили, а база держала старую до
        # вечерней синхронизации. С чтением из БД задержка правки стала
        # видна людям, и сутки для неё слишком много.
        #
        # Цена — одно чтение листа employees в час вместо тысяч чтений
        # на каждое нажатие кнопки, как было до перехода.
        app.job_queue.run_repeating(
            handlers.db_roster_job,
            interval=_dt.timedelta(hours=1),
            first=_dt.timedelta(minutes=5),
            name="hourly_roster_sync",
        )
        logger.info("Синхронизация ростера включена (каждый час)")

        # Новички из Табеля: через три минуты после ростера из Car Bot, чтобы
        # люди, только что пришедшие из листа, уже были в базе и не задвоились.
        # Без TABELI_PASSWORD и TABELI_SYNC=1 задача ничего не делает.
        app.job_queue.run_repeating(
            handlers.db_tabeli_job,
            interval=_dt.timedelta(hours=1),
            first=_dt.timedelta(minutes=8),
            name="hourly_tabeli_sync",
        )

        # «🙋»: запрос закрывается через сутки (до этого тому же водителю
        # второй раз не написать). Напоминаний нет — у водителя нет кнопок.
        app.job_queue.run_repeating(
            handlers.hotel_requests_job,
            interval=_dt.timedelta(minutes=15),
            first=_dt.timedelta(minutes=7),
            name="hotel_ride_requests",
        )

    return app


if __name__ == "__main__":
    application = build_app()
    # drop_pending_updates=False: всё, что люди прислали, пока сервис
    # перезапускался, должно быть обработано, а не выброшено. Раньше стояло
    # True, и каждый деплой молча съедал сообщения — человек отправлял список
    # пассажиров, не получал ответа и считал, что сохранилось.
    application.run_polling(drop_pending_updates=False, allowed_updates=None)
