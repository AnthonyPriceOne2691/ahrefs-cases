"""Уведомления об упавших прогонах.

Время завершения может предшествовать коммиту другой транзакции. Поэтому
реапер хранит в Redis номера уже объявленных прогонов. При первом запуске
он запоминает видимую историю без отправки. При обновлении со старой версии
учитывает прежнюю отметку только при создании начального набора номеров.

Транзакционная блокировка PostgreSQL разделяет одновременные проходы.
После отказа отправителя номер остаётся доступным для следующего прохода.
Подтверждение отправителя и запись в Redis не образуют общей транзакции.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any, Protocol

from redis import Redis
from sqlalchemy import ARRAY, DateTime, Integer, all_, func, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ahrefs_cases.storage import RunStatus
from ahrefs_cases.storage.models.run import Run

logger = logging.getLogger(__name__)

MARK_KEY = "ahrefs-cases:alerts:failed-runs"
DELIVERED_KEY = f"{MARK_KEY}:delivered"
# Отдельная пара ключей для транзакционной блокировки рассылки.
_ALERT_LOCK = (0x41485245, 0x4641494C)
BATCH = 10
"""За тик — не больше десяти: пачка упавших разом не забивает чат одним залпом."""

_REASON_LIMIT = 500


class Mark(Protocol):
    def read(self) -> tuple[datetime, int] | None: ...

    def write(self, at: datetime, run_id: int) -> None: ...


class RedisMark:
    """Номера доставленных прогонов и прежняя отметка для перехода между версиями."""

    def __init__(self, connection: Redis) -> None:
        self._connection = connection

    def read(self) -> tuple[datetime, int] | None:
        raw = self._connection.get(MARK_KEY)
        if raw is None:
            return None
        at, _, run_id = (raw.decode() if isinstance(raw, bytes) else str(raw)).partition("|")
        return datetime.fromisoformat(at), int(run_id or 0)

    def write(self, at: datetime, run_id: int) -> None:
        self._connection.set(MARK_KEY, f"{at.isoformat()}|{run_id}")

    def delivered(self) -> list[int]:
        members: Any = self._connection.smembers(DELIVERED_KEY)
        return [int(member) for member in members]

    def remember(self, run_ids: Sequence[int]) -> None:
        # Ноль отличает пустую начальную историю от отсутствующего набора.
        self._connection.sadd(DELIVERED_KEY, 0, *run_ids)


def failure_text(run: Run) -> str:
    stage = run.params_snapshot.get("stage")
    where = f" (ступень {stage})" if stage else ""
    reason = (run.error or "").strip() or "причина не записана"
    return f"Ahrefs Cases: прогон №{run.id}{where} упал — {reason[:_REASON_LIMIT]}"


def _after(mark: tuple[datetime, int]) -> ColumnElement[Any]:
    """Отметка — строкой сравнения «время, номер»: тип времени — как у колонки."""
    return tuple_(literal(mark[0], DateTime(timezone=True)), literal(mark[1], Integer))


async def _known_ids(
    session: AsyncSession, mark: RedisMark, since: tuple[datetime, int] | None
) -> list[int]:
    """Один раз зафиксировать историю, видимую при включении уведомлений."""
    known = mark.delivered()
    if known:
        return known
    history = select(Run.id).where(Run.status == RunStatus.FAILED)
    if since is not None:
        closed = func.coalesce(Run.finished_at, Run.created_at)
        history = history.where(tuple_(closed, Run.id) <= _after(since))
    known = list(await session.scalars(history))
    mark.remember(known)
    return known


async def _pending_runs(session: AsyncSession, mark: Mark, now: datetime) -> list[Run]:
    since = mark.read()
    closed = func.coalesce(Run.finished_at, Run.created_at)
    stmt = select(Run).where(Run.status == RunStatus.FAILED)
    if isinstance(mark, RedisMark):
        known = await _known_ids(session, mark, since)
        # Один параметр-массив. Уже доставленные исключаются до ограничения пачки.
        stmt = stmt.where(Run.id != all_(literal(known, ARRAY(Integer))))
    elif since is not None:
        # Совместимость с адаптерами прежнего протокола read/write.
        stmt = stmt.where(tuple_(closed, Run.id) > _after(since))
    if since is None:
        mark.write(now, 0)
        return []
    return list(await session.scalars(stmt.order_by(closed, Run.id).limit(BATCH)))


async def announce_failed_runs(
    session: AsyncSession,
    mark: Mark,
    send: Callable[[str], Awaitable[bool]],
    now: datetime,
) -> list[int]:
    """Вернуть номера подтверждённых отправок за один проход сторожа.

    Сторож открывает отдельную сессию для рассылки. Блокировка удерживается
    до конца её транзакции, в том числе во время ожидания отправителя.
    При завершении процесса PostgreSQL освобождает её вместе с соединением.
    """
    acquired = await session.scalar(select(func.pg_try_advisory_xact_lock(*_ALERT_LOCK)))
    if not acquired:
        return []
    runs = await _pending_runs(session, mark, now)
    delivered: list[int] = []
    for run in runs:
        if not await send(failure_text(run)):
            break
        if isinstance(mark, RedisMark):
            mark.remember([run.id])
        else:
            mark.write(run.finished_at or run.created_at, run.id)
        delivered.append(run.id)
    if delivered:
        logger.info("failed_runs_announced", extra={"run_ids": delivered})
    return delivered
