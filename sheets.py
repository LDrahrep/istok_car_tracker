from __future__ import annotations

import time
import logging
from typing import Callable, Optional

import gspread
import difflib
import requests
from gspread.exceptions import APIError
from google.oauth2.service_account import Credentials


from models import (
    MAX_PASSENGERS,
    PASSENGER_KEYS,
    Reason,
    Driver,
    DriverPassengers,
    Employee,
    ShiftType,
    SheetError,
    normalize_text,
    normalize_sorted,
)

logger = logging.getLogger(__name__)

# Retry при 429 (quota exceeded)
_RETRY_MAX = 3
_RETRY_BASE_WAIT = 10  # seconds

# Микро-кеш: дедупликация чтений в рамках одной операции (< 1 сек).
# НЕ влияет на корректность: после каждой записи кеш инвалидируется,
# а TTL настолько мал, что между разными пользовательскими действиями
# всегда будут свежие данные.
_OP_CACHE_TTL = 3  # seconds


# Ещё не вычислено (None — законный ответ: «база недоступна, без фильтра»).
_UNSET = object()


def suggest_names(raw: str, employees: list, driver_shift, *,
                  any_shift: bool = False,
                  keep: Optional[Callable[[str], bool]] = None) -> tuple[list[str], list[str]]:
    """Подсказки для ненайденного имени: (своя смена, другие смены).

    Сравниваем отсортированные слова без ударений, а не сырые строки:
    «Abdurahimov Dzhamshed» против «Dzhamshed Abdurakhimov» по сырым строкам
    похожи на 0.42 и подсказка уходила к чужим людям, по словам — 0.98.
    Совпала фамилия (или любое слово от 4 букв) — тоже кандидат: водители
    пишут второе имя («Enrique» вместо «Asdrubal»).

    Свою смену возвращаем отдельно — её можно предложить кнопкой. Другие
    смены только называем: добавить такого человека всё равно нельзя,
    зато видно, чья смена устарела.

    keep(имя) — кого вообще можно подсказывать (п.21: без «призраков» и
    людей из другого города); отсеянные не занимают места в первой тройке.
    """
    key = normalize_sorted(raw)
    tokens = {t for t in key.split() if len(t) >= 4}
    same: dict[str, str] = {}
    other: dict[str, str] = {}
    for e in employees:
        if not e.name or (keep is not None and not keep(e.name)):
            continue
        shift = ShiftType.from_string(e.shift)
        bucket = same if (any_shift or shift == driver_shift) else other
        bucket.setdefault(normalize_sorted(e.name),
                          e.name if bucket is same else f"{e.name} ({shift.to_display()})")

    def ranked(pool: dict[str, str], limit: int, cutoff: float) -> list[str]:
        scored = []
        for k, label in pool.items():
            ratio = difflib.SequenceMatcher(None, key, k).ratio()
            if ratio >= cutoff or (tokens & set(k.split())):
                scored.append((ratio, label))
        scored.sort(key=lambda x: -x[0])
        return [label for _, label in scored[:limit]]

    options = ranked(same, 3, 0.75)
    elsewhere = [] if options else ranked(other, 2, 0.8)
    return options, elsewhere


class SheetManager:
    def __init__(self, config):
        self.config = config
        self.client = self._build_client()
        self._spreadsheet = None
        self._ws_cache: dict[str, object] = {}
        self._op_cache: dict[str, tuple[float, list]] = {}

    # -------------------------
    # Google client
    # -------------------------

    def _build_client(self):
        import json

        info = json.loads(self.config.GOOGLE_CREDENTIALS)
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_info(info, scopes=scopes)
        return gspread.authorize(creds)

    def _retry(self, fn):
        """Execute fn with retry on transient Google API errors."""
        _RETRIABLE = {429, 500, 502, 503, 504}
        for attempt in range(_RETRY_MAX + 1):
            try:
                return fn()
            except APIError as e:
                if e.response.status_code in _RETRIABLE and attempt < _RETRY_MAX:
                    wait = (attempt + 1) * _RETRY_BASE_WAIT
                    logger.warning(
                        "Sheets API error %s, retry %d/%d in %ds",
                        e.response.status_code,
                        attempt + 1, _RETRY_MAX, wait,
                    )
                    time.sleep(wait)
                    self._spreadsheet = None
                    continue
                raise
            # Google иногда рвёт соединение, не ответив кодом: 17.11 так
            # пропал вечерний снимок (RemoteDisconnected). Повторяем так же.
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                if attempt < _RETRY_MAX:
                    wait = (attempt + 1) * _RETRY_BASE_WAIT
                    logger.warning(
                        "Sheets connection error (%s), retry %d/%d in %ds",
                        type(e).__name__, attempt + 1, _RETRY_MAX, wait,
                    )
                    time.sleep(wait)
                    self._spreadsheet = None
                    continue
                raise

    def _open(self):
        """Return cached Spreadsheet object (one API call on first use)."""
        if self._spreadsheet is None:
            self._spreadsheet = self._retry(
                lambda: self.client.open_by_key(self.config.SPREADSHEET_ID)
            )
        return self._spreadsheet

    def _ws(self, name: str):
        if name not in self._ws_cache:
            self._ws_cache[name] = self._retry(
                lambda: self._open().worksheet(name)
            )
        return self._ws_cache[name]

    def _values(self, name: str):
        now = time.time()
        cached = self._op_cache.get(name)
        if cached:
            ts, data = cached
            if now - ts < _OP_CACHE_TTL:
                return data
        data = self._retry(lambda: self._ws(name).get_all_values())
        self._op_cache[name] = (now, data)
        return data

    def _invalidate(self, name: str):
        """Сбросить микро-кеш для листа после записи."""
        self._op_cache.pop(name, None)

    # -------------------------
    # helpers
    # -------------------------

    @staticmethod
    def _cell_eq(cell: str, tg_id: int) -> bool:
        """Строгое сравнение TGID по требованиям: str(cell).strip() == str(tg_id)."""
        return str(cell).strip() == str(tg_id)

    @staticmethod
    def _col_map(headers):
        return {h.strip(): i for i, h in enumerate(headers)}

    @staticmethod
    def _col_letter(idx: int) -> str:
        """0-based index → A1 notation (A, B, ..., Z, AA, AB, ...)."""
        result = ""
        while True:
            result = chr(ord('A') + idx % 26) + result
            idx = idx // 26 - 1
            if idx < 0:
                break
        return result

    @staticmethod
    def _col_get(col: dict, *keys):
        """Get column index, trying keys in order. Safe for index 0."""
        for k in keys:
            v = col.get(k)
            if v is not None:
                return v
        return None

    @staticmethod
    def _row_dict(headers, row):
        return {
            headers[i]: row[i] if i < len(row) else ""
            for i in range(len(headers))
        }

    # =========================
    # Employees
    # =========================

    def get_all_employees(self) -> list[Employee]:
        """Справочник для РАБОТЫ бота: из БД, если включено, иначе из листа.

        Откат на Sheets при любой неудаче — чтение из базы не должно
        становиться единственной точкой отказа, пока переход не завершён.

        НЕ использовать в импорте: он наполняет базу, и если возьмёт
        справочник отсюда, то скормит ей её же данные. Ровно так и вышло
        08.10 — синхронизация честно работала каждый час и не меняла
        ничего, а правки смен в таблице не доходили до бота вовсе.
        Для импорта есть employees_from_sheet().
        """
        from db import read as db_read

        if db_read.enabled():
            from_db = db_read.employees()
            if from_db:
                return from_db
            logger.warning("USE_DB_READS включён, но база не ответила — читаю лист")

        return self.employees_from_sheet()

    def employees_from_sheet(self) -> list[Employee]:
        """Справочник строго из листа, мимо базы. Источник истины для импорта."""
        values = self._values(self.config.EMPLOYEES_SHEET)
        if not values or len(values) < 2:
            logger.warning("get_all_employees: no data (rows=%d)", len(values) if values else 0)
            return []

        headers = values[0]
        logger.info(
            "get_all_employees: sheet=%s rows=%d headers=%r",
            self.config.EMPLOYEES_SHEET, len(values) - 1, headers,
        )

        employees = []
        for r in values[1:]:
            rd = self._row_dict(headers, r)
            emp = Employee.from_row(rd)
            employees.append(emp)

        with_name = [e for e in employees if e.name]
        logger.info(
            "get_all_employees: total=%d with_name=%d sample_names=%r",
            len(employees), len(with_name),
            [e.name for e in with_name[:5]],
        )
        return employees

    def get_employee_by_name(self, name: str) -> Optional[Employee]:
        n = normalize_text(name)
        n_sorted = normalize_sorted(name)
        all_emp = self.get_all_employees()
        logger.info(
            "get_employee_by_name: looking for %r (normalized=%r) in %d employees",
            name, n, len(all_emp),
        )

        reversed_match: Optional[Employee] = None
        for e in all_emp:
            if not e.name:
                continue
            en = normalize_text(e.name)
            if en == n:
                return e
            if reversed_match is None and normalize_sorted(e.name) == n_sorted:
                reversed_match = e

        if reversed_match:
            logger.info(
                "get_employee_by_name: matched %r via reversed-token lookup -> %r",
                name, reversed_match.name,
            )
            return reversed_match

        # Дополнительная диагностика: покажем первые 10 нормализованных имён
        sample = [normalize_text(e.name) for e in all_emp if e.name][:10]
        logger.warning(
            "get_employee_by_name: NOT FOUND %r among %d employees. Sample normalized: %r",
            n, len(all_emp), sample,
        )
        return None

    def get_employee_by_tgid(self, tg_id: int) -> Optional[Employee]:
        for e in self.get_all_employees():
            if e.tg_id and int(e.tg_id) == int(tg_id):
                return e
        return None

    def get_shift_for_tgid(self, tg_id: int) -> ShiftType:
        # Смена водителя — из drivers, как в validate_passengers. Справочник
        # из базы знает DriverTGID только по сегодняшним поездкам: утром их
        # нет, и рассылка по смене уходила 0 водителям.
        driver = self.get_driver(tg_id)
        if driver:
            shift = ShiftType.from_string(driver.shift)
            if shift != ShiftType.UNKNOWN:
                return shift
        emp = self.get_employee_by_tgid(tg_id)
        return ShiftType.from_string(emp.shift if emp else "")

    # =========================
    # Drivers
    # =========================

    def get_all_driver_tgids(self) -> list[int]:
        """Получить все уникальные telegramID из таблицы drivers."""
        values = self._values(self.config.DRIVERS_SHEET)
        if not values or len(values) < 2:
            return []

        headers = values[0]
        col = self._col_map(headers)
        tg_col = col.get("telegramID")
        if tg_col is None:
            return []

        seen = set()
        result = []
        for row in values[1:]:
            if tg_col < len(row):
                raw = str(row[tg_col]).strip()
                if raw.isdigit() and raw not in seen:
                    seen.add(raw)
                    result.append(int(raw))
        return result

    def get_driver(self, tg_id: int) -> Optional[Driver]:
        values = self._values(self.config.DRIVERS_SHEET)
        if not values or len(values) < 2:
            return None

        headers = values[0]
        col = self._col_map(headers)
        tg_col = col.get("telegramID")

        if tg_col is None:
            return None

        for row in values[1:]:
            if tg_col < len(row) and self._cell_eq(row[tg_col], tg_id):
                return Driver.from_row(self._row_dict(headers, row))

        return None

    def is_name_taken_by_other_driver(self, name: str, tg_id: int) -> bool:
        """Проверить, зарегистрировал ли другой водитель (другой tg_id) это имя."""
        values = self._values(self.config.DRIVERS_SHEET)
        if not values or len(values) < 2:
            return False

        headers = values[0]
        col = self._col_map(headers)
        name_col = col.get("Name")
        tg_col = col.get("telegramID")
        if name_col is None or tg_col is None:
            return False

        n = normalize_text(name)
        for row in values[1:]:
            if name_col < len(row) and normalize_text(row[name_col]) == n:
                if tg_col < len(row):
                    raw = str(row[tg_col]).strip()
                    if raw.isdigit() and int(raw) != tg_id:
                        return True
        return False

    def upsert_driver(self, driver: Driver):
        values = self._values(self.config.DRIVERS_SHEET)
        if not values:
            raise SheetError("drivers sheet empty")

        headers = values[0]
        col = self._col_map(headers)
        tg_col = col.get("telegramID")
        if tg_col is None:
            raise SheetError("telegramID column not found in drivers")
        ws = self._ws(self.config.DRIVERS_SHEET)

        existing = None
        for i, row in enumerate(values[1:], start=2):
            if tg_col < len(row) and self._cell_eq(row[tg_col], driver.tg_id):
                existing = i
                break

        # ВАЖНО: обновляем ТОЛЬКО те колонки, которые управляются ботом.
        # Это позволяет не затирать вручную заполненные поля (например Shift).
        if existing:
            updates = []

            def put(key: str, value: str):
                idx = col.get(key)
                if idx is None:
                    return
                col_letter = SheetManager._col_letter(idx)
                updates.append({"range": f"{col_letter}{existing}", "values": [[value]]})

            put("Name", driver.name)
            # telegramID обязателен
            col_letter = SheetManager._col_letter(tg_col)
            updates.append({"range": f"{col_letter}{existing}", "values": [[str(driver.tg_id)]]})
            put("Username", driver.username)
            put("Car", driver.car)
            put("Plates", driver.plates)
            put("City", driver.city)
            put("State", driver.state)
            put("isActive", "TRUE" if driver.is_active else "FALSE")
            # Телефон необязателен: пишем только если водитель его дал.
            # Пустым значением затирать нельзя — номер мог вписать админ.
            if driver.phone:
                put("Phone Number", driver.phone)

            ws.batch_update(updates)
            self._invalidate(self.config.DRIVERS_SHEET)
        else:
            # Для новой строки заполняем известные поля, остальные оставляем пустыми.
            row_out = [""] * len(headers)

            if "Name" in col:
                row_out[col["Name"]] = driver.name
            row_out[tg_col] = str(driver.tg_id)

            for key, value in (
                ("Username", driver.username),
                ("Phone Number", driver.phone),
                ("Car", driver.car),
                ("Plates", driver.plates),
                ("City", driver.city),
                ("State", driver.state),
                ("isActive", "TRUE" if driver.is_active else "FALSE"),
            ):
                if key in col:
                    row_out[col[key]] = value

            ws.append_row(row_out, value_input_option="USER_ENTERED")
            self._invalidate(self.config.DRIVERS_SHEET)


    def delete_driver(self, tg_id: int):
        values = self._values(self.config.DRIVERS_SHEET)
        headers = values[0]
        col = self._col_map(headers)
        tg_col = col.get("telegramID")
        if tg_col is None:
            return
        ws = self._ws(self.config.DRIVERS_SHEET)

        for i, row in enumerate(values[1:], start=2):
            if tg_col < len(row) and self._cell_eq(row[tg_col], tg_id):
                ws.delete_rows(i)
                self._invalidate(self.config.DRIVERS_SHEET)
                break


    # =========================
    # DriverPassengers
    # =========================

    def get_driver_passengers(self, tg_id: int) -> Optional[DriverPassengers]:
        values = self._values(self.config.DRIVERS_PASSENGERS_SHEET)
        if not values or len(values) < 2:
            return None

        headers = values[0]
        col = self._col_map(headers)
        tg_col = col.get("telegramID")

        for row in values[1:]:
            if tg_col < len(row) and self._cell_eq(row[tg_col], tg_id):
                return DriverPassengers.from_row(
                    self._row_dict(headers, row)
                )

        return None

    def _mirror_carpool(self, tg_id: int, driver_name: str, passengers):
        """Повторить состав карпула в БД.

        Вызывается из методов записи, а не из обработчиков: состав меняется
        в одиннадцати местах, включая откаты после неудачной записи, и
        подключение к каждому означало бы, что однажды одно забудут.
        Здесь — единственная точка, через которую проходят все изменения.
        """
        try:
            from db import read as db_read
            from db.mirror import sync_carpool

            sync_carpool(tg_id, driver_name, passengers)
            db_read.invalidate()
        except Exception as exc:  # noqa: BLE001 — зеркало не трогает основной путь
            logger.error("mirror: %s", exc)

    # Кто пишет карточки. Бот — «bot»; скрипт админа подписывается сам:
    # sm.actor = "admin:claude". Попадает в след каждой записи (card_write).
    actor = "bot"

    def _card_passengers(self, headers, row) -> list[str]:
        d = self._row_dict(headers, row)
        return [str(d.get(k) or "").strip()
                for k in PASSENGER_KEYS
                if str(d.get(k) or "").strip()]

    def _trace_card(self, tg_id: int, driver_name: str, before, after):
        """След записи карточки: время, кто, состав до и после.

        Часовой журнал видит карточку раз в час, а вписать и убрать пассажира
        успевают между чтениями (12/01/2026: открепление в 16:37:59, повторное
        вписывание в 17:08). Как и зеркало, след не трогает основной путь.
        """
        try:
            from db import mirror

            mirror.log_card_write(tg_id, driver_name, before, after, actor=self.actor)
        except Exception as exc:  # noqa: BLE001
            logger.error("card trace: %s", exc)

    def upsert_driver_passengers(self, dp: DriverPassengers):
        values = self._values(self.config.DRIVERS_PASSENGERS_SHEET)
        headers = values[0]
        col = self._col_map(headers)
        tg_col = col.get("telegramID")
        if tg_col is None:
            raise SheetError("telegramID column not found in drivers_passengers")
        ws = self._ws(self.config.DRIVERS_PASSENGERS_SHEET)

        existing = None
        for i, row in enumerate(values[1:], start=2):
            if tg_col < len(row) and self._cell_eq(row[tg_col], dp.driver_tgid):
                existing = i
                break

        # ВАЖНО: при обновлении не затираем неуправляемые колонки (например Shift).
        if existing:
            updates = []

            def put(key: str, value: str):
                idx = col.get(key)
                if idx is None:
                    return
                col_letter = SheetManager._col_letter(idx)
                updates.append({"range": f"{col_letter}{existing}", "values": [[value]]})

            put("Name", dp.driver_name)
            col_letter = SheetManager._col_letter(tg_col)
            updates.append({"range": f"{col_letter}{existing}", "values": [[str(dp.driver_tgid)]]})

            for i, key in enumerate(PASSENGER_KEYS):
                put(key, dp.passengers[i] if i < len(dp.passengers) else "")

            before = self._card_passengers(headers, values[existing - 1])
            ws.batch_update(updates)
            self._invalidate(self.config.DRIVERS_PASSENGERS_SHEET)
            self._mirror_carpool(dp.driver_tgid, dp.driver_name, dp.passengers)
            self._trace_card(dp.driver_tgid, dp.driver_name, before, dp.passengers)
        else:
            row_out = [""] * len(headers)

            if "Name" in col:
                row_out[col["Name"]] = dp.driver_name
            row_out[tg_col] = str(dp.driver_tgid)

            for idx, key in enumerate(PASSENGER_KEYS):
                if key in col:
                    row_out[col[key]] = dp.passengers[idx] if idx < len(dp.passengers) else ""

            ws.append_row(row_out, value_input_option="USER_ENTERED")
            self._invalidate(self.config.DRIVERS_PASSENGERS_SHEET)
            self._mirror_carpool(dp.driver_tgid, dp.driver_name, dp.passengers)
            self._trace_card(dp.driver_tgid, dp.driver_name, [], dp.passengers)

    def delete_driver_passengers(self, tg_id: int) -> bool:
        """Удалить строку водителя из drivers_passengers по TGID."""
        values = self._values(self.config.DRIVERS_PASSENGERS_SHEET)
        if not values or len(values) < 2:
            return False

        headers = values[0]
        col = self._col_map(headers)
        tg_col = col.get("telegramID")
        if tg_col is None:
            return False

        ws = self._ws(self.config.DRIVERS_PASSENGERS_SHEET)
        for i, row in enumerate(values[1:], start=2):
            if tg_col < len(row) and self._cell_eq(row[tg_col], tg_id):
                ws.delete_rows(i)
                self._invalidate(self.config.DRIVERS_PASSENGERS_SHEET)
                # Удаление строки — это тоже состояние: пассажиров больше нет.
                self._mirror_carpool(tg_id, "", [])
                name = str(self._row_dict(headers, row).get("Name") or "").strip()
                self._trace_card(tg_id, name, self._card_passengers(headers, row), [])
                return True

        return False

    def clear_rides_with(self, *, names: set[str]) -> int:
        """Очистить employees.Rides with И employees.telegramID для сотрудников.

        Поиск ТОЛЬКО по имени (колонка Employee/Name).
        Возвращает число обновлённых строк.
        """
        names_norm = {normalize_text(n) for n in names if n}
        if not names_norm:
            return 0

        values = self._values(self.config.EMPLOYEES_SHEET)
        if not values or len(values) < 2:
            return 0

        headers = values[0]
        col = self._col_map(headers)

        tg_col = self._col_get(col, "DriverTGID", "telegramID", "telegramid")
        name_col = self._col_get(col, "Employee", "Name", "")
        rides_col = col.get("Rides with")

        if rides_col is None or name_col is None:
            return 0

        ws = self._ws(self.config.EMPLOYEES_SHEET)
        updates = []
        matched = 0

        for idx, row in enumerate(values[1:], start=2):
            row_name = ""
            if name_col < len(row):
                row_name = str(row[name_col] or "")

            if not row_name or normalize_text(row_name) not in names_norm:
                continue

            matched += 1

            rides_letter = SheetManager._col_letter(rides_col)
            updates.append({"range": f"{rides_letter}{idx}", "values": [[""]]})

            if tg_col is not None:
                tg_letter = SheetManager._col_letter(tg_col)
                updates.append({"range": f"{tg_letter}{idx}", "values": [[""]]})

        if not updates:
            return 0

        ws.batch_update(updates)
        self._invalidate(self.config.EMPLOYEES_SHEET)
        return matched

    def assign_passengers_to_driver(
        self,
        driver_tgid: int,
        driver_name: str,
        passenger_names: list[str],
    ) -> int:
        """Записать в employees.Rides_with и employees.telegramID данные водителя
        для каждого пассажира (по имени). Также записывает водителя самого к себе.

        Возвращает число обновлённых строк.
        """
        names_to_assign = {normalize_text(n) for n in passenger_names if n}
        # Водитель тоже приписывается к себе
        names_to_assign.add(normalize_text(driver_name))

        values = self._values(self.config.EMPLOYEES_SHEET)
        if not values or len(values) < 2:
            return 0

        headers = values[0]
        col = self._col_map(headers)

        name_col = self._col_get(col, "Employee", "Name", "")
        rides_col = col.get("Rides with")
        tg_col = self._col_get(col, "DriverTGID", "telegramID", "telegramid")

        if name_col is None or rides_col is None or tg_col is None:
            return 0

        ws = self._ws(self.config.EMPLOYEES_SHEET)
        updates = []

        for idx, row in enumerate(values[1:], start=2):
            row_name = ""
            if name_col < len(row):
                row_name = str(row[name_col] or "")

            if not row_name or normalize_text(row_name) not in names_to_assign:
                continue

            # Записываем Rides with = имя водителя
            rides_letter = SheetManager._col_letter(rides_col)
            updates.append({"range": f"{rides_letter}{idx}", "values": [[driver_name]]})

            # Записываем telegramID = ID водителя
            tg_letter = SheetManager._col_letter(tg_col)
            updates.append({"range": f"{tg_letter}{idx}", "values": [[str(driver_tgid)]]})

        if not updates:
            return 0

        ws.batch_update(updates)
        self._invalidate(self.config.EMPLOYEES_SHEET)
        return len(updates) // 2  # каждый сотрудник = 2 обновления

    # =========================
    # Passenger lookup
    # =========================

    def find_driver_for_passenger(self, passenger_name: str) -> Optional[tuple[int, str]]:
        """Найти водителя, у которого указанный сотрудник записан пассажиром.

        В таблице drivers_passengers пассажиры хранятся по имени (Passenger1..Passenger6),
        поэтому ищем по нормализованному имени. Порядок слов не важен, как
        и в базе (`name_key`): «Akmal Shah» в чужой карточке и «Shah Akmal»
        в запросе — один человек, и пропустить его значит записать дубль.

        Возвращает (driver_tgid, driver_name) или None.
        """
        n = normalize_sorted(passenger_name)
        if not n:
            return None

        values = self._values(self.config.DRIVERS_PASSENGERS_SHEET)
        if not values or len(values) < 2:
            return None

        headers = values[0]
        col = self._col_map(headers)
        tg_col = col.get("telegramID")
        name_col = col.get("Name")

        passenger_cols = [col.get(k) for k in PASSENGER_KEYS]

        for row in values[1:]:
            hit = False
            for pc in passenger_cols:
                if pc is None or pc >= len(row):
                    continue
                if normalize_sorted(row[pc]) == n:
                    hit = True
                    break
            if not hit:
                continue

            driver_tg = None
            if tg_col is not None and tg_col < len(row):
                raw = str(row[tg_col]).strip()
                if raw.isdigit():
                    driver_tg = int(raw)

            driver_name = ""
            if name_col is not None and name_col < len(row):
                driver_name = str(row[name_col] or "").strip()

            if driver_tg is None:
                continue

            return driver_tg, driver_name

        return None

    # =========================
    # Validation
    # =========================

    def blocked_passenger_keys(self) -> set[str]:
        """Кого админ запретил вписывать (name_key). Без базы — никого."""
        from db import blocks

        return blocks.keys()

    def held_passenger_keys(self, driver_tgid: int) -> set[str]:
        """Кого админ открепил от этого водителя (name_key). Без базы — никого."""
        from db import holds

        return holds.keys_for(driver_tgid)

    def passenger_last_marks(self, keys: list[str]):
        """Отметки табеля для предупреждения «давно без отметок». Сбой — None."""
        from db import read

        try:
            return read.last_marks(keys)
        except Exception:
            logger.exception("passenger_last_marks: база недоступна, проверка пропущена")
            return None

    # Сколько дней без отметок (от последнего дня табеля в базе) — «давно».
    STALE_DAYS = 14

    def suggestion_facts(self):
        """Отметки, город объекта и дата заведения людей — для «Похожих». Сбой — None."""
        from db import read

        try:
            return read.suggestion_facts()
        except Exception:
            logger.exception("suggestion_facts: база недоступна, подсказки без фильтра")
            return None

    def suggestion_filter(self, driver_name: str) -> Optional[Callable[[str], bool]]:
        """П.21: кого можно подсказать водителю вместо ненайденного имени.

        12/14 водитель принял подсказку «Alijon Akhmedov» (ни объекта, ни
        отметок) — 8 дней сгорели; 12/07 другой получил человека из чужого
        города. Подсказываем только тех, у кого свежие отметки (или кого
        завели недавно — табель новичка ещё не загружен), и только из города
        водителя. Человека нет в базе (только что внесён в Car Bot) или город
        водителя неизвестен — этот критерий не применяем. База недоступна —
        None, подсказки как раньше.
        """
        from db.importer import name_key

        res = self.suggestion_facts()
        if not res:
            return None
        ref, facts = res
        driver = facts.get(name_key(driver_name or ""))
        driver_city = driver[1] if driver else None

        def keep(name: str) -> bool:
            f = facts.get(name_key(name))
            if f is None:
                return True
            last, city, created = f
            seen = last if last is not None else created
            if seen is None or (ref - seen).days > self.STALE_DAYS:
                return False
            return not (driver_city and city and city != driver_city)
        return keep

    def stale_warnings(self, valid: list, all_employees: list, driver_shift) -> list[Reason]:
        """П.8: пассажир раньше отмечался, а последние две недели — нет.

        Чаще всего водитель выбрал не того человека с похожим именем
        (Akhmadzhon вместо Akmaldzhon, 11/23). Предлагаем похожих из своей смены,
        у кого отметки свежие. Не отказ — водитель мог и правда взять человека.
        """
        from db.importer import name_key

        if not valid:
            return []
        options = {}
        for emp in valid:
            others = [e for e in all_employees if name_key(e.name) != name_key(emp.name)]
            options[emp.name] = suggest_names(emp.name, others, driver_shift)[0]
        keys = {name_key(e.name) for e in valid} | {
            name_key(n) for opts in options.values() for n in opts}
        res = self.passenger_last_marks(sorted(keys))
        if not res:
            return []
        ref, last = res
        fresh = lambda d: d is not None and (ref - d).days <= self.STALE_DAYS
        out = []
        for emp in valid:
            d = last.get(name_key(emp.name))
            if d is None or fresh(d):
                continue
            similar = [n for n in options[emp.name] if fresh(last.get(name_key(n)))][:3]
            params = {"name": emp.name, "since": d.strftime("%m/%d")}
            if similar:
                out.append(Reason("passenger_warning.stale_suggest",
                                  {**params, "suggestions": ", ".join(similar)}))
            else:
                out.append(Reason("passenger_warning.stale", params))
        return out

    def validate_passengers(
        self, driver_tgid: int, names: list[str]
    ) -> tuple[list[Employee], list[Reason], list[Reason]]:
        """Валидация пассажиров.

        ВАЖНО: в employees.telegramID хранится ID ВОДИТЕЛЯ (не сотрудника).
        Поэтому смену водителя берём из таблицы drivers, а проверку
        «водитель = пассажир» делаем ТОЛЬКО по имени.

        Критерии добавления пассажира:
        0. Админ не запретил его вписывать (/block)
        1. Сотрудник существует в employees
        2. Одна смена с водителем (Day/Meltech = одно)
        3. employees.telegramID и Rides with пустые (свободен)
        4. Если telegramID = ID этого водителя → уже приписан к тебе
        5. Если занят другим водителем → ошибка
        """
        errors: list[Reason] = []
        warnings: list[Reason] = []
        valid: list[Employee] = []
        already_assigned: list[str] = []

        # Смену водителя берём из таблицы drivers (там Shift точно его)
        driver_record = self.get_driver(driver_tgid)
        if not driver_record:
            errors.append(Reason("validate.not_a_driver"))
            return [], errors, warnings

        driver_shift = ShiftType.from_string(driver_record.shift)
        # Себя водитель пишет и как «Фамилия Имя» — сравниваем без порядка слов.
        driver_key = normalize_sorted(driver_record.name)

        # Fallback: drivers.Shift заполняется ARRAYFORMULA, которая может не
        # успеть пересчитаться после регистрации. Берём смену напрямую
        # из employees по имени водителя.
        if driver_shift == ShiftType.UNKNOWN:
            emp_driver = self.get_employee_by_name(driver_record.name)
            if emp_driver:
                driver_shift = ShiftType.from_string(emp_driver.shift)

        if driver_shift == ShiftType.UNKNOWN:
            errors.append(Reason("driver.shift_unknown"))
            return [], errors, warnings

        all_employees = [e for e in self.get_all_employees() if e.name]

        employees = {
            normalize_text(e.name): e
            for e in all_employees
        }
        # Индекс по отсортированным токенам для матчинга перевёрнутых имён
        # ("Ivanov Petr" -> "Petr Ivanov"). Если два сотрудника дают один
        # и тот же ключ, оставляем первого — это крайне маловероятный случай.
        employees_sorted = {}
        for e in all_employees:
            key = normalize_sorted(e.name)
            if key and key not in employees_sorted:
                employees_sorted[key] = e

        # кандидаты для подсказок: только сотрудники той же смены
        same_shift_names = [
            e.name
            for e in all_employees
            if ShiftType.from_string(e.shift) == driver_shift
        ]

        # Нового человека вносят в Car Bot, а в базу он попадает только с
        # ежечасной синхронизацией. Не нашли в справочнике — один раз
        # смотрим лист сотрудников, прежде чем отвечать «не добавили».
        sheet_index: Optional[dict] = None

        def from_sheet(raw_name: str) -> Optional[Employee]:
            nonlocal sheet_index
            if sheet_index is None:
                try:
                    rows = [e for e in self.employees_from_sheet() if e.name]
                except Exception:
                    logger.exception("validate_passengers: лист сотрудников недоступен")
                    rows = []
                sheet_index = {}
                for e in rows:
                    sheet_index.setdefault(normalize_sorted(e.name), e)
            return sheet_index.get(normalize_sorted(raw_name))

        # Диагностика: логируем все смены
        shift_counts: dict[str, int] = {}
        for e in all_employees:
            st = ShiftType.from_string(e.shift).value
            shift_counts[st] = shift_counts.get(st, 0) + 1

        logger.info(
            "validate_passengers: driver_tgid=%d driver_shift=%s "
            "all_employees=%d same_shift=%d shift_distribution=%r",
            driver_tgid, driver_shift.value,
            len(all_employees), len(same_shift_names), shift_counts,
        )

        seen = set()
        # Запреты читаются лениво: сообщение из одних опечаток базу не трогает.
        blocked: Optional[set[str]] = None
        held: Optional[set[str]] = None
        # Фильтр подсказок (п.21) — тоже лениво: база нужна только при опечатке.
        suggest_keep = _UNSET
        from db.importer import name_key

        for raw in names:
            n = normalize_text(raw)
            key = normalize_sorted(raw)
            # Один человек дважды в сообщении («Badma Matsakov, Matsakov
            # Badma») — одно место, а не два.
            if not n or key in seen:
                continue

            seen.add(key)

            # Водитель вписал себя — частая ошибка, и порядок слов тут любой.
            if key == driver_key:
                warnings.append(Reason("passenger_warning.self"))
                continue

            emp = employees.get(n)

            if not emp:
                emp = employees_sorted.get(key)
                if emp:
                    logger.info(
                        "validate_passengers: matched %r via reversed-token lookup -> %r",
                        raw, emp.name,
                    )

            if not emp:
                emp = from_sheet(raw)
                if emp:
                    logger.info(
                        "validate_passengers: %r нет в базе, найден в листе -> %r",
                        raw, emp.name,
                    )

            if not emp:
                if suggest_keep is _UNSET:
                    suggest_keep = self.suggestion_filter(driver_record.name)
                options, elsewhere = suggest_names(raw, all_employees, driver_shift,
                                                   keep=suggest_keep)
                if options or elsewhere:
                    warnings.append(Reason(
                        "passenger_warning.not_found_suggest",
                        {"name": raw, "suggestions": ", ".join(options + elsewhere),
                         "options": options},
                    ))
                else:
                    warnings.append(
                        Reason("passenger_warning.not_found", {"name": raw})
                    )
                continue

            emp_key = normalize_sorted(emp.name)
            if emp_key == driver_key:
                warnings.append(Reason("passenger_warning.self"))
                continue
            if emp_key in seen and emp_key != key:
                continue
            seen.add(emp_key)

            # Запрет админа — раньше занятости и смены: водителю важнее знать,
            # что без админа этого человека не взять вовсе.
            if blocked is None:
                blocked = self.blocked_passenger_keys()
            if blocked and name_key(emp.name) in blocked:
                warnings.append(Reason("passenger_warning.blocked", {"name": emp.name}))
                continue

            # Открепил админ от этого водителя — обратно только после /allow.
            if held is None:
                held = self.held_passenger_keys(driver_tgid)
            if held and name_key(emp.name) in held:
                warnings.append(Reason("passenger_warning.unlinked", {"name": emp.name}))
                continue

            # Проверка смены
            p_shift = ShiftType.from_string(emp.shift)
            if p_shift != driver_shift:
                # Называем обе смены: «в другой смене» не даёт админу понять,
                # чья сторона устарела, и отказ выглядит необъяснимым.
                warnings.append(Reason("passenger_warning.wrong_shift", {
                    "name": emp.name,
                    "driver_shift": driver_shift.value,
                    "passenger_shift": p_shift.value,
                }))
                continue

            # --- Двойная роль ---
            # X может быть зарегистрированным водителем, но если у него НЕТ своих
            # пассажиров — его можно взять пассажиром (он сейчас сам никого не везёт).
            # Если у X есть свои пассажиры — нельзя (он активный водитель).
            x_driver = self.get_driver_by_name(emp.name)
            x_is_driver = x_driver is not None

            # Проверка занятости: employees.Rides with / DriverTGID.
            # Self-assignment (X приписан к самому себе как водитель) занятостью НЕ считаем.
            rides_with = (emp.rides_with or "").strip()
            has_driver_id = emp.tg_id is not None
            self_ref = x_is_driver and (
                (rides_with and normalize_text(rides_with) == normalize_text(emp.name))
                or (has_driver_id and int(emp.tg_id) == int(x_driver.tg_id))
            )

            if (rides_with or has_driver_id) and not self_ref:
                # «Едет с» в справочнике — лишь подсказка: при USE_DB_READS оно
                # из сегодняшних поездок в базе и отстаёт от карточек (ночная
                # проверка чистит список после снимка, ручная правка листа не
                # снимает дневных записей бота). Решает живая карточка.
                hit = self.find_driver_for_passenger(emp.name)
                if hit is not None:
                    other_tgid, other_name = hit
                    if int(other_tgid) == int(driver_tgid):
                        already_assigned.append(emp.name)
                    else:
                        warnings.append(Reason(
                            "passenger_warning.already_with_driver",
                            {"name": emp.name, "driver": other_name},
                        ))
                    continue
                # В карточках его нет — запись устарела, человек свободен.

            # X свободен или сам себе водитель. Если это активный водитель со своими
            # пассажирами — брать пассажиром нельзя.
            if x_is_driver and self.driver_own_passenger_count(emp.name) >= 1:
                warnings.append(
                    Reason("passenger_warning.is_active_driver", {"name": emp.name})
                )
                continue

            # Вторая линия защиты: source of truth (drivers_passengers), кроме self.
            hit = self.find_driver_for_passenger(emp.name)
            if hit:
                other_tgid, other_name = hit
                if int(other_tgid) == int(driver_tgid):
                    already_assigned.append(emp.name)
                    continue
                if normalize_text(other_name) != normalize_text(emp.name):
                    warnings.append(Reason(
                        "passenger_warning.already_with_driver",
                        {"name": emp.name, "driver": other_name},
                    ))
                    continue

            valid.append(emp)

        if len(valid) > MAX_PASSENGERS:
            warnings.append(Reason("passenger_warning.too_many"))
            valid = valid[:MAX_PASSENGERS]

        # Все пассажиры уже приписаны к этому водителю
        if not valid and already_assigned and not warnings:
            errors.append(Reason("validate.all_already_yours", {
                "names": "\n".join(f"• {name}" for name in already_assigned),
            }))
            return [], errors, []

        # Часть приписана, часть новая
        if already_assigned:
            for name in already_assigned:
                warnings.append(
                    Reason("passenger_warning.already_yours", {"name": name})
                )

        if not valid and not already_assigned:
            # Подробности лежат в warnings — собрать их вместе с этим
            # сообщением обязан слой, который знает язык пользователя.
            errors.append(Reason("validate.nobody_added"))


        warnings.extend(self.stale_warnings(valid, all_employees, driver_shift))
        return valid, errors, warnings

    # =========================
    # Shift consistency
    # =========================

    def enforce_shift_consistency(self, driver_tgid: int) -> list[str]:
        """Удалить пассажиров, чья смена не совпадает со сменой водителя.

        Запись водителя НЕ удаляется — удаляются только пассажиры с несовпадающей сменой.
        Возвращает список имён удалённых пассажиров.

        ОТКЛЮЧЕНО: сотрудники часто меняют смены, и авто-очистка удаляла ещё
        актуальных пассажиров раньше, чем админ успевал обновить данные.
        Чтобы вернуть прежнее поведение — убери early-return ниже.
        """
        return []

        driver = self.get_driver(driver_tgid)
        if not driver:
            return []

        driver_shift = ShiftType.from_string(driver.shift)
        # Fallback к employees если ARRAYFORMULA ещё не пересчиталась
        if driver_shift == ShiftType.UNKNOWN:
            emp_driver = self.get_employee_by_name(driver.name)
            if emp_driver:
                driver_shift = ShiftType.from_string(emp_driver.shift)
        if driver_shift == ShiftType.UNKNOWN:
            return []

        dp = self.get_driver_passengers(driver_tgid)
        if not dp or not dp.passengers:
            return []

        keep = []
        removed = []

        for pname in dp.passengers:
            emp = self.get_employee_by_name(pname)
            if not emp:
                # Сотрудник не найден — удаляем из списка
                removed.append(pname)
                continue
            p_shift = ShiftType.from_string(emp.shift)
            if p_shift != driver_shift:
                removed.append(pname)
            else:
                keep.append(pname)

        if not removed:
            return []

        dp.passengers = keep
        self.upsert_driver_passengers(dp)
        self.clear_rides_with(names=set(removed))

        logger.info(
            "enforce_shift_consistency: driver_tgid=%d removed=%r kept=%r",
            driver_tgid, removed, keep,
        )

        return removed
    # =========================
    # Cities (справочник для поиска водителя)
    # =========================

    def cities(self) -> list[tuple[str, str]]:
        values = self._values(self.config.CITIES_SHEET)
        if not values or len(values) < 2:
            return []
        col = self._col_map(values[0])
        c_city, c_state = col.get("City"), col.get("State")
        if c_city is None:
            return []
        out, seen = [], set()
        for row in values[1:]:
            city = (row[c_city] if c_city < len(row) else "").strip()
            state = (row[c_state] if c_state is not None and c_state < len(row) else "").strip()
            if not city:
                continue
            key = (normalize_text(city), normalize_text(state))
            if key in seen:
                continue
            seen.add(key)
            out.append((city, state))
        return out

    def states(self) -> list[str]:
        out, seen = [], set()
        for _, state in self.cities():
            if state and normalize_text(state) not in seen:
                seen.add(normalize_text(state))
                out.append(state)
        return out

    def resolve_city(self, raw: str) -> Optional[tuple[str, str]]:
        # Оставлено для обратной совместимости: одно совпадение или None.
        matches = self.find_cities(raw)
        return matches[0] if len(matches) == 1 else None

    def find_cities(self, raw: str) -> list[tuple[str, str]]:
        """Все совпадения по вводу.
        - «San Jose, CA» / «Springfield IL» → точный (город + штат).
        - «Springfield» (без штата) → все пары с этим городом (может быть >1 → уточнять штат).
        - нет совпадений → [].
        """
        n = normalize_text(raw)
        all_c = self.cities()
        # 1) ввод с штатом: последний токен — 2 буквы
        parts = n.replace(",", " ").split()
        if len(parts) >= 2 and len(parts[-1]) == 2:
            st = parts[-1]
            city_part = " ".join(parts[:-1])
            exact = [(c, s) for c, s in all_c
                     if normalize_text(c) == city_part and normalize_text(s) == st]
            if exact:
                return exact
        # 2) полное «city, state» как есть
        exact2 = [(c, s) for c, s in all_c if normalize_text(f"{c}, {s}") == n]
        if exact2:
            return exact2
        # 3) по названию города (может дать несколько штатов)
        return [(c, s) for c, s in all_c if normalize_text(c) == n]

    def state_of_city(self, city: str) -> str:
        n = normalize_text(city)
        for c, s in self.cities():
            if normalize_text(c) == n:
                return s
        return ""

    # =========================
    # Drivers: полный список и поиск по городу/штату
    # =========================

    def all_active_drivers(self) -> list[Driver]:
        values = self._values(self.config.DRIVERS_SHEET)
        if not values or len(values) < 2:
            return []
        headers = values[0]
        out = []
        for row in values[1:]:
            try:
                d = Driver.from_row(self._row_dict(headers, row))
            except Exception:
                continue
            if d.is_active and d.name:
                out.append(d)
        return out

    def find_drivers(self, *, city: str = "", state: str = "") -> list[Driver]:
        drivers = self.all_active_drivers()
        if state:
            n = normalize_text(state)
            drivers = [d for d in drivers if normalize_text(d.state) == n]
        elif city:
            n = normalize_text(city)
            drivers = [d for d in drivers if normalize_text(d.city) == n]
        else:
            return []
        return drivers

    def get_driver_by_name(self, name: str) -> Optional[Driver]:
        """Найти запись водителя по имени (нормализованно). Для проверки двойной роли."""
        n = normalize_text(name)
        values = self._values(self.config.DRIVERS_SHEET)
        if not values or len(values) < 2:
            return None
        headers = values[0]
        col = self._col_map(headers)
        name_col = col.get("Name")
        if name_col is None:
            return None
        for row in values[1:]:
            if name_col < len(row) and normalize_text(row[name_col]) == n:
                try:
                    return Driver.from_row(self._row_dict(headers, row))
                except Exception:
                    return None
        return None

    def sheet_titles(self) -> list[str]:
        """Имена всех листов таблицы.

        Нужно импорту: табели опознаются по суффиксу в имени листа
        (…AMAZON, …BUFFALO), а их состав меняется каждую неделю, поэтому
        перечислять их в конфиге нельзя.
        """
        return [ws.title for ws in self._retry(lambda: self._open().worksheets())]

    def replace_sheet(self, title: str, values: list[list[str]]):
        """Перезаписать лист целиком. Только для выгрузок из БД.

        Защита от промаха именем стоит здесь, а не только у вызывающего:
        метод стирает лист перед записью, и опечатка в названии означала бы
        стёртый `employees`. Префикс проверяется до любого обращения к Google.
        """
        from db.export import check_target

        check_target(title)
        rows = max(len(values), 1)
        cols = max((len(r) for r in values), default=1)

        sheet = self._open()
        try:
            ws = self._retry(lambda: sheet.worksheet(title))
        except gspread.exceptions.WorksheetNotFound:
            ws = self._retry(
                lambda: sheet.add_worksheet(title=title, rows=rows + 10, cols=cols)
            )
        else:
            # Лист должен вмещать выгрузку целиком: update за границы
            # существующего диапазона Sheets не выполнит.
            self._retry(lambda: ws.resize(rows=rows + 10, cols=max(cols, ws.col_count)))
            self._retry(ws.clear)

        self._retry(lambda: ws.update(values=values, range_name="A1"))
        self._invalidate(title)
        return len(values) - 1

    def carpool_counts(self) -> dict[int, int]:
        """telegramID -> сколько пассажиров записано.

        Один проход по листу на весь список водителей: в выдаче поиска их
        бывает несколько десятков, и поштучные запросы выбрали бы квоту
        Google (60 запросов в минуту) с одного нажатия кнопки.
        """
        values = self._values(self.config.DRIVERS_PASSENGERS_SHEET)
        if not values:
            return {}
        col = self._col_map(values[0])
        tg_col = col.get("telegramID")
        if tg_col is None:
            return {}
        p_cols = [col[k] for k in PASSENGER_KEYS
                  if k in col]
        counts: dict[int, int] = {}
        for row in values[1:]:
            raw = str(row[tg_col]).strip() if tg_col < len(row) else ""
            if not raw.isdigit():
                continue
            counts[int(raw)] = sum(
                1 for c in p_cols if c < len(row) and str(row[c]).strip()
            )
        return counts

    def driver_own_passenger_count(self, name: str) -> int:
        """Сколько СВОИХ пассажиров у водителя с этим именем (0, если не водитель)."""
        d = self.get_driver_by_name(name)
        if not d:
            return 0
        dp = self.get_driver_passengers(d.tg_id)
        return len(dp.passengers) if dp else 0

    def unlink_passenger_everywhere(self, passenger_name: str, *, except_tgid: int) -> Optional[tuple[int, str]]:
        """Убрать пассажира из карпула ЛЮБОГО другого водителя (кроме except_tgid).
        Возвращает (tgid, имя) прежнего водителя, у кого убрали, или None.
        Нужно для авто-отвязки: X «пересел за руль»."""
        hit = self.find_driver_for_passenger(passenger_name)
        if not hit:
            return None
        other_tgid, other_name = hit
        if int(other_tgid) == int(except_tgid):
            return None
        # не считаем self-assignment (X приписан к себе) за карпул
        if normalize_sorted(other_name) == normalize_sorted(passenger_name):
            return None
        dp = self.get_driver_passengers(other_tgid)
        if not dp:
            return None
        # Порядок слов не важен, как в find_driver_for_passenger: иначе
        # водителя находим, а «Azizov Kamol» в карточке не вычёркиваем.
        n = normalize_sorted(passenger_name)
        removed = [p for p in dp.passengers if normalize_sorted(p) == n]
        if not removed:
            return None
        dp.passengers = [p for p in dp.passengers if normalize_sorted(p) != n]
        self.upsert_driver_passengers(dp)
        self.clear_rides_with(names={passenger_name, *removed})
        return other_tgid, other_name
