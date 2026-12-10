"""Память «после конца работ куплено по»: хвост купили, даже если Ahrefs вернул пусто (Z75).

Кэш сбора (`collect/cache.py`) узнаёт покупку по строкам рядов: месяц без строки для
него не куплен. Внутри периода работ это не мешает — месяц без строки там и так «нет у
Ahrefs» (`classify/coverage.py`). После конца работ мешает: у сайта, пропавшего после
кампании, строк за эти месяцы не будет никогда, и каждый прогон покупал бы ту же пустоту
снова, а вердикт просил бы её докупить.

Память — одна дата на проект, метрику и источник: последний день после конца работ,
который захватил запрос истории, сколько бы строк ни вернул Ahrefs. Пишется при записи
исхода задачи (`run_journal.store_outcome`) в снимок прогона, а не в свою таблицу:
снимок — JSONB, и миграция ради одной даты не нужна. У прогонов старше поставки ключа
нет — «не знаем», и хвост покупается, как прежде.

Ключ — номер проекта, а не домен: две кампании сайта делят домен, и хвост первой,
купленный её запросом, второй не куплен (L152).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date

from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.collect.measurement import shift_months
from ahrefs_cases.collect.provider import HistoryRequest
from ahrefs_cases.collect.scheme import months_of
from ahrefs_cases.storage._enums import Metric, MetricSource
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run

TAIL_KEY = "tail_bought"
"""Ключ памяти в снимке прогона: `{номер проекта: {метрика: ISO-дата}}`.

Номер проекта — строкой: ключ JSON и так строка, а число из базы вернулось бы строкой."""


def tail_start(period_end: date) -> date:
    """Первое число первого месяца после конца работ — с него начинается хвост.

    Месяц, в котором работы кончились, — ещё период, даже если конец в середине месяца:
    его пустота — «нет у Ahrefs», как у любого месяца периода, и память о нём не нужна.
    """
    return shift_months(period_end, 1)


def in_bought_tail(month: date, *, period_end: date, bought_until: date | None) -> bool:
    """Месяц после конца работ, который запрос уже захватил, — куплен и без строки.

    Только после конца работ: месяцы периода и окно точки А память не трогает. В схеме
    «две точки» окна не смежные, и память от окна Б иначе объявила бы купленным окно А,
    которого никто не покупал.
    """
    return bought_until is not None and tail_start(period_end) <= month <= bought_until


def tail_months(period_end: date, bought_until: date | None) -> frozenset[date]:
    """Месяцы купленного хвоста — первыми числами, как месяцы рядов: вопрос кэшу.

    Отбор — тем же `in_bought_tail`, а не своей арифметикой: второе правило «что куплено
    после конца работ» разошлось бы с первым при первой правке.
    """
    last = bought_until or tail_start(period_end)
    return frozenset(
        month
        for month in months_of(tail_start(period_end), last)
        if in_bought_tail(month, period_end=period_end, bought_until=bought_until)
    )


def tail_reached(request: HistoryRequest) -> date | None:
    """По какой день запрос захватил хвост после конца работ; не захватил — `None`.

    Конец окна запроса, а не последняя строка ответа: оплачены запрошенные месяцы, и пустой
    ответ — тоже ответ про них. Запрос без конца периода (`period_end`) — не про кампанию.
    """
    if request.period_end is None or request.date_to is None:
        return None
    if request.date_to < tail_start(request.period_end):
        return None
    return request.date_to


def remember(run: Run, project_id: int, metrics: Iterable[Metric], until: date) -> None:
    """Записать в снимок прогона: хвост проекта куплен по `until` — у каждой метрики.

    Остаётся позднее из записанного и нового: у проекта в прогоне бывает несколько задач
    (окна точек, середина, отрезанная кампанией-близнецом), и завершаются они в любом
    порядке. Снимок и вложенные словари заменяются новыми: правку JSONB на месте сессия не
    видит, и память осталась бы в памяти процесса, а не в базе.
    """
    day = until.isoformat()
    snapshot = dict(run.params_snapshot or {})
    tails = _mapping(snapshot.get(TAIL_KEY))
    known = _mapping(tails.get(str(project_id)))
    for metric in metrics:
        current = known.get(metric.value)
        # ISO-даты строкой упорядочены так же, как датой.
        if not isinstance(current, str) or current < day:
            known[metric.value] = day
    run.params_snapshot = {**snapshot, TAIL_KEY: {**tails, str(project_id): known}}


def _mapping(value: object) -> dict[str, object]:
    """Копия вложенного словаря снимка; ключа ещё нет или там не словарь — пустой."""
    return dict(value) if isinstance(value, dict) else {}


async def bought_until(
    session: AsyncSession, project_id: int, metrics: Sequence[Metric], *, source: MetricSource
) -> date | None:
    """По какой день куплен хвост проекта по всем этим метрикам; не знаем — `None`.

    По метрике — позднее по прогонам того же провайдера (`params_snapshot["provider"]`,
    `run_journal.open_run`): синтетика не помнит покупок живого ключа, и наоборот. По
    набору — раннее, как у границы кэша (`cache.Coverage`): хвост endpoint'а куплен, когда
    куплен у каждой его метрики. Метрика без памяти — «не знаем» за весь набор.

    `source` — словом и без умолчания (L107): забытый источник молча читал бы чужую память.
    """
    if not metrics:
        return None
    paths = [Run.params_snapshot[(TAIL_KEY, str(project_id), metric.value)] for metric in metrics]
    stmt = select(*(func.max(cast(path.astext, Date)) for path in paths)).where(
        Run.params_snapshot["provider"].astext == source.value
    )
    found: list[date | None] = list((await session.execute(stmt)).one())
    if any(day is None for day in found):
        return None
    return min(day for day in found if day is not None)


async def tail_of(
    session: AsyncSession,
    project: Project,
    metrics: Sequence[Metric],
    *,
    source: MetricSource,
    refresh: bool,
) -> frozenset[date]:
    """Купленный хвост проекта для плана сбора — один запрос на проект и endpoint.

    Смета и прогон строят один план (`collect/plan.py`), поэтому несделанная покупка видна
    в смете до траты (L151). `refresh` — купить заново: память молчит, как и кэш.
    """
    if refresh:
        return frozenset()
    until = await bought_until(session, project.id, metrics, source=source)
    return tail_months(project.period_end, until)
