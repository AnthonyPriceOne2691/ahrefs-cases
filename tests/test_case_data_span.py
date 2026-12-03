"""Отрезок данных кейса на листе PDF: сайт моложе периода и период, который ещё идёт (M157–M160).

Вторая поставка по разбору 10.11 дала кейс двум новым классам проектов, а лист говорил о них
как о проекте, чьи данные покрывают весь период работ: «за 12 мес.» при четырёх месяцах
данных, «трафик на старте» про первый месяц истории, пунктир «старт работ» там же (урок L263).

Проверки спрашивают про текст листа, а не про блоки разметки (L48): разметка снимается,
пробелы сводятся; неразрывный пробел внутри числа остаётся — его печатает `number`.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date

from dateutil.relativedelta import relativedelta

from ahrefs_cases.cases.format import number
from ahrefs_cases.cases.model import CaseData, CaseSeries, Change, Period
from ahrefs_cases.cases.narrative import compose
from ahrefs_cases.classify.deltas import Delta
from ahrefs_cases.export.brief_known import BriefFacts, known_for
from ahrefs_cases.export.brief_sheet import brief_sections
from ahrefs_cases.export.html_renderer import ATTRIBUTION, render_html
from ahrefs_cases.storage._enums import Group

BEFORE, AFTER = 49099.0, 71893.0
START_MARK = "старт работ"


def _months(first: date, last: date) -> tuple[date, ...]:
    months = [first]
    while months[-1] < last:
        months.append(months[-1] + relativedelta(months=1))
    return tuple(months)


def _case(
    period: Period,
    window_a: tuple[date, ...],
    window_b: tuple[date, ...],
    *,
    before: float = BEFORE,
    after: float = AFTER,
) -> CaseData:
    """Кейс с одной метрикой: ряд трафика — от окна точки А до окна точки Б, как у Ahrefs."""
    first = window_a[0] if window_a else date(period.start.year, period.start.month, 1)
    last = window_b[-1] if window_b else date(period.end.year, period.end.month, 1)
    months = _months(first, last)
    step = (after - before) / max(len(months) - 1, 1)
    pct = (after - before) / before * 100 if before > 0 else None
    case = CaseData(
        title="d3.example.com",
        anonymized=False,
        geo="DE",
        niche="travel",
        service="seo",
        period=period,
        work_volume=None,
        group=Group.MEDIUM,
        ruleset_version="2026-12-A",
        changes=(
            Change(
                subject="org_traffic",
                delta=Delta(before=before, after=after, absolute=after - before, pct=pct),
            ),
        ),
        series=(
            CaseSeries(
                subject="org_traffic",
                points=tuple((month, before + step * index) for index, month in enumerate(months)),
            ),
        ),
        window_a=window_a,
        window_b=window_b,
    )
    return replace(case, narrative=compose(case))


def _sheet(case: CaseData) -> str:
    """Текст листа «Динамика» без разметки — то, что прочтёт человек."""
    html = render_html(case)
    sheet = html.split("<!-- sheet -->", 1)[1].split("<!-- /sheet -->", 1)[0]
    return re.sub(r"[ \t\r\n]+", " ", re.sub(r"<[^>]+>", " ", sheet))


def _brief_row(case: CaseData, label: str) -> str:
    rows = {row.label: row.value for section in brief_sections(case) for row in section.rows}
    return rows[label]


YOUNG = _case(
    Period(start=date(2025, 1, 1), end=date(2025, 12, 31)),
    (date(2025, 9, 1), date(2025, 10, 1)),
    (date(2025, 11, 1), date(2025, 12, 1)),
)
ONGOING = _case(
    Period(start=date(2026, 6, 1), end=date(2026, 12, 20)),
    (date(2026, 6, 1), date(2026, 7, 1)),
    (date(2026, 10, 1), date(2026, 11, 1)),
)
BOTH = _case(
    Period(start=date(2026, 1, 1), end=date(2027, 6, 30)),
    (date(2026, 5, 1), date(2026, 6, 1)),
    (date(2026, 10, 1), date(2026, 11, 1)),
)
FULL = _case(
    Period(start=date(2025, 1, 1), end=date(2025, 12, 31)),
    (date(2025, 1, 1), date(2025, 2, 1)),
    (date(2025, 11, 1), date(2025, 12, 1)),
)


def test_young_site_sheet_names_the_months_of_data_and_says_why() -> None:
    """M157: шапка и строка под главной цифрой — месяцы данных, подпись — почему не весь период."""
    sheet = _sheet(YOUNG)

    assert "Динамика 4 мес. 09.2025 — 12.2025" in sheet
    assert f"{number(BEFORE)} → {number(AFTER)} за 4 мес." in sheet
    assert (
        "Динамика показана с первого месяца данных Ahrefs, а не от старта работ (01.2025)." in sheet
    )
    assert ATTRIBUTION not in sheet
    # Период работ в тексте кейса остаётся (12 мес.), неправда — только про динамику.
    assert "Динамика 12 мес." not in sheet
    assert "за 12 мес." not in sheet


def test_young_site_text_says_where_the_data_begins() -> None:
    """M157: предложение о периоде работ остаётся, за ним — с какого месяца данные."""
    assert YOUNG.narrative.startswith(
        "Проект в нише «travel», страна — Германия (DE). "
        "Период работ — 12 мес.: январь 2025 — декабрь 2025. "
        "Первый месяц данных Ahrefs о сайте — сентябрь 2025: рост посчитан от него, а не от "
        "старта работ."
    )


def test_young_site_without_growth_does_not_claim_the_period_of_works() -> None:
    """M157: трафик не вырос — текст называет точки без «за период работ»: отрезок назван выше."""
    flat = _case(YOUNG.period, YOUNG.window_a, YOUNG.window_b, after=40000.0)

    assert f"Органический трафик: {number(BEFORE)} → {number(40000.0)} визитов в месяц." in (
        flat.narrative
    )
    assert "за период работ" not in flat.narrative
    assert (
        "за период работ: "
        in _case(FULL.period, FULL.window_a, FULL.window_b, after=40000.0).narrative
    )


def test_young_site_has_no_start_mark_where_the_history_begins() -> None:
    """M157: старта работ на оси нет — пунктира нет; рисунок один на лист и карточку (L75)."""
    html = render_html(YOUNG)

    assert "<svg" in html
    assert START_MARK not in html


def test_ongoing_period_sheet_stops_at_the_last_full_month() -> None:
    """M158: шапка, строка под цифрой и подпись — по последний полный месяц; пунктир на старте."""
    sheet = _sheet(ONGOING)

    assert "Динамика 6 мес. 06.2026 — 11.2026" in sheet
    assert f"{number(BEFORE)} → {number(AFTER)} за 6 мес." in sheet
    assert "Динамика показана по последний полный месяц: период работ ещё идёт." in sheet
    assert "Работы ещё идут: рост посчитан по ноябрь 2026 включительно." in ONGOING.narrative
    assert START_MARK in sheet


def test_late_history_and_ongoing_period_together_give_both_reasons() -> None:
    """M158: оба сдвига сразу — одна подпись с двумя причинами, в тексте оба предложения."""
    sheet = _sheet(BOTH)

    assert "Динамика 7 мес. 05.2026 — 11.2026" in sheet
    assert (
        "Динамика показана с первого месяца данных Ahrefs, а не от старта работ (01.2026), "
        "и по последний полный месяц: период работ ещё идёт." in sheet
    )
    assert "Первый месяц данных Ahrefs о сайте — май 2026" in BOTH.narrative
    assert "Работы ещё идут: рост посчитан по ноябрь 2026 включительно." in BOTH.narrative


def test_data_covering_the_period_keeps_the_sheet_as_it_was() -> None:
    """M159: точки на границах периода и кейс без окон — лист как до поставки."""
    for case in (FULL, replace(FULL, window_a=(), window_b=())):
        sheet = _sheet(case)

        assert "Динамика 12 мес. 01.2025 — 12.2025" in sheet
        assert f"{number(BEFORE)} → {number(AFTER)} за 12 мес." in sheet
        assert ATTRIBUTION in sheet
        assert START_MARK in sheet
        assert "Первый месяц данных" not in case.narrative
        assert "Работы ещё идут" not in case.narrative


def test_brief_names_the_month_of_point_a_when_it_is_later_than_the_start() -> None:
    """M160: «трафик на старте» — только когда точка А на старте; ноль — запуск с тем же месяцем."""
    young = _brief_row(YOUNG, "Вид проекта")
    launch = _brief_row(
        _case(YOUNG.period, YOUNG.window_a, YOUNG.window_b, before=0.0), "Вид проекта"
    )

    assert young == (
        f"Рост существующего сайта (трафик в 09.2025, первом месяце данных Ahrefs, — {number(BEFORE)})"
    )
    assert launch == "Запуск нового сайта (в 09.2025, первом месяце данных Ahrefs, трафика не было)"
    assert _brief_row(FULL, "Вид проекта") == (
        f"Рост существующего сайта (трафик на старте — {number(BEFORE)})"
    )


def test_brief_facts_name_the_month_of_point_a_on_both_sides() -> None:
    """M160: поле без умолчания (L74) — правило вида проекта одно для листа и карточки."""
    facts = BriefFacts(
        niche="travel",
        work_volume=None,
        service="seo",
        period=YOUNG.period,
        group=Group.MEDIUM,
        traffic_start=BEFORE,
        point_a_from=date(2025, 9, 1),
    )

    assert known_for(facts, {})["project_kind"] == _brief_row(YOUNG, "Вид проекта")
