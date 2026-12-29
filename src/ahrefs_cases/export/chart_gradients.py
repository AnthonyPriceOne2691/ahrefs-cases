"""Градиент и контур заливки под первой кривой SVG для карточки и PDF."""

from __future__ import annotations

from collections.abc import Sequence


def curve_gradient(subject: str, color: str, surface: str) -> str:
    """Переход от цвета метрики к цвету полотна с непрозрачными стопами.

    Идентификатор зависит от метрики, поскольку карточка объединяет два рисунка (Z76).
    """
    return (
        f'<linearGradient id="curve-fill-{subject}" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="{color}" stop-opacity="1"/>'
        f'<stop offset="100%" stop-color="{surface}" stop-opacity="1"/>'
        "</linearGradient>"
    )


def curve_paths(
    subject: str,
    coords: Sequence[tuple[int, float, float]],
    color: str,
    base: float,
    *,
    filled: bool,
) -> tuple[str, str]:
    """Разделить измерения по соседству делений общей календарной шкалы.

    Каждый ряд проходит шкалу независимо. Один путь с несколькими началами
    задаёт все обводки, а каждый участок заливки имеет собственное основание.
    """
    runs: list[list[tuple[float, float]]] = []
    previous: int | None = None
    for position, x, y in coords:
        if previous is None or position != previous + 1:
            runs.append([])
        runs[-1].append((x, y))
        previous = position

    lines: list[str] = []
    fills: list[str] = []
    dots: list[str] = []
    for run in runs:
        line = " ".join(
            f"{'M' if index == 0 else 'L'}{x:.1f},{y:.1f}" for index, (x, y) in enumerate(run)
        )
        lines.append(line)
        if len(run) == 1:
            # Команда M сама по себе не оставляет видимого следа в SVG.
            x, y = run[0]
            dots.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="1.2" fill="{color}"/>')
        elif filled:
            fills.append(gradient_fill(subject, line, run[0][0], run[-1][0], base))
    return " ".join(lines), "".join(fills + dots)


def gradient_fill(subject: str, line: str, left: float, right: float, base: float) -> str:
    """Замкнуть измеренную линию на основании графика и применить её градиент."""
    return (
        f'<path d="{line} L{right:.1f},{base:.1f} L{left:.1f},{base:.1f} Z" '
        f'fill="url(#curve-fill-{subject})" opacity="0.55"/>'
    )
