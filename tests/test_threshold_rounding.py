"""Границы порогов после вычисления средних и прироста на синтетических данных."""

from __future__ import annotations

from datetime import date
from math import nextafter

import pytest

from ahrefs_cases.classify.decision import Decision
from ahrefs_cases.classify.deltas import between
from ahrefs_cases.classify.fit22 import FitCoverage, FitPoint, FitRow, classify_row, rank_thresholds
from ahrefs_cases.classify.points import KW_TOP10, Point, point_a, point_b
from ahrefs_cases.classify.rules import decide
from ahrefs_cases.classify.thresholds import Thresholds, parse
from ahrefs_cases.storage._enums import Group, Metric


def _rules(pct: float = 58.0) -> Thresholds:
    supporting = {
        "refdomains_growth_pct_min": 58.0,
        "kw_top10_growth_pct_min": 58.0,
        "kw_top3_growth_pct_min": 58.0,
        "dr_growth_abs_min": 0.2,
        "refdomains_from_zero_abs_min": 10.0,
        "kw_from_zero_abs_min": 20.0,
    }
    return parse(
        {
            "version": "synthetic-rounding",
            "groups": {
                "good": {
                    "org_traffic": {"growth_pct_min": pct, "from_zero_abs_min": 500.0},
                    "supporting_required": 0,
                    "supporting": supporting,
                },
                "medium": {
                    "org_traffic": {"growth_pct_min": 10.0, "from_zero_abs_min": 100.0},
                    "supporting_required": 0,
                    "supporting": supporting,
                },
            },
        }
    )


def _point(traffic: float, *, support: float = 100.0, dr: float = 10.0) -> Point:
    return Point(
        at=date(2025, 1, 1),
        values={
            Metric.ORG_TRAFFIC: traffic,
            Metric.REFDOMAINS: support,
            Metric.KW_TOP3: support,
            Metric.DR: dr,
        },
        derived={KW_TOP10: support},
        months_used=2,
    )


def _decision(a: Point, b: Point, rules: Thresholds) -> Decision:
    return decide(between(a, b), b, months_after_start=6, max_gap_months=0, thresholds=rules)


@pytest.mark.parametrize(
    ("after", "expected"),
    [(158.0, Group.GOOD), (157.99, Group.MEDIUM), (158.01, Group.GOOD)],
)
def test_traffic_keeps_raw_fact_and_score(after: float, expected: Group) -> None:
    rules = _rules()
    rules.score.weights.org_traffic_growth_pct = 1.0
    rules.score.weights.org_traffic_growth_abs = 0.0
    a, b = _point(100.0), _point(after)
    raw = (after - 100.0) / 100.0 * 100.0
    decision = _decision(a, b, rules)
    reason = next(r for r in decision.reasons if r.subject == "good.org_traffic_pct")
    assert decision.group is expected
    assert reason.passed is (expected is Group.GOOD)
    assert reason.threshold == 58.0
    assert reason.fact == raw
    assert decision.score == raw
    assert decision.sort_key == after - 100.0
    if after == 158.0:
        assert raw < 58.0


def test_three_month_windows_and_fit_ranking_agree_at_fifty_percent() -> None:
    rules = _rules(50.0)
    rules.windows.point_a_months = 3
    rules.windows.point_b_months = 3
    rules.good.supporting_required = 1
    months = [date(2025, month, 1) for month in range(1, 7)]
    series = {
        Metric.ORG_TRAFFIC: dict(zip(months, [3.0, 3.0, 4.0, 5.0, 5.0, 5.0], strict=True)),
        Metric.REFDOMAINS: dict(zip(months, [100.0] * 3 + [200.0] * 3, strict=True)),
    }
    a = point_a(series, months[0], rules.windows)
    b = point_b(series, months[-1], rules.windows)
    assert a.get(Metric.ORG_TRAFFIC) == 10 / 3
    assert b.get(Metric.ORG_TRAFFIC) == 5.0
    assert a.months_used == b.months_used == 3
    decision = _decision(a, b, rules)
    assert decision.group is Group.GOOD
    row = FitRow(
        "П01",
        Group.GOOD,
        6,
        FitPoint(10 / 3, 100.0, None, None, None),
        FitPoint(5.0, 200.0, None, None, None),
    )
    coverage = FitCoverage(0, None)
    assert classify_row(row, rules, coverage).matched
    ranking = rank_thresholds([row], rules, coverage={row.code: coverage})
    assert ranking.best.good_pct == 50
    assert ranking.best.supporting_required == 1
    assert ranking.best.matches == 1
    assert all(item.matches == 0 for item in ranking.ranked if item.good_pct > 50)


@pytest.mark.parametrize("window", range(1, 13))
def test_percentage_boundary_for_each_supported_window(window: int) -> None:
    rules = _rules()
    rules.windows.point_a_months = window
    rules.windows.point_b_months = window
    months = [date(year, month, 1) for year in (2024, 2025) for month in range(1, 13)]
    traffic = dict(zip(months, [100.0] * 12 + [158.0] * 12, strict=True))
    series = {Metric.ORG_TRAFFIC: traffic}
    a = point_a(series, months[0], rules.windows)
    b = point_b(series, months[-1], rules.windows)
    assert a.months_used == b.months_used == window
    result = decide(between(a, b), b, months_after_start=24, max_gap_months=0, thresholds=rules)
    assert result.group is Group.GOOD


@pytest.mark.parametrize(("after", "passed"), [(158.0, True), (157.99, False)])
def test_domains_and_keyword_buckets_share_percentage_boundary(after: float, passed: bool) -> None:
    rules = _rules()
    rules.good.supporting_required = 2
    decision = _decision(_point(100.0), _point(200.0, support=after), rules)
    reasons = {r.subject: r for r in decision.reasons}
    for name in ("refdomains_pct", "kw_top10_pct", "kw_top3_pct"):
        reason = reasons[f"good.{name}"]
        assert reason.passed is passed
        assert reason.fact == (after - 100.0) / 100.0 * 100.0
    assert reasons["good.supporting_required"].fact == (2 if passed else 0)
    assert decision.group is (Group.GOOD if passed else Group.MEDIUM)


@pytest.mark.parametrize(("after", "passed"), [(10.2, True), (10.199, False)])
def test_absolute_traffic_and_dr_use_unrounded_differences(after: float, passed: bool) -> None:
    rules = _rules(1.0)
    rules.good.org_traffic.growth_abs_min = 0.2
    rules.good.supporting_required = 1
    decision = _decision(_point(10.0), _point(after, dr=after), rules)
    reasons = {r.subject: r for r in decision.reasons}
    for name in ("good.org_traffic_abs", "good.dr_abs"):
        assert reasons[name].fact == after - 10.0
        assert reasons[name].passed is passed
    assert decision.group is (Group.GOOD if passed else Group.POOR)


@pytest.mark.parametrize("near", [True, False])
def test_growth_from_zero_respects_absolute_thresholds(near: bool) -> None:
    rules = _rules()
    rules.good.supporting_required = 2
    traffic = nextafter(500.0, 0.0) if near else 499.99
    domains = nextafter(10.0, 0.0) if near else 9.99
    keys = nextafter(20.0, 0.0) if near else 19.99
    a = _point(0.0, support=0.0)
    b = Point(
        at=date(2025, 6, 1),
        values={Metric.ORG_TRAFFIC: traffic, Metric.REFDOMAINS: domains, Metric.KW_TOP3: keys},
        derived={KW_TOP10: keys},
        months_used=2,
    )
    decision = _decision(a, b, rules)
    reasons = {r.subject: r for r in decision.reasons}
    for name, fact in (
        ("org_traffic", traffic),
        ("refdomains", domains),
        ("kw_top10", keys),
        ("kw_top3", keys),
    ):
        reason = reasons[f"good.{name}_from_zero"]
        assert reason.fact == fact
        assert reason.passed is near
    assert decision.group is (Group.GOOD if near else Group.MEDIUM)


@pytest.mark.parametrize(
    ("after", "expected"),
    [(100.0 - 5e-8, Group.GOOD), (100.0 - 2e-7, Group.INSUFFICIENT_DATA)],
)
def test_minimum_traffic_at_b_uses_relative_tolerance(after: float, expected: Group) -> None:
    rules = _rules()
    rules.eligibility.min_traffic_point_b = 100.0
    assert _decision(_point(50.0), _point(after), rules).group is expected


def test_zero_threshold_does_not_accept_a_small_decline() -> None:
    rules = _rules(0.0)
    assert _decision(_point(100.0), _point(100.0), rules).group is Group.GOOD
    assert _decision(_point(100.0), _point(99.9999999999), rules).group is Group.POOR
