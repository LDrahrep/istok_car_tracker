# Новички из Табеля в базу бота — план

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Раз в час связать людей базы с сотрудниками Табеля по номеру (`person.emp_uuid`) и добавить в базу новичков из Табеля, чтобы бот находил их без ручной работы.

**Architecture:** `db/tabeli_api.py` читает Табель по HTTP (urllib) и отдаёт dataclass'ы. `db/tabeli_sync.py` — чистая логика (`plan_sync`) плюс запись в базу (`apply_sync`) и общий прогон `run`. Задача `db_tabeli_job` в `handlers.py` запускает `run` в потоке раз в час и пишет в админ-чат только о новом.

**Tech Stack:** Python 3.14 (прод 3.11), python-telegram-bot 20.7 job-queue, psycopg 3, pytest; временный Postgres из фикстуры `pg` (`db/conftest.py`).

**Spec:** `docs/superpowers/specs/2026-12-31-tabeli-sync-design.md`

## Global Constraints

- Ветка `feat/tabeli-sync` от main `a78f7aa`. Не пушить без слова пользователя: пуш в main = деплой. Не выкладывать около 21:05 CST.
- Новых зависимостей нет: HTTP через `urllib.request`.
- Синхронизация не меняет существующих людей, кроме `emp_uuid` там, где он `NULL`. Имя, смена, объект и `is_active` — только у новых строк.
- Пароль Табеля и токен не попадают в логи, исключения и audit: в лог — только `type(exc).__name__` и код HTTP.
- Окно отметок `MARK_DAYS = 7`. Объекты: `LOCATION_SITE = {"brownsville": "BROWNSVILLE", "childress": "CHILDRESS"}`. Порог похожести `LOOK_ALIKE = 0.80`.
- Часы смены (America/Chicago, отметка `in`): 4–12 → `day`, 15–23 → `night`, остальные не голосуют.
- Переменные: `TABELI_URL` (по умолчанию `https://tabeli.istokgroup.com`), `TABELI_PASSWORD`, `TABELI_SYNC` (`1` включает; по умолчанию выключено).
- Тесты: `unset DATABASE_URL; ../.venv/bin/python -m pytest -q -p no:cacheprovider` и тот же набор на 3.11 через `uv run --no-project --python 3.11 --with 'python-telegram-bot[job-queue]==20.7' --with gspread==6.1.2 --with google-auth==2.33.0 --with 'psycopg[binary]==3.2.3' --with tzdata==2025.2 --with pytest python -m pytest -q -p no:cacheprovider`.
- Коммиты заканчиваются строкой `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. Табель переименовал человека после связи: новый человек не появляется, связь по номеру держится (тест в Task 2).
2. Car Bot потом заводит того же человека тем же именем: дубля нет, `emp_uuid` не теряется после `PERSON_UPSERT` (тест в Task 3).
3. Табель недоступен или пароль неверный: ни одной записи в базе, сообщения в админ-чат нет, следующий час пробует снова (тест в Task 5).
4. Отложенный человек висит несколько часов: в админ-чат он попадает один раз (тест в Task 3).
5. В Табеле два активных с одним именем: никого не связываем и не добавляем, откладываем с причиной `tabeli_dup` (тест в Task 2).

---

### Task 1: ключ имени, вид имени, похожесть, смена и объект по отметкам

**Files:**
- Create: `db/tabeli_sync.py`
- Test: `db/test_tabeli_sync.py`

**Interfaces:**
- Produces (в `db/tabeli_sync.py`):
  - `@dataclass(frozen=True) TabeliMark(employee_id: str, at: datetime, action: str, location: str)` — `at` с tzinfo America/Chicago.
  - `match_key(raw: str) -> str` — убрать диакритику (NFKD без combining), дефисы в пробелы, затем `db.importer.name_key`.
  - `display_name(raw: str) -> str`.
  - `looks_like(a: str, b: str) -> bool`.
  - `shift_from_marks(marks: list[TabeliMark]) -> Optional[str]`.
  - `site_from_marks(marks: list[TabeliMark]) -> Optional[tuple[str, date]]` — (объект последней отметки, дата самой ранней отметки на этом объекте).

- [ ] **Step 1: Write the failing tests**

```python
def test_match_key_folds_accents_hyphens_and_order():
    assert match_key("Carlos Eduardo paz Vásquez") == match_key("CARLOS EDUARDO PAZ VASQUEZ")
    assert match_key("Islam-Shokh Kochkorov") == match_key("ISLAM SHOKH KOCHKOROV")
    assert match_key("SAIDMIRZOEV ERAJ") == match_key("Eraj Saidmirzoev")

def test_display_name():
    assert display_name("ANATOLII FEDOROV") == "Anatolii Fedorov"
    assert display_name("ULUKBEK ASHIRBAI UULU") == "Ulukbek Ashirbai uulu"
    assert display_name("islam-shokh  KOCHKOROV") == "Islam-Shokh Kochkorov"

def test_looks_like_catches_spelling_variants():
    assert looks_like("Ahamad Farid Hajezy", "Ahmad Farid Hajezy")
    assert looks_like("Faqiri Sami", "Samiuddin Faqiri")
    assert looks_like("Jesus Calderon", "Jesus Calderon Gutierrez")
    assert looks_like("Firuz Siltonmamadov", "Firuz Sultonmamadov")
    assert not looks_like("Anatolii Fedorov", "Anatolii Dorenko")
    assert not looks_like("Davit Sahakyan", "Davit Vardanyan")

def test_shift_by_majority_of_check_ins():
    day = [_m("07:08", "in"), _m("18:47", "out")]          # Fedorov 12/30–12/31
    night = [_m("19:10", "in"), _m("06:54", "out"), _m("19:07", "in")]
    assert shift_from_marks(day) == "day"
    assert shift_from_marks(night) == "night"
    assert shift_from_marks([_m("18:47", "out")]) is None   # одни уходы
    assert shift_from_marks([_m("07:00", "in"), _m("19:00", "in")]) is None  # ничья

def test_site_from_latest_mark_and_first_date():
    marks = [_m("18:47", "out", "brownsville", date(2026, 12, 30)),
             _m("07:08", "in", "brownsville", date(2026, 12, 31))]
    assert site_from_marks(marks) == ("BROWNSVILLE", date(2026, 12, 30))
    assert site_from_marks([_m("07:00", "in", "memphis")]) is None
```

`_m(hhmm, action, location="brownsville", day=date(2026, 12, 31), emp="EMP-1")` — помощник в тесте.

- [ ] **Step 2:** Run `../.venv/bin/python -m pytest -q -p no:cacheprovider db/test_tabeli_sync.py` — FAIL (нет модуля).
- [ ] **Step 3: Implement** функции из Interfaces. `looks_like`: `name_similarity(fold(a), fold(b)) >= LOOK_ALIKE`, либо есть общее слово и каждое слово короткого имени равно слову длинного или одно начинается с другого (слова длиной > 1 из `match_key`).
- [ ] **Step 4:** Тот же запуск — PASS.
- [ ] **Step 5: Commit** `git add db/tabeli_sync.py db/test_tabeli_sync.py && git commit -m "Табель: ключ имени, вид имени, похожесть, смена и объект по отметкам"`

### Task 2: план синхронизации

**Files:**
- Modify: `db/tabeli_sync.py`
- Test: `db/test_tabeli_sync.py`

**Interfaces:**
- Consumes: всё из Task 1.
- Produces:
  - `@dataclass(frozen=True) TabeliEmployee(id: str, name: str, shift: str, active: bool)`.
  - `@dataclass(frozen=True) PersonRow(id: int, full_name: str, emp_uuid: Optional[str])`.
  - `@dataclass(frozen=True) NewPerson(emp_uuid: str, full_name: str, name_key: str, shift: str, site_id: str, site_since: date)`.
  - `@dataclass(frozen=True) Held(emp_uuid: str, name: str, reason: str, candidates: tuple[str, ...])` — `reason` ∈ `look_alike`, `tabeli_dup`.
  - `@dataclass SyncPlan(links: list[tuple[int, str]], adds: list[NewPerson], held: list[Held])`.
  - `plan_sync(employees: list[TabeliEmployee], marks: list[TabeliMark], persons: list[PersonRow], decisions: dict[str, str]) -> SyncPlan` — `decisions`: номер → `add` | `skip` из `tabeli_hold`.

- [ ] **Step 1: Write the failing tests** (все через `plan_sync`):
  - `test_links_unique_name_match` — человек без номера и активный сотрудник с тем же `match_key` → `links == [(person_id, "EMP-1")]`, `adds == []`.
  - `test_already_linked_number_is_not_added_after_rename` — у человека `emp_uuid="EMP-1"`, в Табеле `EMP-1` под другим именем с отметками → `links == []`, `adds == []`, `held == []`.
  - `test_adds_newcomer_with_marks` — «ANATOLII FEDOROV», отметки как в Task 1 → `adds == [NewPerson("EMP-9", "Anatolii Fedorov", "anatolii fedorov", "day", "BROWNSVILLE", date(2026, 12, 30))]`.
  - `test_no_marks_no_add` и `test_inactive_no_add` — `adds == []`, `held == []`.
  - `test_look_alike_is_held` — в базе «Ahmad Farid Hajezy», в Табеле «Ahamad Farid Hajezy» с отметками → `held[0].reason == "look_alike"`, `held[0].candidates == ("Ahmad Farid Hajezy",)`.
  - `test_decision_add_overrides_look_alike`, `test_decision_skip_drops` — `decisions={"EMP-9": "add"}` → в `adds`; `"skip"` → ни в `adds`, ни в `held`.
  - `test_tabeli_duplicates_are_held_not_linked` — два активных с одним ключом, человека нет → оба в `held` с `tabeli_dup`; если человек есть → `links == []`.
  - `test_shift_falls_back_to_tabeli_then_unknown` — одни уходы: смена Табеля `night` → `"night"`; смены нет → `"unknown"`.
- [ ] **Step 2:** запуск файла — FAIL.
- [ ] **Step 3: Implement** `plan_sync` по решениям 1–4 спецификации. Номер, уже записанный за кем-то, не связывается повторно. Двое людей с одним `match_key` — связи нет.
- [ ] **Step 4:** PASS.
- [ ] **Step 5: Commit** `"Табель: план синхронизации — связи, новички, отложенные"`

### Task 3: таблица отложенных и запись в базу

**Files:**
- Modify: `db/schema.sql` (в конец), `db/tabeli_sync.py`
- Test: `db/test_tabeli_sync_pg.py` (фикстура `db` по образцу `db/test_site_since_pg.py`: TRUNCATE `tabeli_hold, audit_log, person`, сайты BROWNSVILLE и CHILDRESS)

**Interfaces:**
- Consumes: `SyncPlan`, `NewPerson`, `Held`, `PersonRow` из Task 2.
- Produces:
  - Таблица `tabeli_hold(emp_uuid text PRIMARY KEY, name text NOT NULL, reason text NOT NULL, candidates text[] NOT NULL DEFAULT '{}', first_seen timestamptz NOT NULL DEFAULT now(), notified_at timestamptz, decision text CHECK (decision IN ('add','skip')))`.
  - `load_persons(conn) -> list[PersonRow]`, `load_decisions(conn) -> dict[str, str]`.
  - `apply_sync(conn, plan: SyncPlan) -> dict` → `{"linked": int, "added": list[NewPerson], "held_new": list[Held]}`. В одной транзакции: `UPDATE person SET emp_uuid = … WHERE id = … AND emp_uuid IS NULL`; `INSERT INTO person (full_name, name_key, shift, current_site_id, site_since, emp_uuid) … ON CONFLICT (name_key) DO NOTHING RETURNING id` (в `added` — только вставленные); upsert отложенных; `held_new` — те, у кого `notified_at IS NULL`, им сразу `notified_at = now()`; строки `tabeli_hold` без `decision`, которых нет в `plan.held`, удаляются; строки с номером, ставшим связанным или добавленным, удаляются всегда. Если что-то изменилось — одна строка `audit_log` (`actor='tabeli'`, `action='tabeli_sync'`, details `{"linked": n, "added": [[id, имя, объект, смена]], "held": [имена held_new]}`).

- [ ] **Step 1: Write the failing tests:**
  - `test_apply_links_and_adds` — после `apply_sync` у связанного `emp_uuid` записан; новичок есть в `person` со всеми полями; ровно одна строка audit `tabeli_sync`.
  - `test_existing_person_fields_untouched` — `full_name`, `shift`, `current_site_id` связанного человека не изменились.
  - `test_car_bot_upsert_keeps_link` — после `apply_sync` выполнить `db.roster.PERSON_UPSERT` с тем же именем и сменой `night` → одна строка, `emp_uuid` прежний.
  - `test_held_notified_once` — два `apply_sync` с тем же отложенным → `held_new` непустой в первый раз и пустой во второй.
  - `test_resolved_hold_row_disappears` — после связи номер уходит из `tabeli_hold`; строка с `decision='skip'` остаётся.
  - `test_nothing_changed_writes_no_audit` — пустой план → audit пуст.
- [ ] **Step 2:** `../.venv/bin/python -m pytest -q -p no:cacheprovider db/test_tabeli_sync_pg.py` — FAIL.
- [ ] **Step 3: Implement** схему и функции из Interfaces.
- [ ] **Step 4:** PASS (без локального Postgres тесты пропускаются — проверить, что они именно прошли, а не пропущены: `-rs`).
- [ ] **Step 5: Commit** `"Табель: таблица отложенных и запись синхронизации в базу"`

### Task 4: клиент Табеля

**Files:**
- Create: `db/tabeli_api.py`
- Test: `db/test_tabeli_api.py`

**Interfaces:**
- Consumes: `TabeliEmployee`, `TabeliMark` из `db/tabeli_sync.py`.
- Produces:
  - `parse_employees(raw: list[dict]) -> list[TabeliEmployee]` — `active` истинно при `active in (1, True)` и `not removed`; `shift` не `day`/`night` → `""`.
  - `parse_marks(raw: dict | list) -> list[TabeliMark]` — принимает и `{records: [...]}`, и список; `timestamp` в мс → America/Chicago; `action` `"in"`/`"out"`; записи без `employee_id` пропускаются.
  - `class TabeliError(Exception)` — несёт только код HTTP или имя исключения.
  - `class TabeliAPI(base_url: str, password: str, opener: Callable = urllib.request.urlopen, timeout: float = 60)` с методами `employees() -> list[TabeliEmployee]` и `marks(since: datetime, until: datetime) -> list[TabeliMark]`. Вход лениво; на 401 один повторный вход; любая другая ошибка → `TabeliError`.

- [ ] **Step 1: Write the failing tests:** `test_parse_employees`, `test_parse_marks_both_shapes`, `test_relogin_once_on_401` (фейковый `opener` считает вызовы `/api/auth/login` == 2 и возвращает данные), `test_error_hides_password` (`opener` бросает `HTTPError(500)` → `TabeliError`, `"secret" not in str(exc)` при пароле `"secret"`).
- [ ] **Step 2:** FAIL. **Step 3:** реализовать. **Step 4:** PASS.
- [ ] **Step 5: Commit** `"Табель: клиент API"`

### Task 5: прогон, сообщение админу, задача раз в час, сухой запуск

**Files:**
- Modify: `db/tabeli_sync.py`, `config.py`, `handlers.py` (рядом с `db_roster_job`), `bot.py` (после `hourly_roster_sync`)
- Test: `db/test_tabeli_sync_pg.py`, `db/test_tabeli_sync.py`

**Interfaces:**
- Consumes: Task 2–4.
- Produces:
  - `run(api: "TabeliAPI", conn, now: datetime, *, apply: bool = True) -> dict` (`db/tabeli_sync.py` не импортирует `db/tabeli_api.py` на уровне модуля: тот сам импортирует dataclass'ы отсюда; аннотация строкой, импорт клиента — внутри `__main__`-блока и в `handlers.py`) — читает сотрудников и отметки за `MARK_DAYS`, `plan_sync`, при `apply` → `apply_sync`; при `apply=False` ничего не пишет и возвращает `{"plan": SyncPlan}`.
  - `report_text(info: dict) -> Optional[str]` — `None`, если `added` и `held_new` пусты; иначе строки `🆕 Из Табеля добавлены в бота: N`, `• Имя — Объект, день|ночь`, затем `Если кто-то из них водитель, ему пока нужна строка в Car Bot.`, затем `⚠️ Не добавлены, похожи на уже записанных: M` и `• ИМЯ ИЗ ТАБЕЛЯ ≈ Имя в базе`. Не длиннее 4000 символов: хвост заменяется на `… и ещё K`.
  - `Config.TABELI_URL`, `Config.TABELI_PASSWORD`, `Config.TABELI_SYNC: bool` (`"1"`, `"true"`, `"yes"`, `"да"`).
  - `BotHandlers.db_tabeli_job(context)` — выходит, если `store.enabled()` ложно, `TABELI_SYNC` выключен или пароля нет; `run` в `asyncio.to_thread` через соединение `db.store._connect()`; `TabeliError` и прочие исключения → `logger.error` с именем типа, без сообщения админу; текст `report_text` уходит в `ADMIN_CHAT_ID`, если он задан.
  - В `bot.py`: `run_repeating(handlers.db_tabeli_job, interval=1 ч, first=8 мин, name="hourly_tabeli_sync")` внутри `if store.apply_schema():`.
  - `python -m db.tabeli_sync --dry` — печатает число связей, список новичков и отложенных; берёт `DATABASE_URL`, `TABELI_URL`, `TABELI_PASSWORD` из окружения, базу открывает только на чтение.

- [ ] **Step 1: Write the failing tests:**
  - `test_run_end_to_end` (pg, фейковый API с Fedorov и одним похожим) → человек добавлен, `report_text` содержит `Anatolii Fedorov — Brownsville, день` и `≈`.
  - `test_run_dry_writes_nothing` → `person` и `tabeli_hold` не изменились.
  - `test_job_off_without_password` и `test_job_api_down_sends_nothing` (бот-заглушка по образцу `Bot` из `db/test_hotel_flows_pg.py`: `config = SimpleNamespace(...)`, `context.bot.send_message` пишет в список) → список пуст, в базе изменений нет.
  - `test_report_text_none_when_nothing_new`, `test_report_text_truncates` (300 отложенных → `len <= 4000`, оканчивается на `… и ещё N`).
- [ ] **Step 2:** FAIL. **Step 3:** реализовать. **Step 4:** весь набор на 3.14 и 3.11 — PASS; сборка `python /private/tmp/claude-501/s/769150121607/scratchpad/build311.py` (или `python -c "import bot; bot.build_app"` с пустым токеном) без ошибок.
- [ ] **Step 5: Commit** `"Табель: прогон раз в час, сообщение админу, сухой запуск"`

### Task 6: выкладка (без кода, всё по слову пользователя)

- [ ] **Step 1:** Сухой запуск на проде из архива ветки: `TABELI_PASSWORD` — на лету, как в `cartracker-lib/tab.py`, не печатать. Ожидание по данным 12/31: связей ≈ 1738, новичков ≈ 11, отложенных ≈ 33.
- [ ] **Step 2:** До включения вручную (actor `admin:claude`, audit) проставить `emp_uuid` троим, кого FIXED переименовал: Freddy Castillo → Freddy Orozco, José Rodolfo Bautista Jaimes → Joae Rodolfo, Saidyakhyokhon Khonov → Saidkhon Aripkhonov. Повторить сухой запуск: новичков ≈ 8.
- [ ] **Step 3:** Показать пользователю списки новичков и отложенных; решения по отложенным записать в `tabeli_hold.decision` только после ответа.
- [ ] **Step 4:** Ревью ветки, затем PR и слияние только по слову пользователя (`TABELI_SYNC` не задан — задача выключена).
- [ ] **Step 5:** Пользователь сам задаёт в Railway `TABELI_PASSWORD` и `TABELI_SYNC=1`. После ближайшего прогона проверить лог деплоя (маскировать), строку audit `tabeli_sync` и сообщение в админ-чате.
- [ ] **Step 6:** Обновить память (`feedback_new_people_db_only.md`): новичков из Табеля бот теперь заводит сам; водителям строка в Car Bot по-прежнему нужна.
