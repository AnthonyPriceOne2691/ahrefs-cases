"""Ось периодов: риски под каждым месяцем и подписи, которые человек узнаёт.

Отдельно от `charts`, потому что ось — своё правило, а не деталь кривой: шаг
подписей берётся из лестницы узнаваемых, а последний период подписывается
всегда. Координаты приходят готовыми — где стоит месяц, знает рисунок.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date

from ahrefs_cases.export.labels import INK, Mark, text

LABEL_WIDTH = 26.0
"""Место под подпись «01.24» вместе с зазором, в единицах холста."""

_NICE_STEPS = (1, 2, 3, 6, 12)
"""Шаги подписей, которые человек узнаёт: месяц, два, квартал, полгода, год."""

MUTED = "#898781"
WORKS = "#1c5cab"
"""Цвет отметок периода работ — пунктиров «старт работ» и «конец работ»."""
"""Цвет оси: подписи и риски приглушены — ось не спорит с кривой."""


def month_number(month: date) -> int:
    """Номер календарного месяца с непрерывным отсчётом через границу года."""
    return month.year * 12 + month.month - 1


def calendar_axis(first: date, last: date, step: int) -> list[date]:
    """Все деления между краями рисунка, включая периоды без измерений."""
    return [
        date(number // 12, number % 12 + 1, 1)
        for number in range(month_number(first), month_number(last) + 1, step)
    ]


def label_step(count: int, room_width: float, *, period_months: int | None = None) -> int:
    """Через сколько календарных делений подписывать ось.

    На шкале с пропусками period_months задаёт размер деления. Подписи идут
    через месяц, квартал или год. Непрерывные ряды сохраняют прежнюю раскладку.

    Прежде шаг считался как «примерно пять подписей на ось»
    (`round(len(months) / 4)`), и на восемнадцати месяцах выходил каждый
    четвёртый: 01.24, 05.24, 09.24… Такой ритм не читается ни как месяц, ни как
    квартал — владелец так и сказал: «стоит месяц, а снизу не месяц» (15.09.2026).

    Теперь шаг берётся из лестницы узнаваемых (1, 2, 3, 6, 12) — наименьший, чей
    ряд подписей влезает по ширине. На восемнадцати месяцах это каждый второй,
    на трёх годах — полугодие.
    """
    room = max(1, int(room_width // LABEL_WIDTH))
    if period_months is not None:
        if count <= room:
            return 1
        if period_months == 1 and count <= 3 * room:
            return 3
        return 12 // period_months
    for step in _NICE_STEPS:
        if -(-count // step) <= room:
            return step
    return max(1, -(-count // room))


def month_ticks(xs: Sequence[float], step: int, *, base: float) -> str:
    """Короткая риска под КАЖДЫМ месяцем, подписанные — длиннее.

    Подписей на оси меньше, чем месяцев: они не влезают. Без рисок месяцы между
    подписями не видно вовсе — владелец так и сказал: «81 месяц, потом 10, потом
    12-й, а 9 и 11-й как будто и не видны» (15.09.2026). Риска возвращает им
    место на оси, не занимая ширины подписи.
    """
    return "".join(
        f'<line x1="{x:.1f}" y1="{base:.1f}" '
        f'x2="{x:.1f}" y2="{base + (4.5 if index % step == 0 else 2.5):.1f}" '
        f'stroke="{MUTED}" stroke-width="{0.9 if index % step == 0 else 0.6}" opacity="0.7"/>'
        for index, x in enumerate(xs)
    )


def month_labels(
    months: Sequence[date], xs: Sequence[float], *, baseline: float, step: int | None = None
) -> str:
    """Подписи оси. Последний месяц подписан ВСЕГДА.

    Без него ось обрывалась молча: конец кривой подписан значением (83 184), а
    каким месяцем — нет, и период приходилось достраивать в уме. Если ближайшая
    подпись слева мешает последней, она уступает: две налезающие подписи хуже
    одной.
    """
    if not months:
        return ""
    at = dict(zip(months, xs, strict=True))
    step = step or label_step(len(months), xs[-1] - xs[0] if len(xs) > 1 else LABEL_WIDTH)
    shown = [month for index, month in enumerate(months) if index % step == 0]
    last = months[-1]
    if shown and shown[-1] != last:
        if at[last] - at[shown[-1]] < LABEL_WIDTH:
            shown.pop()
        shown.append(last)
    return "".join(
        text(
            at[month],
            baseline,
            f"{month.month:02d}.{month.year % 100:02d}",
            size=7.5,
            fill=MUTED,
            anchor="middle",
        )
        for month in shown
    )


def window_band(
    at: Mapping[date, float],
    window: Sequence[date],
    label: str,
    *,
    top: float,
    height: float,
    field: float,
) -> str:
    """Окно, по которому усреднена точка А или Б.

    Показывается, потому что число вердикта — среднее по окну, а не месяц: без
    полосы человек ищет его на кривой как отдельную точку.

    После свёртки в кварталы и годы окно раздувается до целого периода. Шире
    трети поля полоса перестаёт значить «здесь усреднено» — на годовом шаге она
    закрывала рисунок целиком (`client-09.example`, 16.09.2026), — и остаётся одна
    буква у кромки.
    """
    present = [month for month in window if month in at]
    if not present:
        return ""
    left = at[present[0]]
    width = max(at[present[-1]] - left, 3.0)
    letter = text(
        left + width / 2, top - 6, label, size=8, fill=MUTED, anchor="middle", weight="700"
    )
    if width > field / 3:
        return letter
    return (
        f'<rect x="{left:.1f}" y="{top}" width="{width:.1f}" '
        f'height="{height:.1f}" fill="{INK}" opacity="0.05"/>' + letter
    )


def after_end_shade(
    at: Mapping[date, float], period_end: date | None, *, top: float, height: float, right: float
) -> str:
    """Месяцы после конца работ приглушены, как месяцы до старта (Z75, M212).

    Точка Б через N мес. после конца работ мерит эффект кампании, но это уже не месяцы
    работ, и рисунок отличает их тем же приёмом, что месяцы до старта, — зеркально ему: от
    первого месяца после конца работ до правого края поля.
    """
    after = [month for month in at if period_end is not None and month > period_end]
    if not after:
        return ""
    left = at[min(after)]
    return (
        f'<rect x="{left:.1f}" y="{top}" width="{right - left:.1f}" '
        f'height="{height:.1f}" fill="{INK}" opacity="0.04"/>'
    )


def end_mark(
    at: Mapping[date, float], period_end: date | None, *, top: float, bottom: float
) -> tuple[str, Mark | None]:
    """Пунктир «конец работ» на последнем месяце работ — как «старт работ» на первом (M212).

    Только когда ось заходит за конец работ (точка Б после него, Z75): у версии без сдвига
    рисунок прежний. Внутри шкалы конец работ сохраняет своё место даже без измерения.
    За пределами шкалы пунктира нет. Подпись — строкой ниже «старт работ»:
    на коротком периоде они встали бы рядом, а столкновение принадлежит паре.
    """
    if period_end is None or period_end not in at or max(at) <= period_end:
        return "", None
    x = at[period_end]
    mark = Mark(x + 7, top + 15, "конец работ", size=8, anchor="start", fill=WORKS)
    return (
        f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{bottom:.1f}" '
        f'stroke="{WORKS}" stroke-width="1" stroke-dasharray="3 2.5"/>'
        f'<circle cx="{x:.1f}" cy="{top + 2}" r="6" fill="{WORKS}" opacity="0.12"/>'
        f'<circle cx="{x:.1f}" cy="{top + 2}" r="2.6" fill="{WORKS}"/>' + mark.draw(mark.y),
        mark,
    )
