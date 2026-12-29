"""Точка Б каждой метрики совпадает с последним узлом её кривой."""

from __future__ import annotations

from datetime import date
from xml.etree import ElementTree

from ahrefs_cases.cases.model import CaseSeries
from ahrefs_cases.classify.points import KW_TOP10
from ahrefs_cases.export.charts import SUBJECT_COLORS, curve_blocks, curves_svg
from ahrefs_cases.storage._enums import Metric

_MONTHS = tuple(date(2025, month, 1) for month in range(1, 5))
_TOP3 = Metric.KW_TOP3.value
_FULL = CaseSeries(_TOP3, tuple(zip(_MONTHS, (10.0, 20.0, 30.0, 40.0), strict=True)))


def _check_mark(
    root: ElementTree.Element, subject: str, expected_x: float, body: str, *, command: str = "L"
) -> None:
    color = SUBJECT_COLORS[subject]
    (circle,) = [node for node in root.findall("{*}circle") if node.get("stroke") == color]
    (line,) = [
        node
        for node in root.findall("{*}path")
        if node.get("stroke") == color and node.get("stroke-width") == "2.4"
    ]
    x = float(circle.attrib["cx"])
    y = float(circle.attrib["cy"])
    assert x == expected_x
    assert line.attrib["d"].endswith(f"{command}{x:.1f},{y:.1f}")

    (label,) = [
        node
        for node in root.findall("{*}text")
        if node.get("font-size") == "10" and node.text == body
    ]
    anchor = label.attrib["text-anchor"]
    assert anchor in {"start", "end"}
    label_x = float(label.attrib["x"])
    assert label_x == (x + 8 if anchor == "start" else x - 8)
    width = len(body) * 5.8
    left = label_x - width if anchor == "end" else label_x
    assert left >= 0
    assert left + width <= float(root.attrib["viewBox"].split()[2])
    assert 22 <= float(label.attrib["y"]) <= 185


def test_short_series_marks_its_last_measured_month() -> None:
    # Февраль пропущен. Март остаётся третьим месяцем общей оси из четырёх.
    short = CaseSeries(KW_TOP10, ((_MONTHS[0], 100.0), (_MONTHS[2], 180.0)))
    blocks = curve_blocks(
        [short, _FULL],
        period_start=_MONTHS[0],
        window_b=_MONTHS[2:],
        point_b={KW_TOP10: 175.0, _TOP3: 35.0},
    )
    (block,) = blocks
    root = ElementTree.fromstring(block["svg"])
    # Координаты рассчитаны отдельно по ширине поля 296 и левому отступу 62.
    # Март после пропущенного февраля начинает отдельный участок.
    _check_mark(root, KW_TOP10, 259.3, "175", command="M")
    (short_path,) = [
        node
        for node in root.findall("{*}path")
        if node.get("stroke") == SUBJECT_COLORS[KW_TOP10] and node.get("stroke-width") == "2.4"
    ]
    assert short_path.attrib["d"] == "M62.0,101.6 M259.3,42.8"
    assert not any(node.get("fill", "").startswith("url(") for node in root)
    _check_mark(root, _TOP3, 358.0, "35")
    months = [node.text for node in root.findall("{*}text") if node.get("font-size") == "7.5"]
    assert months == ["01.25", "02.25", "03.25", "04.25"]


def test_independent_gaps_keep_zero_and_both_verdict_marks() -> None:
    """У двух метрик разные края и пропуски на одной заполненной шкале."""
    months = tuple(date(2025, month, 1) for month in range(1, 7))
    first = CaseSeries(
        KW_TOP10,
        ((months[0], 5.0), (months[1], 0.0), (months[3], 20.0), (months[4], 15.0)),
    )
    second = CaseSeries(
        _TOP3,
        ((months[1], 8.0), (months[2], 5.0), (months[4], 10.0), (months[5], 12.0)),
    )
    (block,) = curve_blocks(
        [first, second],
        period_start=months[0],
        window_a=months[:2],
        window_b=months[-2:],
        point_a={KW_TOP10: 10.0, _TOP3: 0.0},
        point_b={KW_TOP10: 0.0, _TOP3: 15.0},
    )
    root = ElementTree.fromstring(block["svg"])
    paths = root.findall("{*}path")
    strokes = [node for node in paths if node.get("stroke-width") == "2.4"]
    assert [node.attrib["d"] for node in strokes] == [
        "M62.0,109.5 L121.2,180.0 M239.6,38.9 L298.8,180.0",
        "M121.2,180.0 L180.4,144.7 M298.8,109.5 L358.0,74.2",
    ]
    fills = [node for node in paths if node.get("fill", "").startswith("url(")]
    assert [node.get("fill") for node in fills] == [f"url(#curve-fill-{KW_TOP10})"] * 2
    assert [node.get("d") for node in fills] == [
        "M62.0,109.5 L121.2,180.0 L121.2,180.0 L62.0,180.0 Z",
        "M239.6,38.9 L298.8,180.0 L298.8,180.0 L239.6,180.0 Z",
    ]
    for subject, expected in (
        (KW_TOP10, [("62.0", "109.5"), ("298.8", "180.0")]),
        (_TOP3, [("121.2", "180.0"), ("358.0", "74.2")]),
    ):
        marks = [
            (node.get("cx"), node.get("cy"))
            for node in root.findall("{*}circle")
            if node.get("stroke") == SUBJECT_COLORS[subject]
        ]
        assert marks == expected


def test_point_a_preserves_zero_before_work_and_gap_after_window() -> None:
    """Январь предшествует работам. Среднее февраля и марта отмечается в феврале."""
    jan, feb, mar, apr, may, jun = (date(2025, month, 1) for month in range(1, 7))
    subject = Metric.ORG_TRAFFIC.value
    item = CaseSeries(subject, ((jan, 0.0), (feb, 10.0), (mar, 30.0), (may, 40.0), (jun, 60.0)))
    (block,) = curve_blocks(
        [item],
        period_start=feb,
        period_end=jun,
        window_a=(feb, mar),
        window_b=(may, jun),
        point_a={subject: 20.0},
        point_b={subject: 50.0},
    )
    root = ElementTree.fromstring(block["svg"])
    paths = root.findall("{*}path")
    (stroke,) = [node for node in paths if node.get("stroke-width") == "2.4"]
    first = "M62.0,180.0 L121.2,133.0 L180.4,109.5"
    second = "M298.8,86.0 L358.0,62.4"
    assert stroke.get("d") == f"{first} {second}"
    fills = [node.get("d") for node in paths if node.get("fill", "").startswith("url(")]
    assert fills == [
        f"{first} L180.4,180.0 L62.0,180.0 Z",
        f"{second} L358.0,180.0 L298.8,180.0 Z",
    ]
    marks = [
        (node.get("cx"), node.get("cy"))
        for node in root.findall("{*}circle")
        if node.get("stroke") == SUBJECT_COLORS[subject]
    ]
    assert marks == [("121.2", "133.0"), ("358.0", "62.4")]
    labels = [node.text for node in root.findall("{*}text") if node.get("font-size") == "10"]
    assert labels == ["20", "50"]
    assert apr not in dict(item.points)
    assert dict(item.points)[jan] == 0.0


def test_point_a_without_measurement_in_window_preserves_history() -> None:
    jan, feb, mar, apr = _MONTHS
    item = CaseSeries(_TOP3, ((jan, 0.0), (mar, 10.0), (apr, 20.0)))
    original = curves_svg([item], period_start=feb, window_a=(feb,))
    svg = curves_svg([item], period_start=feb, window_a=(feb,), point_a={_TOP3: 100.0})
    assert svg == original
    root = ElementTree.fromstring(svg)
    (stroke,) = [node for node in root.findall("{*}path") if node.get("stroke-width") == "2.4"]
    assert stroke.get("d") == "M62.0,180.0 M259.3,109.5 L358.0,38.9"
    assert not any(
        node.get("stroke") == SUBJECT_COLORS[_TOP3] for node in root.findall("{*}circle")
    )


def test_one_month_does_not_create_a_curve_or_mark() -> None:
    single = CaseSeries(KW_TOP10, ((_MONTHS[2], 175.0),))
    single_svg = curves_svg(
        [single],
        period_start=_MONTHS[0],
        window_b=_MONTHS[2:],
        point_b={KW_TOP10: 175.0},
    )
    assert single_svg == ""
    svg = curves_svg(
        [single, _FULL],
        period_start=_MONTHS[0],
        window_b=_MONTHS[2:],
        point_b={KW_TOP10: 175.0, _TOP3: 35.0},
    )
    root = ElementTree.fromstring(svg)
    assert not any(node.get("stroke") == SUBJECT_COLORS[KW_TOP10] for node in root)
    assert not any(node.text == "175" for node in root.findall("{*}text"))
    _check_mark(root, _TOP3, 358.0, "35")


def test_full_series_keeps_last_mark_and_long_label_inside_canvas() -> None:
    svg = curves_svg(
        [_FULL],
        period_start=_MONTHS[0],
        window_b=_MONTHS[-1:],
        point_b={_TOP3: 123_456_789.0},
    )
    root = ElementTree.fromstring(svg)
    _check_mark(root, _TOP3, 358.0, "123\u00a0456\u00a0789")
