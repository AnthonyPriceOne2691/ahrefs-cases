"""Градиент и контур заливки под первой кривой SVG для карточки и PDF."""

from __future__ import annotations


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


def gradient_fill(subject: str, line: str, left: float, right: float, base: float) -> str:
    """Замкнуть измеренную линию на основании графика и применить её градиент."""
    return (
        f'<path d="{line} L{right:.1f},{base:.1f} L{left:.1f},{base:.1f} Z" '
        f'fill="url(#curve-fill-{subject})" opacity="0.55"/>'
    )
