"""«Хороший» — две подтверждающие метрики из трёх, DR — третья (M170–M175, M177, M179).

Подтверждающими названы рост ключей в топ-10 или топ-3, ссылающихся доменов и DR, и
«хороший» — две из трёх. Порог DR живёт в версии порогов, в пунктах прироста; порог топ-3 — там же,
внутри метрики ключей; версия без них считает как прежде. DR покупается на шаге 2 кандидатам — до
классификации, а не на ступени кейса после неё. Пороги примеров — сид умолчаний и условные пороги
DR 5 пунктов и топ-3 50 %: числа заказчика в git не кладут.
"""

from __future__ import annotations

from datetime import date

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.api.routers.projects import _reason
from ahrefs_cases.classify.deltas import between
from ahrefs_cases.classify.points import KW_TOP10, Point
from ahrefs_cases.classify.rules import Decision, Reason, decide
from ahrefs_cases.classify.thresholds import Thresholds, ThresholdsError, load_seed, parse
from ahrefs_cases.collect.endpoints import DOMAIN_RATING_HISTORY
from ahrefs_cases.collect.plan import build_case_plan, build_stage2_plan
from ahrefs_cases.collect.purchases import bought_metrics
from ahrefs_cases.collect.run_journal import open_run, system_user
from ahrefs_cases.collect.scheme import CollectScheme, PointWindows
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import Group, LedgerKind, Metric, MetricSource
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.units_ledger import UnitsLedger

START, END = date(2025, 1, 1), date(2025, 12, 1)
DR_NOTE = "рост DR (Domain Rating), пунктов"
TOP3_NOTE = "рост числа ключей в топ-3"


def _rules(dr: float | None = 5.0, required: int = 2, top3: float | None = None) -> Thresholds:
    """Сид умолчаний, а у «хорошего» — пороги DR и топ-3 и сколько подтверждающих нужно: так их заводят версией."""
    payload = load_seed().model_dump()
    payload["groups"]["good"]["supporting"]["dr_growth_abs_min"] = dr
    payload["groups"]["good"]["supporting"]["kw_top3_growth_pct_min"] = top3
    payload["groups"]["good"]["supporting_required"] = required
    return parse(payload)


def _point(
    at: date,
    refdomains: float,
    top10: float,
    dr: float | None,
    traffic: float,
    top3: float | None = None,
) -> Point:
    values = {Metric.ORG_TRAFFIC: traffic, Metric.REFDOMAINS: refdomains}
    if dr is not None:
        values[Metric.DR] = dr
    if top3 is not None:
        values[Metric.KW_TOP3] = top3
    return Point(at=at, values=values, derived={KW_TOP10: top10}, months_used=2)


def _decide(
    *,
    refdomains: tuple[float, float] = (100.0, 160.0),
    top10: tuple[float, float] = (200.0, 220.0),
    dr: tuple[float, float] | None = (20.0, 26.0),
    top3: tuple[float, float] | None = None,
    rules: Thresholds | None = None,
) -> Decision:
    a = _point(
        START,
        refdomains[0],
        top10[0],
        dr[0] if dr else None,
        traffic=1000.0,
        top3=top3[0] if top3 else None,
    )
    b = _point(
        END,
        refdomains[1],
        top10[1],
        dr[1] if dr else None,
        traffic=3500.0,
        top3=top3[1] if top3 else None,
    )
    return decide(
        between(a, b),
        b,
        months_after_start=12,
        max_gap_months=0,
        thresholds=rules or _rules(),
    )


def _reasons(decision: Decision) -> dict[str, Reason]:
    return {reason.subject: reason for reason in decision.reasons}


def test_any_two_metrics_pass() -> None:
    """Любая пара подтверждает good. Топ-3 и топ-10 вместе дают одну метрику."""
    rules = _rules(dr=5.0, required=2, top3=50.0)
    refs = "good.refdomains_pct"
    dr = "good.dr_abs"
    top10 = "good.kw_top10_pct"
    top3 = "good.kw_top3_pct"
    checks = (refs, dr, top10, top3)
    cases = (
        ({refs, dr}, 2.0, Group.GOOD),
        ({refs, top10}, 2.0, Group.GOOD),
        ({refs, top3}, 2.0, Group.GOOD),
        ({dr, top10}, 2.0, Group.GOOD),
        ({dr, top3}, 2.0, Group.GOOD),
        ({top10, top3}, 1.0, Group.MEDIUM),
    )
    for passed, count, expected in cases:
        decision = _decide(
            refdomains=(100.0, 160.0 if refs in passed else 100.0),
            dr=(20.0, 26.0 if dr in passed else 20.0),
            top10=(200.0, 320.0 if top10 in passed else 200.0),
            top3=(40.0, 70.0 if top3 in passed else 40.0),
            rules=rules,
        )
        reasons = _reasons(decision)
        assert {key for key in checks if reasons[key].passed} == passed
        required = reasons["good.supporting_required"]
        assert required.fact == count, passed
        assert required.threshold == 2.0, passed
        assert required.passed is (expected is Group.GOOD), passed
        assert decision.group is expected, passed


def test_two_of_three_with_dr_is_good() -> None:
    """M170: ссылающиеся домены +60 % и DR +6 при пороге 5 — две из трёх, «хороший»."""
    decision = _decide()
    reasons = _reasons(decision)

    assert decision.group is Group.GOOD
    dr = reasons["good.dr_abs"]
    assert (dr.fact, dr.threshold, dr.passed, dr.decisive) == (6.0, 5.0, True, False)
    assert dr.note == DR_NOTE
    assert reasons["good.refdomains_pct"].passed
    assert not reasons["good.kw_top10_pct"].passed
    required = reasons["good.supporting_required"]
    assert (required.fact, required.threshold, required.passed) == (2.0, 2.0, True)


def test_one_of_three_is_not_good() -> None:
    """M171: DR +2 при пороге 5 — сработала одна метрика из трёх, «средний»."""
    decision = _decide(dr=(20.0, 22.0))
    reasons = _reasons(decision)

    assert decision.group is Group.MEDIUM
    assert (reasons["good.dr_abs"].fact, reasons["good.dr_abs"].passed) == (2.0, False)
    required = reasons["good.supporting_required"]
    assert (required.fact, required.threshold, required.passed) == (1.0, 2.0, False)


def test_dr_from_zero_counts_in_points() -> None:
    """M172: DR 0 → 12 засчитан пунктами, ссылающиеся домены 0 → 15 — нет: процента от нуля нет."""
    decision = _decide(refdomains=(0.0, 15.0), top10=(200.0, 320.0), dr=(0.0, 12.0))
    reasons = _reasons(decision)

    assert decision.group is Group.GOOD
    assert (reasons["good.dr_abs"].fact, reasons["good.dr_abs"].passed) == (12.0, True)
    # M172 — с 03.12.2026 запись с нуля называет прирост, а не стоит пустой: порога с нуля у версии
    # нет — не засчитана, как и была.
    refdomains = reasons["good.refdomains_from_zero"]
    assert (refdomains.fact, refdomains.threshold, refdomains.passed) == (15.0, None, False)
    assert reasons["good.kw_top10_pct"].passed
    assert reasons["good.supporting_required"].fact == 2.0


def test_missing_dr_history_does_not_count() -> None:
    """M173: истории DR нет — у записи DR факта нет, метрика не засчитана, «средний»."""
    decision = _decide(dr=None)
    dr = _reasons(decision)["good.dr_abs"]

    assert decision.group is Group.MEDIUM
    assert (dr.fact, dr.threshold, dr.passed) == (None, 5.0, False)


async def _spend(session: AsyncSession, domain: str, endpoints: tuple[str, ...]) -> None:
    user = await system_user(session)
    run = await open_run(session, started_by=user.id, projects_total=1)
    session.add_all(
        UnitsLedger(
            run_id=run.id,
            kind=LedgerKind.SPENT,
            endpoint=endpoint,
            target=domain,
            units_estimated=50,
            units_actual=50,
            rows=12,
        )
        for endpoint in endpoints
    )
    await session.flush()


async def test_empty_dr_fact_is_explained_by_the_ledger(db_session: AsyncSession) -> None:
    """M173: пустой факт DR на карточке — «не собирали» без покупки DR и «нет данных» после неё."""
    stage_two = ("metrics-history", "keywords-history", "refdomains-history")
    await _spend(db_session, "no-dr.example", stage_two)
    await _spend(db_session, "empty-dr.example", (*stage_two, DOMAIN_RATING_HISTORY.name))
    row = {
        "subject": "good.dr_abs",
        "fact": None,
        "threshold": 5.0,
        "passed": False,
        "decisive": False,
        "note": DR_NOTE,
    }

    not_bought = _reason(row, await bought_metrics(db_session, "no-dr.example"))
    no_data = _reason(row, await bought_metrics(db_session, "empty-dr.example"))

    assert not_bought.fact_missing == "not_bought"
    assert no_data.fact_missing == "no_data"


def test_version_without_dr_threshold_counts_as_before() -> None:
    """M174: версия без порога DR — две подтверждающие метрики, нужна одна, записи DR нет."""
    decision = _decide(rules=load_seed())
    reasons = _reasons(decision)

    assert decision.group is Group.GOOD
    assert "good.dr_abs" not in reasons
    required = reasons["good.supporting_required"]
    assert (required.fact, required.threshold, required.passed) == (1.0, 1.0, True)


def test_top3_counts_instead_of_top10_not_on_top() -> None:
    """M179: ключи засчитаны по топ-3 (+75 % при пороге 50 %), хотя топ-10 вырос на 10 %, — «хороший».

    Без порога топ-3 тот же проект — «средний». Метрика ключей одна: выросли и топ-10, и топ-3,
    а ссылающиеся домены и DR — нет, — сработала одна метрика из трёх, а не две.
    """
    rules = _rules(top3=50.0)
    with_top3 = _decide(dr=(20.0, 22.0), top3=(40.0, 70.0), rules=rules)
    reasons = _reasons(with_top3)

    assert with_top3.group is Group.GOOD
    top3 = reasons["good.kw_top3_pct"]
    assert (top3.fact, top3.threshold, top3.passed, top3.decisive) == (75.0, 50.0, True, False)
    assert top3.note == TOP3_NOTE
    assert not reasons["good.kw_top10_pct"].passed
    assert not reasons["good.dr_abs"].passed
    required = reasons["good.supporting_required"]
    assert (required.fact, required.threshold, required.passed) == (2.0, 2.0, True)

    without = _reasons(_decide(dr=(20.0, 22.0), top3=(40.0, 70.0)))
    assert "good.kw_top3_pct" not in without
    assert (
        without["good.supporting_required"].fact,
        without["good.supporting_required"].passed,
    ) == (
        1.0,
        False,
    )

    both = _decide(
        refdomains=(100.0, 120.0),
        top10=(200.0, 320.0),
        dr=(20.0, 22.0),
        top3=(40.0, 70.0),
        rules=rules,
    )
    assert both.group is Group.MEDIUM
    assert _reasons(both)["good.supporting_required"].fact == 1.0


def test_unreachable_or_broken_versions_are_refused() -> None:
    """M175: «нужно 3» без порога DR, «нужно 4», пороги DR и топ-3 по нулю — версия не принимается.

    Ошибка разбора называет поле. Порог топ-3 метрики не добавляет: он второй порог ключей.
    """
    assert _rules(dr=5.0, required=3).good.supporting_required == 3

    with pytest.raises(ThresholdsError, match="supporting_required") as unreachable:
        _rules(dr=None, required=3)
    assert "задано 2" in str(unreachable.value)
    with pytest.raises(ThresholdsError, match="задано 2"):
        _rules(dr=None, required=3, top3=50.0)
    with pytest.raises(ThresholdsError, match="supporting_required"):
        _rules(dr=5.0, required=4)
    with pytest.raises(ThresholdsError, match="dr_growth_abs_min"):
        _rules(dr=0.0)
    with pytest.raises(ThresholdsError, match="kw_top3_growth_pct_min"):
        _rules(top3=0.0)


PLAN_START, PLAN_END = date(2025, 1, 1), date(2026, 6, 30)
NOW = date(2026, 9, 15)
WINDOWS = PointWindows(point_months=2)
COLUMNS = (
    "domain,period_start,period_end,niche,geo,service_type,"
    "work_volume,client,owner,publishable,target_mode,notes"
)


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """План считается до запросов: сеть здесь — дефект."""

    async def forbidden(*_args: object, **_kwargs: object) -> None:
        message = "планирование шага 2 и ступени кейса не ходит в сеть"
        raise AssertionError(message)

    monkeypatch.setattr(httpx.AsyncClient, "request", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)


async def _project(session: AsyncSession, domain: str) -> Project:
    row = (
        f"{domain},{PLAN_START.isoformat()},{PLAN_END.isoformat()},"
        "fintech,US,seo,10,Acme,i.petrov,yes,subdomains,"
    )
    await accept(session, parse_csv_text(f"{COLUMNS}\n{row}\n", origin="test"))
    return (await session.execute(select(Project).where(Project.domain == domain))).scalars().one()


@pytest.mark.usefixtures("no_network")
async def test_dr_is_bought_on_stage_two_and_once(db_session: AsyncSession) -> None:
    """M177: DR — в плане шага 2 историей за 50 units, в плане ступени кейса его нет.

    Сметы цикла и второй кнопки складывают оба плана по одним и тем же проектам, поэтому
    DR, посчитанный ровно один раз, их не меняет: 50 units переехали из строки кейса в строку шага 2.
    Схему выбирает цена, как прежде на ступени кейса (замер 12.09.2026): строка DR стоит 2 units,
    полтора года истории не пробивают минимум запроса, а две точки — это два минимума.
    """
    project = await _project(db_session, "dr-stage-two.example")

    second = await build_stage2_plan(
        db_session, [project], source=MetricSource.FIXTURE, now=NOW, windows=WINDOWS
    )
    case = await build_case_plan(
        db_session, [project], source=MetricSource.FIXTURE, now=NOW, windows=WINDOWS
    )

    choice = second.choices[(project.id, DOMAIN_RATING_HISTORY.name)]
    assert choice.scheme is CollectScheme.FULL_HISTORY, "история дешевле двух точек"
    assert (choice.units_full_history, choice.units_two_points) == (50, 100)
    in_second = sum(t.estimated_units() for t in second.tasks if t.spec is DOMAIN_RATING_HISTORY)
    in_case = sum(t.estimated_units() for t in case.tasks if t.spec is DOMAIN_RATING_HISTORY)
    assert (in_second, in_case) == (50, 0)
    assert (project.id, DOMAIN_RATING_HISTORY.name) not in case.choices
