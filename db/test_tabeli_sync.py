"""Новички из Табеля: чистая логика без базы и сети (план 2026-12-31-tabeli-sync)."""
from __future__ import annotations

import os
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.tabeli_sync import (  # noqa: E402
    Held, NewPerson, PersonRow, TabeliEmployee, TabeliMark, display_name, looks_like,
    match_key, plan_sync, report_text, shift_from_marks, site_from_marks, split_message,
)
from db.importer import name_key  # noqa: E402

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


# ─────────────────────────── план синхронизации ───────────────────────────

FEDOROV_MARKS = [_m("18:47", "out", day=date(2026, 12, 30), emp="EMP-9"),
                 _m("07:08", "in", day=date(2026, 12, 31), emp="EMP-9")]


def _emp(eid, name, shift="day", active=True):
    return TabeliEmployee(eid, name, shift, active)


def test_links_unique_name_match():
    plan = plan_sync([_emp("EMP-1", "SAIDMIRZOEV ERAJ")], [],
                     [PersonRow(7, "Eraj Saidmirzoev", None)], {})
    assert plan.links == [(7, "EMP-1")]
    assert plan.adds == []


def test_already_linked_number_is_not_added_after_rename():
    marks = [_m("07:00", "in", emp="EMP-1")]
    plan = plan_sync([_emp("EMP-1", "Freddy Castillo")], marks,
                     [PersonRow(7, "Freddy Orozco", "EMP-1")], {})
    assert plan.links == [] and plan.adds == [] and plan.held == []


def test_adds_newcomer_with_marks():
    plan = plan_sync([_emp("EMP-9", "ANATOLII FEDOROV")], FEDOROV_MARKS,
                     [PersonRow(1, "Anatolii Dorenko", None)], {})
    assert plan.adds == [NewPerson("EMP-9", "Anatolii Fedorov", "anatolii fedorov", "day",
                                   "BROWNSVILLE", date(2026, 12, 30))]
    assert plan.held == []


def test_no_marks_no_add():
    plan = plan_sync([_emp("EMP-9", "ANATOLII FEDOROV")], [], [], {})
    assert plan.adds == [] and plan.held == []


def test_inactive_no_add():
    plan = plan_sync([_emp("EMP-9", "ANATOLII FEDOROV", active=False)], FEDOROV_MARKS, [], {})
    assert plan.adds == [] and plan.held == []


def test_look_alike_is_held():
    marks = [_m("07:00", "in", emp="EMP-9")]
    plan = plan_sync([_emp("EMP-9", "Ahamad Farid Hajezy")], marks,
                     [PersonRow(3, "Ahmad Farid Hajezy", None)], {})
    assert plan.adds == []
    assert plan.held == [Held("EMP-9", "Ahamad Farid Hajezy", "look_alike", ("Ahmad Farid Hajezy",))]


def test_decision_add_overrides_look_alike():
    marks = [_m("07:00", "in", emp="EMP-9")]
    plan = plan_sync([_emp("EMP-9", "Ahamad Farid Hajezy")], marks,
                     [PersonRow(3, "Ahmad Farid Hajezy", None)], {"EMP-9": "add"})
    assert [p.full_name for p in plan.adds] == ["Ahamad Farid Hajezy"]
    assert plan.held == []


def test_decision_skip_drops():
    marks = [_m("07:00", "in", emp="EMP-9")]
    plan = plan_sync([_emp("EMP-9", "Ahamad Farid Hajezy")], marks,
                     [PersonRow(3, "Ahmad Farid Hajezy", None)], {"EMP-9": "skip"})
    assert plan.adds == [] and plan.held == []


def test_tabeli_duplicates_are_held_not_linked():
    marks = [_m("07:00", "in", emp="EMP-1"), _m("07:00", "in", emp="EMP-2")]
    emps = [_emp("EMP-1", "Amin Karimov"), _emp("EMP-2", "KARIMOV AMIN")]
    plan = plan_sync(emps, marks, [], {})
    assert plan.adds == []
    assert {(h.emp_uuid, h.reason) for h in plan.held} == {("EMP-1", "tabeli_dup"), ("EMP-2", "tabeli_dup")}
    plan = plan_sync(emps, marks, [PersonRow(5, "Amin Karimov", None)], {})
    assert plan.links == [] and plan.adds == []


def test_shift_falls_back_to_tabeli_then_unknown():
    marks = [_m("06:54", "out", emp="EMP-9")]
    plan = plan_sync([_emp("EMP-9", "Danzan Garmaev", shift="night")], marks, [], {})
    assert plan.adds[0].shift == "night"
    plan = plan_sync([_emp("EMP-9", "Danzan Garmaev", shift="")], marks, [], {})
    assert plan.adds[0].shift == "unknown"


# ─────────────────────────── сообщение админу ───────────────────────────

def test_report_text_none_when_nothing_new():
    assert report_text({"linked": 5, "added": [], "held_new": []}) is None


def test_report_text_lists_added_and_held():
    added = [NewPerson("EMP-9", "Anatolii Fedorov", "anatolii fedorov", "day",
                       "BROWNSVILLE", date(2026, 12, 30))]
    held = [Held("EMP-5", "Ahamad Farid Hajezy", "look_alike", ("Ahmad Farid Hajezy",)),
            Held("EMP-6", "Amin Karimov", "tabeli_dup", ("KARIMOV AMIN",))]
    text = report_text({"linked": 0, "added": added, "held_new": held})
    assert "🆕 Из Табеля добавлены в бота: 1" in text
    assert "• Anatolii Fedorov — Brownsville, день" in text
    assert "Если кто-то из них водитель, ему пока нужна строка в Car Bot." in text
    assert "⚠️ Не добавлены, похожи на уже записанных: 1" in text
    assert "• Ahamad Farid Hajezy ≈ Ahmad Farid Hajezy" in text
    assert "• Amin Karimov" in text and "Ahmad Farid Hajezy" in text


def test_long_report_is_split_not_cut():
    # Финальное ревью: обрезка «… и ещё N» теряла людей, а отмечены они были все.
    held = [Held(f"EMP-{i}", f"Long Name Number {i:03d}", "look_alike",
                 (f"Long Name Numbr {i:03d}",)) for i in range(300)]
    text = report_text({"linked": 0, "added": [], "held_new": held})
    parts = split_message(text)
    assert len(parts) > 1 and all(len(p) <= 4000 for p in parts)
    assert "\n".join(parts) == text
    assert "Long Name Number 299" in text


def test_split_message_cuts_an_overlong_line():
    parts = split_message("x" * 9000)
    assert [len(p) for p in parts] == [4000, 4000, 1000]


def test_newcomer_name_folded_like_car_bot():
    # Финальное ревью: в Табеле «Marilú García-Pérez», в Car Bot «Marilu Garcia Perez»
    # (так в 6 парах из 7 на проде). Ключ новичка должен совпасть с ключом Car Bot,
    # иначе строка Car Bot заводит второго человека.
    marks = [_m("07:00", "in", emp="EMP-7")]
    plan = plan_sync([_emp("EMP-7", "MARILÚ GARCÍA-PÉREZ")], marks, [], {})
    assert [(p.full_name, p.name_key) for p in plan.adds] == [
        ("Marilu Garcia Perez", name_key("Marilu Garcia Perez"))]
