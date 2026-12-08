"""Рост с нуля у ссылающихся доменов и ключей — порогом в штуках (M180–M184).

От нуля процента нет (`deltas.delta_of`), и подтверждающая метрика с нулём в точке А не засчитывалась
никогда (M163): новый сайт при «двух из трёх» набирал максимум DR. Порог в штуках живёт в версии
порогов; пусто — как до поставки, а запись «с нуля» показывает прирост вместо «нет данных». Пороги
примеров — сид умолчаний и условные числа поверх: DR 5 пунктов, две метрики из трёх, рост трафика с
нуля 500 и 100 визитов, с нуля 10 доменов и 20 ключей. Числа заказчика в git не кладут.
"""

from __future__ import annotations

from datetime import date

import pytest

from ahrefs_cases.api.routers.projects import _reason
from ahrefs_cases.classify.deltas import between
from ahrefs_cases.classify.points import KW_TOP10, Point
from ahrefs_cases.classify.rules import Decision, Reason, decide
from ahrefs_cases.classify.thresholds import Thresholds, ThresholdsError, load_seed, parse
from ahrefs_cases.storage._enums import Group, Metric

START, END = date(2025, 1, 1), date(2025, 12, 1)
REFDOMAINS_NOTE = "рост ссылающихся доменов с нуля: в точке А их не было — прирост, доменов"
TOP10_NOTE = "рост числа ключей в топ-10 с нуля: в точке А их не было — прирост, ключей"
TOP3_NOTE_START = "рост числа ключей в топ-3 с нуля"
NO_THRESHOLD = "процента от нуля нет, а порога роста с нуля в версии нет"


def _rules(
    *,
    refdomains: float | None = 10.0,
    keywords: float | None = 20.0,
    top3: float | None = None,
    dr: float | None = 5.0,
    required: int = 2,
) -> Thresholds:
    """Сид умолчаний и условные пороги поверх — так их заводит человек новой версией на экране «Пороги»."""
    payload = load_seed().model_dump()
    good, medium = payload["groups"]["good"], payload["groups"]["medium"]
    good["supporting"]["refdomains_from_zero_abs_min"] = refdomains
    good["supporting"]["kw_from_zero_abs_min"] = keywords
    good["supporting"]["kw_top3_growth_pct_min"] = top3
    good["supporting"]["dr_growth_abs_min"] = dr
    good["supporting_required"] = required
    good["org_traffic"]["from_zero_abs_min"] = 500.0
    medium["org_traffic"]["from_zero_abs_min"] = 100.0
    return parse(payload)


def _point(
    at: date, *, traffic: float, refdomains: float, top10: float, dr: float, top3: float | None
) -> Point:
    values = {Metric.ORG_TRAFFIC: traffic, Metric.REFDOMAINS: refdomains, Metric.DR: dr}
    if top3 is not None:
        values[Metric.KW_TOP3] = top3
    return Point(at=at, values=values, derived={KW_TOP10: top10}, months_used=2)


def _decide(
    *,
    traffic: tuple[float, float] = (0.0, 640.0),
    refdomains: tuple[float, float] = (0.0, 15.0),
    top10: tuple[float, float] = (0.0, 40.0),
    dr: tuple[float, float] = (0.0, 3.0),
    top3: tuple[float, float] | None = None,
    rules: Thresholds | None = None,
) -> Decision:
    a, b = (
        _point(
            at,
            traffic=traffic[i],
            refdomains=refdomains[i],
            top10=top10[i],
            dr=dr[i],
            top3=top3[i] if top3 else None,
        )
        for i, at in enumerate((START, END))
    )
    return decide(
        between(a, b), b, months_after_start=12, max_gap_months=0, thresholds=rules or _rules()
    )


def _reasons(decision: Decision) -> dict[str, Reason]:
    return {reason.subject: reason for reason in decision.reasons}


def test_new_site_counts_supporting_metrics_from_zero() -> None:
    """M180: новый сайт — ссылающиеся домены 0 → 15 и ключи 0 → 40 засчитаны порогом в штуках, «хороший»."""
    decision = _decide()
    reasons = _reasons(decision)

    assert decision.group is Group.GOOD
    refdomains = reasons["good.refdomains_from_zero"]
    assert (refdomains.fact, refdomains.threshold, refdomains.passed, refdomains.decisive) == (
        15.0,
        10.0,
        True,
        False,
    )
    assert refdomains.note == REFDOMAINS_NOTE
    keywords = reasons["good.kw_top10_from_zero"]
    assert (keywords.fact, keywords.threshold, keywords.passed) == (40.0, 20.0, True)
    assert keywords.note == TOP10_NOTE
    assert not reasons["good.dr_abs"].passed
    required = reasons["good.supporting_required"]
    assert (required.fact, required.threshold, required.passed) == (2.0, 2.0, True)
    assert "good.refdomains_pct" not in reasons
    assert "good.kw_top10_pct" not in reasons


def test_growth_from_zero_below_thresholds_is_not_counted() -> None:
    """M181: 0 → 6 доменов и 0 → 12 ключей — ниже 10 и 20; у «хорошего» ноль метрик, «средний»."""
    decision = _decide(refdomains=(0.0, 6.0), top10=(0.0, 12.0))
    reasons = _reasons(decision)

    assert decision.group is Group.MEDIUM
    assert (
        reasons["good.refdomains_from_zero"].fact,
        reasons["good.refdomains_from_zero"].passed,
    ) == (6.0, False)
    assert (reasons["good.kw_top10_from_zero"].fact, reasons["good.kw_top10_from_zero"].passed) == (
        12.0,
        False,
    )
    required = reasons["good.supporting_required"]
    assert (required.fact, required.passed) == (0.0, False)
    assert reasons["medium.org_traffic_from_zero"].passed


def test_version_without_thresholds_keeps_the_group_and_shows_the_gain() -> None:
    """M182: версия без порогов с нуля — «средний», как до поставки, а у записей с нуля прирост и прочерк."""
    decision = _decide(rules=_rules(refdomains=None, keywords=None))
    reasons = _reasons(decision)

    assert decision.group is Group.MEDIUM
    for subject, fact in (("good.refdomains_from_zero", 15.0), ("good.kw_top10_from_zero", 40.0)):
        record = reasons[subject]
        assert (record.fact, record.threshold, record.passed) == (fact, None, False)
        assert NO_THRESHOLD in record.note
    # Медиум подтверждающих не требует, но записи с нуля стоят и у него: прирост виден в обеих группах.
    assert reasons["medium.refdomains_from_zero"].fact == 15.0


def test_card_shows_the_gain_instead_of_no_data() -> None:
    """M182: на карточке у записи с нуля — прирост, а не «нет данных», хотя метрика куплена."""
    decision = _decide(rules=_rules(refdomains=None, keywords=None))
    record = _reasons(decision)["good.refdomains_from_zero"]
    row = {
        "subject": record.subject,
        "fact": record.fact,
        "threshold": record.threshold,
        "passed": record.passed,
        "decisive": record.decisive,
        "note": record.note,
    }

    shown = _reason(row, frozenset({Metric.REFDOMAINS, Metric.KW_TOP3}))

    assert shown.fact == 15.0
    assert shown.fact_missing is None


@pytest.mark.parametrize(("keywords", "group"), [(20.0, Group.GOOD), (None, Group.MEDIUM)])
def test_top3_from_zero_counts_the_keywords_metric(keywords: float | None, group: Group) -> None:
    """M183: топ-3 0 → 30 при топ-10 +10 % — метрика ключей по порогу ключей с нуля; без него — «средний»."""
    decision = _decide(
        traffic=(1000.0, 3500.0),
        refdomains=(100.0, 160.0),
        top10=(200.0, 220.0),
        dr=(20.0, 22.0),
        top3=(0.0, 30.0),
        rules=_rules(keywords=keywords, top3=50.0),
    )
    reasons = _reasons(decision)

    assert decision.group is group
    top3 = reasons["good.kw_top3_from_zero"]
    assert (top3.fact, top3.threshold, top3.passed) == (30.0, keywords, keywords is not None)
    assert top3.note.startswith(TOP3_NOTE_START)
    assert not reasons["good.kw_top10_pct"].passed
    assert reasons["good.refdomains_pct"].passed


def test_zero_thresholds_and_unreachable_versions_are_refused() -> None:
    """M184: пороги с нуля 0 и «нужно 3» без DR — отказ разбора с именем поля; пороги с нуля метрик не добавляют."""
    with pytest.raises(ThresholdsError, match="refdomains_from_zero_abs_min"):
        _rules(refdomains=0.0)
    with pytest.raises(ThresholdsError, match="kw_from_zero_abs_min"):
        _rules(keywords=0.0)
    with pytest.raises(ThresholdsError, match="задано 2"):
        _rules(dr=None, required=3)


def test_versions_without_new_fields_parse_as_before() -> None:
    """M184: сид умолчаний без новых полей разбирается, а пороги с нуля у него пусты."""
    seed = load_seed()

    assert seed.good.supporting.refdomains_from_zero_abs_min is None
    assert seed.good.supporting.kw_from_zero_abs_min is None
    assert parse(seed.model_dump(mode="json")) == seed
