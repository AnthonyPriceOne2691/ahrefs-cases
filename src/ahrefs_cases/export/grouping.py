"""Свёртка месяцев в кварталы и годы — перед рисованием, не после.

Тумблер «месяц/квартал/год» решён владельцем при выборе вида графиков: на
двухлетнем проекте помесячная кривая это 24 точки пилы, по которой тренд читается
хуже, чем по восьми кварталам. Свёртка при этом **бесплатна**: месяцы уже
собраны, Ahrefs не спрашивается.

**Правило зависит от природы метрики, и одно на обе группы врёт.** Поток
(органический трафик, стоимость трафика) — это то, что накоплено *за* месяц:
квартал — **среднее за месяц** внутри квартала. Запас (ссылающиеся домены, ключи
в топе) измеряется *на момент*: квартал — значение на конец. Взять у запаса
среднее значило бы показать не то число доменов, которое есть сегодня.

**Почему у потока среднее, а не сумма — это исправление, а не вкус.** До
15.09.2026 квартал был суммой трёх месяцев, и на ровных данных это читалось
разумно: «трафик за квартал». Беда в крайних корзинах. Период работ почти
никогда не начинается первого января и не кончается 31 декабря, поэтому первый и
последний квартал **неполные**, а год — тем более: у проекта с периодом 12.24 →
12.25 в корзине 2024 года один месяц, в корзине 2025-го двенадцать. Сумма
рисовала прямую от почти нуля до 755 835 — то есть кривая показывала не рост
трафика, а разницу в числе месяцев. Владелец увидел это на `client-10.example`:
78 531 за месяц, 228 855 за квартал, 755 835 за год — одни и те же данные,
разъезжающиеся втрое и вдесятеро.

Среднее лечит это целиком: корзины любой полноты сопоставимы между собой и с
помесячной кривой, а шкала совпадает с тем, как посчитаны точки А и Б — они
тоже средние по окнам порогов. Экран и PDF обязаны отвечать то же, что вердикт
(L41), и после этой правки они отвечают то же и на всех трёх шагах.

Список потоков берётся из классификации (`series.FLOW_METRICS`), а не пишется
здесь заново: свойство принадлежит метрике, а не графику.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from enum import StrEnum

from ahrefs_cases.cases.model import CaseSeries
from ahrefs_cases.classify.series import FLOW_METRICS


class Grouping(StrEnum):
    """Шаг кривой. Больше трёх значений ТЗ не называет."""

    MONTH = "month"
    QUARTER = "quarter"
    YEAR = "year"

    @property
    def months(self) -> int:
        """Расстояние между соседними делениями календарной оси в месяцах."""
        return {Grouping.MONTH: 1, Grouping.QUARTER: 3, Grouping.YEAR: 12}[self]


_FLOW_SUBJECTS = frozenset(metric.value for metric in FLOW_METRICS)
"""Подписи потоков строками: ряды кривых адресуются `subject`, и среди них есть
производный «топ-10», которого нет в перечислении метрик. Неизвестная подпись
считается запасом — это верно для всех сегодняшних производных."""


def period_start(month: date, grouping: Grouping) -> date:
    """Начало периода, в который попадает месяц.

    Начало, а не конец: подпись оси рисуется по этой дате, и «01.25» у первого
    квартала читается как «с января», тогда как «03.25» выглядело бы как март.
    """
    if grouping is Grouping.YEAR:
        return date(month.year, 1, 1)
    if grouping is Grouping.QUARTER:
        return date(month.year, month.month - (month.month - 1) % 3, 1)
    return date(month.year, month.month, 1)


def cut_after(series: Sequence[CaseSeries], last: date | None) -> tuple[CaseSeries, ...]:
    """Ряды по месяц `last` включительно: рисунок вердикта кончается его отрезком данных (L41).

    Точка Б рисуется на последнем месяце оси, и месяц, купленный после вердикта, поставил бы
    её на чужое место. `None` — окна точки Б нет (вердикта нет): ряды как есть.
    """
    if last is None:
        return tuple(series)
    cut = date(last.year, last.month, 1)
    return tuple(
        CaseSeries(subject=item.subject, points=tuple(p for p in item.points if p[0] <= cut))
        for item in series
    )


def regroup(series: Sequence[CaseSeries], grouping: Grouping) -> tuple[CaseSeries, ...]:
    """Свернуть ряды к выбранному шагу. Помесячный шаг возвращает их как есть."""
    if grouping is Grouping.MONTH:
        return tuple(series)
    return tuple(CaseSeries(subject=item.subject, points=_fold(item, grouping)) for item in series)


def _fold(item: CaseSeries, grouping: Grouping) -> tuple[tuple[date, float], ...]:
    """Точки одного ряда, свёрнутые по периодам.

    Период, в котором нет ни одного измеренного месяца, здесь не появляется
    вовсе: «данных нет» и «ноль» — разные утверждения, и дорисовать ноль значило
    бы показать провал в квартале, которого мы не мерили (урок L30).
    """
    flow = item.subject in _FLOW_SUBJECTS
    buckets: dict[date, list[float]] = {}
    for month, value in sorted(item.points):
        buckets.setdefault(period_start(month, grouping), []).append(value)
    return tuple(
        (anchor, _mean(values) if flow else values[-1])
        for anchor, values in sorted(buckets.items())
    )


def _mean(values: list[float]) -> float:
    """Среднее за месяц внутри корзины.

    Делитель — число ИЗМЕРЕННЫХ месяцев, а не длина периода: в квартале, где
    куплено два месяца из трёх, делить на три значило бы засчитать
    неизмеренный месяц за ноль — то же самое, что дорисовать провал (L30).
    """
    return sum(values) / len(values)


def regroup_window(window: Sequence[date], grouping: Grouping) -> list[date]:
    """Окно точки А или Б в тех же координатах, что и кривая.

    Окно задано месяцами вердикта; после свёртки ось состоит из начал периодов,
    и полоса обязана лечь на те периоды, в которые эти месяцы попали — иначе
    она просто исчезнет с рисунка.
    """
    return sorted({period_start(month, grouping) for month in window})
