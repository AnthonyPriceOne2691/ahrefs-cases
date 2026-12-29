"""DR растёт пунктами, а не процентом (Z74).

Примеры приёмки поставки `dr-points`: M194 (таблица, плитка и рост — разность
напечатанных точек), M195 (DR с нуля — тоже пунктами; слово при числе), M196 (без
роста и падение), M197 (остальные метрики — процентом, как раньше), M198 (текст
кейса и сверка его чисел), M199 (лист брифа и подсветка в базе — она же строка
списка пачки), M200 (строки таблицы карточки печатает сервер — те же, что на листе), M201
(без базы и без роста — «—»), M202 (консольный предпросмотр — та же строка, что на листе).
Экран карточки — `web/src/pages/__tests__/card-comparison.test.tsx`.
"""

from __future__ import annotations

from datetime import date

import pytest

from ahrefs_cases.api.routers import projects as projects_router
from ahrefs_cases.cases import highlights as highlights_module
from ahrefs_cases.cases import narrative as narrative_module
from ahrefs_cases.cases import store as store_module
from ahrefs_cases.cases.format import growth, number, percent, rating_points
from ahrefs_cases.cases.model import CaseData, Change, Period
from ahrefs_cases.classify.deltas import Delta
from ahrefs_cases.cli import case_commands
from ahrefs_cases.export.brief_sheet import brief_sections
from ahrefs_cases.export.html_renderer import render_html
from ahrefs_cases.storage._enums import Group
from ahrefs_cases.storage.models.verdict import Verdict

NBSP = "\u00a0"


def _change(subject: str, before: float, after: float) -> Change:
    absolute = after - before
    pct = (absolute / before) * 100 if before > 0 else None
    return Change(
        subject=subject, delta=Delta(before=before, after=after, absolute=absolute, pct=pct)
    )


TRAFFIC = _change("org_traffic", 1000.0, 2600.0)


def _case(*changes: Change) -> CaseData:
    picked = (TRAFFIC, *changes)
    return CaseData(
        title="example.com",
        anonymized=False,
        geo="US",
        niche="fintech",
        service="linkbuilding",
        period=Period(start=date(2025, 1, 1), end=date(2026, 6, 1)),
        work_volume=120,
        group=Group.GOOD,
        ruleset_version="2026-12-A",
        changes=picked,
        highlights=highlights_module.pick(picked),
    )


def test_dr_grows_in_points_of_the_printed_numbers() -> None:
    """M194: точки 52,4 и 58,6 печатаются «52» и «59», и рост — «+7 пунктов», а не «+12 %».

    Пункты — разность напечатанных точек, а не округлённая разность 6,2: читатель
    вычитает то, что видит в соседних колонках.
    """
    dr = _change("dr", 52.4, 58.6)
    assert growth(dr) == f"+7{NBSP}пунктов"

    html = render_html(_case(dr))
    assert '<td class="cell-num">52</td>' in html
    assert '<td class="cell-num">59</td>' in html
    assert f'<td class="cell-num up">+7{NBSP}пунктов</td>' in html
    assert f"+7{NBSP}пунктов · было 52" in html  # плитка


def test_dr_from_zero_is_points_too() -> None:
    """M195: от DR 0 рост есть и пишется пунктами, а не «с нуля»; у дроби — «пункта»."""
    dr = _change("dr", 0.0, 8.5)
    assert dr.pct is None
    assert growth(dr) == f"+8,5{NBSP}пункта"

    html = render_html(_case(dr))
    assert '<td class="cell-num">8,5</td>' in html
    assert f'<td class="cell-num up">+8,5{NBSP}пункта</td>' in html


def test_point_word_agrees_with_the_number() -> None:
    """M195: «1 пункт», «3 пункта», «5 пунктов», «11 пунктов», «14 пунктов», «21 пункт», «22 пункта»."""
    expected = {
        (10.0, 11.0): "+1 пункт",
        (10.0, 13.0): "+3 пункта",
        (10.0, 15.0): "+5 пунктов",
        (10.0, 21.0): "+11 пунктов",
        (10.0, 24.0): "+14 пунктов",
        (10.0, 31.0): "+21 пункт",
        (10.0, 32.0): "+22 пункта",
        (4.5, 12.0): "+7,5 пункта",
    }
    for (before, after), shown in expected.items():
        assert rating_points(before, after) == shown.replace(" ", NBSP)


def test_dr_without_growth_and_dr_drop() -> None:
    """M196: напечатанные точки равны — «0 пунктов» без знака; падение — «-3 пункта»."""
    assert rating_points(40.0, 40.4) == f"0{NBSP}пунктов"
    assert rating_points(58.0, 55.0) == f"-3{NBSP}пункта"
    assert rating_points(9.5, 8.0) == f"-1,5{NBSP}пункта"


def test_other_metrics_stay_in_percent() -> None:
    """M197: трафик, ссылающиеся домены и ключи — процентом, как раньше; от нуля — «с нуля»."""
    refdomains = _change("refdomains", 100.0, 160.0)
    keys = _change("kw_top10", 0.0, 25.0)
    assert growth(TRAFFIC) == f"+160{NBSP}%"
    assert growth(refdomains) == f"+60{NBSP}%"
    assert growth(keys) == "с нуля"


def test_case_text_names_dr_points_and_passes_the_number_check() -> None:
    """M198: текст кейса — «Domain Rating — +7 пунктов (было 52)»; сверка чисел его пропускает."""
    case = _case(_change("dr", 52.4, 58.6))
    text = narrative_module.compose(case)
    assert f"Domain Rating — +7{NBSP}пунктов (было 52)" in text
    narrative_module.verify_numbers(text, case)

    zero = _case(_change("dr", 0.0, 8.5))
    text = narrative_module.compose(zero)
    assert f"Domain Rating — +8,5{NBSP}пункта (было 0)" in text
    narrative_module.verify_numbers(text, zero)


def test_brief_sheet_and_stored_highlight_use_points() -> None:
    """M199: лист брифа и подсветка в базе (из неё строка списка пачки) — DR пунктами."""
    dr = _change("dr", 52.4, 58.6)
    rows = {row.label: row.value for section in brief_sections(_case(dr)) for row in section.rows}
    assert rows["Процент роста показателей"] == (
        f"органический трафик +160{NBSP}%; Domain Rating +7{NBSP}пунктов"
    )
    assert store_module._highlight_json(dr)["shown"] == f"52 → 59 (+7{NBSP}пунктов)"


def test_card_rows_carry_the_strings_of_the_sheet() -> None:
    """M200: строка таблицы карточки несёт точки и рост так, как их печатает лист PDF.

    Экран их не пересчитывает: малые дробные точки — с десятой, проценты — как на
    листе, DR — пунктами.
    """
    verdict = Verdict(
        point_a={"values": {"org_traffic": 1000.0, "dr": 52.4, "kw_top3": 4.5}},
        point_b={"values": {"org_traffic": 2600.0, "dr": 58.6, "kw_top3": 12.0}},
    )
    rows = {row.subject: row for row in projects_router._comparison(verdict)}

    shown = {
        subject: (row.shown_before, row.shown_after, row.shown_growth)
        for subject, row in rows.items()
    }
    assert shown["dr"] == ("52", "59", f"+7{NBSP}пунктов")
    assert shown["kw_top3"] == ("4,5", "12", f"+167{NBSP}%")
    assert shown["org_traffic"] == (f"1{NBSP}000", f"2{NBSP}600", f"+160{NBSP}%")


def test_no_base_and_no_growth_is_a_dash_not_from_zero() -> None:
    """M201: базы не было и роста нет (0 → 0) — «—»: «с нуля» сказало бы о росте, которого нет."""
    flat = _change("kw_top3", 0.0, 0.0)
    assert growth(flat) == "—"
    assert growth(_change("kw_top3", 0.0, 3.0)) == "с нуля"
    assert '<td class="cell-num down">—</td>' in render_html(_case(flat))


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (1.0, 124.0, f"+12{NBSP}300{NBSP}%"),
        (10000.0, 9996.0, f"0{NBSP}%"),
        (10000.0, 10004.0, f"0{NBSP}%"),
        (100.0, 100.0, f"0{NBSP}%"),
    ],
)
def test_percent_matches_card_and_print_table(before: float, after: float, expected: str) -> None:
    """№2360. Одинаковые проценты в карточке и таблице печатного листа."""
    change = _change("refdomains", before, after)
    verdict = Verdict(
        point_a={"values": {"refdomains": before}},
        point_b={"values": {"refdomains": after}},
    )
    (row,) = projects_router._comparison(verdict)
    assert row.shown_growth == expected
    assert percent(change.pct) == expected
    sheet = render_html(_case(change)).split("<!-- sheet -->", 1)[1]
    assert f">{expected}</td>" in sheet


@pytest.mark.parametrize(
    ("subject", "before", "after", "expected"),
    [
        ("dr", 40.0, 40.4, f"0{NBSP}пунктов"),
        ("refdomains", 10000.0, 10004.0, f"0{NBSP}%"),
    ],
)
def test_printed_zero_stays_in_table_but_leaves_growth_list(
    subject: str, before: float, after: float, expected: str
) -> None:
    """№2360. Нулевой результат остаётся в сравнении и исключается из перечня роста."""
    change = _change(subject, before, after)
    case = _case(change)
    rows = {row.label: row.value for section in brief_sections(case) for row in section.rows}
    assert rows["Процент роста показателей"] == f"органический трафик +160{NBSP}%"
    verdict = Verdict(
        point_a={"values": {subject: before}},
        point_b={"values": {subject: after}},
    )
    (row,) = projects_router._comparison(verdict)
    assert row.shown_growth == expected
    sheet = render_html(case).split("<!-- sheet -->", 1)[1]
    assert f">{expected}</td>" in sheet


def test_growth_list_preserves_visible_changes_and_zero_base() -> None:
    """№2360. Сохраняются рост с нуля, десятые, группировка тысяч и пункты DR."""
    case = _case(
        _change("kw_top3", 0.0, 3.0),
        _change("refdomains", 1.0, 124.0),
        _change("org_cost", 100.0, 101.2),
        _change("dr", 40.0, 41.0),
    )
    rows = {row.label: row.value for section in brief_sections(case) for row in section.rows}
    assert rows["Процент роста показателей"] == (
        f"органический трафик +160{NBSP}%; ключи в топ-3 с нуля; "
        f"ссылающиеся домены +12{NBSP}300{NBSP}%; "
        f"стоимость трафика,{NBSP}$ +1,2{NBSP}%; Domain Rating +1{NBSP}пункт"
    )
    assert number(0.04) == "0,0"
    assert percent(0.05) == f"+0,1{NBSP}%"
    assert percent(-0.05) == f"-0,1{NBSP}%"
    assert percent(9.99) == f"+10,0{NBSP}%"
    assert percent(999.6) == f"+1{NBSP}000{NBSP}%"


def test_console_preview_prints_the_case_line() -> None:
    """M202: предпросмотр `cases` печатает точки и рост так же, как лист: DR пунктами, точки без своего округления."""
    rating = case_commands._change_line(_change("dr", 40.4, 48.6))
    traffic = case_commands._change_line(_change("org_traffic", 34534.5, 83464.0))

    assert rating.startswith("Domain Rating ")
    assert rating.endswith(f" 40 →         49  (+9{NBSP}пунктов)")
    assert traffic.endswith(f" 34{NBSP}535 →     83{NBSP}464  (+142{NBSP}%)")
