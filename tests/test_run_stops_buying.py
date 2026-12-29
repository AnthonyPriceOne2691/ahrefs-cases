"""Отклонённый или остановленный прогон не начинает новых покупок."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ahrefs_cases import config
from ahrefs_cases.collect import execute, runner
from ahrefs_cases.collect.budget import reserved_units, run_spend
from ahrefs_cases.collect.endpoints import EndpointSpec
from ahrefs_cases.collect.fixtures.provider import AhrefsFixture
from ahrefs_cases.collect.fixtures.scenarios import ScenarioName
from ahrefs_cases.collect.fixtures.table import ScenarioTable
from ahrefs_cases.collect.provider import HistoryRequest, HistoryResult
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.run_journal import STAGE1, STAGE2, open_run, system_user
from ahrefs_cases.collect.run_reaper import reap_stale_runs
from ahrefs_cases.collect.scheme import PointWindows
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import RunStatus
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run
from ahrefs_cases.workers import jobs

_COLUMNS = (
    "domain,period_start,period_end,niche,geo,service_type,"
    "work_volume,client,owner,publishable,target_mode,notes"
)
_DOMAINS = [f"stopbuy{i}.example.com" for i in range(4)]
_NOW = date(2026, 9, 15)


class CountingProvider(AhrefsFixture):
    """Счётчик на границе запроса к синтетическому поставщику."""

    def __init__(self) -> None:
        assignments = dict.fromkeys(_DOMAINS, ScenarioName.STEADY_GROWTH)
        super().__init__(table=ScenarioTable(assignments=assignments, seed=42))
        self.calls: list[str] = []

    async def fetch_history(self, spec: EndpointSpec, request: HistoryRequest) -> HistoryResult:
        self.calls.append(request.target)
        return await super().fetch_history(spec, request)


@pytest.fixture
async def projects(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[Project]:
    monkeypatch.setattr(config.ahrefs, "collect_scheme", "history")
    rows = "\n".join(
        f"{domain},2025-01-01,2026-06-30,fintech,US,seo,10,Acme,test,yes,subdomains,"
        for domain in _DOMAINS
    )
    await accept(db_session, parse_csv_text(f"{_COLUMNS}\n{rows}\n", origin="test"))
    await db_session.flush()
    result = list(await db_session.scalars(select(Project).order_by(Project.id)))
    assert len(result) == len(_DOMAINS)
    return result


@pytest.fixture
async def sessions(db_session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """Откат рабочей сессии сохраняет внешнюю транзакцию фикстуры."""
    return async_sessionmaker(
        bind=await db_session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


@pytest.mark.parametrize("crash", [False, True], ids=["quota", "exception"])
async def test_failed_second_step_never_starts_case_purchases(
    sessions: async_sessionmaker[AsyncSession],
    projects: list[Project],
    monkeypatch: pytest.MonkeyPatch,
    crash: bool,
) -> None:
    provider = CountingProvider()
    ids = [project.id for project in projects]
    async with sessions() as session:
        author = await system_user(session)
        run = await open_run(session, author.id, len(ids), stage=STAGE2)
        run_id = run.id
        await session.commit()

    groups = Mock()
    groups.as_lines.return_value = []
    classify = AsyncMock(return_value=groups)
    case = AsyncMock(wraps=jobs.collect_case_data)
    monkeypatch.setattr(jobs, "get_sessionmaker", lambda: sessions)
    monkeypatch.setattr(jobs, "work_lock", nullcontext)
    monkeypatch.setattr(jobs, "point_windows", AsyncMock(return_value=PointWindows()))
    monkeypatch.setattr(jobs, "stage2_candidates", AsyncMock(return_value=ids))
    monkeypatch.setattr(jobs, "_classify", classify)
    monkeypatch.setattr(jobs, "_with_case", AsyncMock(return_value=ids))
    monkeypatch.setattr(jobs, "collect_case_data", case)
    monkeypatch.setattr(jobs, "build_provider", lambda: provider)
    monkeypatch.setattr(runner, "build_provider", lambda: provider)
    # Ошибочно запущенной ступени кейса хватит квоты для покупки.
    quotas = iter([FixtureQuota(left=0), FixtureQuota(left=200_000)])
    monkeypatch.setattr(runner, "build_quota", lambda: next(quotas))
    if crash:
        reason = "сбой планирования второго шага"
        monkeypatch.setitem(runner._PLAN_BUILDERS, 2, AsyncMock(side_effect=RuntimeError(reason)))
        with pytest.raises(RuntimeError, match=reason):
            await jobs._run_guarded(run_id, jobs._stage2(run_id, only=ids))
    else:
        reason = "не хватает units"
        await jobs._run_guarded(run_id, jobs._stage2(run_id, only=ids))

    assert provider.calls == []
    case.assert_not_awaited()
    classify.assert_not_awaited()
    async with sessions() as session:
        failed = (await session.scalars(select(Run))).one()
        assert failed.id == run_id
        assert failed.status is RunStatus.FAILED
        assert reason in failed.error
        assert failed.started_at is None
        assert failed.finished_at is not None
        assert failed.units_actual == 0
        assert await run_spend(session, run_id) == 0
        assert await reserved_units(session) == 0


async def _close(
    sessions: async_sessionmaker[AsyncSession], run_id: int, status: RunStatus
) -> tuple[str, datetime]:
    """Другая сессия закрывает прогон, оставляя прежний объект у исполнителя."""
    async with sessions() as other:
        run = await other.get(Run, run_id)
        assert run is not None
        moment = datetime.now(UTC)
        if status is RunStatus.FAILED:
            assert run.started_at is not None
            moment = run.started_at + timedelta(seconds=config.ahrefs.run_stale_sec + 1)
            assert await reap_stale_runs(other, now=moment) == [run_id]
        else:
            await other.execute(
                update(Run)
                .where(Run.id == run_id)
                .values(status=status, error="остановлено оператором", finished_at=moment)
            )
        await other.commit()
        await other.refresh(run)
        assert run.status is status
        assert run.error
        return run.error, moment


async def test_cancelled_queue_entry_is_not_restarted(
    sessions: async_sessionmaker[AsyncSession], projects: list[Project]
) -> None:
    provider = CountingProvider()
    async with sessions() as session:
        user = await system_user(session)
        run = await open_run(session, user.id, len(projects), stage=STAGE1)
        await session.commit()
        reason, moment = await _close(sessions, run.id, RunStatus.CANCELLED)
        assert run.status is RunStatus.QUEUED
        report = await runner.collect_projects(
            session, projects, provider, run=run, now=_NOW, quota=FixtureQuota()
        )
        assert provider.calls == []
        assert report.status == RunStatus.CANCELLED.value
        assert report.error == reason
        assert report.requests_made == report.units_spent == 0
        await session.refresh(run)
        assert run.status is RunStatus.CANCELLED
        assert run.started_at is None
        assert run.finished_at == moment
        assert run.error == reason
        assert await reserved_units(session) == 0


@pytest.mark.parametrize("status", [RunStatus.CANCELLED, RunStatus.FAILED])
@pytest.mark.parametrize("paid", [0, 1])
async def test_external_stop_blocks_the_next_batch(
    sessions: async_sessionmaker[AsyncSession],
    projects: list[Project],
    monkeypatch: pytest.MonkeyPatch,
    status: RunStatus,
    paid: int,
) -> None:
    monkeypatch.setattr(config.ahrefs, "checkpoint_every", 1)
    monkeypatch.setattr(config.ahrefs, "max_parallel", 3)
    provider = CountingProvider()
    closed: list[tuple[str, datetime]] = []
    async with sessions() as session:
        user = await system_user(session)
        run = await open_run(session, user.id, len(projects), stage=STAGE1)
        run_id = run.id
        await session.commit()
        commit = session.commit

        async def stop_at_checkpoint() -> None:
            await commit()
            if not closed and run.status is RunStatus.RUNNING and len(provider.calls) >= paid:
                closed.append(await _close(sessions, run_id, status))
                assert run.status is RunStatus.RUNNING

        monkeypatch.setattr(session, "commit", stop_at_checkpoint)
        report = await runner.collect_projects(
            session, projects, provider, run=run, now=_NOW, quota=FixtureQuota()
        )

    assert len(closed) == 1
    reason, moment = closed[0]
    assert len(provider.calls) == paid
    assert report.requests_made == paid
    assert report.status == status.value
    assert report.error == reason
    async with sessions() as session:
        saved = await session.get(Run, run_id)
        assert saved is not None
        assert saved.status is status
        assert saved.finished_at == moment
        assert saved.error == reason
        assert await reserved_units(session) == 0
        spent = await run_spend(session, run_id)
        assert saved.units_actual == report.units_spent == spent
        stored = set(await session.scalars(select(MetricPoint.project_id).distinct()))
        assert len(stored) == paid
        if paid:
            assert spent > 0
            assert report.points_written > 0
            retry = await runner.collect_projects(
                session, projects, provider, now=_NOW, quota=FixtureQuota()
            )
            assert retry.status == RunStatus.DONE.value
            assert retry.requests_made == len(projects) - paid
            assert sorted(provider.calls) == sorted(_DOMAINS)
        else:
            assert spent == 0
            assert report.points_written == 0


@pytest.mark.parametrize("status", [RunStatus.CANCELLED, RunStatus.FAILED])
async def test_stop_during_first_request_blocks_waiting_tasks(
    sessions: async_sessionmaker[AsyncSession],
    projects: list[Project],
    monkeypatch: pytest.MonkeyPatch,
    status: RunStatus,
) -> None:
    """Остановка до возврата первого ответа при длинной порции заданий."""
    monkeypatch.setattr(config.ahrefs, "checkpoint_every", 4)
    monkeypatch.setattr(config.ahrefs, "max_parallel", 1)
    provider = CountingProvider()
    original = provider.fetch_history
    closed: list[tuple[str, datetime]] = []
    async with sessions() as session:
        user = await system_user(session)
        run = await open_run(session, user.id, len(projects), stage=STAGE1)
        run_id = run.id
        await session.commit()

        async def stop_during_fetch(spec: EndpointSpec, request: HistoryRequest) -> HistoryResult:
            result = await original(spec, request)
            if not closed:
                closed.append(await _close(sessions, run_id, status))
            return result

        monkeypatch.setattr(provider, "fetch_history", stop_during_fetch)
        report = await runner.collect_projects(
            session, projects, provider, run=run, now=_NOW, quota=FixtureQuota()
        )

    assert len(closed) == 1
    reason, moment = closed[0]
    assert len(provider.calls) == 1
    assert report.requests_made == 1
    assert report.status == status.value
    assert report.error == reason
    assert report.points_written > 0
    async with sessions() as session:
        saved = await session.get(Run, run_id)
        assert saved is not None
        assert saved.status is status
        assert saved.error == reason
        assert saved.finished_at == moment
        assert saved.units_actual == await run_spend(session, run_id)
        assert saved.units_actual == report.units_spent > 0
        assert await reserved_units(session) == 0
        stored = select(Project.domain).join(MetricPoint).distinct()
        assert list(await session.scalars(stored)) == provider.calls


async def test_storage_failure_stops_new_purchases(
    sessions: async_sessionmaker[AsyncSession],
    projects: list[Project],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """После ошибки записи следующая порция не должна уйти поставщику."""
    monkeypatch.setattr(config.ahrefs, "checkpoint_every", 1)
    monkeypatch.setattr(config.ahrefs, "max_parallel", 3)
    provider = CountingProvider()
    reason = "сбой записи результата"
    store = AsyncMock(side_effect=RuntimeError(reason))
    monkeypatch.setattr(execute, "store_outcome", store)
    async with sessions() as session:
        with pytest.raises(RuntimeError, match=reason):
            await runner.collect_projects(
                session, projects, provider, now=_NOW, quota=FixtureQuota()
            )
    store.assert_awaited_once()
    assert len(provider.calls) == 1
    async with sessions() as session:
        failed = (await session.scalars(select(Run))).one()
        assert failed.status is RunStatus.FAILED
        assert reason in failed.error
        assert failed.finished_at is not None
        assert await reserved_units(session) == 0
