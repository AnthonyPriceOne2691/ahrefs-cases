"""Две доставки одного задания дают один резерв и одну покупку."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import date, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.test_collect_resilience import CountingFixture

from ahrefs_cases import config
from ahrefs_cases.collect import runner
from ahrefs_cases.collect.budget import reserve, run_spend
from ahrefs_cases.collect.endpoints import EndpointSpec
from ahrefs_cases.collect.provider import HistoryRequest, HistoryResult
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.run_journal import CYCLE, STAGE1, STAGE2, open_run, start_run, system_user
from ahrefs_cases.collect.run_reaper import reap_stale_runs
from ahrefs_cases.collect.scheme import PointWindows
from ahrefs_cases.storage._enums import LedgerKind, RunStatus
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run, RunItem
from ahrefs_cases.storage.models.units_ledger import UnitsLedger
from ahrefs_cases.storage.session import get_engine
from ahrefs_cases.workers import jobs

_NOW = date(2026, 7, 1)


@pytest.fixture
async def pair(
    migrated_db: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[AsyncSession, AsyncSession, int, int]]:
    """Два физических подключения видят коммиты друг друга. Убираем только свои строки."""
    monkeypatch.setattr(config.ahrefs, "collect_scheme", "history")
    monkeypatch.setattr(config.ahrefs, "history_lead_months", 0)
    engine = get_engine()
    async with engine.connect() as left, engine.connect() as right:
        async with (
            AsyncSession(left, expire_on_commit=False) as first,
            AsyncSession(right, expire_on_commit=False) as second,
        ):
            first_pid = await first.scalar(select(func.pg_backend_pid()))
            second_pid = await second.scalar(select(func.pg_backend_pid()))
            assert first_pid != second_pid
            project = Project(
                domain=f"one-{uuid4().hex}.example.com",
                period_start=date(2026, 5, 1),
                period_end=date(2026, 6, 30),
                niche="fintech",
                geo="US",
                service_type="seo",
                client="Synthetic",
                owner="test",
            )
            first.add(project)
            author = await system_user(first)
            run = await open_run(first, author.id, 1, stage=STAGE1)
            run_id, project_id = run.id, project.id
            await first.commit()
            try:
                yield first, second, run_id, project_id
            finally:
                await second.rollback()
                await first.rollback()
                await first.execute(delete(Run).where(Run.id == run_id))
                await first.execute(delete(Project).where(Project.id == project_id))
                await first.commit()


class _PausedProvider(CountingFixture):
    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def fetch_history(self, spec: EndpointSpec, request: HistoryRequest) -> HistoryResult:
        result = await super().fetch_history(spec, request)
        if len(self.calls) == 1:
            self.entered.set()
            await self.release.wait()
        return result


async def _ledger(session: AsyncSession, run_id: int) -> list[LedgerKind]:
    stmt = select(UnitsLedger.kind).where(UnitsLedger.run_id == run_id).order_by(UnitsLedger.id)
    return list(await session.scalars(stmt))


async def test_two_connections_buy_once(
    pair: tuple[AsyncSession, AsyncSession, int, int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first, second, run_id, project_id = pair
    provider = _PausedProvider()
    barrier = asyncio.Barrier(2)
    original = runner.preflight

    async def simultaneous(*args: object, **kwargs: object) -> object:
        state = await original(*args, **kwargs)
        await barrier.wait()
        return state

    monkeypatch.setattr(runner, "preflight", simultaneous)

    async def deliver(session: AsyncSession) -> runner.RunReport:
        run = await session.get(Run, run_id)
        project = await session.get(Project, project_id)
        assert run is not None and run.status is RunStatus.QUEUED
        assert project is not None
        return await runner.collect_projects(
            session, [project], provider, run=run, now=_NOW, quota=FixtureQuota(left=200_000)
        )

    tasks = [asyncio.create_task(deliver(session)) for session in (first, second)]
    try:
        async with asyncio.timeout(15):
            await provider.entered.wait()
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            assert len(done) == len(pending) == 1
            loser = next(iter(done))
            report = loser.result()
            assert len(provider.calls) == 1
            assert report.status == RunStatus.RUNNING.value
            assert report.requests_made == report.units_spent == report.points_written == 0
            observer = first if loser is tasks[0] else second
            current = await observer.get(Run, run_id, populate_existing=True)
            assert current is not None and current.status is RunStatus.RUNNING
            assert current.started_at is not None and current.finished_at is None
            started = current.started_at
            estimate = current.units_estimated
            assert estimate > 0
            assert current.units_actual == 0
            assert await _ledger(observer, run_id) == [LedgerKind.RESERVE]
            assert await run_spend(observer, run_id) == 0
            assert any(
                record.getMessage() == "collect_run_duplicate" and record.run_id == run_id
                for record in caplog.records
            )
            provider.release.set()
            winner = await next(iter(pending))
            assert winner.status == RunStatus.DONE.value
            assert winner.requests_made == 1
            assert winner.points_written > 0
            assert winner.units_spent > 0
            await observer.refresh(current)
            assert current.status is RunStatus.DONE
            assert current.started_at == started
            assert current.units_estimated == estimate
            assert current.units_actual == winner.units_spent == await run_spend(observer, run_id)
            assert await _ledger(observer, run_id) == [LedgerKind.RESERVE, LedgerKind.SPENT]
            items = select(RunItem).where(RunItem.run_id == run_id)
            assert (await observer.scalars(items)).one().units_actual == winner.units_spent
            assert len(provider.calls) == 1
    finally:
        provider.release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("stage", [STAGE1, STAGE2])
async def test_running_delivery_preserves_owner_and_reaper(
    db_session: AsyncSession, stage: str, caplog: pytest.LogCaptureFixture
) -> None:
    author = await system_user(db_session)
    run = await open_run(db_session, author.id, 7, stage=stage)
    run.units_estimated = 123
    run.units_actual = 37
    await reserve(db_session, run.id, 123)
    await start_run(db_session, run)
    started = run.started_at
    assert started is not None
    provider = CountingFixture()
    quota = FixtureQuota(left=0)
    if stage == STAGE1:
        report = await runner.collect_projects(db_session, [], provider, run=run, quota=quota)
    else:
        report = await runner.collect_stage2(db_session, [], provider, run=run, quota=quota)
    assert report.status == RunStatus.RUNNING.value
    assert report.requests_made == report.units_spent == 0
    assert provider.calls == []
    await db_session.refresh(run)
    assert run.status is RunStatus.RUNNING
    assert run.started_at == started and run.finished_at is None
    assert (run.projects_total, run.units_estimated, run.units_actual) == (7, 123, 37)
    assert await _ledger(db_session, run.id) == [LedgerKind.RESERVE]
    assert any(record.getMessage() == "collect_run_duplicate" for record in caplog.records)
    later = started + timedelta(seconds=config.ahrefs.run_stale_sec + 1)
    assert await reap_stale_runs(db_session, now=later) == [run.id]
    await db_session.refresh(run)
    assert run.status is RunStatus.FAILED
    assert run.finished_at == later


@pytest.fixture
async def worker_sessions(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> async_sessionmaker[AsyncSession]:
    sessions = async_sessionmaker(
        bind=await db_session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    monkeypatch.setattr(jobs, "get_sessionmaker", lambda: sessions)
    monkeypatch.setattr(jobs, "work_lock", nullcontext)
    monkeypatch.setattr(jobs, "point_windows", AsyncMock(return_value=PointWindows()))
    monkeypatch.setattr(jobs, "build_provider", CountingFixture)
    monkeypatch.setattr(runner, "build_provider", CountingFixture)
    monkeypatch.setattr(runner, "build_quota", FixtureQuota)
    return sessions


@pytest.mark.parametrize("stage", [STAGE1, STAGE2, "empty", CYCLE])
async def test_worker_does_not_finish_another_delivery(
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    async with worker_sessions() as session:
        author = await system_user(session)
        run = await open_run(session, author.id, 7, stage=STAGE2 if stage == "empty" else stage)
        await start_run(session, run)
        run.units_estimated = 150
        run.units_actual = 40
        started = run.started_at
        run_id = run.id
        await session.commit()
    classify = AsyncMock()
    case = AsyncMock()
    monkeypatch.setattr(jobs, "_classify", classify)
    monkeypatch.setattr(jobs, "collect_case_data", case)
    if stage == CYCLE:
        assert await jobs._cycle_open(run_id) is None
    elif stage == STAGE1:
        await jobs._run_guarded(run_id, jobs._collect(run_id, refresh=False, only=[]))
    else:
        candidates = [] if stage == "empty" else [1]
        monkeypatch.setattr(jobs, "stage2_candidates", AsyncMock(return_value=candidates))
        await jobs._run_guarded(run_id, jobs._stage2(run_id, only=[]))
    classify.assert_not_awaited()
    case.assert_not_awaited()
    async with worker_sessions() as session:
        saved = await session.get(Run, run_id)
        assert saved is not None and saved.status is RunStatus.RUNNING
        assert saved.started_at == started and saved.finished_at is None
        assert (saved.projects_total, saved.units_estimated, saved.units_actual) == (7, 150, 40)
        assert await _ledger(session, run_id) == []


async def test_cycle_and_empty_second_step_start_once(
    worker_sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with worker_sessions() as session:
        user = await system_user(session)
        parent = await open_run(session, user.id, 1, stage=CYCLE)
        parent.params_snapshot = {**parent.params_snapshot, "projects": [7]}
        second = await open_run(session, user.id, 1, stage=STAGE2)
        await session.commit()
    assert await jobs._cycle_open(parent.id) == [7]
    assert await jobs._cycle_open(parent.id) is None
    monkeypatch.setattr(jobs, "stage2_candidates", AsyncMock(return_value=[]))
    await jobs._run_guarded(second.id, jobs._stage2(second.id, only=[]))
    async with worker_sessions() as session:
        saved = await session.get(Run, second.id)
        assert saved is not None and saved.status is RunStatus.DONE
        assert saved.projects_total == 0
        assert saved.finished_at is not None
        assert await _ledger(session, second.id) == []


async def test_queued_stage_two_updates_count_after_claim(db_session: AsyncSession) -> None:
    author = await system_user(db_session)
    run = await open_run(db_session, author.id, 9, stage=STAGE2)
    report = await runner.collect_stage2(
        db_session, [], CountingFixture(), run=run, quota=FixtureQuota()
    )
    assert report.status == RunStatus.DONE.value
    assert report.projects_total == 0
    assert report.requests_made == 0
    assert run.projects_total == 0


@pytest.mark.parametrize("finished", [False, True], ids=["running", "done"])
async def test_failed_duplicate_cannot_close_owner(
    pair: tuple[AsyncSession, AsyncSession, int, int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    finished: bool,
) -> None:
    """Владелец начинает сбор, пока вторая доставка ещё готовит задание."""
    owner, other, run_id, project_id = pair
    sessions = async_sessionmaker(bind=other.bind, expire_on_commit=False)
    monkeypatch.setattr(jobs, "get_sessionmaker", lambda: sessions)
    monkeypatch.setattr(jobs, "work_lock", nullcontext)
    run = await owner.get(Run, run_id)
    assert run is not None and run.status is RunStatus.QUEUED
    reason = "сбой подготовки повторной доставки"

    async def fail_before_claim(session: AsyncSession) -> PointWindows:
        queued = await session.get(Run, run_id)
        assert queued is not None and queued.status is RunStatus.QUEUED
        run.units_estimated = 150
        run.units_actual = 40
        await reserve(owner, run_id, 150)
        await start_run(owner, run)
        if finished:
            run.status = RunStatus.DONE
            run.finished_at = run.started_at
        await owner.commit()
        raise RuntimeError(reason)

    monkeypatch.setattr(jobs, "point_windows", fail_before_claim)
    with pytest.raises(RuntimeError, match=reason):
        await jobs._run_guarded(run_id, jobs._collect(run_id, refresh=False, only=[project_id]))
    saved = await other.get(Run, run_id, populate_existing=True)
    assert saved is not None
    assert saved.status is (RunStatus.DONE if finished else RunStatus.RUNNING)
    assert saved.started_at == run.started_at
    assert saved.finished_at == run.finished_at
    assert saved.error == ""
    assert (saved.projects_total, saved.units_estimated, saved.units_actual) == (1, 150, 40)
    assert await _ledger(other, run_id) == [LedgerKind.RESERVE]
    assert any(
        record.getMessage() == "job_failure_without_claim" and record.run_id == run_id
        for record in caplog.records
    )


async def test_stage_two_plan_failure_preserves_other_owner(
    pair: tuple[AsyncSession, AsyncSession, int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Вторая доставка падает при подготовке шага 2 после старта владельца."""
    owner, other, run_id, project_id = pair
    run = await owner.get(Run, run_id)
    assert run is not None and run.status is RunStatus.QUEUED
    run.params_snapshot = {**run.params_snapshot, "stage": STAGE2}
    run.projects_total = 7
    await owner.commit()
    duplicate = await other.get(Run, run_id, populate_existing=True)
    assert duplicate is not None and duplicate.status is RunStatus.QUEUED
    provider = CountingFixture()
    reason = "сбой построения плана шага 2"

    async def fail_plan(*_args: object, **_kwargs: object) -> None:
        run.units_estimated = 150
        run.units_actual = 40
        await reserve(owner, run_id, 150)
        await start_run(owner, run)
        await owner.commit()
        raise RuntimeError(reason)

    monkeypatch.setitem(runner._PLAN_BUILDERS, 2, fail_plan)
    async with asyncio.timeout(15):
        with pytest.raises(RuntimeError, match=reason):
            await runner.collect_stage2(
                other, [project_id], provider, run=duplicate, now=_NOW, quota=FixtureQuota()
            )
    assert provider.calls == []
    saved = await other.get(Run, run_id, populate_existing=True)
    assert saved is not None and saved.status is RunStatus.RUNNING
    assert saved.started_at == run.started_at and saved.started_at is not None
    assert saved.finished_at is None and saved.error == ""
    assert (saved.projects_total, saved.units_estimated, saved.units_actual) == (7, 150, 40)
    assert await _ledger(other, run_id) == [LedgerKind.RESERVE]
    assert await run_spend(other, run_id) == 0


async def test_unclaimed_queued_job_records_its_failure(
    worker_sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Отказ подготовки до старта по-прежнему закрывает ожидающий прогон."""
    async with worker_sessions() as session:
        user = await system_user(session)
        run = await open_run(session, user.id, 1, stage=STAGE1)
        await session.commit()
    reason = "сбой подготовки первого исполнителя"
    monkeypatch.setattr(jobs, "point_windows", AsyncMock(side_effect=RuntimeError(reason)))
    with pytest.raises(RuntimeError, match=reason):
        await jobs._run_guarded(run.id, jobs._collect(run.id, refresh=False, only=[]))
    async with worker_sessions() as session:
        saved = await session.get(Run, run.id)
        assert saved is not None and saved.status is RunStatus.FAILED
        assert reason in saved.error
        assert saved.started_at is None and saved.finished_at is not None
        assert await _ledger(session, run.id) == []
