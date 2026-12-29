"""Фактические месяцы точек вердикта на графиках карточки и печатного кейса."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_card_pdf_fill import _print_html
from tests.test_cases_charts import _project

from ahrefs_cases.api.routers import projects
from ahrefs_cases.cases import builder
from ahrefs_cases.cases.builder import VerdictFormatError, VerdictView, build_case
from ahrefs_cases.cases.freshness import case_mismatch
from ahrefs_cases.classify.coverage import CoverageGap
from ahrefs_cases.classify.decision import Evidence
from ahrefs_cases.classify.deltas import between
from ahrefs_cases.classify.points import Point, point_a, point_b
from ahrefs_cases.classify.rules import decide
from ahrefs_cases.classify.thresholds import GroupRule, Supporting, Thresholds, TrafficRule, Windows
from ahrefs_cases.classify.verdicts import _point_json
from ahrefs_cases.export.html_renderer import render_html
from ahrefs_cases.storage import Group, Metric, MetricSource

JAN, FEB, MAR, APR, MAY, JUN = (date(2025, month, 1) for month in range(1, 7))
TRAFFIC = Metric.ORG_TRAFFIC


def _stored(a: Point, b: Point) -> SimpleNamespace:
    return SimpleNamespace(
        id=51,
        group=Group.GOOD,
        source=MetricSource.FIXTURE,
        decided_at=None,
        point_a=json.loads(json.dumps(_point_json(a))),
        point_b=json.loads(json.dumps(_point_json(b))),
    )


@pytest.mark.parametrize("missing_january", [True, False])
async def test_card_and_print_use_actual_months(
    monkeypatch: pytest.MonkeyPatch, missing_january: bool
) -> None:
    traffic = {FEB: 1200.0, MAR: 1400.0, APR: 1600.0, MAY: 1800.0, JUN: 2200.0}
    if not missing_january:
        traffic[JAN] = 1000.0
    series = {TRAFFIC: traffic}
    windows = Windows(point_a_months=2, point_b_months=2)
    a = point_a(series, JAN, windows)
    b = point_b(series, JUN, windows)
    stored = _stored(a, b)
    expected = (FEB,) if missing_january else (JAN, FEB)
    assert a.at == JAN
    assert a.months_used == len(expected)
    assert a.get(TRAFFIC) == (1200.0 if missing_january else 1100.0)
    project = _project(id=51, domain="months.example", period_start=JAN, period_end=JUN)
    ruleset = SimpleNamespace(version="synthetic-months")
    view = VerdictView.of(stored, ruleset.version)
    case = build_case(project, view, series)

    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = project
    monkeypatch.setattr(projects, "_active_verdict", AsyncMock(return_value=(ruleset, stored)))
    load = AsyncMock(return_value=series)
    monkeypatch.setattr(projects, "load_series", load)
    blocks = await projects.project_charts(project.id, session, source=MetricSource.FIXTURE)
    load.assert_awaited_once_with(session, project.id, MetricSource.FIXTURE)
    assert len(blocks) == 1
    svg = blocks[0].svg
    root = ElementTree.fromstring(svg)
    labels = {node.text: node for node in root.findall(".//{*}text")}
    assert "А" in labels
    assert "Б" in labels
    assert "02.25" in labels
    february_x = float(labels["02.25"].attrib["x"])
    if missing_january:
        assert "01.25" not in labels
        # Минимальная ширина полосы одного месяца равна трём единицам.
        expected_x = february_x + 1.5
    else:
        assert "01.25" in labels
        january_x = float(labels["01.25"].attrib["x"])
        expected_x = (january_x + february_x) / 2
    assert float(labels["А"].attrib["x"]) == pytest.approx(expected_x, abs=0.1)
    assert case.window_a == expected
    assert case.window_b == (MAY, JUN)
    assert projects._window(stored.point_a, forward=True) == list(expected)
    assert projects._window(stored.point_b, forward=False) == [MAY, JUN]
    assert stored.point_a["months"] == [month.isoformat() for month in expected]
    assert stored.point_b["months"] == [MAY.isoformat(), JUN.isoformat()]
    html = render_html(case)
    assert html.split("<!-- sheet -->", 1)[1].count(svg) == 1
    _print_html(html)


def test_nonconsecutive_months_survive_json_in_both_directions() -> None:
    series = {TRAFFIC: {JAN: 0.0, MAR: 200.0, APR: 300.0, JUN: 500.0}}
    windows = Windows(point_a_months=3, point_b_months=3)
    stored = _stored(point_a(series, JAN, windows), point_b(series, JUN, windows))
    view = VerdictView.of(stored, "synthetic-months")
    assert view.point_a.get(TRAFFIC) == 100.0
    assert view.point_b.get(TRAFFIC) == 400.0
    assert view.point_a.months == (JAN, MAR)
    assert view.point_b.months == (APR, JUN)
    assert projects._window(stored.point_a, forward=True) == [JAN, MAR]
    assert projects._window(stored.point_b, forward=False) == [APR, JUN]


def test_other_metrics_do_not_move_traffic_mark_to_missing_january() -> None:
    series = {TRAFFIC: {FEB: 100.0}, Metric.REFDOMAINS: {JAN: 10.0, FEB: 20.0}}
    a = point_a(series, JAN, Windows())
    assert a.get(TRAFFIC) == 100.0
    assert a.get(Metric.REFDOMAINS) == 15.0
    assert a.months == (FEB,)
    assert a.months_used == 1
    assert projects._window(_point_json(a), forward=True) == [FEB]


def _window_thresholds() -> Thresholds:
    supporting = Supporting(refdomains_growth_pct_min=10.0, kw_top10_growth_pct_min=10.0)
    return Thresholds(
        version="synthetic-windows",
        windows=Windows(point_a_months=2, point_b_months=2),
        groups={
            "good": GroupRule(
                org_traffic=TrafficRule(growth_pct_min=50.0),
                supporting=supporting,
            ),
            "medium": GroupRule(
                org_traffic=TrafficRule(growth_pct_min=10.0),
                supporting=supporting,
                supporting_required=0,
            ),
        },
    )


def test_february_traffic_alone_warns_for_both_january_february_windows() -> None:
    series = {TRAFFIC: {FEB: 100.0}, Metric.REFDOMAINS: {JAN: 10.0, FEB: 20.0}}
    thresholds = _window_thresholds()
    a = point_a(series, JAN, thresholds.windows)
    b = point_b(series, FEB, thresholds.windows)
    for point in (a, b):
        assert point.get(TRAFFIC) == 100.0
        assert point.get(Metric.REFDOMAINS) == 15.0
        assert point.months == (FEB,)
        assert point.months_used == 1
        assert _point_json(point)["months_used"] == 1

    decision = decide(
        between(a, b),
        b,
        months_after_start=1,
        max_gap_months=0,
        thresholds=thresholds,
        evidence=Evidence(point_a=a, history_starts_at=FEB, period_start=JAN),
    )
    assert decision.group is Group.INSUFFICIENT_DATA
    assert any(reason.subject == "months_after_start" for reason in decision.reasons)
    notes = [reason for reason in decision.reasons if reason.subject.endswith("_months_used")]
    assert [reason.subject for reason in notes] == ["point_a_months_used", "point_b_months_used"]
    for reason in notes:
        assert reason.fact == 1.0
        assert reason.threshold == 2.0
        assert reason.decisive is False
        assert "1 мес. из 2" in reason.note


@pytest.mark.parametrize("complete", [False, True])
def test_traffic_window_notes_preserve_case_group_and_means(complete: bool) -> None:
    traffic = {FEB: 100.0, MAR: 120.0, APR: 140.0, JUN: 200.0}
    if complete:
        traffic.update({JAN: 100.0, MAY: 200.0})
    series = {
        TRAFFIC: traffic,
        Metric.REFDOMAINS: {JAN: 10.0, FEB: 20.0, MAY: 20.0, JUN: 40.0},
    }
    thresholds = _window_thresholds()
    a = point_a(series, JAN, thresholds.windows)
    b = point_b(series, JUN, thresholds.windows)
    assert a.get(TRAFFIC) == 100.0
    assert b.get(TRAFFIC) == 200.0
    assert a.get(Metric.REFDOMAINS) == 15.0
    assert b.get(Metric.REFDOMAINS) == 30.0
    decision = decide(
        between(a, b),
        b,
        months_after_start=len(traffic),
        max_gap_months=0 if complete else 1,
        thresholds=thresholds,
        evidence=Evidence(point_a=a),
    )
    assert decision.group is Group.GOOD
    assert decision.sort_key == 100.0
    notes = [reason for reason in decision.reasons if reason.subject.endswith("_months_used")]
    expected = [] if complete else ["point_a_months_used", "point_b_months_used"]
    assert [reason.subject for reason in notes] == expected
    for reason in notes:
        assert reason.fact == 1.0
        assert reason.threshold == 2.0
        assert reason.decisive is False


def test_zero_traffic_counts_and_unbought_month_has_its_own_reason() -> None:
    series = {TRAFFIC: {FEB: 0.0}, Metric.REFDOMAINS: {JAN: 10.0, FEB: 20.0}}
    thresholds = _window_thresholds()
    a = point_a(series, JAN, thresholds.windows)
    b = point_b(series, MAR, thresholds.windows)
    assert a.get(TRAFFIC) == 0.0
    assert a.months_used == 1
    assert b.months_used == 1
    gap = CoverageGap(point_a=(), point_b=(MAR,), baseline=())
    decision = decide(
        between(a, b),
        b,
        months_after_start=1,
        max_gap_months=0,
        thresholds=thresholds,
        evidence=Evidence(point_a=a, gap=gap),
    )
    subjects = {reason.subject for reason in decision.reasons}
    assert "point_a_months_used" in subjects
    assert "point_b_months_used" not in subjects
    assert "unbought_months" in subjects
    assert decision.group is Group.INSUFFICIENT_DATA


def test_keywords_total_preserves_actual_months_of_point_a() -> None:
    series = {
        TRAFFIC: {FEB: 100.0},
        Metric.KW_TOP3: {FEB: 3.0},
        Metric.KW_TOP4_10: {FEB: 7.0},
        Metric.KW_TOP11_20: {FEB: 10.0},
        Metric.KW_TOP21_50: {FEB: 20.0},
        Metric.KW_TOP51_PLUS: {FEB: 60.0},
    }
    original = point_a(series, JAN, Windows(point_a_months=2))
    enriched = builder._with_keywords_total(original)

    assert enriched.derived[builder.KW_TOTAL] == 100.0
    assert enriched.derived[builder.KW_TOP10] == 10.0
    assert builder.KW_TOTAL not in original.derived
    assert enriched.values == original.values
    assert enriched.at == JAN
    assert enriched.months_used == 1
    assert enriched.months == (FEB,)
    assert enriched.window(forward=True) == (FEB,)
    assert projects._window(_point_json(enriched), forward=True) == [FEB]


def test_without_traffic_only_measured_months_are_retained() -> None:
    a = point_a({Metric.KW_TOP3: {FEB: 0.0}}, JAN, Windows())
    assert a.months == (FEB,)
    assert a.months_used == 0
    empty = point_a({}, JAN, Windows())
    assert empty.months_used == 0
    assert _point_json(empty)["months"] == []
    assert projects._window(_point_json(empty), forward=True) == []


def test_legacy_verdict_keeps_anchor_and_count_in_card_and_case() -> None:
    a = Point(at=JAN, values={TRAFFIC: 100.0}, derived={}, months_used=1)
    b = Point(at=JUN, values={TRAFFIC: 200.0}, derived={}, months_used=2)
    stored = _stored(a, b)
    assert "months" not in stored.point_a
    assert "months" not in stored.point_b
    view = VerdictView.of(stored, "legacy")
    project = _project(id=51, domain="legacy.example", period_start=JAN, period_end=JUN)
    series = {TRAFFIC: {FEB: 100.0, MAY: 200.0, JUN: 200.0}}
    case = build_case(project, view, series)
    assert case.window_a == (JAN,)
    assert case.window_b == (MAY, JUN)
    assert projects._window(stored.point_a, forward=True) == [JAN]
    assert projects._window(stored.point_b, forward=False) == [MAY, JUN]


def test_month_metadata_alone_does_not_make_an_existing_case_stale() -> None:
    series = {TRAFFIC: {FEB: 100.0, MAY: 200.0, JUN: 200.0}}
    stored = _stored(point_a(series, JAN, Windows()), point_b(series, JUN, Windows()))
    printed = {"subject": TRAFFIC.value, "before": 100.0, "after": 200.0}
    case = SimpleNamespace(verdict_id=stored.id, highlights={"picked": [printed]})
    assert stored.point_a["months"] == [FEB.isoformat()]
    assert case_mismatch(case, stored) is None
    stored.point_a.pop("months")
    stored.point_b.pop("months")
    assert case_mismatch(case, stored) is None
    stored.point_a["values"][TRAFFIC.value] = 110.0
    assert case_mismatch(case, stored) == "numbers"


@pytest.mark.parametrize(
    "invalid",
    [None, "2025-02-01", ["bad"], ["2025-02-02"], ["2025-02-01", "2025-01-01"]],
)
def test_invalid_months_do_not_invent_a_window(invalid: object) -> None:
    series = {TRAFFIC: {FEB: 100.0, JUN: 200.0}}
    stored = _stored(point_a(series, JAN, Windows()), point_b(series, JUN, Windows()))
    stored.point_a["months"] = invalid
    assert projects._window(stored.point_a, forward=True) == []
    with pytest.raises(VerdictFormatError):
        VerdictView.of(stored, "synthetic-months")
