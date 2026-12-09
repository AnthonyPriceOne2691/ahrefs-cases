"""Точки А и Б на краях периода: сайт моложе периода, период, который ещё идёт, сверка кейса.

Примеры приёмки поставки `run-1011-classify` (разбор прогона 10.11) — M151, M152 и
M154–M156 из `delivery/active/spec.md`. Сбор на тех же краях — в
`tests/test_period_edges.py` (поставка `run-1011-fixes`): он покупает по последний
полный месяц, а здесь — что из купленного берут вердикт и сверка кейса. Граница
точки А и сверка — чистые функции; вердикт и сборка кейса — на базе.

«Сегодня» везде задано явно — 02.12.2026, день, когда примеры отправили на
подпись. Тест, считающий от настоящих часов, через месяц проверял бы другое
(урок L107).
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.settled import SETTLED

from ahrefs_cases.cases.builder import VerdictView, build_cases, numbers_mismatch
from ahrefs_cases.cases.model import CaseOutcome
from ahrefs_cases.classify.deltas import between
from ahrefs_cases.classify.points import point_a, point_a_anchor, point_b
from ahrefs_cases.classify.rules import Evidence, decide
from ahrefs_cases.classify.rulesets import seed_thresholds
from ahrefs_cases.classify.series import MetricSeries
from ahrefs_cases.classify.thresholds import Windows, load_seed
from ahrefs_cases.classify.verdicts import classify_all, compute_verdict
from ahrefs_cases.storage._enums import Group, Metric, MetricSource
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.verdict import Verdict

TODAY = date(2026, 12, 2)
LAST_FULL = date(2026, 11, 30)
"""Последний полный месяц до `TODAY`: по него мерят период, который ещё идёт."""
WINDOWS = Windows(point_a_months=2, point_b_months=2)
_SOURCE = MetricSource.FIXTURE


def _months(first: date, count: int) -> list[date]:
    return [
        date(first.year + (first.month - 1 + i) // 12, (first.month - 1 + i) % 12 + 1, 1)
        for i in range(count)
    ]


def _traffic(months: list[date], *, start: float = 1000.0, step: float = 100.0) -> MetricSeries:
    return {Metric.ORG_TRAFFIC: {month: start + step * i for i, month in enumerate(months)}}


# --- Граница точки А (M151, M152, M154) --------------------------------------


@pytest.mark.parametrize(
    ("period_start", "months", "point_months", "expected"),
    [
        # M151: Ahrefs знает домен с июня — точка А от июня.
        (date(2025, 1, 1), _months(date(2025, 6, 1), 7), 2, date(2025, 6, 1)),
        # M152: строки только за ноябрь–декабрь — граница там же, судит правило месяцев.
        (date(2025, 1, 1), _months(date(2025, 11, 1), 2), 2, date(2025, 11, 1)),
        # M154: отставание меньше окна — граница на старте, точка по тем месяцам, что есть.
        (date(2024, 6, 1), _months(date(2024, 7, 1), 18), 2, date(2024, 6, 1)),
        # Окно в месяц и отставание в месяц: окно от старта пусто — граница сдвигается.
        (date(2024, 6, 1), _months(date(2024, 7, 1), 18), 1, date(2024, 7, 1)),
        # Месяцы до старта есть, а в начале периода дыра — это дыра, а не молодой сайт.
        (
            date(2025, 1, 1),
            _months(date(2024, 10, 1), 3) + _months(date(2025, 6, 1), 7),
            2,
            date(2025, 1, 1),
        ),
        # История начинается после конца периода — сдвигать некуда.
        (date(2025, 1, 1), _months(date(2026, 2, 1), 3), 2, date(2025, 1, 1)),
        (date(2025, 1, 1), [], 2, date(2025, 1, 1)),
    ],
)
def test_point_a_anchor(
    period_start: date, months: list[date], point_months: int, expected: date
) -> None:
    """M151, M152, M154: граница сдвигается, только когда окно от старта пусто."""
    windows = Windows(point_a_months=point_months, point_b_months=2)
    series = _traffic(months) if months else {}

    assert point_a_anchor(series, period_start, date(2025, 12, 31), windows) == expected


def test_moved_anchor_is_said_even_one_month_late() -> None:
    """M154: перенос точки А не проходит молча и при отставании в месяц (урок L129).

    При окне в месяц точка от первого месяца истории полная, и `_short_windows`
    молчит; сказать должна запись `history_truncated`.
    """
    start = date(2024, 6, 1)
    series = _traffic(_months(date(2024, 7, 1), 18), step=50.0)
    windows = Windows(point_a_months=1, point_b_months=1)
    a = point_a(series, point_a_anchor(series, start, date(2025, 12, 1), windows), windows)
    b = point_b(series, date(2025, 12, 1), windows)
    thresholds = load_seed().model_copy(update={"windows": windows})

    decision = decide(
        between(a, b),
        b,
        months_after_start=18,
        max_gap_months=0,
        thresholds=thresholds,
        evidence=Evidence(point_a=a, history_starts_at=date(2024, 7, 1), period_start=start),
    )

    note = next(reason for reason in decision.reasons if reason.subject == "history_truncated")
    assert note.decisive is False
    assert decision.group is not Group.INSUFFICIENT_DATA


# --- Сверка кейса теми же правилами ------------------------------------------


def _case_project(start: date, end: date) -> Project:
    return Project(
        id=1,
        domain="edge.example",
        niche="фин",
        geo="US",
        service_type="seo",
        period_start=start,
        period_end=end,
        client="Заказчик",
        owner="владелец",
        publishable=True,
    )


def _view(series: MetricSeries, anchor_a: date, end: date, decided_on: date | None) -> VerdictView:
    """Вердикт, каким его записала классификация: точки от тех же границ."""
    return VerdictView(
        group=Group.MEDIUM,
        ruleset_version="test",
        point_a=point_a(series, anchor_a, WINDOWS),
        point_b=point_b(series, end, WINDOWS),
        source=_SOURCE,
        decided_on=decided_on,
    )


def test_case_check_accepts_the_young_site_anchor() -> None:
    """M155: сверка кейса ставит точку А тем же правилом, что вердикт, — иначе отказ (Z67)."""
    project = _case_project(date(2025, 1, 1), date(2025, 12, 31))
    series = _traffic(_months(date(2025, 6, 1), 7))
    view = _view(series, date(2025, 6, 1), date(2025, 12, 31), decided_on=TODAY)

    assert numbers_mismatch(project, view, series, WINDOWS, next_start=None) is None


def test_case_check_measures_point_b_on_the_verdict_day() -> None:
    """M155: точка Б периода, который ещё идёт, — на последнем полном месяце дня вердикта (Z65).

    Без дня вердикта сверка ставила бы её на конец периода и отказывала бы кейсу;
    месяц, прошедший после вердикта, кейс не останавливает — вердикт говорит,
    по какой день посчитан.
    """
    project = _case_project(date(2026, 6, 1), date(2026, 12, 20))
    series = _traffic(_months(date(2026, 6, 1), 6))
    view = _view(series, date(2026, 6, 1), LAST_FULL, decided_on=TODAY)

    assert numbers_mismatch(project, view, series, WINDOWS, next_start=None) is None
    undated = _view(series, date(2026, 6, 1), LAST_FULL, decided_on=None)
    assert numbers_mismatch(project, undated, series, WINDOWS, next_start=None) is not None


def test_case_check_still_catches_a_moved_period_end() -> None:
    """M155: правка конца периода после вердикта по-прежнему останавливает кейс (как E8)."""
    series = _traffic(_months(date(2026, 6, 1), 6))
    view = _view(series, date(2026, 6, 1), LAST_FULL, decided_on=TODAY)
    moved = _case_project(date(2026, 6, 1), date(2026, 10, 31))

    reason = numbers_mismatch(moved, view, series, WINDOWS, next_start=None)

    assert reason is not None
    assert "точка Б" in reason and "2026-10" in reason


# --- На базе: вердикт и кейс ---------------------------------------------------


async def _project(session: AsyncSession, domain: str, start: date, end: date) -> Project:
    project = Project(
        domain=domain,
        niche="фин",
        geo="US",
        service_type="seo",
        period_start=start,
        period_end=end,
        client="Заказчик",
        owner="владелец",
        publishable=True,
    )
    session.add(project)
    await session.flush()
    return project


async def _store_traffic(session: AsyncSession, project: Project, series: MetricSeries) -> None:
    for month, value in series[Metric.ORG_TRAFFIC].items():
        session.add(
            MetricPoint(
                project_id=project.id,
                metric=Metric.ORG_TRAFFIC,
                point_date=month,
                value=value,
                source=_SOURCE,
                fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    await session.flush()


async def test_ongoing_period_is_measured_to_the_last_full_month(db_session: AsyncSession) -> None:
    """M156: точка Б — по ноябрь, справка «период работ ещё идёт», группу она не меняет.

    Строка за неполный декабрь, купленная до правки, не идёт ни в точку Б, ни в
    месяцы после старта.
    """
    ruleset = await seed_thresholds(db_session)
    project = await _project(db_session, "ongoing.example", date(2026, 6, 1), date(2026, 12, 20))
    await _store_traffic(db_session, project, _traffic(_months(date(2026, 6, 1), 7)))

    computed = await compute_verdict(db_session, project, ruleset, source=_SOURCE, today=TODAY)

    assert computed.point_b.at == LAST_FULL
    assert computed.point_b.get(Metric.ORG_TRAFFIC) == 1450.0, "октябрь и ноябрь, без декабря"
    note = next(r for r in computed.decision.reasons if r.subject == "period_ongoing")
    assert note.note == "период работ ещё идёт: посчитано по 30.11.2026"
    assert note.decisive is False
    assert computed.decision.group is Group.MEDIUM

    finished = await compute_verdict(db_session, project, ruleset, source=_SOURCE, today=SETTLED)
    subjects = {reason.subject for reason in finished.decision.reasons}
    assert "period_ongoing" not in subjects, "кончившийся период о себе не говорит"


async def test_nothing_to_measure_says_why_in_the_run_log_words(db_session: AsyncSession) -> None:
    """M156: мерить ещё нечего — справка называет причину, а не «посчитано по» дню раньше старта.

    Стенд 02.12: проекту с началом 15.12.2026 вердикт писал «период работ ещё идёт:
    посчитано по 30.11.2026» — работ ещё нет, и день стоит до их начала.
    """
    ruleset = await seed_thresholds(db_session)
    waiting = await _project(db_session, "later.example", date(2026, 12, 15), date(2027, 5, 31))

    computed = await compute_verdict(db_session, waiting, ruleset, source=_SOURCE, today=TODAY)

    notes = [r.note for r in computed.decision.reasons if r.subject == "period_ongoing"]
    assert notes == ["работы ещё не начались: начало периода 15.12.2026"]
    assert computed.decision.group is Group.INSUFFICIENT_DATA


async def test_young_site_gets_a_verdict(db_session: AsyncSession) -> None:
    """M151: точка А — июнь–июль, вердикт по порогам, справка «история начинается позже»."""
    ruleset = await seed_thresholds(db_session)
    project = await _project(db_session, "young.example", date(2025, 1, 1), date(2025, 12, 31))
    await _store_traffic(db_session, project, _traffic(_months(date(2025, 6, 1), 7)))

    computed = await compute_verdict(db_session, project, ruleset, source=_SOURCE, today=TODAY)

    assert computed.point_a.at == date(2025, 6, 1)
    assert computed.point_a.months_used == 2
    assert computed.decision.group is not Group.INSUFFICIENT_DATA
    late = next(r for r in computed.decision.reasons if r.subject == "history_truncated")
    assert late.fact == 5.0
    assert late.decisive is False


async def test_too_short_history_stays_insufficient(db_session: AsyncSession) -> None:
    """M152: строки только за ноябрь–декабрь — «данных не хватает» по правилу месяцев."""
    ruleset = await seed_thresholds(db_session)
    project = await _project(db_session, "younger.example", date(2025, 1, 1), date(2025, 12, 31))
    await _store_traffic(db_session, project, _traffic(_months(date(2025, 11, 1), 2)))

    computed = await compute_verdict(db_session, project, ruleset, source=_SOURCE, today=TODAY)

    assert computed.decision.group is Group.INSUFFICIENT_DATA
    blockers = {r.subject for r in computed.decision.reasons if r.decisive and not r.passed}
    assert "months_after_start" in blockers


# --- На базе: кейс собирается у тех, ради кого правило -------------------------


async def test_young_site_and_ongoing_period_still_get_cases(db_session: AsyncSession) -> None:
    """M155: вердикт и сверка кейса — одни правила: кейс собран, а не «вердикт не про эти данные».

    День вердикта задан явно: по нему сверка ставит точку Б периода, который ещё
    идёт, и тест не должен зависеть от того, в каком месяце его запустили.
    """
    await seed_thresholds(db_session)
    young = await _project(db_session, "young-case.example", date(2025, 1, 1), date(2025, 12, 31))
    await _store_traffic(db_session, young, _traffic(_months(date(2025, 6, 1), 7)))
    ongoing = await _project(
        db_session, "ongoing-case.example", date(2026, 6, 1), date(2026, 12, 20)
    )
    await _store_traffic(db_session, ongoing, _traffic(_months(date(2026, 6, 1), 6)))
    await classify_all(db_session, source=_SOURCE, today=TODAY)
    own = select(Verdict).where(Verdict.project_id.in_([young.id, ongoing.id]))
    for verdict in (await db_session.execute(own)).scalars():
        verdict.decided_at = datetime(2026, 12, 2, 12, tzinfo=UTC)
    await db_session.flush()

    report = await build_cases(db_session, source=_SOURCE)

    outcomes = {attempt.domain: attempt.outcome for attempt in report.attempts}
    assert outcomes == {
        "young-case.example": CaseOutcome.BUILT,
        "ongoing-case.example": CaseOutcome.BUILT,
    }


async def test_reclassification_refreshes_the_decision_day(db_session: AsyncSession) -> None:
    """M155: пересчёт по той же версии переписывает день вердикта — по нему сверяют точку Б."""
    await seed_thresholds(db_session)
    project = await _project(db_session, "again.example", date(2025, 1, 1), date(2025, 12, 31))
    await _store_traffic(db_session, project, _traffic(_months(date(2025, 1, 1), 12)))
    await classify_all(db_session, source=_SOURCE, today=TODAY)
    old = datetime(2026, 1, 1, tzinfo=UTC)
    own = select(Verdict).where(Verdict.project_id == project.id)
    verdict = (await db_session.execute(own)).scalars().one()
    verdict.decided_at = old
    await db_session.flush()

    await classify_all(db_session, source=_SOURCE, today=TODAY)
    await db_session.refresh(verdict)

    assert verdict.decided_at > old
