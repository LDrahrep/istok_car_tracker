from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

# Мест в машине. 12/11/2026 — шесть: у водителей Suburban и минивэны на
# пять-шесть человек. В листе drivers_passengers Passenger1..4 стоят в E:H,
# Passenger5..6 — после site, в J:K. Тот же лимит держат db/capture, db/export,
# db/importer, db/mirror и CHECK seat в schema.sql.
MAX_PASSENGERS = 6
PASSENGER_KEYS = tuple(f"Passenger{i}" for i in range(1, MAX_PASSENGERS + 1))


def normalize_text(s: str) -> str:
    s = (s or "").replace('\u00a0', ' ').replace('\u200b', '').replace('\ufeff', '')
    # Ударения не различаем: «Jesús» на телефоне набирают как «Jesus»,
    # а в ростере бывает и так и так.
    s = "".join(c for c in unicodedata.normalize("NFKD", s)
                if not unicodedata.combining(c))
    return " ".join(s.split()).casefold()


def normalize_sorted(s: str) -> str:
    return " ".join(sorted(normalize_text(s).split()))


def split_passenger_names(text: str) -> list[str]:
    """Имена пассажиров из сообщения водителя.

    Есть запятая или точка с запятой — делим по ним, а перенос строки считаем
    пробелом: водители пишут «Mariia Tcyrenzhapova, Bator↵Tcyrenzhapov», и
    перенос посреди имени не должен его разрезать. Иначе — по строке на имя.
    """
    text = text or ""
    if re.search(r"[,;]", text):
        parts = re.split(r"[,;]", text)
    else:
        parts = text.splitlines()
    return [" ".join(p.split()) for p in parts if p.strip()]


def normalize_shift(raw: str) -> str:
    s = normalize_text(raw)

    if s in ("day",):
        return "day"

    if s in ("night",):
        return "night"

    if s in ("meltech day",):
        return "meltech_day"

    if s in ("meltech night",):
        return "meltech_night"

    # Обратная совместимость: старое "Meltech" (без Day/Night) → meltech_day
    if s in ("meltech",):
        return "meltech_day"

    if not s:
        return "unknown"

    return "other"


class ShiftType(Enum):
    DAY = "day"
    NIGHT = "night"
    MELTECH_DAY = "meltech_day"
    MELTECH_NIGHT = "meltech_night"
    UNKNOWN = "unknown"
    OTHER = "other"

    @staticmethod
    def from_string(raw: str) -> "ShiftType":
        s = normalize_shift(raw)
        for member in ShiftType:
            if member.value == s:
                return member
        return ShiftType.OTHER

    def to_display(self) -> str:
        if self == ShiftType.DAY:
            return "Day"
        if self == ShiftType.NIGHT:
            return "Night"
        if self == ShiftType.MELTECH_DAY:
            return "Meltech Day"
        if self == ShiftType.MELTECH_NIGHT:
            return "Meltech Night"
        if self == ShiftType.UNKNOWN:
            return "Unknown"
        return "Other"


class SheetError(Exception):
    pass


class ValidationError(Exception):
    pass


@dataclass
class Employee:
    name: str
    phone: str = ""
    shift: str = "unknown"
    rides_with: str = ""
    tg_id: Optional[int] = None

    @staticmethod
    def from_row(row: dict) -> "Employee":
        # DriverTGID = ID водителя, с которым едет сотрудник (переименовано с telegramID).
        # Старые имена оставлены запасными на случай неполной миграции.
        tg_raw = (
            row.get("DriverTGID")
            or row.get("telegramID")
            or row.get("telegramid")
            or ""
        ).strip()
        tg_id = int(tg_raw) if tg_raw.isdigit() else None

        # Колонка с именем может называться "Employee", "Name",
        # или вообще не иметь заголовка (пустая строка "").
        name = (
            row.get("Employee")
            or row.get("Name")
            or row.get("")
            or ""
        )

        return Employee(
            name=name.strip() if name else "",
            phone=row.get("Phone Number") or "",
            shift=row.get("Shift") or "",
            rides_with=row.get("Rides with") or "",
            tg_id=tg_id,
        )


@dataclass
class Driver:
    name: str
    tg_id: int
    username: str = ""
    phone: str = ""
    car: str = ""
    plates: str = ""
    shift: str = ""
    city: str = ""
    state: str = ""
    is_active: bool = True

    @staticmethod
    def from_row(row: dict) -> "Driver":
        tg_raw = (row.get("telegramID") or "").strip()
        if not tg_raw.isdigit():
            raise ValidationError("Driver telegramID missing")

        is_active_raw = str(row.get("isActive") or "TRUE").strip().casefold()

        return Driver(
            name=row.get("Name") or "",
            tg_id=int(tg_raw),
            username=(row.get("Username") or "").strip(),
            phone=(row.get("Phone Number") or row.get("Phone") or "").strip(),
            car=row.get("Car") or "",
            plates=row.get("Plates") or "",
            shift=row.get("Shift") or "",
            city=(row.get("City") or "").strip(),
            state=(row.get("State") or "").strip(),
            is_active=is_active_raw != "false",
        )


@dataclass
class DriverPassengers:
    driver_name: str
    driver_tgid: int
    passengers: list[str]
    shift_raw: str = ""

    @staticmethod
    def from_row(row: dict) -> "DriverPassengers":
        tg_raw = (row.get("telegramID") or "").strip()
        if not tg_raw.isdigit():
            raise ValidationError("DriverPassengers telegramID missing")

        passengers = []
        for key in PASSENGER_KEYS:
            val = (row.get(key) or "").strip()
            if val:
                passengers.append(val)

        return DriverPassengers(
            driver_name=row.get("Name") or "",
            driver_tgid=int(tg_raw),
            passengers=passengers,
            shift_raw=row.get("Shift") or "",
        )

@dataclass(frozen=True)
class Reason:
    """Причина отказа в машинном виде: код локали + подстановки.

    Слой данных не знает ни языка пользователя, ни того, как называется
    кнопка в его клавиатуре, — поэтому он не должен собирать текст. Раньше
    собирал: validate_passengers возвращал готовые русские строки, и
    англоязычный водитель получал ответ вперемешку — часть по-английски
    из локали, часть по-русски из sheets.py.

    Тот же тип переиспользуется, когда причину сообщает не проверка, а
    ограничение в схеме: имя ограничения отображается в такой же код.
    """
    code: str
    params: dict = field(default_factory=dict)
