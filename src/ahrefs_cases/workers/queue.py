"""Очередь задач: интерфейс и две реализации.

Тот же приём, что с провайдером Ahrefs, и по той же причине. На машине
разработчика Redis может не быть, а сервис обязан подниматься и работать;
`inline` выполняет задачу тут же, `redis` ставит её в RQ настоящему воркеру.
Выбор делает **конфиг**, а не тот, кто первым дошёл до очереди (урок L53).

Аргументы задач — простые значения: в режиме `redis` задача уезжает в другой
процесс через сериализацию, и объект сессии, провайдера или кейса туда не
доедет. Ограничение выглядит мелким ровно до первой попытки передать сессию.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import anyio.to_thread
from redis import Redis
from rq import Queue
from rq.job import Job, JobStatus

from ahrefs_cases import config

logger = logging.getLogger(__name__)

JobArg = int | str | bool | None
"""Что можно передать задаче. Не «почти всё, лишь бы сериализовалось»: список
типов назван, чтобы нарушение было видно в подписи, а не в проде."""


class JobQueue(Protocol):
    """Куда ставится фоновая работа.

    Постановка асинхронная у обеих реализаций: `inline` выполняет задачу сразу
    и обязан не занимать цикл событий, а `redis` только пишет в очередь.
    """

    async def enqueue(
        self, job: Callable[..., object], *args: JobArg, key: str | None = None
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class InlineQueue:
    """Выполняет задачу немедленно, в вызывающем процессе.

    Не заглушка: это рабочий режим разработки. Поэтому и поведение при падении
    такое же, как у настоящей очереди: **вызывающий узнаёт, что задача
    поставлена, а не что она удалась**. Падение записывает сама задача (она
    закрывает прогон статусом `failed`), а здесь оно логируется и не
    превращается в `500` — иначе ответ API зависел бы от выбранного бэкенда.

    **Граница применимости, оплаченная прогоном в контейнере: только там, где
    движок базы не разделяется с другим циклом событий.** Задача поднимает свой
    цикл в отдельном потоке, а движок кэширован на процесс и его соединения
    привязаны к циклу, в котором созданы. В сервере (uvicorn) это даёт
    `asyncpg InternalClientError: got result for unknown protocol state` —
    соединение из чужого цикла. В тестах не проявляется: там движок собран без
    пула, и каждая сессия открывает новое соединение в своём цикле; в CLI
    процесс один и цикл один.

    Значит для сервера бэкенд обязан быть `redis`: задача уходит в отдельный
    процесс воркера, где у неё свой движок. В компоузе воркер для этого и есть.
    """

    async def enqueue(
        self, job: Callable[..., object], *args: JobArg, key: str | None = None
    ) -> str:
        """Выполнить задачу в отдельном потоке и дождаться её. `key` не нужен:
        здесь задача не переживёт процесс, и спрашивать о ней реаперу незачем.

        В потоке, а не прямо здесь: задача внутри поднимает свой цикл событий
        (`asyncio.run`), а вызов этого из уже работающего цикла — ошибка. То
        есть «выполнить сразу» и «выполнить в том же цикле» — разные вещи, и
        разницу видно только исполнением.
        """
        logger.info("job_inline_start", extra={"job": job.__name__})
        try:
            await anyio.to_thread.run_sync(job, *args)
        except Exception:
            logger.exception("job_inline_failed", extra={"job": job.__name__})
        return f"inline:{job.__name__}"


class RedisQueue:
    """Настоящая очередь RQ: задача уходит отдельному воркеру."""

    def __init__(self) -> None:
        self._queue = Queue(
            config.storage.queue_name,
            connection=Redis.from_url(config.storage.redis_url),
        )

    async def enqueue(
        self, job: Callable[..., object], *args: JobArg, key: str | None = None
    ) -> str:
        # Ключ задаёт вызывающий и записывает в строку прогона: по нему реапер
        # находит задачу и спрашивает, жива ли она (`workers/reaper.py`).
        enqueued = self._queue.enqueue(job, *args, job_id=key, job_timeout=_JOB_TIMEOUT_SEC)
        logger.info("job_enqueued", extra={"job": job.__name__, "job_id": enqueued.id})
        return str(enqueued.id)


def lost_queue_entry(connection: Redis, job: Job) -> bool:
    """Подтвердить потерю ожидающей задачи одним снимком Redis.

    RQ переносит задачу в промежуточный список перед началом исполнения.
    Проверяем оба списка и повторно читаем статус в одной транзакции:
    воркер мог забрать задачу после первоначального Job.fetch.
    Ошибка Redis передаётся сторожу, который оставит прогон открытым.
    """
    if not job.origin:
        return False
    queue = Queue(job.origin, connection=connection)
    with connection.pipeline(transaction=True) as pipe:
        pipe.lpos(queue.key, job.id)
        pipe.lpos(f"{queue.key}:intermediate", job.id)
        pipe.hget(job.key, "status")
        waiting, transferring, status = pipe.execute()
    return (
        waiting is None
        and transferring is None
        and status in (JobStatus.QUEUED.value, JobStatus.QUEUED.value.encode())
    )


_JOB_TIMEOUT_SEC = 4 * 60 * 60
"""Потолок времени задачи. Не оптимизм: прогон сотни доменов на живом API с
паузами между запросами идёт часами, и таймаут в минутах убивал бы оплаченную
работу на середине."""


def build_queue() -> JobQueue:
    """Очередь по конфигу. Одно место, где решается «сразу или воркером»."""
    return RedisQueue() if config.storage.queue_backend == "redis" else InlineQueue()
