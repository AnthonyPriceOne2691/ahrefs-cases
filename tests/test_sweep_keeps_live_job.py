"""Долгий прогон с ключом задачи закрывается только по ответу очереди."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from redis import Redis
from redis.exceptions import RedisError
from rq.job import JobStatus
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ahrefs_cases import config
from ahrefs_cases.collect import run_reaper
from ahrefs_cases.collect.run_journal import open_run, start_run, system_user
from ahrefs_cases.storage import RunStatus
from ahrefs_cases.storage.models.run import Run
from ahrefs_cases.workers import reaper


async def _old_run(session: AsyncSession, status: RunStatus, key: str = "") -> Run:
    user = await system_user(session)
    run = await open_run(session, started_by=user.id, projects_total=1, job_key=key)
    threshold = max(config.ahrefs.run_stale_sec, config.ahrefs.run_queued_stale_sec, 60)
    old = datetime.now(UTC) - timedelta(seconds=threshold + 120)
    run.created_at = old
    if status is RunStatus.RUNNING:
        await start_run(session, run)
        run.started_at = old
    await session.flush()
    return run


async def _sweep(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    lookup: Mock,
) -> list[int]:
    connection = await session.connection()
    factory = async_sessionmaker(
        connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    monkeypatch.setattr(reaper, "get_sessionmaker", lambda: factory)
    monkeypatch.setattr(reaper, "job_state", lookup)
    monkeypatch.setattr(reaper, "_announce", AsyncMock(return_value=None))
    redis = Mock(spec=Redis)
    closed = await reaper.sweep(redis)
    lookup.assert_called_once_with(redis, "job-182")
    assert connection.in_transaction()
    return closed


@pytest.mark.parametrize(
    ("status", "state"),
    [
        (RunStatus.QUEUED, reaper.JobState(True, JobStatus.QUEUED.value)),
        (RunStatus.QUEUED, reaper.JobState(True, JobStatus.DEFERRED.value)),
        (RunStatus.QUEUED, reaper.JobState(True, JobStatus.SCHEDULED.value)),
        (RunStatus.RUNNING, reaper.JobState(True, JobStatus.STARTED.value, worker_alive=True)),
        (RunStatus.RUNNING, reaper.JobState(True, "")),
        (RunStatus.RUNNING, reaper.JobState(True, "unknown")),
    ],
)
async def test_sweep_keeps_live_job(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    status: RunStatus,
    state: reaper.JobState,
) -> None:
    run = await _old_run(db_session, status, "job-182")
    closed = await _sweep(db_session, monkeypatch, Mock(return_value=state))
    await db_session.refresh(run)
    assert closed == []
    assert run.status is status
    assert run.finished_at is None
    assert run.error == ""


@pytest.mark.parametrize("status", [RunStatus.QUEUED, RunStatus.RUNNING])
async def test_sweep_keeps_job_when_redis_unreachable(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: RunStatus
) -> None:
    run = await _old_run(db_session, status, "job-182")
    lookup = Mock(side_effect=RedisError("очередь временно недоступна"))
    assert await _sweep(db_session, monkeypatch, lookup) == []
    await db_session.refresh(run)
    assert run.status is status
    assert run.finished_at is None
    assert run.error == ""


@pytest.mark.parametrize("status", [RunStatus.QUEUED, RunStatus.RUNNING])
async def test_sweep_closes_missing_job_with_queue_reason(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: RunStatus
) -> None:
    run = await _old_run(db_session, status, "job-182")
    lookup = Mock(return_value=reaper.JobState(found=False))
    assert await _sweep(db_session, monkeypatch, lookup) == [run.id]
    await db_session.refresh(run)
    assert run.status is RunStatus.FAILED
    assert run.finished_at is not None
    assert "задачи прогона нет в очереди" in run.error


@pytest.mark.parametrize(
    "terminal",
    [JobStatus.FINISHED, JobStatus.CANCELED, JobStatus.STOPPED],
)
async def test_sweep_closes_run_with_terminal_job(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    terminal: JobStatus,
) -> None:
    run = await _old_run(db_session, RunStatus.RUNNING, "job-182")
    state = reaper.JobState(found=True, status=terminal.value)
    closed = await _sweep(db_session, monkeypatch, Mock(return_value=state))
    await db_session.refresh(run)
    assert closed == [run.id]
    assert run.status is RunStatus.FAILED
    assert run.finished_at is not None
    assert f"задача кончилась ({terminal.value})" in run.error


async def test_sweep_closes_job_when_worker_disappears(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await _old_run(db_session, RunStatus.RUNNING, "job-182")
    state = reaper.JobState(True, JobStatus.STARTED.value, worker_alive=False)
    closed = await _sweep(db_session, monkeypatch, Mock(return_value=state))
    await db_session.refresh(run)
    assert closed == [run.id]
    assert run.status is RunStatus.FAILED
    assert run.finished_at is not None
    assert "воркер, взявший задачу, исчез" in run.error


@pytest.mark.parametrize("status", [RunStatus.QUEUED, RunStatus.RUNNING])
async def test_age_rechecks_job_at_update(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: RunStatus
) -> None:
    run = await _old_run(db_session, status)
    original = run_reaper._stale_runs

    async def attach_job_after_select(
        session: AsyncSession, *, running_before: datetime, queued_before: datetime, limit: int
    ) -> list[tuple[int, RunStatus]]:
        selected = await original(
            session, running_before=running_before, queued_before=queued_before, limit=limit
        )
        assert selected == [(run.id, status)]
        run.params_snapshot = {**run.params_snapshot, "job": "job-182"}
        await session.flush()
        return selected

    monkeypatch.setattr(run_reaper, "_stale_runs", attach_job_after_select)
    assert await run_reaper.reap_stale_runs(db_session) == []
    await db_session.refresh(run)
    assert run.params_snapshot["job"] == "job-182"
    assert run.status is status
    assert run.finished_at is None
    assert run.error == ""


async def test_job_does_not_consume_age_batch_limit(db_session: AsyncSession) -> None:
    live = await _old_run(db_session, RunStatus.QUEUED, "job-182")
    stale = await _old_run(db_session, RunStatus.QUEUED)
    assert live.id < stale.id
    assert await run_reaper.reap_stale_runs(db_session, limit=1) == [stale.id]
    await db_session.refresh(live)
    await db_session.refresh(stale)
    assert live.status is RunStatus.QUEUED
    assert live.finished_at is None
    assert stale.status is RunStatus.FAILED
    assert stale.finished_at is not None
    assert "реапером" in stale.error


@pytest.mark.parametrize("key", [None, ""])
async def test_empty_job_uses_age(db_session: AsyncSession, key: str | None) -> None:
    run = await _old_run(db_session, RunStatus.RUNNING)
    run.params_snapshot = {**run.params_snapshot, "job": key}
    await db_session.flush()
    assert await run_reaper.reap_stale_runs(db_session) == [run.id]
    await db_session.refresh(run)
    assert run.status is RunStatus.FAILED
    assert run.finished_at is not None
    assert "реапером" in run.error
