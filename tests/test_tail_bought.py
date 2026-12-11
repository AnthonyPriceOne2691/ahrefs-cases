"""Память «после конца работ куплено по» (Z75): кто её пишет, кто читает, чего она не трогает.

Края к примерам M216 и M217 — сами примеры идут настоящим прогоном в `tests/test_point_b_tail.py`.
«Сегодня» задано явно — 09.12.2026, день примеров (урок L107).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.classify import coverage as coverage_module
from ahrefs_cases.classify.thresholds import Windows
from ahrefs_cases.collect import bought, cache
from ahrefs_cases.collect.endpoints import METRICS_HISTORY, EndpointSpec
from ahrefs_cases.collect.fetch import TaskOutcome, fetch_one
from ahrefs_cases.collect.plan import CollectTask
from ahrefs_cases.collect.provider import HistoryRequest, HistoryResult
from ahrefs_cases.collect.run_journal import store_outcome, system_user
from ahrefs_cases.storage._enums import Metric, MetricSource, RunItemOutcome, RunStatus, TargetMode
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run, RunItem

TODAY = date(2026, 12, 9)
FEB, MAY, AUG = date(2026, 2, 1), date(2026, 5, 31), date(2026, 8, 31)
"""M203: работы — февраль–май 2026; со сдвигом на 3 мес. хвост — июнь–август."""
MAR, APR, MAY_1 = date(2026, 3, 1), date(2026, 4, 1), date(2026, 5, 1)
JUN, JUL, AUG_1 = date(2026, 6, 1), date(2026, 7, 1), date(2026, 8, 1)
MID_MAY, JUL_31, SEP_30 = date(2026, 5, 15), date(2026, 7, 31), date(2026, 9, 30)
PERIOD = (FEB, MAR, APR, MAY_1)
"""Строки периода; после конца работ строк нет — сайт пропал после кампании (M216)."""
_DOMAIN, _TRAFFIC, _FIXTURE = "tail.example", (Metric.ORG_TRAFFIC,), MetricSource.FIXTURE
_OK, _SKIP, _FAIL = RunItemOutcome.OK, RunItemOutcome.SKIPPED_NO_DATA, RunItemOutcome.FAILED
_Fate = tuple[RunItemOutcome, str]
A_EMPTY, A_FULL = (_SKIP, "Ahrefs не отдал историю по домену"), (_OK, "")
B_TAIL = (_OK, cache.TAIL_EMPTY)
"""Исходы окон двух точек: А пусто, А со строками, Б — пустой хвост после конца работ."""


def _task(date_from: date, date_to: date | None, *, period_end: date | None = MAY) -> CollectTask:
    """Задача шага 1 по окну — так её ставит план: с концом работ проекта в запросе."""
    request = HistoryRequest(_DOMAIN, TargetMode.SUBDOMAINS, "US", date_from, date_to, period_end)
    return CollectTask(project_id=1, domain=_DOMAIN, spec=METRICS_HISTORY, request=request)


class _Empty:
    """Ahrefs, у которого в запрошенном окне пусто: ответ без строк, но оплаченный."""

    source = MetricSource.FIXTURE

    async def fetch_history(self, spec: EndpointSpec, request: HistoryRequest) -> HistoryResult:
        return HistoryResult(spec.name, request.target, (), 50, 50, self.source)


async def _project(
    session: AsyncSession, domain: str = _DOMAIN, *, rows: tuple[date, ...] = ()
) -> Project:
    """Проект с периодом M203 и его трафик за месяцы `rows`."""
    project = Project(
        domain=domain,
        niche="фин",
        geo="US",
        service_type="seo",
        period_start=FEB,
        period_end=MAY,
        client="Заказчик",
        owner="владелец",
    )
    session.add(project)
    await session.flush()
    for month in rows:
        traffic = {"metric": Metric.ORG_TRAFFIC, "value": 1.0, "source": _FIXTURE}
        session.add(MetricPoint(project_id=project.id, point_date=month, **traffic))
    await session.flush()
    return project


async def _run(
    session: AsyncSession, provider: str, tails: dict[int, dict[Metric, date]] | None = None
) -> Run:
    """Прогон с провайдером в снимке, как его пишет `open_run`, и памятью `tails`."""
    user = await system_user(session)
    run = Run(
        started_by=user.id,
        status=RunStatus.DONE,
        finished_at=datetime(2026, 12, 1, tzinfo=UTC),
        params_snapshot={"provider": provider},
    )
    for project_id, days in (tails or {}).items():
        for metric, day in days.items():
            bought.remember(run, project_id, (metric,), day)
    session.add(run)
    await session.flush()
    return run


@pytest.mark.parametrize(
    ("window", "period_end", "reached", "fate"),
    [
        ((JUN, AUG), MAY, AUG, B_TAIL),
        ((JUN, JUL_31), MID_MAY, JUL_31, B_TAIL),
        ((MAY_1, MAY), MID_MAY, None, A_EMPTY),
        ((FEB, AUG), MAY, AUG, A_EMPTY),
        ((JUN, AUG), None, None, A_EMPTY),
    ],
    ids=["хвост", "конец-в-середине-месяца", "месяц-конца-работ", "с-периодом", "без-периода"],
)
async def test_tail_starts_the_month_after_the_works(
    window: tuple[date, date], period_end: date | None, reached: date | None, fate: _Fate
) -> None:
    """Хвост — с 1-го числа месяца после конца работ; пустой хвост — `ok` с причиной (L13, L130)."""
    task = _task(*window, period_end=period_end)
    got = await fetch_one(_Empty(), task)

    assert bought.tail_reached(task.request) == reached
    assert (got.outcome, got.reason) == fate


def test_memory_keeps_the_latest_day_in_a_new_snapshot() -> None:
    """Остаётся позднее из записанного и нового; снимок — новый: правку JSONB на месте не видно."""
    run = Run(params_snapshot={"provider": "fixture"})
    bought.remember(run, 7, _TRAFFIC, AUG)
    first = run.params_snapshot
    bought.remember(run, 7, (Metric.ORG_TRAFFIC, Metric.ORG_COST), JUL_31)

    assert first == {"provider": "fixture", bought.TAIL_KEY: {"7": {"org_traffic": "2026-08-31"}}}
    known = run.params_snapshot[bought.TAIL_KEY]
    assert known == {"7": {"org_traffic": "2026-08-31", "org_cost": "2026-07-31"}}


@pytest.mark.parametrize(
    ("date_to", "outcome", "remembered"),
    [(AUG, _OK, AUG), (AUG, _SKIP, AUG), (AUG, _FAIL, None), (MAY, _OK, None)],
    ids=["ok", "skipped_no_data", "failed", "до-хвоста-не-дошёл"],
)
async def test_only_a_paid_request_remembers_the_tail(
    db_session: AsyncSession, date_to: date, outcome: RunItemOutcome, remembered: date | None
) -> None:
    """L87: память пишут оплаченные запросы (`ok`, `skipped_no_data`), дошедшие до хвоста."""
    project = await _project(db_session)
    run = await _run(db_session, "fixture")
    task = replace(_task(FEB, date_to), project_id=project.id)
    result = None if outcome is _FAIL else await _Empty().fetch_history(task.spec, task.request)

    await store_outcome(db_session, run, TaskOutcome(task=task, outcome=outcome, result=result))
    await db_session.flush()

    got = await bought.bought_until(db_session, project.id, _TRAFFIC, source=_FIXTURE)
    assert got == remembered


async def test_memory_is_read_per_source_project_and_metric(db_session: AsyncSession) -> None:
    """По метрике — позднее, по набору — раннее; источник (L107) и проект (L152) — свои."""
    project = await _project(db_session)
    other = await _project(db_session, "other.example")
    keywords = {Metric.KW_TOP3: AUG, Metric.KW_TOP4_10: JUL_31}
    await _run(db_session, "fixture", {project.id: {Metric.ORG_TRAFFIC: AUG, **keywords}})
    await _run(db_session, "fixture", {project.id: {Metric.ORG_TRAFFIC: JUL_31}})
    await _run(db_session, "fixture", {other.id: {Metric.ORG_TRAFFIC: SEP_30}})
    await _run(db_session, "live", {project.id: {Metric.ORG_TRAFFIC: SEP_30}})

    async def until(*metrics: Metric, source: MetricSource = _FIXTURE) -> date | None:
        return await bought.bought_until(db_session, project.id, metrics, source=source)

    assert await until(Metric.ORG_TRAFFIC) == AUG
    assert await until(Metric.ORG_TRAFFIC, source=MetricSource.LIVE) == SEP_30
    assert await until(Metric.KW_TOP3, Metric.KW_TOP4_10) == JUL_31
    assert await until(Metric.KW_TOP3, Metric.KW_TOP11_20) is None, "метрика без памяти"
    kept = await bought.tail_of(db_session, project, _TRAFFIC, source=_FIXTURE, refresh=False)
    fresh = await bought.tail_of(db_session, project, _TRAFFIC, source=_FIXTURE, refresh=True)
    assert (kept, fresh) == ({JUN, JUL, AUG_1}, frozenset())


@pytest.mark.parametrize(
    ("rows", "window", "memory", "covered", "missing"),
    [
        (PERIOD, (JUL, AUG), AUG, True, None),
        (PERIOD, (JUL, AUG), None, False, (JUN, AUG_1)),
        (PERIOD, (MAY_1, AUG), AUG, True, None),
        ((APR, JUL), (FEB, date(2026, 3, 31)), AUG, False, (FEB, MAY_1)),
        ((APR, JUL), (MAY_1, AUG), AUG, False, (FEB, MAY_1)),
        ((), (JUL, AUG), AUG, False, (FEB, MAY_1)),
    ],
    ids=["окно-Б", "без-памяти", "строки-и-хвост", "окно-А", "май-без-строки", "пустой-ряд"],
)
async def test_memory_covers_the_tail_but_not_the_period(
    db_session: AsyncSession,
    rows: tuple[date, ...],
    window: tuple[date, date],
    memory: date | None,
    covered: bool,
    missing: tuple[date, date] | None,
) -> None:
    """Строки и купленный хвост вместе покрывают окно; окно А, месяц периода и пустой ряд — нет.

    Строка июля (хвост) недостающий май не заменяет; пустой ряд — память о пустом домене (Z33).
    """
    project = await _project(db_session, rows=rows)
    tail = bought.tail_months(MAY, memory)
    query = (db_session, project.id, _TRAFFIC, _FIXTURE)
    got = await cache.window_is_covered(
        *query, window_from=window[0], window_to=window[1], now=TODAY, tail=tail
    )
    span = await cache.missing_span(*query, window_from=FEB, window_to=AUG, tail=tail)

    assert (got, span) == (covered, missing)


@pytest.mark.parametrize(
    ("last_point", "memory", "now", "expected"),
    [
        (MAY_1, AUG, TODAY, None),
        (MAY_1, JUL_31, TODAY, AUG_1),
        (MAY_1, AUG, date(2026, 9, 9), None),
        (MAY_1, None, TODAY, JUN),
        (None, AUG, TODAY, FEB),
    ],
    ids=["куплено", "месяц-после-памяти", "последний-закрытый", "без-памяти", "пустая-база"],
)
def test_history_starts_after_rows_and_bought_tail(
    last_point: date | None, memory: date | None, now: date, expected: date | None
) -> None:
    """История — после последней строки и купленного хвоста; пустую базу хвост не заменяет (Z33)."""
    known = cache.Coverage(last_point=last_point, fetched_at=datetime(2026, 12, 1, tzinfo=UTC))
    tail = bought.tail_months(MAY, memory)
    got = cache.next_date_from(
        known, window_from=FEB, window_to=AUG, now=now, fresh=False, tail=tail
    )
    assert got == expected


@pytest.mark.parametrize(
    ("memory", "unbought"),
    [(None, (JUL, AUG_1)), (JUL_31, (AUG_1,)), (AUG, ()), (date(2026, 3, 31), (JUL, AUG_1))],
    ids=["не-покупали", "половина-окна", "куплено", "память-раньше-конца-работ"],
)
def test_gap_moves_the_bought_boundary_by_memory(
    memory: date | None, unbought: tuple[date, ...]
) -> None:
    """Граница «куплено» — позднее из конца работ и памяти; до неё пустой месяц — «нет у Ahrefs»."""
    gap = coverage_module.gap(
        PERIOD,
        period_start=FEB,
        period_end=MAY,
        measured_end=AUG,
        windows=Windows(point_a_months=2, point_b_months=2, point_b_after_end_months=3),
        bought_until=memory,
    )
    assert (gap.point_a, gap.point_b) == ((), unbought)


@pytest.mark.parametrize(
    ("journal", "remembered"),
    [(((A_EMPTY, B_TAIL), (A_EMPTY, B_TAIL)), True), (((A_FULL, B_TAIL), (B_TAIL,)), False)],
    ids=["две-точки-без-истории", "история-и-пустые-хвосты"],
)
async def test_empty_tail_is_not_a_check_of_the_domain(
    db_session: AsyncSession, journal: tuple[tuple[_Fate, ...], ...], remembered: bool
) -> None:
    """Z33: пустой хвост в подсчёте подтверждений пропускается, как исход из памяти.

    Окно А домена без истории — «нет данных», окно Б после конца работ — пустой хвост: рви он
    цепочку — домен покупался бы каждым прогоном. Контроль: домен с историей хвосты не глушат.
    """
    project = await _project(db_session)
    for fates in journal:
        run = await _run(db_session, "fixture")
        for outcome, reason in fates:
            db_session.add(
                RunItem(run_id=run.id, project_id=project.id, outcome=outcome, reason=reason)
            )
    await db_session.flush()

    assert (await cache.empty_since(db_session, project) is not None) is remembered
