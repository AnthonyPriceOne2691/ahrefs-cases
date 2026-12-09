"""Сверка: числа вердикта воспроизводятся по рядам, которые кейс кладёт рядом с ними.

Не воспроизводятся — кейса нет: лист с таблицей из одних данных и кривой из
других уже уходил клиенту (Z10). Сверка считает точки заново тем же кодом, что
вердикт (`classify.points.verdict_points`), и с тем же концом измерения: днём
вердикта, сдвигом точки Б из версии порогов и следующей кампанией сайта.

Вынесено из `builder.py`, когда сверке понадобилась следующая кампания сайта
(Z75), а сборка упёрлась в предел длины файла.
"""

from __future__ import annotations

from datetime import date
from math import isclose
from typing import TYPE_CHECKING

from ahrefs_cases.classify import points as points_module
from ahrefs_cases.classify.points import Point
from ahrefs_cases.classify.series import MetricSeries
from ahrefs_cases.classify.thresholds import Windows
from ahrefs_cases.storage.models.project import Project

if TYPE_CHECKING:
    # Только для подписи: `builder` зовёт сверку, и рантайм-импорт замкнул бы круг.
    from ahrefs_cases.cases.builder import VerdictView

_SAME_NUMBER = 1e-6
"""Насколько два числа считаются одним. Точка — среднее по тем же месяцам тем
же кодом, поэтому расхождение здесь либо нулевое, либо крупное: допуск нужен
только на то, что число съездило через JSONB и обратно."""


def numbers_mismatch(
    project: Project,
    verdict: VerdictView,
    series: MetricSeries,
    windows: Windows,
    *,
    next_start: date | None,
) -> str | None:
    """Чем числа вердикта разошлись с рядами, которые показывают рядом с ними.

    Кейс уходит клиенту, и число в его таблице обязано быть сверено с данными
    механикой, а не совпадать по договорённости. Сверка **считает точки заново
    тем же кодом** (`classify.points`) по окнам той версии порогов, которой
    вынесен вердикт: вторая формула границ разошлась бы с первой на ближайшей
    правке окон, и кейс начал бы отказываться на ровном месте.

    Что сверяется: метрики, которые в вердикте **есть**. Купленная после
    решения метрика расхождением не считается — у неё свой канал
    (`stale_subjects`, урок L41), и молчать о ней нельзя ровно так же.

    `None` — числа сходятся. Строка — готовое объяснение человеку.

    Границы точек — то же правило, что у вердикта: `points.verdict_points` (Z65, Z67).
    `next_start` — старт следующей кампании сайта, как у вердикта
    (`cache.next_campaign_start`): кампания, заведённая после вердикта, сдвигает
    точку Б, и сверка это покажет (Z75, M211).
    """
    day = verdict.decided_on or date.max  # без дня — по концу периода, как до Z65
    fresh_a, fresh_b = points_module.verdict_points(
        series,
        project.period_start,
        project.period_end,
        windows,
        today=day,
        next_start=next_start,
    )
    for name, stored, fresh in (("А", verdict.point_a, fresh_a), ("Б", verdict.point_b, fresh_b)):
        if stored.at != fresh.at:
            return (
                f"точка {name} вердикта стоит на {stored.at:%Y-%m}, "
                f"а период работ и ряды ставят её на {fresh.at:%Y-%m}"
            )
        diverged = _diverged(stored, fresh)
        if diverged:
            return f"точка {name} не сходится с рядом: {'; '.join(diverged)}"
    return None


def _diverged(stored: Point, fresh: Point) -> list[str]:
    """Метрики, чьё число вердикта не воспроизводится по серии, — с обоими числами.

    Оба числа названы, потому что действие человека зависит от их порядка:
    «1 058 129 против 35 394» — это разные источники, а «60 101 против 60 400»
    — докупленный в окно месяц.
    """
    lines = []
    for metric, value in sorted(stored.values.items(), key=lambda item: item[0].value):
        now = fresh.values.get(metric)
        if now is not None and isclose(value, now, rel_tol=_SAME_NUMBER):
            continue
        shown = "в ряду нет" if now is None else f"{now:,.0f}".replace(",", " ")
        lines.append(f"{metric.value} {value:,.0f}".replace(",", " ") + f" против {shown}")
    return lines
