"""Рост с нуля: группа по приросту визитов, когда в точке А трафика не было (M161–M165, M167).

От нулевой базы процента нет (`deltas.delta_of`), и условие «рост в процентах» отправляло запуск
нового сайта в «плохие» при любом приросте. Порог роста с нуля живёт в версии порогов; версия без
него считает как прежде. Пороги примеров — сид умолчаний и условные 500 и 100 визитов: числа
заказчика в git не кладут.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date

import pytest

from ahrefs_cases.cases.model import CaseData, CaseSeries, Change, Period
from ahrefs_cases.cases.narrative import compose
from ahrefs_cases.classify.deltas import Delta, between
from ahrefs_cases.classify.points import KW_TOP10, Point, point_a, point_b
from ahrefs_cases.classify.rules import Decision, Reason, decide
from ahrefs_cases.classify.series import max_gap_months, months_covered
from ahrefs_cases.classify.thresholds import Thresholds, ThresholdsError, load_seed, parse
from ahrefs_cases.collect.fixtures.generator import generate_series
from ahrefs_cases.collect.fixtures.scenarios import ScenarioName
from ahrefs_cases.export.brief_sheet import brief_sections
from ahrefs_cases.export.html_renderer import render_html
from ahrefs_cases.storage._enums import Group, Metric

START, END = date(2025, 1, 1), date(2025, 12, 1)
NO_THRESHOLD = "в точке А трафика не было: процента нет, а порога роста с нуля в версии нет"


def _rules(good: float | None = 500.0, medium: float | None = 100.0) -> Thresholds:
    """Сид умолчаний и порог роста с нуля поверх — так их заводит человек новой версией."""
    payload = load_seed().model_dump()
    payload["groups"]["good"]["org_traffic"]["from_zero_abs_min"] = good
    payload["groups"]["medium"]["org_traffic"]["from_zero_abs_min"] = medium
    return parse(payload)


def _point(at: date, traffic: float, refdomains: float, top10: float | None) -> Point:
    derived = {} if top10 is None else {KW_TOP10: top10}
    values = {Metric.ORG_TRAFFIC: traffic, Metric.REFDOMAINS: refdomains}
    return Point(at=at, values=values, derived=derived, months_used=2)


def _decide(
    traffic: tuple[float, float],
    *,
    refdomains: tuple[float, float] = (10.0, 20.0),
    top10: tuple[float, float] | None = None,
    rules: Thresholds | None = None,
) -> Decision:
    a = _point(START, traffic[0], refdomains[0], top10[0] if top10 else None)
    b = _point(END, traffic[1], refdomains[1], top10[1] if top10 else None)
    return decide(
        between(a, b),
        b,
        months_after_start=12,
        max_gap_months=0,
        thresholds=rules or _rules(),
    )


def _reasons(decision: Decision) -> dict[str, Reason]:
    return {reason.subject: reason for reason in decision.reasons}


def test_growth_from_zero_is_judged_by_visits() -> None:
    """M161: 0 → 640 при пороге «хорошего» 500 — «хороший», условие трафика одно — рост с нуля."""
    decision = _decide((0.0, 640.0))
    reasons = _reasons(decision)

    assert decision.group is Group.GOOD
    from_zero = reasons["good.org_traffic_from_zero"]
    assert (from_zero.fact, from_zero.threshold, from_zero.passed) == (640.0, 500.0, True)
    assert from_zero.decisive
    assert "good.org_traffic_pct" not in reasons
    assert "good.org_traffic_abs" not in reasons


@pytest.mark.parametrize(
    ("after", "group", "good_passed", "medium_passed"),
    [(120.0, Group.MEDIUM, False, True), (80.0, Group.POOR, False, False)],
)
def test_growth_from_zero_below_good_threshold(
    after: float, group: Group, good_passed: bool, medium_passed: bool
) -> None:
    """M162: 0 → 120 — «средний» (500 у «хорошего» не набрано, 100 у «среднего» набрано), 0 → 80 — «плохой»."""
    decision = _decide((0.0, after))
    reasons = _reasons(decision)

    assert decision.group is group
    assert reasons["good.org_traffic_from_zero"].passed is good_passed
    assert reasons["medium.org_traffic_from_zero"].threshold == 100.0
    assert reasons["medium.org_traffic_from_zero"].passed is medium_passed


def test_zero_growth_edges() -> None:
    """Пороги роста с нуля включительны. Без измерения в А рост определить нельзя."""
    rules = _rules(good=500.0, medium=100.0)
    a = _point(START, 0.0, 10.0, None)
    for after, expected, name, threshold, passed in (
        (500.0, Group.GOOD, "good", 500.0, True),
        (499.0, Group.MEDIUM, "good", 500.0, False),
        (100.0, Group.MEDIUM, "medium", 100.0, True),
        (99.0, Group.POOR, "medium", 100.0, False),
    ):
        b = _point(END, after, 20.0, None)
        deltas = between(a, b)
        traffic = deltas.metric(Metric.ORG_TRAFFIC)
        assert traffic is not None
        assert traffic.absolute == after
        assert traffic.pct is None

        decision = decide(deltas, b, months_after_start=12, max_gap_months=0, thresholds=rules)
        assert decision.group is expected, after
        reasons = _reasons(decision)
        reason = reasons[f"{name}.org_traffic_from_zero"]
        assert (reason.fact, reason.threshold) == (after, threshold)
        assert reason.passed is passed
        assert reason.decisive
        assert not any(key.endswith(".org_traffic_pct") for key in reasons)

    missing_a = Point(at=START, values={Metric.REFDOMAINS: 10.0}, derived={}, months_used=2)
    b = _point(END, 500.0, 20.0, None)
    deltas = between(missing_a, b)
    assert deltas.metric(Metric.ORG_TRAFFIC) is None
    decision = decide(deltas, b, months_after_start=12, max_gap_months=0, thresholds=rules)
    assert decision.group is Group.INSUFFICIENT_DATA
    reasons = _reasons(decision)
    assert reasons["org_traffic"].fact is None
    assert not reasons["org_traffic"].passed
    assert not any(key.endswith(".org_traffic_from_zero") for key in reasons)


def test_supporting_metrics_from_zero_are_not_counted() -> None:
    """M163: ссылающиеся домены и ключи в топ-10 с нуля процента не имеют — «хороший» не набран."""
    decision = _decide((0.0, 640.0), refdomains=(0.0, 15.0), top10=(0.0, 40.0))
    required = _reasons(decision)["good.supporting_required"]

    assert decision.group is Group.MEDIUM
    assert (required.fact, required.threshold, required.passed) == (0.0, 1.0, False)


def test_near_zero_goes_by_percent_and_visits() -> None:
    """M164: 5 → 645 — обычные условия: процент выполнен, прирост 640 при 2 000 — нет; «средний»."""
    decision = _decide((5.0, 645.0))
    reasons = _reasons(decision)

    assert decision.group is Group.MEDIUM
    assert reasons["good.org_traffic_pct"].fact == pytest.approx(12800.0)
    assert reasons["good.org_traffic_pct"].passed
    assert (reasons["good.org_traffic_abs"].fact, reasons["good.org_traffic_abs"].passed) == (
        640.0,
        False,
    )
    assert not any(subject.endswith("org_traffic_from_zero") for subject in reasons)


def test_version_without_threshold_keeps_the_old_group_and_says_why() -> None:
    """M165: версия без порога роста с нуля — «плохой», как прежде, а процент объясняет прочерк."""
    decision = _decide((0.0, 640.0), rules=load_seed())
    reasons = _reasons(decision)

    assert decision.group is Group.POOR
    for name in ("good", "medium"):
        pct = reasons[f"{name}.org_traffic_pct"]
        assert (pct.fact, pct.passed) == (None, False)
        assert pct.note == NO_THRESHOLD


def test_zero_threshold_is_refused() -> None:
    """M166: порог 0 версия не принимает — «прирост от 0» пропускал бы и 0 → 0; ошибка называет поле."""
    assert _rules(good=1.0).good.org_traffic.from_zero_abs_min == 1.0
    with pytest.raises(ThresholdsError, match="from_zero_abs_min"):
        _rules(good=0.0)


def test_launch_fixture_starts_from_zero() -> None:
    """M161: сценарий фикстур `launch` — точка А ноль, группу решает рост с нуля."""
    series = generate_series(
        "launch.example.com", ScenarioName.LAUNCH, seed=42, end=date(2025, 12, 31)
    )
    by_metric: dict[Metric, dict[date, float]] = {}
    for point in series:
        for metric, value in point.values.items():
            by_metric.setdefault(metric, {})[point.at] = value
    months = months_covered(by_metric, Metric.ORG_TRAFFIC)
    rules = _rules()
    a = point_a(by_metric, months[0], rules.windows)
    b = point_b(by_metric, months[-1], rules.windows)
    decision = decide(
        between(a, b),
        b,
        months_after_start=len(months),
        max_gap_months=max_gap_months(months),
        thresholds=rules,
    )

    assert a.get(Metric.ORG_TRAFFIC) == 0.0
    assert decision.group is Group.GOOD
    assert _reasons(decision)["good.org_traffic_from_zero"].passed


def _case() -> CaseData:
    """Кейс проекта из M161: работы 2025 года, трафик 0 → 640, точки — на границах периода."""
    months = tuple(date(2025, month, 1) for month in range(1, 13))
    case = CaseData(
        title="launch.example.com",
        anonymized=False,
        geo="DE",
        niche="travel",
        service="seo",
        period=Period(start=date(2025, 1, 1), end=date(2025, 12, 31)),
        work_volume=None,
        group=Group.GOOD,
        ruleset_version="2026-12-A",
        changes=(
            Change(
                subject="org_traffic",
                delta=Delta(before=0.0, after=640.0, absolute=640.0, pct=None),
            ),
        ),
        series=(
            CaseSeries(
                subject="org_traffic",
                points=tuple(
                    (month, 0.0 if index < 2 else 640.0) for index, month in enumerate(months)
                ),
            ),
        ),
        window_a=months[:2],
        window_b=months[-2:],
    )
    return replace(case, narrative=compose(case))


def test_case_of_growth_from_zero_reads_as_a_launch() -> None:
    """M167: лист — «с нуля» и «0 → 640 за 12 мес.», текст — рост с нуля, бриф — запуск нового сайта."""
    case = _case()
    html = render_html(case)
    sheet = html.split("<!-- sheet -->", 1)[1].split("<!-- /sheet -->", 1)[0]
    text = re.sub(r"[ \t\r\n]+", " ", re.sub(r"<[^>]+>", " ", sheet))
    rows = {row.label: row.value for section in brief_sections(case) for row in section.rows}

    assert "с нуля" in text
    assert "0 → 640 за 12 мес." in text
    assert "Органический трафик вырос с нуля до 640 визитов в месяц." in case.narrative
    assert rows["Вид проекта"] == "Запуск нового сайта (на старте трафика не было)"
