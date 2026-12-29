"""Независимые проверки границ классификации на синтетических точках А и Б."""

from __future__ import annotations

from datetime import date

import pytest

from ahrefs_cases.classify.decision import Decision, Reason
from ahrefs_cases.classify.deltas import between
from ahrefs_cases.classify.points import KW_TOP10, Point
from ahrefs_cases.classify.rules import decide
from ahrefs_cases.classify.thresholds import Thresholds, parse
from ahrefs_cases.storage._enums import Group, Metric

START = date(2025, 1, 1)
END = date(2025, 12, 1)


def _rules() -> Thresholds:
    """Явные пороги примеров исключают зависимость от действующей версии и сида."""
    supporting = {
        "refdomains_growth_pct_min": 20.0,
        "kw_top10_growth_pct_min": 15.0,
        "kw_top3_growth_pct_min": 50.0,
        "dr_growth_abs_min": 5.0,
        "refdomains_from_zero_abs_min": 10.0,
        "kw_from_zero_abs_min": 20.0,
    }
    return parse(
        {
            "version": "synthetic-edges",
            "groups": {
                "good": {
                    "org_traffic": {"growth_pct_min": 50.0, "from_zero_abs_min": 500.0},
                    "supporting_required": 2,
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


def _point(
    at: date,
    traffic: float | None,
    domains: float | None,
    top10: float | None,
    *,
    top3: float | None = None,
    dr: float | None = None,
) -> Point:
    values = {
        Metric.ORG_TRAFFIC: traffic,
        Metric.REFDOMAINS: domains,
        Metric.KW_TOP3: top3,
        Metric.DR: dr,
    }
    return Point(
        at=at,
        values={metric: value for metric, value in values.items() if value is not None},
        derived={} if top10 is None else {KW_TOP10: top10},
        months_used=2,
    )


def _classify(a: Point, b: Point) -> Decision:
    return decide(
        between(a, b),
        b,
        months_after_start=12,
        max_gap_months=0,
        thresholds=_rules(),
    )


def _reason(decision: Decision, subject: str) -> Reason:
    matches = [reason for reason in decision.reasons if reason.subject == subject]
    assert len(matches) == 1, subject
    return matches[0]


def _assert_support(decision: Decision, count: int, passed: bool) -> None:
    required = _reason(decision, "good.supporting_required")
    assert required.decisive
    assert required.fact == count
    assert required.threshold == 2.0
    assert required.passed is passed


@pytest.mark.parametrize(
    ("after", "growth", "group", "good_passed", "medium_passed"),
    [
        (15_000, 50.0, Group.GOOD, True, None),
        (14_999, 49.99, Group.MEDIUM, False, True),
        (11_000, 10.0, Group.MEDIUM, False, True),
        (10_999, 9.99, Group.POOR, False, False),
        (9_000, -10.0, Group.POOR, False, False),
    ],
)
def test_traffic_percentage_edges(
    after: float,
    growth: float,
    group: Group,
    good_passed: bool,
    medium_passed: bool | None,
) -> None:
    """При базе 10 000 один визит меняет рост на 0,01 процентного пункта."""
    a = _point(START, 10_000, 10_000, 10_000)
    b = _point(END, after, 12_000, 11_500)
    decision = _classify(a, b)

    assert decision.group is group
    _assert_support(decision, 2, True)
    good = _reason(decision, "good.org_traffic_pct")
    assert good.decisive
    assert good.fact == pytest.approx(growth)
    assert good.threshold == 50.0
    assert good.passed is good_passed
    if medium_passed is not None:
        medium = _reason(decision, "medium.org_traffic_pct")
        assert medium.decisive
        assert medium.fact == pytest.approx(growth)
        assert medium.threshold == 10.0
        assert medium.passed is medium_passed


@pytest.mark.parametrize(
    ("domains", "top10", "domain_pct", "keyword_pct", "domain_ok", "keyword_ok", "group"),
    [
        (12_000, 11_500, 20.0, 15.0, True, True, Group.GOOD),
        (11_999, 11_500, 19.99, 15.0, False, True, Group.MEDIUM),
        (12_000, 11_499, 20.0, 14.99, True, False, Group.MEDIUM),
        (9_000, 11_500, -10.0, 15.0, False, True, Group.MEDIUM),
        (12_000, 9_000, 20.0, -10.0, True, False, Group.MEDIUM),
    ],
)
def test_domains_and_keywords_percentage_edges(
    domains: float,
    top10: float,
    domain_pct: float,
    keyword_pct: float,
    domain_ok: bool,
    keyword_ok: bool,
    group: Group,
) -> None:
    """Каждую границу проверяем при выполненном пороге другой метрики."""
    a = _point(START, 10_000, 10_000, 10_000)
    b = _point(END, 15_000, domains, top10)
    decision = _classify(a, b)

    assert decision.group is group
    assert _reason(decision, "good.org_traffic_pct").passed
    links = _reason(decision, "good.refdomains_pct")
    keys = _reason(decision, "good.kw_top10_pct")
    assert links.fact == pytest.approx(domain_pct)
    assert links.threshold == 20.0
    assert links.passed is domain_ok
    assert not links.decisive
    assert keys.fact == pytest.approx(keyword_pct)
    assert keys.threshold == 15.0
    assert keys.passed is keyword_ok
    assert not keys.decisive
    if group is Group.GOOD:
        _assert_support(decision, 2, True)
    else:
        _assert_support(decision, 1, False)


@pytest.mark.parametrize(
    ("after", "group", "passed"),
    [(500.0, Group.GOOD, True), (499.99, Group.MEDIUM, False)],
)
def test_zero_traffic_uses_absolute_threshold(after: float, group: Group, passed: bool) -> None:
    a = _point(START, 0, 10_000, 10_000)
    b = _point(END, after, 12_000, 11_500)
    delta = between(a, b).metric(Metric.ORG_TRAFFIC)
    assert delta is not None
    assert delta.pct is None
    assert delta.absolute == after

    decision = _classify(a, b)
    assert decision.group is group
    reason = _reason(decision, "good.org_traffic_from_zero")
    assert reason.decisive
    assert (reason.fact, reason.threshold, reason.passed) == (after, 500.0, passed)
    assert all(item.subject != "good.org_traffic_pct" for item in decision.reasons)
    _assert_support(decision, 2, True)


def test_missing_traffic_at_start_blocks_classification() -> None:
    a = _point(START, None, 10_000, 10_000)
    b = _point(END, 500, 12_000, 11_500)
    assert between(a, b).metric(Metric.ORG_TRAFFIC) is None

    decision = _classify(a, b)
    assert decision.group is Group.INSUFFICIENT_DATA
    reason = _reason(decision, "org_traffic")
    assert reason.decisive
    assert not reason.passed
    assert reason.fact is None
    assert all(item.subject != "good.org_traffic_from_zero" for item in decision.reasons)


@pytest.mark.parametrize(
    ("domains_a", "top10_a", "domains_b", "top10_b", "group", "count"),
    [
        (0, 0, 10, 20, Group.GOOD, 2),
        (0, 0, 9.99, 20, Group.MEDIUM, 1),
        (0, 0, 10, 19.99, Group.MEDIUM, 1),
        (None, 0, 10, 20, Group.MEDIUM, 1),
        (0, None, 10, 20, Group.MEDIUM, 1),
        (None, None, 10, 20, Group.MEDIUM, 0),
    ],
)
def test_zero_and_missing_supporting_bases(
    domains_a: float | None,
    top10_a: float | None,
    domains_b: float,
    top10_b: float,
    group: Group,
    count: int,
) -> None:
    a = _point(START, 10_000, domains_a, top10_a)
    b = _point(END, 15_000, domains_b, top10_b)
    decision = _classify(a, b)

    assert decision.group is group
    _assert_support(decision, count, group is Group.GOOD)
    for name, before, after, threshold in (
        ("refdomains", domains_a, domains_b, 10.0),
        ("kw_top10", top10_a, top10_b, 20.0),
    ):
        if before is None:
            missing = _reason(decision, f"good.{name}_pct")
            assert missing.fact is None
            assert not missing.passed
            assert all(item.subject != f"good.{name}_from_zero" for item in decision.reasons)
        else:
            zero = _reason(decision, f"good.{name}_from_zero")
            assert zero.fact == after
            assert zero.threshold == threshold
            assert zero.passed is (after == threshold)


@pytest.mark.parametrize(
    ("top3", "growth", "group"),
    [(15_000, 50.0, Group.GOOD), (14_999, 49.99, Group.MEDIUM)],
)
def test_top3_can_confirm_when_top10_is_flat(top3: float, growth: float, group: Group) -> None:
    a = _point(START, 10_000, 10_000, 20_000, top3=10_000)
    b = _point(END, 15_000, 12_000, 20_000, top3=top3)
    decision = _classify(a, b)

    assert decision.group is group
    assert not _reason(decision, "good.kw_top10_pct").passed
    reason = _reason(decision, "good.kw_top3_pct")
    assert reason.fact == pytest.approx(growth)
    assert reason.threshold == 50.0
    assert reason.passed is (group is Group.GOOD)
    if group is Group.GOOD:
        _assert_support(decision, 2, True)
    else:
        _assert_support(decision, 1, False)


def test_two_keyword_thresholds_supply_only_one_confirmation() -> None:
    a = _point(START, 10_000, 10_000, 20_000, top3=10_000, dr=10)
    b = _point(END, 15_000, 10_000, 23_000, top3=15_000, dr=10)
    decision = _classify(a, b)

    assert decision.group is Group.MEDIUM
    assert _reason(decision, "good.org_traffic_pct").passed
    assert _reason(decision, "good.kw_top3_pct").passed
    assert _reason(decision, "good.kw_top10_pct").passed
    assert not _reason(decision, "good.refdomains_pct").passed
    assert not _reason(decision, "good.dr_abs").passed
    _assert_support(decision, 1, False)


@pytest.mark.parametrize(
    ("after", "growth", "group", "count"),
    [(15.0, 5.0, Group.GOOD, 2), (14.99, 4.99, Group.MEDIUM, 1)],
)
def test_dr_edge_uses_absolute_points(
    after: float, growth: float, group: Group, count: int
) -> None:
    a = _point(START, 10_000, 10_000, 10_000, dr=10)
    b = _point(END, 15_000, 12_000, 10_000, dr=after)
    decision = _classify(a, b)

    assert decision.group is group
    reason = _reason(decision, "good.dr_abs")
    assert reason.fact == pytest.approx(growth)
    assert reason.threshold == 5.0
    assert reason.passed is (group is Group.GOOD)
    assert not reason.decisive
    _assert_support(decision, count, group is Group.GOOD)
