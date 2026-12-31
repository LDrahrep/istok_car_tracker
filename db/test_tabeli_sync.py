"""Новички из Табеля: чистая логика без базы и сети (план 2026-12-31-tabeli-sync)."""
from __future__ import annotations

import os
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.tabeli_sync import (  # noqa: E402
    TabeliMark, display_name, looks_like, match_key, shift_from_marks, site_from_marks,
)

TZ = ZoneInfo("America/Chicago")


def _m(hhmm, action, location="brownsville", day=date(2026, 12, 31), emp="EMP-1"):
    h, m = map(int, hhmm.split(":"))
    return TabeliMark(emp, datetime(day.year, day.month, day.day, h, m, tzinfo=TZ), action, location)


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
