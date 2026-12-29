"""Завершение сбора после переноса точек и восстановление после обрыва."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ahrefs_cases import config
from ahrefs_cases.collect import runner
from ahrefs_cases.collect.budget import reserved_units, run_spend
from ahrefs_cases.collect.fixtures.provider import AhrefsFixture
from ahrefs_cases.collect.fixtures.scenarios import ScenarioName
from ahrefs_cases.collect.fixtures.table import ScenarioTable
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.run_journal import (
    STAGE1,
    RunAlreadyActiveError,
    claim_start,
    open_run,
    system_user,
)
from ahrefs_cases.collect.run_reaper import reap_stale_runs
from ahrefs_cases.collect.scheme import PointWindows
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import RunStatus
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run
from ahrefs_cases.workers import jobs

_DOMAIN = "twins.example.com"
_NOW = date(2026, 9, 15)
_COLUMNS = (
    "domain,period_start,period_end,niche,geo,service_type,"
    "work_volume,client,owner,publishable,target_mode,notes"
)
_WINDOWS = PointWindows(baseline_months=2)


class WorkerStopped(BaseException):
    """Обрыв без выполнения обработчика обычных исключений сборщика."""


@pytest.fixture
async def sessions(db_session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """Каждый commit сохраняет результат внутри внешней транзакции фикстуры."""
    return async_sessionmaker(
        bind=await db_session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


@pytest.fixture
async def campaigns(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    monkeypatch.setattr(config.ahrefs, "collect_scheme", "history")
    for start, end in [("2025-01-01", "2025-12-31"), ("2025-07-01", "2026-06-30")]:
        row = f"{_DOMAIN},{start},{end},fintech,US,seo,10,Acme,test,yes,subdomains,"
        await accept(db_session, parse_csv_text(f"{_COLUMNS}\n{row}\n", origin="test"))
    await db_session.flush()
    ids = list(await db_session.scalars(select(Project.id).order_by(Project.period_start)))
    assert len(ids) == 2
    return ids


@pytest.fixture
def provider() -> AhrefsFixture:
    table = ScenarioTable(assignments={_DOMAIN: ScenarioName.STEADY_GROWTH}, seed=42)
    return AhrefsFixture(table=table)


async def _projects(session: AsyncSession) -> list[Project]:
    stmt = select(Project).order_by(Project.period_start)
    return list(await session.scalars(stmt))


async def _points(session: AsyncSession, project_id: int) -> dict[date, float]:
    stmt = select(MetricPoint.point_date, MetricPoint.value).where(
        MetricPoint.project_id == project_id
    )
    return {day: float(value) for day, value in (await session.execute(stmt)).all()}


async def _collect(session: AsyncSession, provider: AhrefsFixture) -> runner.RunReport:
    return await runner.collect_projects(
        session,
        await _projects(session),
        provider,
        now=_NOW,
        quota=FixtureQuota(),
        windows=_WINDOWS,
    )


async def test_run_stays_open_until_twin_points_are_shared(
    db_session: AsyncSession,
    campaigns: list[int],
    provider: AhrefsFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = runner.share_twin_points
    observed: list[tuple[RunStatus, int]] = []

    async def observe(session: AsyncSession, *args: Any, **kwargs: Any) -> int:
        count = await original(session, *args, **kwargs)
        status = (await session.execute(select(Run.status))).scalar_one()
        observed.append((status, count))
        return count

    monkeypatch.setattr(runner, "share_twin_points", observe)
    report = await _collect(db_session, provider)
    assert len(observed) == 2
    assert observed[0] == (RunStatus.QUEUED, 0)
    assert observed[1] == (RunStatus.RUNNING, report.points_shared)
    assert report.points_shared > 0
    assert report.status == RunStatus.DONE.value
    run = await db_session.get(Run, report.run_id)
    assert run is not None
    await db_session.refresh(run)
    assert run.status is RunStatus.DONE
    assert run.finished_at is not None
    first = await _points(db_session, campaigns[0])
    second = await _points(db_session, campaigns[1])
    common = first.keys() & second.keys()
    assert common
    assert all(first[day] == second[day] for day in common)
    assert await reserved_units(db_session) == 0


@pytest.mark.parametrize("after_transfer", [False, True], ids=["before", "after"])
async def test_worker_loss_leaves_run_for_reaper_and_retry_uses_cache(
    sessions: async_sessionmaker[AsyncSession],
    campaigns: list[int],
    provider: AhrefsFixture,
    monkeypatch: pytest.MonkeyPatch,
    after_transfer: bool,
) -> None:
    original = runner.share_twin_points
    calls = 0
    fetch = AsyncMock(wraps=provider.fetch_history)
    monkeypatch.setattr(provider, "fetch_history", fetch)

    async def interrupt(session: AsyncSession, *args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            return await original(session, *args, **kwargs)
        if after_transfer:
            assert await original(session, *args, **kwargs) > 0
        raise WorkerStopped

    with monkeypatch.context() as patch:
        patch.setattr(runner, "share_twin_points", interrupt)
        with pytest.raises(WorkerStopped):
            async with sessions() as session:
                await _collect(session, provider)
    assert calls == 2
    paid_calls = fetch.await_count
    assert paid_calls > 0

    async with sessions() as session:
        run = (await session.scalars(select(Run))).one()
        assert run.status is RunStatus.RUNNING
        assert run.finished_at is None
        assert run.started_at is not None
        run_id = run.id
        spent = await run_spend(session, run_id)
        assert spent > 0
        assert await reserved_units(session) > 0
        bought = await _points(session, campaigns[0])
        assert bought
        with pytest.raises(RunAlreadyActiveError) as active:
            await claim_start(session)
        assert active.value.run_id == run_id
        later = run.started_at + timedelta(seconds=config.ahrefs.run_stale_sec + 1)
        assert await reap_stale_runs(session, now=later) == [run_id]
        await session.commit()

    async with sessions() as session:
        failed = await session.get(Run, run_id)
        assert failed is not None
        assert failed.status is RunStatus.FAILED
        assert failed.finished_at == later
        assert "реапером" in failed.error
        assert "догрузит только недостающее" in failed.error
        assert await reserved_units(session) == 0
        assert await run_spend(session, run_id) == spent
        assert await _points(session, campaigns[0]) == bought
        retry = await _collect(session, provider)
        assert retry.run_id != run_id
        assert retry.status == RunStatus.DONE.value
        assert retry.requests_made == 0
        assert retry.requests_saved > 0
        assert retry.units_spent == 0
        assert retry.points_shared > 0
        assert fetch.await_count == paid_calls
        assert await run_spend(session, retry.run_id) == 0
        second = await _points(session, campaigns[1])
        common = bought.keys() & second.keys()
        assert common
        assert all(bought[day] == second[day] for day in common)


async def test_transfer_exception_records_original_reason(
    sessions: async_sessionmaker[AsyncSession],
    campaigns: list[int],
    provider: AhrefsFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = runner.share_twin_points
    calls = 0
    reason = "Ошибка переноса между кампаниями"

    async def fail_transfer(session: AsyncSession, *args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        count = await original(session, *args, **kwargs)
        if calls == 2:
            assert count > 0
            raise RuntimeError(reason)
        return count

    monkeypatch.setattr(runner, "share_twin_points", fail_transfer)
    async with sessions() as session:
        with pytest.raises(RuntimeError, match=reason):
            await _collect(session, provider)
    async with sessions() as session:
        run = (await session.scalars(select(Run))).one()
        assert run.status is RunStatus.FAILED
        assert reason in run.error
        assert run.finished_at is not None
        assert run.units_actual == await run_spend(session, run.id)
        assert run.units_actual > 0
        assert await _points(session, campaigns[0])
        assert await reserved_units(session) == 0


async def test_failed_refresh_preserves_transfer_error_and_run_id(
    sessions: async_sessionmaker[AsyncSession],
    campaigns: list[int],
    provider: AhrefsFixture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """После отката отказ базы не должен заслонить ошибку переноса."""
    original = runner.share_twin_points
    transfer_error = RuntimeError("Ошибка второго переноса")
    refresh_error = SQLAlchemyError("Не удалось перечитать прогон")
    calls = 0

    async def fail_transfer(session: AsyncSession, *args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        count = await original(session, *args, **kwargs)
        if calls == 2:
            assert count > 0
            raise transfer_error
        return count

    async with sessions() as session:
        author = await system_user(session)
        run = await open_run(session, author.id, len(campaigns), stage=STAGE1)
        run_id = run.id
        await session.commit()

        async def fail_refresh(instance: Run) -> None:
            assert instance is run
            assert not session.in_transaction()
            assert inspect(instance).expired
            raise refresh_error

        monkeypatch.setattr(runner, "share_twin_points", fail_transfer)
        monkeypatch.setattr(session, "refresh", fail_refresh)
        projects = await _projects(session)
        with pytest.raises(RuntimeError, match="Ошибка второго переноса") as caught:
            await runner.collect_projects(
                session,
                projects,
                provider,
                now=_NOW,
                quota=FixtureQuota(),
                windows=_WINDOWS,
                run=run,
            )
        assert caught.value is transfer_error
        assert calls == 2

    records = [
        record
        for record in caplog.records
        if record.name == runner.logger.name
        and record.getMessage() == "collect_run_status_not_saved"
    ]
    assert len(records) == 1
    assert records[0].run_id == run_id
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is refresh_error

    async with sessions() as session:
        pending = await session.get(Run, run_id)
        assert pending is not None
        assert pending.status is RunStatus.RUNNING
        assert pending.finished_at is None
        assert pending.started_at is not None
        assert await reserved_units(session) > 0
        spent = await run_spend(session, run_id)
        assert spent > 0
        bought = await _points(session, campaigns[0])
        assert bought
        later = pending.started_at + timedelta(seconds=config.ahrefs.run_stale_sec + 1)
        assert await reap_stale_runs(session, now=later) == [run_id]
        await session.commit()

    async with sessions() as session:
        failed = await session.get(Run, run_id)
        assert failed is not None
        assert failed.status is RunStatus.FAILED
        assert failed.finished_at == later
        assert "реапером" in failed.error
        assert await reserved_units(session) == 0
        assert await run_spend(session, run_id) == spent
        assert await _points(session, campaigns[0]) == bought


async def test_worker_records_classification_failure_after_collection(
    sessions: async_sessionmaker[AsyncSession],
    campaigns: list[int],
    provider: AhrefsFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reason = "Не удалось пересчитать группы после сбора"
    async with sessions() as session:
        author = await system_user(session)
        run = await open_run(session, author.id, len(campaigns), stage=STAGE1)
        run_id = run.id
        await session.commit()

    async def fail_groups(session: AsyncSession, **_kwargs: Any) -> None:
        assert await run_spend(session, run_id) > 0
        assert await _points(session, campaigns[0])
        raise RuntimeError(reason)

    monkeypatch.setattr(jobs, "get_sessionmaker", lambda: sessions)
    monkeypatch.setattr(jobs, "work_lock", nullcontext)
    monkeypatch.setattr(jobs, "point_windows", AsyncMock(return_value=_WINDOWS))
    monkeypatch.setattr(jobs, "classify_all", fail_groups)
    monkeypatch.setattr(jobs, "build_provider", lambda: provider)
    monkeypatch.setattr(runner, "build_provider", lambda: provider)
    monkeypatch.setattr(runner, "build_quota", FixtureQuota)
    with pytest.raises(RuntimeError, match=reason):
        await jobs._run_guarded(run_id, jobs._collect(run_id, refresh=False, only=campaigns))
    async with sessions() as session:
        failed = await session.get(Run, run_id)
        assert failed is not None
        assert failed.status is RunStatus.FAILED
        assert reason in failed.error
        assert failed.finished_at is not None
        assert failed.units_actual == await run_spend(session, run_id)
        assert failed.units_actual > 0
