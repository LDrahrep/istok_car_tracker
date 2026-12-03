# Сообщение «с даты засчитываются водительские дни» — план

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** После сохранения пассажиров бот отдельным сообщением говорит водителю, что с сегодняшней даты ему засчитываются водительские дни, если этим добавлением он впервые набрал порог объекта.

**Architecture:** Порог читается из базы той же SQL-функцией `min_passengers`, что и в сводке, через новую функцию `db/read.py`. Обработчик `add_passengers_input` сравнивает число пассажиров до и после сохранения с порогом и при пересечении шлёт сообщение. Без базы бот молчит.

**Tech Stack:** Python 3.14, python-telegram-bot, psycopg, pytest; временный Postgres из фикстуры `pg` (`db/conftest.py`).

**Spec:** `docs/superpowers/specs/2026-12-03-threshold-notice-design.md`

## Global Constraints

- Ключ локали `passengers.threshold_reached`, плейсхолдеры `{count}` и `{date}`; контакт — `_ADMIN` из `locales.contacts` (f-строка, фигурные скобки плейсхолдеров удвоены).
- Русский текст ровно: `🚗 У тебя в машине {count} пассажира — с {date} тебе засчитываются водительские дни.\nЕсли ты возил этих людей и раньше, а добавил только сейчас, напиши {_ADMIN}.`
- Дата — `today_in_business_tz()` в формате `MM/DD` (`12/03`).
- Условие: `len(было) < порог <= len(стало)`.
- Если порог не получен (база выключена, ошибка, человека нет), сообщения нет, а ответ «Пассажиры сохранены» уходит как обычно.
- Запрос к базе — в `asyncio.to_thread`, любая ошибка глотается.
- Ветка `feat/threshold-notice`, не пушить.

## Review Focus

1. Водитель уже был на пороге и добавил ещё одного: сообщения нет (тест в Task 2).
2. Добавление закончилось подсказкой «нажми кнопку с именем» (ветка `options`): сообщение всё равно приходит, диалог остаётся открытым (тест в Task 2).
3. Водителя нет в базе по telegram_id, но есть по имени: порог находится по `name_key` (тест в Task 1).
4. У водителя пустой `current_site_id`: порог 2 по умолчанию (тест в Task 1).
5. База бросила исключение: ответ «Пассажиры сохранены» всё равно ушёл, второго сообщения нет (тест в Task 2).

---

### Task 1: порог водителя из базы

**Files:**
- Modify: `db/read.py` (новая функция рядом с `whois`)
- Test: `db/test_threshold_pg.py` (новый, по образцу `db/test_svodka_rules.py`)

**Interfaces:**
- Produces: `driver_threshold(telegram_id: int, name: str, day: date) -> Optional[int]` в `db/read.py`. Возвращает `min_passengers(person.current_site_id, day)` для человека, найденного по `telegram_id` или по `name_key(name)` (как в `WHOIS_SQL`; при двух совпадениях берётся строка с этим telegram_id). `None`, если `enabled()` ложно или человек не найден. Исключения не ловит: их глотает вызывающий код.

- [ ] **Step 1: Write the failing tests** в `db/test_threshold_pg.py` с фикстурой `db` (TRUNCATE person, payout_rule; сайты CHILDRESS, TULANE; правило CHILDRESS с 2026-10-19 = 3):
  - `test_childress_driver_needs_three`: person CHILDRESS с telegram_id 501 → `driver_threshold(501, "X Y", date(2026,12,3)) == 3`.
  - `test_other_site_needs_two`: TULANE, telegram_id 502 → `2`.
  - `test_empty_site_defaults_to_two`: `current_site_id` NULL → `2`.
  - `test_found_by_name_when_telegram_unknown`: person CHILDRESS «Astanali Sagbayev» без telegram_id → `driver_threshold(999, "Sagbayev Astanali", day) == 3`.
  - `test_unknown_driver_gives_none`: → `None`.
  - `test_without_database_gives_none` (без фикстуры, `monkeypatch.delenv("DATABASE_URL", raising=False)`) → `None`.
- [ ] **Step 2: Run** `../.venv/bin/python -m pytest db/test_threshold_pg.py -v` — FAIL: `driver_threshold` не существует.
- [ ] **Step 3: Implement** `driver_threshold` в `db/read.py`: один SQL-запрос `SELECT min_passengers(p.current_site_id, %s) FROM person p WHERE p.telegram_id = %s OR p.name_key = %s ORDER BY (p.telegram_id = %s) DESC NULLS LAST LIMIT 1`.
- [ ] **Step 4: Run** тот же pytest — PASS (6 passed).
- [ ] **Step 5: Commit** `feat(db): порог пассажиров для водителя по его объекту`.

### Task 2: сообщение водителю

**Files:**
- Modify: `handlers.py` (`add_passengers_input`, ~строки 906–997; новый метод рядом)
- Modify: `locales/ru.py`, `locales/en.py`, `locales/es.py`, `locales/tg.py`, `locales/uz.py` (ключ после `passengers.saved`)
- Test: `test_flows.py` (новый блок после тестов недельной проверки)

**Interfaces:**
- Consumes: `db.read.driver_threshold(telegram_id, name, day)` из Task 1; `db.capture.today_in_business_tz()`.
- Produces: `BotHandlers._driver_threshold(self, tg_id: int, name: str) -> tuple[Optional[int], date]` (async): порог через `asyncio.to_thread`, любое исключение → `None`; второй элемент — сегодняшняя дата. Тесты подменяют его на экземпляре.

- [ ] **Step 1: Write the failing tests** в `test_flows.py` (фейк `_saving_sheets`, у которого было `["Old One"]`, добавляем «Badma Matsakov» → стало 2; подмена `h._driver_threshold = async lambda…` через `async def`):
  - `test_reaching_the_threshold_tells_the_driver_the_date`: порог 2, дата `date(2026,12,3)` → последний ответ равен `t("passengers.threshold_reached", tg_id=DRIVER_ID, count=2, date="12/03")`, и в нём есть `@ldrahrep`.
  - `test_no_notice_when_the_threshold_was_already_reached`: было `["Old One", "Old Two"]`, порог 2 → среди ответов нет текста с «засчитываются».
  - `test_no_notice_below_the_threshold`: порог 3, стало 2 → нет.
  - `test_no_notice_without_a_threshold`: `_driver_threshold` → `(None, …)` → нет; «Пассажиры сохранены» есть.
  - `test_threshold_failure_does_not_break_saving`: настоящий `_driver_threshold`, `monkeypatch` `db.read.driver_threshold` бросает `RuntimeError` → ответы содержат `t("passengers.saved")`, сообщения о пороге нет.
  - `test_notice_also_comes_with_a_name_suggestion`: `validate_passengers` возвращает ещё и варианты (как в `test_suggestion_keeps_the_dialog_open_with_buttons`) → функция возвращает `ST_ADD_PASSENGERS`, сообщение о пороге в ответах есть.
- [ ] **Step 2: Run** `../.venv/bin/python -m pytest test_flows.py -k "threshold or notice" -v` — FAIL (нет ключа/метода).
- [ ] **Step 3: Add locale strings** (ru — ровно из Global Constraints; остальные — смысл тот же, обращение как в остальном файле):
  - en: `🚗 You now have {count} passengers in your car — your driver days count from {date}.\nIf you drove these people before but only added them now, message {_ADMIN}.`
  - es: `🚗 Ya tienes {count} pasajeros en tu auto: tus días de conductor cuentan desde el {date}.\nSi ya llevabas a estas personas antes y las agregaste recién ahora, escribe a {_ADMIN}.`
  - tg: `🚗 Ҳоло дар мошини шумо {count} мусофир ҳаст — аз {date} рӯзҳои ронандагии шумо ҳисоб мешаванд.\nАгар ин одамонро пештар ҳам мебурдед, вале ҳозир илова кардед, ба {_ADMIN} нависед.`
  - uz: `🚗 Endi mashinangizda {count} ta yoʻlovchi bor — {date} dan boshlab haydovchilik kunlaringiz hisoblanadi.\nAgar bu odamlarni oldin ham olib yurgan boʻlsangiz-u, faqat hozir qoʻshgan boʻlsangiz, {_ADMIN} ga yozing.`
- [ ] **Step 4: Implement** `_driver_threshold` и в `add_passengers_input` после успешного сохранения: `before = len(existing_passengers)`, `after = len(merged)`; если `threshold` не `None` и `before < threshold <= after` — после основного ответа (в обеих ветках: с `options` и без) отправить `t("passengers.threshold_reached", tg_id=tg_id, count=after, date=day.strftime("%m/%d"))` отдельным `self._reply` без клавиатуры. В админ-лог «Passengers updated» дописать строку `Порог {threshold} набран — сообщение отправлено`, если оно ушло.
- [ ] **Step 5: Run** `../.venv/bin/python -m pytest test_flows.py -v` и затем весь набор `../.venv/bin/python -m pytest -q` — всё зелёное (включая `test_ui.py`: ключ есть во всех локалях, без дублей).
- [ ] **Step 6: Commit** `feat: водитель узнаёт, с какой даты ему засчитываются дни`.
