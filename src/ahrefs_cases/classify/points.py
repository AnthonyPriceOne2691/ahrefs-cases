"""Точки А и Б: среднее по окну у границ периода работ.

Не первое и последнее значение серии. Одна аномальная точка на границе —
распродажа, сбой Ahrefs, выброс парсинга — иначе превращает шум в «рост», и
заказчику уходит PDF с результатом, которого не было (пример D1).

Окно берётся из порогов (`windows.point_a_months`), а не из константы: его
меняют вместе с калибровкой, и оно обязано попадать в версию порогов.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from ahrefs_cases.classify.series import MetricSeries
from ahrefs_cases.classify.thresholds import Windows
from ahrefs_cases.collect.measurement import measured_end
from ahrefs_cases.storage._enums import Metric

KW_TOP10 = "kw_top10"
"""Производная метрика «ключей в топ-10»: `top3 + top4_10`. В Ahrefs её нет —
она собирается из двух корзин, и делать это надо в одном месте, иначе
подтверждающее условие и объяснение к нему посчитают по-разному."""


@dataclass(frozen=True, slots=True)
class Point:
    """Значения метрик на границе периода и сколько месяцев в них усреднено."""

    at: date
    values: Mapping[Metric, float]
    derived: Mapping[str, float]
    months_used: int
    """Число месяцев окна с измеренным трафиком, включая нулевые значения."""

    months: tuple[date, ...] | None = None
    """Месяцы измерений для графика. У прежних вердиктов список неизвестен."""

    def window(self, *, forward: bool) -> tuple[date, ...]:
        """Восстанавливаем непрерывное окно только для прежних точек."""
        if self.months is not None:
            return self.months
        return tuple(window_from(self.at, self.months_used, forward=forward))

    def get(self, metric: Metric) -> float | None:
        return self.values.get(metric)


def point_a(series: MetricSeries, period_start: date, windows: Windows) -> Point:
    """Точка А — среднее по первым месяцам периода работ, включая месяц старта."""
    months = _window_forward(period_start, windows.point_a_months)
    return _average(series, months, at=period_start)


def point_a_anchor(
    series: MetricSeries, period_start: date, period_end: date, windows: Windows
) -> date:
    """С какой границы считать точку А (Z67).

    От старта работ — если в окне от старта есть хоть один месяц трафика: часть
    окна — дыра в данных Ahrefs, и о ней говорит запись `point_a_months_used`.
    Сайт моложе периода в окне от старта строк не имеет вовсе: точка А пуста,
    дельты нет, и вердикт — «данных не хватает», хотя история за остальной период
    есть (прогон 10.11). Тогда граница — первый месяц истории, если он внутри
    периода; запись `history_truncated` говорит об этом справкой.

    Одна функция на вердикт и сверку кейса (`cases.numbers_check.numbers_mismatch`):
    разойдись они, кейс отказался бы ровно у тех проектов, ради которых правило.
    """
    traffic = sorted(series.get(Metric.ORG_TRAFFIC, {}))
    asked = window_a(period_start, windows)
    if not traffic or any(month in asked for month in traffic):
        return period_start
    first = traffic[0]
    if date(period_start.year, period_start.month, 1) < first <= period_end:
        return first
    return period_start


def verdict_points(
    series: MetricSeries,
    period_start: date,
    period_end: date,
    windows: Windows,
    *,
    today: date,
    next_start: date | None,
) -> tuple[Point, Point]:
    """Точки А и Б вердикта — одно правило на вердикт и сверку кейса (Z65, Z67, Z75).

    Точка А — от `point_a_anchor`, точка Б — на конце измерения дня `today`
    (`measurement.measured_end`): через `point_b_after_end_months` после конца
    работ, но не дальше месяца перед стартом следующей кампании сайта `next_start`.
    Сверка кейса передаёт день вердикта, а не сборки: месяц, прошедший после
    вердикта, кейс не останавливает — вердикт сам говорит, по какой день посчитан
    (`period_ongoing`, `point_b_after_end`).
    """
    anchor = point_a_anchor(series, period_start, period_end, windows)
    end = measured_end(
        period_end,
        today,
        after_end_months=windows.point_b_after_end_months,
        next_start=next_start,
    )
    return point_a(series, anchor, windows), point_b(series, end, windows)


def point_b(series: MetricSeries, period_end: date, windows: Windows) -> Point:
    """Точка Б — среднее по последним месяцам периода, включая месяц конца.

    Конец задаёт агентство, даже если работы продолжаются: иначе кейс менялся
    бы от даты пересборки (см. докстринг `Project.period_end`). Конец позже
    последнего полного месяца вызывающий заменяет `measurement.measured_end` (Z65).
    """
    months = _window_backward(period_end, windows.point_b_months)
    return _average(series, months, at=period_end)


def _average(series: MetricSeries, months: list[date], *, at: date) -> Point:
    """Среднее по тем месяцам окна, которые в серии **есть**.

    Отсутствующий месяц не считается нулём: «данных нет» и «трафик упал в ноль»
    — разные вещи, и подмена первого вторым даёт готовый ложный кейс о падении.
    """
    values: dict[Metric, float] = {}
    for metric, by_month in series.items():
        present = [by_month[month] for month in months if month in by_month]
        if not present:
            continue
        values[metric] = sum(present) / len(present)

    derived: dict[str, float] = {}
    top3 = values.get(Metric.KW_TOP3)
    top4_10 = values.get(Metric.KW_TOP4_10)
    if top3 is not None or top4_10 is not None:
        derived[KW_TOP10] = (top3 or 0.0) + (top4_10 or 0.0)

    # Общая ось вердикта следует месяцам трафика. При отсутствии трафика
    # сохраняем месяцы доступных измерений других метрик.
    traffic = series.get(Metric.ORG_TRAFFIC, {})
    measured = tuple(month for month in months if month in traffic)
    # Другие метрики могут дополнить ось графика, но не покрытие трафика.
    used = len(measured)
    if not measured:
        measured = tuple(month for month in months if any(month in row for row in series.values()))
    return Point(at=at, values=values, derived=derived, months_used=used, months=measured)


def window_a(period_start: date, windows: Windows) -> list[date]:
    """Месяцы, по которым считается точка А.

    Публичные, потому что их надо не только считать, но и спрашивать: куплены
    ли эти месяцы под ту версию порогов, по которой пересчитывают (Ф3б).
    Арифметика границ остаётся в одном месте — второй её экземпляр разошёлся бы
    с первым при первой же правке окон.
    """
    return _window_forward(period_start, windows.point_a_months)


def window_b(period_end: date, windows: Windows) -> list[date]:
    """Месяцы, по которым считается точка Б."""
    return sorted(_window_backward(period_end, windows.point_b_months))


def baseline_window(period_start: date, windows: Windows) -> list[date]:
    """Месяцы ДО старта работ, которые просит версия порогов.

    Пусто при `pre_start_baseline_months: 0` — опция ТЗ «показать, что рост
    начался после старта работ» по умолчанию выключена. Если её включат на
    калибровке, эти месяцы придётся покупать: с 11.09.2026 сбор берёт запас до
    старта ровно по этому полю, а не безусловно.
    """
    return sorted(
        _shift(period_start, -offset) for offset in range(1, windows.pre_start_baseline_months + 1)
    )


def stored_months(payload: Mapping[str, object]) -> tuple[date, ...] | None:
    """Прочитать фактические месяцы точки из JSON прежнего или нового вердикта."""
    if "months" not in payload:
        return None
    raw = payload["months"]
    if not isinstance(raw, list):
        message = "месяцы точки вердикта должны быть списком дат"
        raise ValueError(message)
    dates = tuple(date.fromisoformat(item) for item in raw)
    if any(day.day != 1 for day in dates) or dates != tuple(sorted(set(dates))):
        message = "месяцы точки вердикта должны идти по порядку без повторов"
        raise ValueError(message)
    return dates


def window_from(anchor: date, months: int, *, forward: bool) -> list[date]:
    """Месяцы окна от границы: вперёд для точки А, назад для точки Б.

    Публичная, потому что окно спрашивают снаружи классификации: кейс рисует
    его на кривой, чтобы было видно, откуда взялось число таблицы. Считать эту
    арифметику второй раз в рисовальщике значило бы развести два экземпляра
    одного правила (урок L29).
    """
    direction = 1 if forward else -1
    return sorted(_shift(anchor, direction * offset) for offset in range(months))


def _window_forward(anchor: date, months: int) -> list[date]:
    return window_from(anchor, months, forward=True)


def _window_backward(anchor: date, months: int) -> list[date]:
    return window_from(anchor, months, forward=False)


def _shift(anchor: date, months: int) -> date:
    total = anchor.year * 12 + (anchor.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)
