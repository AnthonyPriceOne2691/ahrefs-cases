"""Доставка тревог по номеру прогона при задержке записи и двух сторожах."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
from redis import Redis
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.collect.run_journal import open_run, system_user
from ahrefs_cases.storage import RunStatus
from ahrefs_cases.storage._enums import UserGroup
from ahrefs_cases.storage.models.run import Run
from ahrefs_cases.storage.models.user import User
from ahrefs_cases.storage.session import get_sessionmaker
from ahrefs_cases.workers.failed_runs import BATCH, RedisMark, announce_failed_runs, failure_text

NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)


@pytest.fixture
def redis_store() -> Mock:
    """Два экземпляра RedisMark читают одно хранилище без сетевых обращений."""
    strings: dict[str, bytes] = {}
    sets: dict[str, set[bytes]] = {}

    def put(key: str, value: str) -> bool:
        strings[key] = value.encode()
        return True

    def add(key: str, *values: int) -> int:
        members = sets.setdefault(key, set())
        before = len(members)
        members.update(str(value).encode() for value in values)
        return len(members) - before

    store = Mock(spec=Redis)
    store.get.side_effect = strings.get
    store.set.side_effect = put
    store.smembers.side_effect = lambda key: sets.get(key, set()).copy()
    store.sadd.side_effect = add
    return store


async def _fail(session: AsyncSession, run: Run, at: datetime) -> None:
    run.status = RunStatus.FAILED
    run.finished_at = at
    run.error = f"синтетический сбой {run.id}"
    await session.flush()


async def _new_run(session: AsyncSession) -> Run:
    user = await system_user(session)
    return await open_run(session, started_by=user.id, projects_total=1)


@pytest.fixture
async def committed_runs(migrated_db: None) -> AsyncIterator[tuple[int, int]]:
    """Две независимые транзакции должны видеть одни и те же строки.

    Сценарий создаёт отдельного автора и удаляет только его прогоны и его
    запись. Общая фикстура с откатом одной транзакции здесь не подходит.
    """
    factory = get_sessionmaker()
    async with factory.begin() as session:
        author = User(
            email=f"alert-{uuid4().hex}@example.com",
            full_name="Проверка уведомлений",
            password_hash="!",
            group=UserGroup.ENGINEER,
            is_active=False,
        )
        session.add(author)
        await session.flush()
        author_id = author.id
        first = await open_run(session, started_by=author_id, projects_total=1)
        second = await open_run(session, started_by=author_id, projects_total=1)
        ids = (first.id, second.id)
    try:
        yield ids
    finally:
        async with factory.begin() as session:
            await session.execute(
                delete(Run).where(Run.started_by == author_id, Run.id.in_(ids))
            )
            await session.execute(delete(User).where(User.id == author_id))


async def test_alert_late_commit(committed_runs: tuple[int, int], redis_store: Mock) -> None:
    early_id, later_id = committed_runs
    assert early_id < later_id
    factory = get_sessionmaker()
    send = AsyncMock(return_value=True)
    async with factory() as observer:
        assert await announce_failed_runs(observer, RedisMark(redis_store), send, NOW) == []

    async with factory.begin() as delayed:
        early = await delayed.get(Run, early_id)
        assert early is not None
        await _fail(delayed, early, NOW + timedelta(seconds=1))
        async with factory.begin() as writer:
            later = await writer.get(Run, later_id)
            assert later is not None
            await _fail(writer, later, NOW + timedelta(seconds=2))
        async with factory() as observer:
            delivered = await announce_failed_runs(observer, RedisMark(redis_store), send, NOW)
        assert delivered == [later_id]
        send.assert_awaited_once_with(failure_text(later))

    async with factory() as observer:
        delivered = await announce_failed_runs(observer, RedisMark(redis_store), send, NOW)
    assert delivered == [early_id]
    async with factory() as observer:
        assert await announce_failed_runs(observer, RedisMark(redis_store), send, NOW) == []
    assert send.await_args_list == [call(failure_text(later)), call(failure_text(early))]


async def test_alert_concurrent_claim(committed_runs: tuple[int, int], redis_store: Mock) -> None:
    factory = get_sessionmaker()
    entered = asyncio.Event()
    release = asyncio.Event()
    messages: list[str] = []

    async def send(message: str) -> bool:
        messages.append(message)
        if len(messages) == 1:
            entered.set()
            await release.wait()
        return True

    async def sweep() -> list[int]:
        async with factory() as session:
            return await announce_failed_runs(session, RedisMark(redis_store), send, NOW)

    assert await sweep() == []
    async with factory.begin() as writer:
        run = await writer.get(Run, committed_runs[0])
        assert run is not None
        await _fail(writer, run, NOW + timedelta(seconds=1))

    async with asyncio.timeout(10):
        async with asyncio.TaskGroup() as group:
            first = group.create_task(sweep())
            await entered.wait()
            try:
                second = await sweep()
            finally:
                release.set()
    assert first.result() == [run.id]
    assert second == []
    assert await sweep() == []
    assert messages == [failure_text(run)]


async def test_alert_retry_after_refusal(db_session: AsyncSession, redis_store: Mock) -> None:
    send = AsyncMock(side_effect=[False, True])
    mark = RedisMark(redis_store)
    assert await announce_failed_runs(db_session, mark, send, NOW) == []
    run = await _new_run(db_session)
    await _fail(db_session, run, NOW + timedelta(seconds=1))
    assert await announce_failed_runs(db_session, mark, send, NOW) == []
    send.assert_awaited_once_with(failure_text(run))
    restarted = RedisMark(redis_store)
    assert await announce_failed_runs(db_session, restarted, send, NOW) == [run.id]
    assert await announce_failed_runs(db_session, restarted, send, NOW) == []
    assert send.await_args_list == [call(failure_text(run)), call(failure_text(run))]


async def test_alert_restart_keeps_receipts(db_session: AsyncSession, redis_store: Mock) -> None:
    history = await _new_run(db_session)
    await _fail(db_session, history, NOW - timedelta(days=1))
    send = AsyncMock(return_value=True)
    assert await announce_failed_runs(db_session, RedisMark(redis_store), send, NOW) == []
    run = await _new_run(db_session)
    await _fail(db_session, run, NOW + timedelta(seconds=1))
    assert await announce_failed_runs(db_session, RedisMark(redis_store), send, NOW) == [run.id]
    message = failure_text(run)
    run.finished_at = NOW + timedelta(seconds=5)
    await db_session.flush()
    assert await announce_failed_runs(db_session, RedisMark(redis_store), send, NOW) == []
    send.assert_awaited_once_with(message)


async def test_alert_migrates_old_mark(db_session: AsyncSession, redis_store: Mock) -> None:
    first = await _new_run(db_session)
    second = await _new_run(db_session)
    await _fail(db_session, first, NOW)
    await _fail(db_session, second, NOW)
    mark = RedisMark(redis_store)
    mark.write(NOW, first.id)
    send = AsyncMock(return_value=True)
    assert await announce_failed_runs(db_session, mark, send, NOW) == [second.id]
    late = await _new_run(db_session)
    await _fail(db_session, late, NOW - timedelta(seconds=1))
    assert await announce_failed_runs(db_session, RedisMark(redis_store), send, NOW) == [late.id]
    assert send.await_args_list == [call(failure_text(second)), call(failure_text(late))]


async def test_alert_batch_excludes_delivered(db_session: AsyncSession, redis_store: Mock) -> None:
    mark = RedisMark(redis_store)
    send = AsyncMock(return_value=True)
    assert await announce_failed_runs(db_session, mark, send, NOW) == []
    runs = []
    for _ in range(BATCH + 1):
        run = await _new_run(db_session)
        await _fail(db_session, run, NOW + timedelta(seconds=1))
        runs.append(run)
    ids = [run.id for run in runs]
    assert await announce_failed_runs(db_session, mark, send, NOW) == ids[:BATCH]
    assert await announce_failed_runs(db_session, mark, send, NOW) == ids[BATCH:]
    assert await announce_failed_runs(db_session, mark, send, NOW) == []
    assert send.await_args_list == [call(failure_text(run)) for run in runs]


class CursorMark:
    """Прежний контракт для вызывающих, которые хранят только отметку."""

    def __init__(self) -> None:
        self.value: tuple[datetime, int] | None = None

    def read(self) -> tuple[datetime, int] | None:
        return self.value

    def write(self, at: datetime, run_id: int) -> None:
        self.value = (at, run_id)


async def test_alert_legacy_mark_contract(db_session: AsyncSession) -> None:
    mark = CursorMark()
    send = AsyncMock(return_value=True)
    assert await announce_failed_runs(db_session, mark, send, NOW) == []
    assert mark.read() == (NOW, 0)
    run = await _new_run(db_session)
    await _fail(db_session, run, NOW + timedelta(seconds=1))
    assert await announce_failed_runs(db_session, mark, send, NOW) == [run.id]
    assert mark.read() == (run.finished_at, run.id)
    assert await announce_failed_runs(db_session, mark, send, NOW) == []
    send.assert_awaited_once_with(failure_text(run))
