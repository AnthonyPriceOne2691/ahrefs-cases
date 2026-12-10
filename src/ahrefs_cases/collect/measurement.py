"""Конец измерения: по какой день период мерят сегодня, — и календарь месяцев под ним.

Вынесено из `scheme.py`, когда конец измерения перестал быть одной строкой (Z75):
кроме последнего полного месяца (Z65) его ставят сдвиг точки Б из версии порогов
и старт следующей кампании того же сайта. Одна функция на смету, сбор, перенос
между кампаниями, вердикт и сверку кейса: разойдись они, смета купила бы одно, а
вердикт спросил бы другое.

Чистая арифметика дат: ни базы, ни `date.today()`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum


def shift_months(anchor: date, months: int) -> date:
    """Первое число месяца, сдвинутого на `months` от `anchor`.

    Вся арифметика границ периода — правило предметной области («сколько истории
    нужно кейсу»), и второй её экземпляр разошёлся бы с первым при правке окон.
    """
    total = anchor.year * 12 + (anchor.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)


def month_end(day: date) -> date:
    """Последнее число месяца, в котором лежит `day`.

    Конец любого окна, кроме конца периода из файла, ставится сюда (Z66):
    `date_to` на 1-е число Ahrefs читает как «месяц по его первый день» —
    замер 26.10.2026, ключей на десятую часть меньше при той же цене.
    """
    return shift_months(day, 1) - timedelta(days=1)


class EndLimit(StrEnum):
    """Что поставило конец измерения — для справки вердикта (Z75)."""

    TARGET = "target"  # конец, который просит версия: конец работ или N мес. после него
    TODAY = "today"  # последний полный месяц до сегодняшнего дня (Z65)
    NEXT_CAMPAIGN = "next_campaign"  # месяц перед стартом следующей кампании сайта (M211)


@dataclass(frozen=True, slots=True)
class MeasuredEnd:
    """Конец измерения и то, что его ограничило."""

    at: date
    limit: EndLimit


def measure(
    period_end: date,
    today: date,
    *,
    after_end_months: int,
    next_start: date | None,
) -> MeasuredEnd:
    """Последний день, по который период мерят сегодня, и что его ограничило.

    Конец — наименьшее из трёх:

    - **цель версии**: конец работ, а при `after_end_months` = N — последнее число
      месяца, отстоящего на N от месяца конца работ (Z75). Последнее число, а не
      «день в день»: на дату внутри месяца Ahrefs отдаёт месяц обрезанным (Z66);
    - **последний полный месяц до сегодня** (Z65): `date_to` в будущем Ahrefs не
      принимает (`400 bad 'date_to'`, прогон 10.11), текущий месяц отдаёт неполным;
    - **месяц перед стартом следующей кампании того же сайта** (M211), но не
      раньше конца работ: месяцы после её старта мерили бы уже её работу.

    Ограничителем названа следующая кампания, только если она уже началась или
    срезала конец раньше сегодняшнего: кампания из будущего, совпавшая с
    «сегодня», ещё ничего не меняла. Цель — только когда ничто её не срезало.

    Оба аргумента — словом и **без умолчаний** (L107): вызывающий, забывший сдвиг,
    молча считал бы по концу работ при версии, которая просит другое.
    """
    target = (
        period_end
        if after_end_months == 0
        else month_end(shift_months(period_end, after_end_months))
    )
    last_full = shift_months(today, 0) - timedelta(days=1)
    if next_start is None:
        return MeasuredEnd(
            at=min(target, last_full),
            limit=EndLimit.TARGET if target <= last_full else EndLimit.TODAY,
        )
    neighbour = max(period_end, shift_months(next_start, 0) - timedelta(days=1))
    end = min(target, last_full, neighbour)
    if end == target:
        limit = EndLimit.TARGET
    elif end == neighbour and (end < last_full or next_start <= today):
        limit = EndLimit.NEXT_CAMPAIGN
    else:
        limit = EndLimit.TODAY
    return MeasuredEnd(at=end, limit=limit)


def measured_end(
    period_end: date, today: date, *, after_end_months: int, next_start: date | None
) -> date:
    """Дата конца измерения (`measure`) — для тех, кому причина не нужна."""
    return measure(period_end, today, after_end_months=after_end_months, next_start=next_start).at


def not_started(period_start: date, period_end: date, today: date) -> bool:
    """Мерить нечего: ни одного полного месяца работ до сегодняшнего дня (M149).

    Окно такого проекта перевернулось бы (`Window.__post_init__`, урок L26),
    поэтому вопрос задаётся **до** выбора схемы, а не ловится исключением.
    Сдвиг точки Б и соседняя кампания ответа не меняют — конец они отодвигают
    или режут не раньше конца работ, — поэтому здесь они нули явно, а не забыты.
    """
    return period_start > measured_end(period_end, today, after_end_months=0, next_start=None)


def not_started_reason(period_start: date, today: date) -> str:
    """Почему мерить нечего — словами: работы впереди или идёт первый, ещё не полный месяц."""
    start = f"{period_start:%d.%m.%Y}"
    if period_start > today:
        return f"работы ещё не начались: начало периода {start}"
    return (
        f"полного месяца работ ещё нет: начало периода {start}, мерить можно после "
        f"{month_end(period_start):%d.%m.%Y}"
    )
