"""Края периода при сборе: конец в будущем, работы не начались, окно до последнего числа.

Примеры приёмки поставки `run-1011-fixes` (разбор прогона 10.11) — M147–M150
из `delivery/active/spec.md`. Арифметика окон — чистые функции, и половина файла
обходится без базы. Планировщик и прогон — на базе: дефекты прогона 10.11 жили
там, где схема, кэш и журнал прогона встречаются, и по отдельности их не видно.

«Сегодня» везде задано явно — 02.12.2026, день, когда примеры отправили на
подпись. Тест, считающий от настоящих часов, через месяц проверял бы другое
(урок L107).
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.settled import SETTLED

from ahrefs_cases.collect.endpoints import METRICS_HISTORY
from ahrefs_cases.collect.fixtures.provider import AhrefsFixture
from ahrefs_cases.collect.measurement import (
    measured_end,
    month_end,
    not_started,
    not_started_reason,
)
from ahrefs_cases.collect.plan import build_stage1_plan
from ahrefs_cases.collect.runner import collect_all
from ahrefs_cases.collect.scheme import CollectScheme, PointWindows, choose_scheme, history_span
from ahrefs_cases.config.ahrefs import CollectSchemeMode
from ahrefs_cases.storage._enums import MetricSource, RunItemOutcome
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import RunItem

TODAY = date(2026, 12, 2)
LAST_FULL = date(2026, 11, 30)
"""Последний полный месяц до `TODAY`: по него мерят период, который ещё идёт."""
_SOURCE = MetricSource.FIXTURE


def _months(first: date, count: int) -> list[date]:
    return [
        date(first.year + (first.month - 1 + i) // 12, (first.month - 1 + i) % 12 + 1, 1)
        for i in range(count)
    ]


# --- Конец измерения (M147, M148, M149) -------------------------------------


@pytest.mark.parametrize(
    ("period_end", "today", "expected"),
    [
        (date(2026, 12, 20), TODAY, LAST_FULL),  # M147: кампания ещё идёт
        (date(2026, 12, 1), TODAY, LAST_FULL),  # M148: декабрь не кончился
        (date(2026, 11, 30), date(2026, 12, 1), LAST_FULL),  # ноябрь кончился вчера
        (date(2026, 11, 15), TODAY, date(2026, 11, 15)),  # конец из файла в прошлом — как есть
        (date(2026, 6, 30), TODAY, date(2026, 6, 30)),
    ],
)
def test_measurement_ends_on_the_last_full_month(
    period_end: date, today: date, expected: date
) -> None:
    """M147, M148: будущее Ahrefs не принимает, текущий месяц отдаёт неполным."""
    assert measured_end(period_end, today, after_end_months=0, next_start=None) == expected


@pytest.mark.parametrize(
    ("period_start", "expected"),
    [
        (date(2026, 12, 15), True),  # M149: работы впереди
        (date(2026, 12, 1), True),  # первый месяц работ ещё идёт
        (date(2026, 11, 1), False),  # ноябрь полный — мерить можно
    ],
)
def test_nothing_to_measure_before_the_first_full_month(period_start: date, expected: bool) -> None:
    """M149: «работы не начались» решается до выбора схемы — окно перевернулось бы (L26)."""
    assert not_started(period_start, date(2027, 5, 31), TODAY) is expected


@pytest.mark.parametrize(
    ("period_start", "reason"),
    [
        (date(2026, 12, 15), "работы ещё не начались: начало периода 15.12.2026"),
        (
            date(2026, 12, 1),
            "полного месяца работ ещё нет: начало периода 01.12.2026, "
            "мерить можно после 31.12.2026",
        ),
    ],
)
def test_nothing_to_measure_says_which_case(period_start: date, reason: str) -> None:
    """M149: причина называет случай — работы впереди или первый месяц ещё идёт."""
    assert not_started_reason(period_start, TODAY) == reason


@pytest.mark.parametrize("mode", ["auto", "history"])
@pytest.mark.parametrize("period_end", [date(2026, 12, 20), date(2026, 12, 1)])
def test_no_window_reaches_the_unfinished_month(mode: CollectSchemeMode, period_end: date) -> None:
    """M147, M148: ни одного окна позже 30.11.2026 — ни в одной схеме, ни у переноса."""
    start, windows = date(2026, 6, 1), PointWindows(point_months=2)
    choice = choose_scheme(
        period_start=start,
        period_end=period_end,
        spec=METRICS_HISTORY,
        windows=windows,
        max_history_months=24,
        mode=mode,
        today=TODAY,
        next_start=None,
    )
    span = history_span(
        period_start=start,
        period_end=period_end,
        windows=windows,
        max_history_months=24,
        today=TODAY,
        next_start=None,
    )

    assert max(window.date_to for window in choice.windows) == LAST_FULL
    assert span.date_to == LAST_FULL


# --- Окно кончается последним числом (M150) ----------------------------------


def test_point_a_window_ends_on_the_last_day_of_a_month() -> None:
    """M150: окно точки А — до последнего числа, строк столько же, цена та же."""
    choice = choose_scheme(
        period_start=date(2025, 1, 1),
        period_end=date(2026, 12, 31),
        spec=METRICS_HISTORY,
        windows=PointWindows(point_months=2),
        max_history_months=24,
        mode="auto",
        today=SETTLED,
        next_start=None,
    )
    bought = max(2, METRICS_HISTORY.rows_under_minimum())

    assert choice.scheme is CollectScheme.TWO_POINTS
    window_a = choice.windows[0]
    assert window_a.date_to == month_end(_months(date(2025, 1, 1), bought)[-1])
    assert window_a.rows == bought, "конец месяца не добавляет строк"


@pytest.mark.parametrize(
    ("period_start", "period_end"),
    [
        (date(2025, 1, 1), date(2026, 12, 31)),
        (date(2025, 1, 15), date(2026, 6, 30)),
        (date(2024, 3, 1), date(2025, 12, 1)),  # конец периода 1-м числом — его право
        (date(2025, 5, 20), date(2025, 9, 10)),
        (date(2023, 1, 1), date(2026, 10, 31)),  # длиннее глубины истории
    ],
)
@pytest.mark.parametrize("mode", ["auto", "history"])
@pytest.mark.parametrize("point_months", [1, 2, 4])
def test_windows_end_on_a_month_end_unless_the_period_does(
    period_start: date, period_end: date, mode: CollectSchemeMode, point_months: int
) -> None:
    """M150: по таблице периодов окно кончается 1-м числом, только если им кончается период."""
    choice = choose_scheme(
        period_start=period_start,
        period_end=period_end,
        spec=METRICS_HISTORY,
        windows=PointWindows(point_months=point_months),
        max_history_months=24,
        mode=mode,
        today=SETTLED,
        next_start=None,
    )

    for window in choice.windows:
        assert window.date_to in (period_end, month_end(window.date_to)), window


# --- На базе: планировщик и прогон -------------------------------------------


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


async def test_plan_never_asks_past_the_last_full_month(db_session: AsyncSession) -> None:
    """M147, M148: ни одна задача прогона 02.12.2026 не спрашивает декабрь.

    Прогон 10.11 отдавал конец периода в `date_to` как есть, и Ahrefs отвечал
    `400 bad 'date_to'` — проект падал целиком.
    """
    ongoing = await _project(db_session, "ongoing.example", date(2026, 6, 1), date(2026, 12, 20))
    ending = await _project(db_session, "ends-today.example", date(2026, 6, 1), date(2026, 12, 1))

    plan = await build_stage1_plan(
        db_session, [ongoing, ending], source=_SOURCE, now=TODAY, windows=PointWindows()
    )

    assert plan.tasks, "проекты, которые уже можно мерить, собираются"
    assert max(task.request.date_to or TODAY for task in plan.tasks) == LAST_FULL


async def test_not_started_project_is_skipped_with_a_reason(db_session: AsyncSession) -> None:
    """M149: запросов нет, 0 units, причина словами — и прогон идёт дальше."""
    waiting = await _project(db_session, "later.example", date(2026, 12, 15), date(2027, 5, 31))
    ready = await _project(db_session, "ready.example", date(2025, 1, 1), date(2026, 6, 30))

    plan = await build_stage1_plan(
        db_session, [waiting, ready], source=_SOURCE, now=TODAY, windows=PointWindows()
    )

    assert [item.project_id for item in plan.not_started] == [waiting.id]
    assert plan.not_started[0].reason == "работы ещё не начались: начало периода 15.12.2026"
    assert all(task.project_id != waiting.id for task in plan.tasks)
    assert all(item.project_id != waiting.id for item in plan.cached), "это не экономия"

    report = await collect_all(db_session, AhrefsFixture(), now=TODAY)
    items = (
        (await db_session.execute(select(RunItem).where(RunItem.run_id == report.run_id)))
        .scalars()
        .all()
    )
    fates = {item.project_id: item for item in items}

    assert fates[waiting.id].outcome is RunItemOutcome.SKIPPED_NOT_STARTED
    assert fates[waiting.id].units_actual == 0
    assert fates[ready.id].outcome is RunItemOutcome.OK
    assert report.status == "done"
    assert report.projects_skipped == 1


async def test_twin_chunks_end_on_the_last_day_of_a_month(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M150: кусок кампании-близнеца кончается последним числом месяца, а не 1-м."""
    from ahrefs_cases import config

    monkeypatch.setattr(config.ahrefs, "collect_scheme", "history")
    inner = await _project(db_session, "twin-edge.example", date(2025, 1, 1), date(2025, 12, 1))
    outer = await _project(db_session, "twin-edge.example", date(2024, 7, 1), date(2026, 6, 1))

    plan = await build_stage1_plan(
        db_session, [inner, outer], source=_SOURCE, now=TODAY, windows=PointWindows()
    )

    ends = {project.id: project.period_end for project in (inner, outer)}
    asked = [(task.project_id, task.request.date_to) for task in plan.tasks]
    assert (outer.id, date(2024, 12, 31)) in asked, asked
    for project_id, date_to in asked:
        assert date_to is not None
        assert date_to in (ends[project_id], month_end(date_to)), asked
