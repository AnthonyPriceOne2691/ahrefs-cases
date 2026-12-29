"""Отклонённый или остановленный прогон не начинает новых покупок."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests import test_run_one_hand
from tests.test_collect_resilience import CountingFixture

from ahrefs_cases import config
from ahrefs_cases.collect import execute, runner
from ahrefs_cases.collect.budget import reserved_units, run_spend
from ahrefs_cases.collect.endpoints import EndpointSpec
from ahrefs_cases.collect.fetch import TaskOutcome
from ahrefs_cases.collect.fixtures.provider import AhrefsFixture
from ahrefs_cases.collect.fixtures.scenarios import ScenarioName
from ahrefs_cases.collect.fixtures.table import ScenarioTable
from ahrefs_cases.collect.plan import CollectTask, build_stage1_plan
from ahrefs_cases.collect.provider import HistoryRequest, HistoryResult
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.run_journal import STAGE1, STAGE2, open_run, start_run, system_user
from ahrefs_cases.collect.run_reaper import reap_stale_runs
from ahrefs_cases.collect.scheme import PointWindows
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import LedgerKind, MetricSource, RunItemOutcome, RunStatus
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run, RunItem
from ahrefs_cases.storage.models.units_ledger import UnitsLedger
from ahrefs_cases.workers import jobs, reaper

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


# Здесь нужны настоящие коммиты между двумя подключениями PostgreSQL.
pair = test_run_one_hand.pair
PendingAnswer = tuple[AsyncSession, AsyncSession, Run, CollectTask]


class WorkerStopped(BaseException):
    """Обрыв исполнителя после чекпойнта, до финализации прогона."""


@pytest.fixture(params=[False, True], ids=["age", "queue"])
async def pending_answer(
    pair: tuple[AsyncSession, AsyncSession, int, int], request: pytest.FixtureRequest
) -> PendingAnswer:
    writer, observer, run_id, project_id = pair
    run = await writer.get(Run, run_id)
    project = await writer.get(Project, project_id)
    assert run is not None and project is not None
    if request.param:
        run.params_snapshot = {**run.params_snapshot, "job": f"late-{run_id}"}
    plan = await build_stage1_plan(
        writer, [project], source=MetricSource.FIXTURE, now=date(2026, 7, 1)
    )
    (task,) = plan.tasks
    await start_run(writer, run)
    old = datetime.now(UTC) - timedelta(seconds=max(config.ahrefs.run_stale_sec, 60) + 120)
    run.created_at = old
    run.started_at = old
    # Предыдущее списание должно сохраниться вместе с поздним ответом.
    writer.add(UnitsLedger(run_id=run_id, kind=LedgerKind.SPENT, units_actual=17))
    await writer.commit()
    return writer, observer, run, task


async def _reap_pending(observer: AsyncSession, run: Run) -> Run:
    moment = datetime.now(UTC)
    key = run.params_snapshot.get("job")

    def ask(candidate: str) -> tuple[reaper.Liveness, str]:
        if candidate == key:
            return reaper.Liveness.DEAD, "синтетический обрыв воркера"
        return reaper.Liveness.UNKNOWN, ""

    if key:
        closed = await reaper.close_orphans(observer, ask, moment)
    else:
        closed = await reap_stale_runs(observer, now=moment)
    assert closed == [run.id]
    await observer.commit()
    saved = await observer.get(Run, run.id, populate_existing=True)
    assert saved is not None and saved.status is RunStatus.FAILED
    assert saved.finished_at == moment
    assert saved.error
    return saved


@pytest.mark.parametrize("paid_error", [False, True], ids=["answer", "paid-error"])
async def test_late_charge_survives_worker_loss_before_finalization(
    pending_answer: PendingAnswer, monkeypatch: pytest.MonkeyPatch, paid_error: bool
) -> None:
    writer, observer, run, task = pending_answer
    provider = CountingFixture()
    store = execute.store_outcome
    commit = writer.commit
    before: list[tuple[str, datetime, int]] = []

    async def store_late(session: AsyncSession, current: Run, item: TaskOutcome) -> int:
        assert item.result is not None and item.result.units_actual > 0
        closed = await _reap_pending(observer, current)
        assert closed.units_actual == 17
        assert closed.finished_at is not None
        assert current.status is RunStatus.RUNNING
        before.append((closed.error, closed.finished_at, item.result.units_actual))
        if paid_error:
            item = TaskOutcome(
                task=item.task,
                outcome=RunItemOutcome.FAILED,
                reason="ошибка разбора позднего оплаченного ответа",
                failed_charge=item.result,
            )
        return await store(session, current, item)

    async def stop_after_commit() -> None:
        await commit()
        raise WorkerStopped

    with monkeypatch.context() as patch:
        patch.setattr(execute, "store_outcome", store_late)
        patch.setattr(writer, "commit", stop_after_commit)
        async with asyncio.timeout(15):
            with pytest.raises(WorkerStopped):
                await execute.execute_tasks(writer, provider, run, [task])

    assert provider.calls == [task.domain]
    (previous,) = before
    reason, moment, charge = previous
    saved = await observer.get(Run, run.id, populate_existing=True)
    assert saved is not None and saved.status is RunStatus.FAILED
    assert (saved.error, saved.finished_at) == (reason, moment)
    spent = select(UnitsLedger.units_actual).where(
        UnitsLedger.run_id == run.id, UnitsLedger.kind == LedgerKind.SPENT
    )
    assert list(await observer.scalars(spent.order_by(UnitsLedger.id))) == [17, charge]
    assert saved.units_actual == await run_spend(observer, run.id) == 17 + charge
    items = select(RunItem).where(RunItem.run_id == run.id)
    recorded = (await observer.scalars(items)).one()
    assert recorded.units_actual == charge
    assert recorded.outcome is (RunItemOutcome.FAILED if paid_error else RunItemOutcome.OK)


async def test_reaper_waits_for_uncommitted_charge(pending_answer: PendingAnswer) -> None:
    writer, observer, run, task = pending_answer
    writer_pid = await writer.scalar(select(func.pg_backend_pid()))
    observer_pid = await observer.scalar(select(func.pg_backend_pid()))
    assert writer_pid != observer_pid
    item = await execute.fetch_one(CountingFixture(), task)
    assert item.result is not None and item.result.units_actual > 0
    await execute.store_outcome(writer, run, item)
    await writer.flush()
    assert await run_spend(observer, run.id) == 17
    closing = asyncio.create_task(_reap_pending(observer, run))
    try:
        async with asyncio.timeout(15):
            # Коммит разрешён только после подтверждения ожидания в PostgreSQL.
            while True:
                blockers = await writer.scalar(select(func.pg_blocking_pids(observer_pid)))
                if writer_pid in blockers:
                    break
                if closing.done():
                    await closing
                    pytest.fail("Сторож закрыл прогон до фиксации оплаченного ответа")
            await writer.commit()
            saved = await closing
        assert saved.units_actual == await run_spend(observer, run.id)
        assert saved.units_actual == 17 + item.result.units_actual
    finally:
        if not closing.done():
            closing.cancel()
        await asyncio.gather(closing, return_exceptions=True)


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
