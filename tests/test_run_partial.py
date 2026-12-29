"""Частичный сбор проекта при остановке между запросами."""

from __future__ import annotations

from datetime import date
from itertools import permutations
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases import config
from ahrefs_cases.collect import run_journal
from ahrefs_cases.collect.execute import execute_tasks
from ahrefs_cases.collect.fixtures.provider import AhrefsFixture
from ahrefs_cases.collect.fixtures.scenarios import ScenarioName
from ahrefs_cases.collect.fixtures.table import ScenarioTable
from ahrefs_cases.collect.plan import build_stage1_plan
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.run_journal import (
    STAGE1,
    add_item,
    fates,
    finish_run,
    open_run,
    start_run,
    system_user,
)
from ahrefs_cases.collect.runner import collect_projects
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import RunItemOutcome, RunStatus
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run, RunItem

_DOMAIN = "partial.example.com"
_NOW = date(2026, 9, 15)
_COLUMNS = (
    "domain,period_start,period_end,niche,geo,service_type,"
    "work_volume,client,owner,publishable,target_mode,notes"
)
_STOP = "Достигнут лимит времени. Повторный запуск догрузит остаток."
_FAILURE = "Провайдер не ответил после повторных попыток."
_SUCCESS = (RunItemOutcome.OK, "Ответ получен", 50)
_CACHED = (RunItemOutcome.OK, "Окно уже куплено", 0)
_ABORTED = (RunItemOutcome.SKIPPED_ABORTED, _STOP, 0)
_FAILED = (RunItemOutcome.FAILED, _FAILURE, 0)
Entry = tuple[RunItemOutcome, str, int]


def test_journal_is_imported_from_the_tested_tree() -> None:
    """Проверяется исходник того дерева, которому принадлежит регрессия."""
    root = Path(__file__).resolve().parents[1]
    expected = root / "src/ahrefs_cases/collect/run_journal.py"
    actual = Path(run_journal.__file__).resolve()
    assert expected.is_file(), f"Нет исходника свёртки в проверяемом дереве: {expected}"
    assert actual.samefile(expected), f"Загружен {actual}, ожидался {expected}"


async def _load_project(session: AsyncSession, domain: str) -> Project:
    row = f"{domain},2025-01-01,2026-06-30,fintech,US,seo,10,Acme,test,yes,subdomains,"
    await accept(session, parse_csv_text(f"{_COLUMNS}\n{row}\n", origin="test"))
    return (await session.scalars(select(Project).where(Project.domain == domain))).one()


@pytest.fixture
async def project(db_session: AsyncSession) -> Project:
    return await _load_project(db_session, _DOMAIN)


async def _start(session: AsyncSession, total: int = 1) -> Run:
    author = await system_user(session)
    run = await open_run(session, author.id, projects_total=total, stage=STAGE1)
    await start_run(session, run)
    return run


async def _items(session: AsyncSession, run: Run) -> list[RunItem]:
    stmt = select(RunItem).where(RunItem.run_id == run.id).order_by(RunItem.id)
    return list((await session.scalars(stmt)).all())


async def _points(session: AsyncSession, project: Project) -> int:
    stmt = select(func.count()).select_from(MetricPoint).where(MetricPoint.project_id == project.id)
    return int((await session.execute(stmt)).scalar_one())


async def _check_partial(session: AsyncSession, run: Run, reason: str, spent: int) -> None:
    await session.refresh(run)
    assert run.status is RunStatus.PARTIAL, f"получен {run.status.value}, ожидался partial"
    assert (run.projects_total, run.projects_ok, run.projects_failed) == (1, 0, 0)
    assert run.units_actual == spent
    (fate,) = await fates(session, run.id, limit=10)
    assert fate.domain == _DOMAIN
    assert fate.outcome is RunItemOutcome.SKIPPED_ABORTED
    assert fate.reason == reason
    assert fate.units_actual == spent


@pytest.mark.parametrize("cached", [False, True], ids=["fetched", "cached"])
async def test_second_window_stopped_after_first_was_saved(
    db_session: AsyncSession,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    cached: bool,
) -> None:
    """Получить первое окно один раз и остановить второе до вызова провайдера."""
    monkeypatch.setattr(config.ahrefs, "collect_scheme", "auto")
    monkeypatch.setattr(config.ahrefs, "max_parallel", 1)
    table = ScenarioTable(assignments={_DOMAIN: ScenarioName.STEADY_GROWTH}, seed=42)
    provider = AhrefsFixture(table=table)
    fetch = AsyncMock(wraps=provider.fetch_history)
    monkeypatch.setattr(provider, "fetch_history", fetch)
    plan = await build_stage1_plan(db_session, [project], source=provider.source, now=_NOW)
    assert not plan.cached
    first, second = plan.tasks
    assert first.project_id == second.project_id == project.id
    assert first.request.date_from != second.request.date_from
    run = await _start(db_session)
    written = await execute_tasks(db_session, provider, run, [first])
    assert written > 0
    assert await _points(db_session, project) == written
    fetch.assert_awaited_once_with(first.spec, first.request)
    (saved,) = await _items(db_session, run)
    assert saved.outcome is RunItemOutcome.OK
    assert saved.units_actual > 0
    spent = saved.units_actual

    monkeypatch.setattr(config.ahrefs, "run_timeout_sec", 0)
    if cached:
        await finish_run(db_session, run)
        await db_session.commit()
        assert run.status is RunStatus.DONE
        remaining = await build_stage1_plan(db_session, [project], source=provider.source, now=_NOW)
        assert remaining.tasks == [second]
        (hit,) = remaining.cached
        assert hit.project_id == project.id
        assert hit.spec == first.spec
        assert "уже куплено" in hit.reason
        report = await collect_projects(
            db_session,
            [project],
            provider,
            now=_NOW,
            quota=FixtureQuota(),
        )
        assert report.run_id != run.id
        assert report.tasks_total == 2
        assert report.requests_saved == 1
        assert report.projects_aborted == 1
        assert report.points_written == 0
        assert report.units_spent == 0
        assert report.status == RunStatus.PARTIAL.value, f"статус {report.status}, нужен partial"
        assert (report.projects_ok, report.projects_failed) == (0, 0)
        repeated = await db_session.get(Run, report.run_id)
        assert repeated is not None
        run = repeated
        spent = 0
    else:
        assert await execute_tasks(db_session, provider, run, [second]) == 0
        await finish_run(db_session, run)

    success, stopped = await _items(db_session, run)
    assert success.project_id == stopped.project_id == project.id
    assert success.outcome is RunItemOutcome.OK
    assert success.units_actual == spent
    if cached:
        assert success.reason == hit.reason
    assert stopped.outcome is RunItemOutcome.SKIPPED_ABORTED
    assert stopped.units_actual == 0
    assert "превысил лимит" in stopped.reason
    assert "повторный запуск догрузит остаток" in stopped.reason
    await _check_partial(db_session, run, stopped.reason, spent)
    fetch.assert_awaited_once_with(first.spec, first.request)
    assert await _points(db_session, project) == written


async def _record(session: AsyncSession, run: Run, project: Project, entry: Entry) -> None:
    outcome, reason, units = entry
    await add_item(
        session,
        run,
        project_id=project.id,
        raw_domain=project.domain,
        outcome=outcome,
        reason=reason,
        units_actual=units,
    )
    await session.flush()


async def _journal(session: AsyncSession, project: Project, entries: tuple[Entry, ...]) -> Run:
    run = await _start(session)
    for entry in entries:
        await _record(session, run, project, entry)
    await finish_run(session, run)
    await session.refresh(run)
    return run


@pytest.mark.parametrize("success", [_SUCCESS, _CACHED], ids=["fetched", "cached"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_aborted_request_dominates_success(
    db_session: AsyncSession, project: Project, success: Entry, reverse: bool
) -> None:
    entries = (_ABORTED, success) if reverse else (success, _ABORTED)
    run = await _journal(db_session, project, entries)
    await _check_partial(db_session, run, _STOP, success[2])


@pytest.mark.parametrize("success", [_SUCCESS, _CACHED], ids=["fetched", "cached"])
@pytest.mark.parametrize("order", list(permutations(range(3))))
async def test_failure_dominates_every_completion_order(
    db_session: AsyncSession, project: Project, success: Entry, order: tuple[int, ...]
) -> None:
    """Сбой определяет причину и исход при каждом порядке завершения."""
    source = (success, _ABORTED, _FAILED)
    entries = tuple(source[index] for index in order)
    run = await _journal(db_session, project, entries)
    assert run.status is RunStatus.PARTIAL
    assert (run.projects_ok, run.projects_failed) == (0, 1)
    (fate,) = await fates(db_session, run.id, limit=10)
    assert fate.outcome is RunItemOutcome.FAILED
    assert fate.reason == _FAILURE
    assert fate.units_actual == run.units_actual == success[2]


@pytest.mark.parametrize("success", [_SUCCESS, _CACHED], ids=["fetched", "cached"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "skip",
    [RunItemOutcome.SKIPPED_NO_DATA, RunItemOutcome.SKIPPED_NOT_STARTED],
)
async def test_regular_skip_preserves_success(
    db_session: AsyncSession, project: Project, success: Entry, reverse: bool, skip: RunItemOutcome
) -> None:
    skipped = (skip, "Штатный пропуск", 0)
    entries = (skipped, success) if reverse else (success, skipped)
    run = await _journal(db_session, project, entries)
    assert run.status is RunStatus.DONE
    assert (run.projects_ok, run.projects_failed) == (1, 0)
    (fate,) = await fates(db_session, run.id, limit=10)
    assert fate.outcome is RunItemOutcome.OK
    assert fate.reason == success[1]
    assert fate.units_actual == run.units_actual == success[2]


async def test_partial_project_keeps_all_completed_spend(
    db_session: AsyncSession, project: Project
) -> None:
    """Два выполненных запроса и один остановленный дают одну судьбу."""
    another = (RunItemOutcome.OK, "Второй ответ получен", 105)
    run = await _journal(db_session, project, (_SUCCESS, _CACHED, another, _ABORTED))
    await _check_partial(db_session, run, _STOP, 155)


async def test_partial_project_keeps_its_own_reason_and_spend(
    db_session: AsyncSession, project: Project
) -> None:
    """Остановка одного проекта сохраняет результат соседнего проекта."""
    other = await _load_project(db_session, "complete.example.com")
    run = await _start(db_session, total=2)
    await _record(db_session, run, project, _SUCCESS)
    await _record(db_session, run, other, (RunItemOutcome.OK, "История получена", 105))
    await _record(db_session, run, project, _ABORTED)
    await finish_run(db_session, run)
    await db_session.refresh(run)
    assert run.status is RunStatus.PARTIAL
    assert (run.projects_total, run.projects_ok, run.projects_failed) == (2, 1, 0)
    assert run.units_actual == 155
    rows = await fates(db_session, run.id, limit=10)
    assert len(rows) == 2
    by_domain = {row.domain: row for row in rows}
    interrupted = by_domain[project.domain]
    completed = by_domain[other.domain]
    assert interrupted.outcome is RunItemOutcome.SKIPPED_ABORTED
    assert interrupted.reason == _STOP
    assert interrupted.units_actual == 50
    assert completed.outcome is RunItemOutcome.OK
    assert completed.reason == "История получена"
    assert completed.units_actual == 105
    assert sum(row.units_actual for row in rows) == run.units_actual
