"""№2578. Запись RQ пережила потерю идентификатора в списке очереди."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException
from redis import Redis
from redis.exceptions import RedisError
from rq.job import Job, JobStatus
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ahrefs_cases.api.routers import runs
from ahrefs_cases.collect.run_journal import open_run, system_user
from ahrefs_cases.storage import RunStatus
from ahrefs_cases.workers import reaper

NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)
KEY = "run-lost-2578"
ORIGIN = "fixture-2578"
QUEUE = f"rq:queue:{ORIGIN}"


@pytest.fixture
def redis_queue(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock, MagicMock]:
    connection = Mock(spec=Redis)
    job = Mock(spec=Job)
    job.id = KEY
    job.origin = ORIGIN
    job.key = f"rq:job:{KEY}"
    job.worker_name = ""
    job.get_status.return_value = JobStatus.QUEUED
    monkeypatch.setattr(reaper.Job, "fetch", Mock(return_value=job))
    pipe = MagicMock()
    pipe.__enter__.return_value = pipe
    connection.pipeline.return_value = pipe
    pipe.execute.return_value = [None, None, b"queued"]
    return connection, job, pipe


async def test_lost_queue_entry_releases_start(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    redis_queue: tuple[Mock, Mock, MagicMock],
) -> None:
    connection, job, pipe = redis_queue
    factory = async_sessionmaker(
        await db_session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    queue = Mock()
    queue.enqueue = AsyncMock(return_value="run-next")
    monkeypatch.setattr(runs, "build_queue", lambda: queue)
    async with factory() as session:
        author = await system_user(session)
        run = await open_run(session, author.id, 1, job_key=KEY)
        run.created_at = NOW - timedelta(seconds=61)
        await session.flush()
        with pytest.raises(HTTPException) as conflict:
            await runs.start_run(session, author)
        assert conflict.value.status_code == 409
        queue.enqueue.assert_not_awaited()

        ask = reaper._asker(connection)
        assert await reaper.close_orphans(session, ask, NOW) == [run.id]
        await session.refresh(run)
        assert run.status is RunStatus.FAILED
        assert run.finished_at == NOW
        assert "потеряна" in run.error
        assert "очереди" in run.error
        assert "запустите прогон заново" in run.error
        connection.pipeline.assert_called_once_with(transaction=True)
        assert [item.args for item in pipe.lpos.call_args_list] == [
            (QUEUE, KEY),
            (f"{QUEUE}:intermediate", KEY),
        ]
        pipe.hget.assert_called_once_with(job.key, "status")
        assert await reaper.close_orphans(session, ask, NOW) == []
        started = await runs.start_run(session, author)
        assert started.run_id != run.id
        queue.enqueue.assert_awaited_once()


@pytest.mark.parametrize(
    ("waiting", "transferring", "status"),
    [
        (0, None, b"queued"),
        (17, None, b"queued"),
        (None, 0, b"queued"),
        (None, None, b"started"),
        (None, None, b"deferred"),
        (None, None, None),
    ],
)
async def test_queue_transition_keeps_run_open(
    db_session: AsyncSession,
    redis_queue: tuple[Mock, Mock, MagicMock],
    waiting: int | None,
    transferring: int | None,
    status: bytes | None,
) -> None:
    connection, _, pipe = redis_queue
    pipe.execute.return_value = [waiting, transferring, status]
    author = await system_user(db_session)
    run = await open_run(db_session, author.id, 1, job_key=KEY)
    run.created_at = NOW - timedelta(hours=5)
    await db_session.flush()
    assert await reaper.close_orphans(db_session, reaper._asker(connection), NOW) == []
    await db_session.refresh(run)
    assert run.status is RunStatus.QUEUED
    assert run.finished_at is None
    assert run.error == ""
    pipe.execute.assert_called_once_with()


@pytest.mark.parametrize("seconds", [0, 59, 60])
async def test_enqueue_grace_includes_first_minute(
    db_session: AsyncSession,
    redis_queue: tuple[Mock, Mock, MagicMock],
    seconds: int,
) -> None:
    connection, job, _ = redis_queue
    author = await system_user(db_session)
    run = await open_run(db_session, author.id, 1, job_key=KEY)
    run.created_at = NOW - timedelta(seconds=seconds)
    await db_session.flush()
    assert await reaper.close_orphans(db_session, reaper._asker(connection), NOW) == []
    await db_session.refresh(run)
    assert run.status is RunStatus.QUEUED
    job.get_status.assert_not_called()
    connection.pipeline.assert_not_called()


async def test_empty_origin_keeps_queued_run_open(
    db_session: AsyncSession,
    redis_queue: tuple[Mock, Mock, MagicMock],
) -> None:
    connection, job, pipe = redis_queue
    job.origin = ""
    author = await system_user(db_session)
    run = await open_run(db_session, author.id, 1, job_key=KEY)
    run.created_at = NOW - timedelta(seconds=61)
    await db_session.flush()

    closed = await reaper.close_orphans(db_session, reaper._asker(connection), NOW)
    await db_session.refresh(run)
    assert closed == []
    assert run.status is RunStatus.QUEUED
    assert run.finished_at is None
    assert run.error == ""
    assert run.params_snapshot["job"] == KEY
    job.get_status.assert_called_once_with(refresh=False)
    connection.pipeline.assert_not_called()
    pipe.lpos.assert_not_called()
    pipe.execute.assert_not_called()


def test_started_job_does_not_need_queue_entry(
    redis_queue: tuple[Mock, Mock, MagicMock],
) -> None:
    connection, job, _ = redis_queue
    job.get_status.return_value = JobStatus.STARTED
    job.worker_name = "fixture-worker"
    connection.exists.return_value = 1
    assert reaper._asker(connection)(KEY) == (reaper.Liveness.ALIVE, "")
    connection.pipeline.assert_not_called()


def test_queue_read_failure_is_unknown(redis_queue: tuple[Mock, Mock, MagicMock]) -> None:
    connection, _, pipe = redis_queue
    pipe.execute.side_effect = RedisError("синтетический сбой чтения очереди")
    assert reaper._asker(connection)(KEY) == (reaper.Liveness.UNKNOWN, "")


def test_decoded_redis_status_also_detects_loss(redis_queue: tuple[Mock, Mock, MagicMock]) -> None:
    connection, _, pipe = redis_queue
    pipe.execute.return_value = [None, None, "queued"]
    verdict, reason = reaper._asker(connection)(KEY)
    assert verdict is reaper.Liveness.DEAD
    assert "потеряна" in reason
