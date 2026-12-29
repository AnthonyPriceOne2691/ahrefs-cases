"""Кривые кейса: ряды, геометрия SVG и лист с двумя графиками.

Примеры приёмки поставки `case-charts`: E1 (дыра не интерполируется), E2
(помесячный топ-10), E3 (некупленная метрика), E4 (отметка старта), E5 (окна А
и Б), E6 (расхождение последнего месяца и точки Б видно), E7 (кириллица), E8
(градиент), E9 (лист остаётся одностраничным), E10 (детерминированность).

Вид графика выбран владельцем из двух собранных прототипов: плоские данные,
объём даёт оформление. Тесты держат не красоту, а то, на чём она стоит, —
что кривая рисуется по измеренным месяцам и не врёт про шкалу.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from itertools import combinations, pairwise
from pathlib import Path
from xml.etree import ElementTree

import pytest
from dateutil.relativedelta import relativedelta
from tests.sheet_pages import sheet_pages

from ahrefs_cases.cases.builder import VerdictView, build_case
from ahrefs_cases.cases.model import CaseSeries
from ahrefs_cases.classify.points import KW_TOP10, Point
from ahrefs_cases.export import pdf_renderer
from ahrefs_cases.export.charts import SUBJECT_COLORS, curve_blocks, curves_svg
from ahrefs_cases.export.grouping import Grouping
from ahrefs_cases.export.html_renderer import render_html
from ahrefs_cases.storage._enums import Group, Metric
from ahrefs_cases.storage.models.project import Project

START = date(2025, 3, 1)
END = date(2026, 2, 1)


def _months(count: int, first: date = date(2025, 1, 1)) -> list[date]:
    return [
        date(first.year + (first.month - 1 + i) // 12, (first.month - 1 + i) % 12 + 1, 1)
        for i in range(count)
    ]


def _series(subject: str, values: list[float], months: list[date] | None = None) -> CaseSeries:
    months = months or _months(len(values))
    return CaseSeries(subject=subject, points=tuple(zip(months, values, strict=True)))


def _project(**overrides: object) -> Project:
    fields: dict[str, object] = {
        "id": 1,
        "domain": "example.com",
        "period_start": START,
        "period_end": END,
        "niche": "fintech",
        "geo": "US",
        "service_type": "seo",
        "client": "Acme",
        "owner": "i.petrov",
        "publishable": True,
        "work_volume": 10,
        "notes": "",
    }
    fields.update(overrides)
    return Project(**fields)


def _verdict(months_used: int = 3) -> VerdictView:
    point = lambda at: Point(  # noqa: E731 — короткая фабрика точки, не логика
        at=at, values={Metric.ORG_TRAFFIC: 1000.0}, derived={}, months_used=months_used
    )
    return VerdictView(
        group=Group.GOOD, ruleset_version="2026-09-A", point_a=point(START), point_b=point(END)
    )


def _label_x(svg: str, text: str) -> tuple[float, str]:
    """Координата и выравнивание подписи с заданным текстом.

    Тег ищется целиком, а атрибуты разбираются из него: одним выражением с
    необязательной группой `text-anchor` ловится «start» всегда — жадный
    `[^>]*` съедает атрибут раньше, чем до него дойдёт очередь.
    """
    # Тот же текст бывает и на оси Y — подпись значения отличается кеглем 10.
    matches = [
        found.group(1)
        for found in re.finditer(rf"<text ([^>]*)>{re.escape(text)}</text>", svg)
        if 'font-size="10"' in found.group(1)
    ]
    assert matches, f"подписи {text!r} кеглем 10 нет в рисунке"
    attributes = matches[0]
    x = re.search(r'x="([\d.]+)"', attributes)
    anchor = re.search(r'text-anchor="(\w+)"', attributes)
    assert x, "у подписи нет координаты"
    return float(x.group(1)), anchor.group(1) if anchor else "start"


def test_long_value_label_stays_inside_the_frame() -> None:
    """Подпись точки Б не уезжает за край рисунка.

    Найдено глазами на готовом PDF: у `ahrefs.com` величина семизначная, и
    «3 596 464» превратилось в «3 596 46…». В разметке обрезания нет — режет
    `viewBox` при растеризации, поэтому проверяется геометрия (класс L84).
    """
    months = _months(3)
    svg = curves_svg(
        [_series("org_traffic", [900_000.0, 2_000_000.0, 3_596_464.0], months)],
        period_start=months[0],
        window_b=months[-1:],
        point_b={"org_traffic": 3_596_464.0},
    )

    x, anchor_kind = _label_x(svg, "3\u00a0596\u00a0464")

    # Справа места нет — подпись переходит на другую сторону отметки, но
    # остаётся целиком внутри `viewBox`: срезает её растеризация, а не разметка.
    width = len("3 596 464") * 5.8
    left = x - width if anchor_kind == "end" else x
    assert left >= 0.0 and left + width <= 420.0, "подпись вышла за холст"


def test_missing_month_is_not_interpolated() -> None:
    """E1: кривая рисуется по измеренным месяцам, без сглаживания и подстановок."""
    months = _months(6)
    del months[2]
    svg = curves_svg(
        [_series("org_traffic", [10.0, 20.0, 40.0, 50.0, 60.0], months)], period_start=months[0]
    )

    paths = ElementTree.fromstring(svg).findall("{*}path")
    strokes = [node.attrib["d"] for node in paths if node.get("fill") == "none"]
    # Четвёртый отрезок соединял февраль с апрелем через неизмеренный март.
    first = "M62.0,156.5 L121.2,133.0"
    second = "M239.6,86.0 L298.8,62.4 L358.0,38.9"
    assert strokes == [f"{first} {second}"] * 4
    assert strokes[0].count("L") == 3
    assert strokes[0].count("M") == 2
    assert "C" not in strokes[0]
    fills = [node.attrib["d"] for node in paths if node.get("fill", "").startswith("url(")]
    assert fills == [
        f"{first} L121.2,180.0 L62.0,180.0 Z",
        f"{second} L358.0,180.0 L239.6,180.0 Z",
    ]


def test_calendar_axis_preserves_missing_month_and_work_boundaries() -> None:
    """Строка 64. Март занимает место на оси даже без измерения."""
    months = _months(6)
    measured = [months[i] for i in (0, 1, 3, 4, 5)]
    item = _series("org_traffic", [10.0, 20.0, 40.0, 50.0, 60.0], measured)
    svg = curves_svg([item], period_start=months[2], period_end=months[4])
    root = ElementTree.fromstring(svg)
    lines = root.findall("{*}line")
    ticks = [float(node.attrib["x1"]) for node in lines if node.get("opacity") == "0.7"]
    assert ticks == [62.0, 121.2, 180.4, 239.6, 298.8, 358.0]
    labels = [node for node in root.findall("{*}text") if node.get("font-size") == "7.5"]
    assert [node.text for node in labels] == ["01.25", "02.25", "03.25", "04.25", "05.25", "06.25"]
    assert [float(node.attrib["x"]) for node in labels] == ticks
    boundaries = [float(node.attrib["x1"]) for node in lines if node.get("stroke-dasharray")]
    assert boundaries == [180.4, 298.8]
    assert "старт работ" in svg
    assert "конец работ" in svg
    paths = root.findall("{*}path")
    (stroke,) = [node for node in paths if node.get("stroke-width") == "2.4"]
    xs = [float(x) for x in re.findall(r"[ML]([\d.]+),", stroke.attrib["d"])]
    assert xs == [62.0, 121.2, 239.6, 298.8, 358.0]
    assert xs[2] - xs[1] == pytest.approx(2 * (xs[1] - xs[0]))


@pytest.mark.parametrize(
    ("grouping", "dates", "expected"),
    [
        (
            Grouping.MONTH,
            [date(2024, 11, 1), date(2025, 1, 1), date(2025, 2, 1)],
            ["11.24", "12.24", "01.25", "02.25"],
        ),
        (
            Grouping.QUARTER,
            [date(2024, 10, 1), date(2025, 4, 1), date(2025, 7, 1)],
            ["10.24", "01.25", "04.25", "07.25"],
        ),
        (
            Grouping.YEAR,
            [date(2023, 1, 1), date(2025, 1, 1), date(2026, 1, 1)],
            ["01.23", "01.24", "01.25", "01.26"],
        ),
    ],
)
def test_calendar_axis_keeps_empty_period_across_years(
    grouping: Grouping, dates: list[date], expected: list[str]
) -> None:
    item = _series("org_traffic", [10.0, 20.0, 30.0], dates)
    (block,) = curve_blocks([item], period_start=dates[0], grouping=grouping)
    root = ElementTree.fromstring(block["svg"])
    labels = [node for node in root.findall("{*}text") if node.get("font-size") == "7.5"]
    assert [node.text for node in labels] == expected
    assert [float(node.attrib["x"]) for node in labels] == [62.0, 160.7, 259.3, 358.0]
    paths = root.findall("{*}path")
    (stroke,) = [node for node in paths if node.get("stroke-width") == "2.4"]
    assert re.findall(r"[ML]([\d.]+),", stroke.attrib["d"]) == ["62.0", "259.3", "358.0"]
    assert stroke.attrib["d"] == "M62.0,133.0 M259.3,86.0 L358.0,38.9"
    fills = [node.attrib["d"] for node in paths if node.get("fill", "").startswith("url(")]
    assert fills == ["M259.3,86.0 L358.0,38.9 L358.0,180.0 L259.3,180.0 Z"]
    (dot,) = [node for node in root.findall("{*}circle") if node.get("r") == "1.2"]
    assert (dot.get("cx"), dot.get("cy")) == ("62.0", "133.0")


@pytest.mark.parametrize(
    ("count", "grouping", "expected"),
    [
        (13, Grouping.MONTH, ["01.25", "04.25", "07.25", "10.25", "01.26"]),
        (37, Grouping.MONTH, ["01.25", "01.26", "01.27", "01.28"]),
        (37, Grouping.QUARTER, ["01.25", "01.26", "01.27", "01.28"]),
    ],
)
def test_sparse_axis_uses_calendar_label_intervals(
    count: int, grouping: Grouping, expected: list[str]
) -> None:
    """Пропуск на длинной шкале сохраняет календарный шаг подписей и рисок."""
    months = _months(count)
    if grouping is Grouping.QUARTER:
        del months[3:6]
    else:
        del months[2]
    item = _series("org_traffic", [100.0] * len(months), months)
    (block,) = curve_blocks([item], period_start=months[0], grouping=grouping)
    root = ElementTree.fromstring(block["svg"])
    labels = [node for node in root.findall("{*}text") if node.get("font-size") == "7.5"]
    assert [node.text for node in labels] == expected
    ticks = [node for node in root.findall("{*}line") if node.get("opacity") == "0.7"]
    assert len(ticks) == (13 if grouping is Grouping.QUARTER else count)
    major = [node.attrib["x1"] for node in ticks if node.get("stroke-width") == "0.9"]
    assert major == [node.attrib["x"] for node in labels]
    assert not _collisions(block["svg"])


def test_dense_axis_keeps_previous_two_month_label_interval() -> None:
    months = _months(13)
    item = _series("org_traffic", [100.0] * len(months), months)
    svg = curves_svg([item], period_start=months[0])
    assert [box.body for box in _boxes(svg) if box.size == 7.5] == [
        "01.25",
        "03.25",
        "05.25",
        "07.25",
        "09.25",
        "11.25",
        "01.26",
    ]


def test_calendar_axis_preserves_dense_series_geometry() -> None:
    months = _months(4, date(2024, 11, 1))
    item = _series("org_traffic", [0.0, 10.0, 20.0, 10.0], months)
    svg = curves_svg([item], period_start=months[0], period_end=months[-1])
    root = ElementTree.fromstring(svg)
    paths = root.findall("{*}path")
    (stroke,) = [node for node in paths if node.get("stroke-width") == "2.4"]
    assert stroke.attrib["d"] == "M62.0,180.0 L160.7,109.5 L259.3,38.9 L358.0,109.5"
    assert [box.body for box in _boxes(svg) if box.size == 7.5] == [
        "11.24",
        "12.24",
        "01.25",
        "02.25",
    ]
    assert "конец работ" not in svg


def test_monthly_top10_needs_both_buckets() -> None:
    """E2: месяц с одной корзиной пропускается, а не считается половиной."""
    months = _months(3)
    series = {
        Metric.KW_TOP3: dict(zip(months, [10.0, 11.0, 12.0], strict=True)),
        Metric.KW_TOP4_10: {months[0]: 20.0, months[2]: 24.0},
    }
    case = build_case(_project(), _verdict(), series)

    by_subject = {item.subject: item for item in case.series}
    assert by_subject[KW_TOP10].points == ((months[0], 30.0), (months[2], 36.0))


def test_metric_never_bought_draws_nothing() -> None:
    """E3: пустые оси сказали бы «роста не было» (урок L30)."""
    assert curves_svg([], period_start=START) == ""
    assert curves_svg([_series("org_traffic", [10.0])], period_start=START) == ""


def test_start_of_works_is_marked_and_earlier_months_are_dimmed() -> None:
    """E4: отметка «старт работ» — требование ТЗ, а не украшение."""
    months = _months(6)
    svg = curves_svg(
        [_series("org_traffic", [10.0, 12.0, 14.0, 18.0, 22.0, 26.0], months)],
        period_start=months[2],
    )

    assert "старт работ" in svg
    assert 'opacity="0.04"' in svg  # приглушённые месяцы до старта


def test_windows_of_points_a_and_b_are_shown() -> None:
    """E5 и E6: последний месяц кривой не равен точке Б, и кейс это показывает.

    Точка Б — среднее по окну, последний месяц — одно измерение. Рядом на листе
    без окна это читается как ошибка в одном из двух чисел.
    """
    months = _months(6)
    svg = curves_svg(
        [_series("org_traffic", [10.0, 12.0, 14.0, 18.0, 22.0, 26.0], months)],
        period_start=months[1],
        window_a=months[1:3],
        window_b=months[-2:],
    )

    assert svg.count('opacity="0.05"') == 2
    assert ">А</text>" in svg
    assert ">Б</text>" in svg


def test_every_text_carries_an_explicit_font() -> None:
    """E7: без `font-family` WeasyPrint расставляет кириллицу по буквам (L43)."""
    svg = curves_svg([_series("org_traffic", [10.0, 20.0, 30.0])], period_start=START)

    texts = re.findall(r"<text[^>]*>", svg)
    assert texts
    assert all("font-family=" in tag for tag in texts)


def test_gradient_stops_are_opaque() -> None:
    """E8: `stop-opacity` меньше единицы гасит заливку в PDF целиком (L43)."""
    svg = curves_svg([_series("org_traffic", [10.0, 20.0, 30.0])], period_start=START)

    assert 'fill="url(#curve-fill-org_traffic)"' in svg
    assert svg.count('stop-opacity="1"') == 2
    assert SUBJECT_COLORS["org_traffic"] in svg


def test_case_with_two_charts_still_fits_one_page(tmp_path: Path) -> None:
    """E9 и M36: две кривые не уводят лист «Динамика» на вторую страницу (бриф — перед ним)."""
    months = _months(16, date(2024, 12, 1))
    case = build_case(
        _project(),
        _verdict(),
        {
            Metric.ORG_TRAFFIC: dict(
                zip(months, [1000.0 + 200 * i for i in range(16)], strict=True)
            ),
            Metric.KW_TOP3: dict(zip(months, [50.0 + i for i in range(16)], strict=True)),
            Metric.KW_TOP4_10: dict(zip(months, [120.0 + 3 * i for i in range(16)], strict=True)),
        },
    )

    html = render_html(case)
    rendered = pdf_renderer.render_pdf(case, output_dir=tmp_path)

    assert html.count("<svg") == 2
    assert "Динамика органического трафика" in html
    assert "Динамика позиций" in html
    assert sheet_pages(html) == 1
    assert rendered.pages > 1, "бриф идёт перед листом, документ не одностраничный"


def _print_selected_case(
    project_id: int, domain: str, traffic: tuple[int, ...], positions: tuple[int, ...]
) -> tuple[str, bytes]:
    """Собрать выбранный кейс и напечатать его целиком в памяти."""
    months = _months(4, START)
    project = _project(id=project_id, domain=domain, period_start=months[0], period_end=months[-1])
    rows = {Metric.ORG_TRAFFIC: traffic, Metric.KW_TOP3: positions}

    def point(index: int) -> Point:
        return Point(
            at=months[index],
            values={metric: float(values[index]) for metric, values in rows.items()},
            derived={},
            months_used=1,
        )

    verdict = VerdictView(
        group=Group.GOOD, ruleset_version="2026-09-A", point_a=point(0), point_b=point(-1)
    )
    series = {metric: dict(zip(months, values, strict=True)) for metric, values in rows.items()}
    case = build_case(project, verdict, series)
    assert case.domain == domain
    assert case.shown.start == months[0]
    assert case.shown.end == months[-1]
    assert {item.subject: dict(item.points) for item in case.series} == {
        metric.value: series[metric] for metric in rows
    }

    html = render_html(case)
    assert domain in html
    sheet = html.split("<!-- sheet -->", 1)[1]
    drawings = re.findall(r"<svg\b.*?</svg>", sheet, re.DOTALL)
    assert len(drawings) == 2
    for drawing in drawings:
        assert [box.body for box in _boxes(drawing) if box.size == 7.5] == [
            "03.25",
            "04.25",
            "05.25",
            "06.25",
        ]

    # Штатный загрузчик запрещает сеть. Без пути назначения PDF возвращается байтами.
    document = pdf_renderer.HTML(string=html, url_fetcher=pdf_renderer._DenyNetwork()).render()
    content = document.write_pdf(uncompressed_pdf=True)
    assert len(document.pages) > 1
    assert content.startswith(b"%PDF-")
    assert content.rstrip().endswith(b"%%EOF")
    return html, content


def _printed_curves(content: bytes) -> set[tuple[float, ...]]:
    """Высоты четырёх месячных узлов из векторных команд PDF.

    Ореол и линия повторяют один путь. Множество сохраняет каждую различную
    кривую, в том числе лишнюю, если она перешла из предыдущей печати.
    """
    paths = re.findall(
        rb"(?<!\S)62(?:\.0+)?\s+([\d.]+)\s+m\s+160\.70*\s+([\d.]+)\s+l\s+"
        rb"259\.30*\s+([\d.]+)\s+l\s+358(?:\.0+)?\s+([\d.]+)\s+l\b",
        content,
    )
    return {tuple(float(value) for value in path) for path in paths}


def test_second_pdf_keeps_only_selected_case_series_in_memory() -> None:
    """Строка 51. Одинаковые даты двух кейсов не делают их ряды общими."""
    first_html, first_pdf = _print_selected_case(
        1, "first-series.example", (1200, 2400, 1800, 3000), (40, 80, 120, 160)
    )
    second_html, second_pdf = _print_selected_case(
        2, "second-series.example", (4500, 2250, 9000, 7200), (90, 300, 120, 270)
    )

    assert "first-series.example" not in second_html
    assert "second-series.example" not in first_html
    first_sheet = first_html.split("<!-- sheet -->", 1)[1]
    second_sheet = second_html.split("<!-- sheet -->", 1)[1]
    assert [box.body for box in _boxes(first_sheet) if box.size == 10] == [
        "1\u00a0200",
        "3\u00a0000",
        "40",
        "160",
    ]
    assert [box.body for box in _boxes(second_sheet) if box.size == 10] == [
        "4\u00a0500",
        "7\u00a0200",
        "90",
        "270",
    ]
    assert "1\u00a0200" not in second_sheet
    assert "3\u00a0000" not in second_sheet
    assert first_pdf != second_pdf

    # Контрольные координаты заданы независимо от функций построения графиков.
    # Проверяем также внутренние месяцы, которые не подписаны числами на листе.
    first_lines = _printed_curves(first_pdf)
    second_lines = _printed_curves(second_pdf)
    assert first_lines == {(123.6, 67.1, 95.4, 38.9), (144.7, 109.5, 74.2, 38.9)}
    assert second_lines == {(109.5, 144.7, 38.9, 67.1), (137.7, 38.9, 123.6, 53.0)}
    assert first_lines.isdisjoint(second_lines)


def test_zero_axis() -> None:
    """Нулевой ряд остаётся на базовой линии с единственным делением шкалы."""
    months = _months(3, START)

    def scale(svg: str) -> list[str]:
        return [box.body for box in _boxes(svg) if box.size == 8 and box.right < 62]

    zero = curves_svg([_series("org_traffic", [0.0, 0.0, 0.0], months)], period_start=START)
    assert scale(zero) == ["0"]
    assert zero.count('<line x1="62.0" y1="180.0" x2="358.0" y2="180.0"') == 1
    assert 'd="M62.0,180.0 L210.0,180.0 L358.0,180.0" fill="none"' in zero

    normal = curves_svg([_series("org_traffic", [0.0, 10.0, 20.0], months)], period_start=START)
    assert scale(normal) == ["0", "10", "20"]
    assert 'd="M62.0,180.0 L210.0,109.5 L358.0,38.9" fill="none"' in normal


@pytest.mark.parametrize(
    ("point_a", "point_b", "expected"),
    [
        pytest.param(0.0, 10.0, "M62.0,180.0 L210.0,38.9 L358.0,109.5", id="zero-a"),
        pytest.param(5.0, 0.0, "M62.0,144.7 L210.0,38.9 L358.0,180.0", id="zero-b"),
    ],
)
def test_zero_verdict_endpoint_overrides_positive_month(
    point_a: float, point_b: float, expected: str
) -> None:
    """Нулевая точка вердикта остаётся на основании графика при ненулевом месяце."""
    months = _months(3, START)
    subject = "org_traffic"
    svg = curves_svg(
        [_series(subject, [5.0, 20.0, 10.0], months)],
        period_start=START,
        window_a=months[:1],
        window_b=months[-1:],
        point_a={subject: point_a},
        point_b={subject: point_b},
    )

    # Координаты рассчитаны отдельно для шкалы с максимумом 20 и основанием y=180.
    paths = ElementTree.fromstring(svg).findall("{*}path")
    (stroke,) = [path for path in paths if path.get("stroke-width") == "2.4"]
    assert stroke.get("d") == expected
    (fill,) = [path for path in paths if path.get("fill") == f"url(#curve-fill-{subject})"]
    assert fill.get("d") == f"{expected} L358.0,180.0 L62.0,180.0 Z"


def test_zero_fill_belongs_to_first_drawable_series() -> None:
    """Одиночное измерение пропускается, нулевой ряд сохраняет свою заливку."""
    months = _months(3, START)
    short = _series("org_traffic", [9000.0], months[:1])
    zero = _series("kw_top3", [0.0, 0.0, 0.0], months)
    other = _series(KW_TOP10, [0.0, 0.0, 0.0], months)
    line = "M62.0,180.0 L210.0,180.0 L358.0,180.0"

    for first, second in ((zero, other), (other, zero)):
        svg = curves_svg([short, first, second], period_start=START)
        root = ElementTree.fromstring(svg)
        (gradient,) = root.findall(".//{*}linearGradient")
        identifier = f"curve-fill-{first.subject}"
        assert gradient.get("id") == identifier
        stops = gradient.findall("{*}stop")
        assert [stop.get("offset") for stop in stops] == ["0%", "100%"]
        assert [stop.get("stop-opacity") for stop in stops] == ["1", "1"]
        assert stops[0].get("stop-color") == SUBJECT_COLORS[first.subject]
        (paper, *_) = root.findall("{*}rect")
        assert stops[1].get("stop-color") == paper.attrib["fill"]

        paths = root.findall("{*}path")
        (fill,) = [path for path in paths if path.get("fill", "").startswith("url(")]
        assert fill.get("fill") == f"url(#{identifier})"
        assert fill.get("opacity") == "0.55"
        assert fill.get("d") == f"{line} L358.0,180.0 L62.0,180.0 Z"
        strokes = [path for path in paths if path.get("stroke-width") == "2.4"]
        assert [path.get("d") for path in strokes] == [line, line]
        assert [path.get("stroke") for path in strokes] == [
            SUBJECT_COLORS[first.subject],
            SUBJECT_COLORS[second.subject],
        ]
        assert paths.index(fill) < paths.index(strokes[0])
        assert [box.body for box in _boxes(svg) if box.size == 8 and box.right < 62] == ["0"]


def test_curve_gradient_is_strictly_vertical() -> None:
    """Градиент идёт сверху вниз без горизонтального смещения."""
    series = _series("org_traffic", [5.0, 20.0, 10.0], _months(3, START))
    root = ElementTree.fromstring(curves_svg([series], period_start=START))
    (gradient,) = root.findall("{*}defs/{*}linearGradient")
    assert gradient.get("id") == "curve-fill-org_traffic"
    assert gradient.attrib["x1"] == gradient.attrib["x2"]
    assert gradient.attrib["y1"] == "0"
    assert gradient.attrib["y2"] == "1"
    paths = root.findall("{*}path")
    (fill,) = [path for path in paths if path.get("fill", "").startswith("url(")]
    assert fill.get("fill") == "url(#curve-fill-org_traffic)"


def test_gradient_closes_at_fractional_right_edge() -> None:
    """Правая граница заливки сохраняет дробную координату последнего измерения."""
    months = _months(4, START)
    first = _series(KW_TOP10, [5.0, 20.0, 10.0], months[:3])
    second = _series("kw_top3", [1.0, 2.0, 3.0, 4.0], months)
    root = ElementTree.fromstring(curves_svg([first, second], period_start=START))
    paths = root.findall("{*}path")
    (fill,) = [path for path in paths if path.get("fill", "").startswith("url(")]
    assert fill.get("fill") == f"url(#curve-fill-{KW_TOP10})"

    # На общей оси четырёх месяцев третья точка имеет x = 62 + 296 * 2 / 3.
    line = "M62.0,144.7 L160.7,38.9 L259.3,109.5"
    strokes = [path for path in paths if path.get("stroke-width") == "2.4"]
    assert strokes[0].get("d") == line
    assert fill.get("d") == f"{line} L259.3,180.0 L62.0,180.0 Z"


def test_gradient_closes_at_the_measured_edges_of_the_first_curve() -> None:
    months = _months(5, START)
    first = _series(KW_TOP10, [0.0, 20.0, 0.0], months[1:4])
    second = _series("kw_top3", [0.0, 0.0, 5.0, 0.0, 0.0], months)
    root = ElementTree.fromstring(curves_svg([first, second], period_start=START))
    paths = root.findall("{*}path")
    (fill,) = [path for path in paths if path.get("fill", "").startswith("url(")]
    assert fill.get("fill") == f"url(#curve-fill-{KW_TOP10})"
    assert fill.get("d") == "M136.0,180.0 L210.0,38.9 L284.0,180.0 L284.0,180.0 L136.0,180.0 Z"


def test_svg_is_deterministic() -> None:
    """E10: геометрия считается от данных, а не от порядка обхода."""
    series = [_series("org_traffic", [10.0, 20.0, 30.0])]
    assert curves_svg(series, period_start=START) == curves_svg(series, period_start=START)


def test_chart_carries_its_own_paper() -> None:
    """E1 и E2: рисунок несёт свою бумагу, а не полагается на чужую.

    Найдено тёмной темой веб-карточки: чернила выбраны под белый лист, заливка
    затухает в цвет полотна, а самого полотна в разметке не было — на тёмном
    фоне подписи значений сливались (урок L82).

    Проверяется, что подложка идёт **первой** (иначе она закроет кривые) и
    покрывает весь холст, включая подписи осей и легенду.
    """
    from ahrefs_cases.export.charts import SURFACE, curves_svg

    svg = curves_svg(
        [
            CaseSeries(
                subject=Metric.ORG_TRAFFIC.value,
                points=((date(2025, 1, 1), 10.0), (date(2025, 2, 1), 20.0)),
            )
        ],
        period_start=date(2025, 1, 1),
    )

    body = svg.split("</defs>", 1)[1]
    assert body.startswith("<rect"), "подложка обязана идти под всем остальным"
    assert f'fill="{SURFACE}"' in body
    # Холст 420×210: подложка меньше только на толщину рамки.
    assert 'width="419"' in body
    assert 'height="209"' in body


def test_empty_series_draw_no_paper() -> None:
    """E3: рядов нет — рисунка нет вовсе, подложка в одиночку не появляется."""
    from ahrefs_cases.export.charts import curves_svg

    assert curves_svg([], period_start=date(2025, 1, 1)) == ""


def test_axis_step_is_recognisable_and_the_last_month_is_named() -> None:
    """Подписи оси идут узнаваемым шагом, и конец периода назван.

    Владелец смотрел `ahrefs.com` на шаге «месяц» и увидел снизу 01.24, 05.24,
    09.24 — каждый четвёртый месяц: «стоит месяц, а снизу не месяц»
    (15.09.2026). Шаг считался как «примерно пять подписей на ось» и попадал в
    число, которое не читается ни как месяц, ни как квартал.

    Проверяется два свойства: шаг взят из лестницы узнаваемых (месяц, два,
    квартал, полгода, год) и последний месяц подписан — без него ось
    обрывалась молча, и период приходилось достраивать в уме.
    """
    months = [date(2024, 1, 1) + relativedelta(months=index) for index in range(18)]
    values = [1000.0 + index * 100 for index in range(18)]
    svg = curves_svg([_series("org_traffic", values, months)], period_start=months[0])

    # Сортировка по ВРЕМЕНИ, а не по паре (месяц, год): иначе январь 2025-го
    # встаёт между январём и мартом 2024-го, и шаг считается по мусору.
    ordered = sorted(
        date(2000 + int(year), int(month), 1)
        for month, year in re.findall(r">(\d{2})\.(\d{2})</text>", svg)
    )
    assert ordered, "подписей оси нет вовсе"

    # Первый и последний месяцы названы: это границы периода.
    assert ordered[0] == months[0]
    assert ordered[-1] == months[-1]
    gaps = {
        (later.year - earlier.year) * 12 + later.month - earlier.month
        for earlier, later in pairwise(ordered)
    }
    assert gaps <= {1, 2, 3, 6, 12}, f"шаг подписей не узнаётся: {sorted(gaps)}"


def test_point_a_is_marked_with_its_own_value() -> None:
    """Точка А подписана СВОИМ значением — средним по окну, а не месяцем.

    До 16.09.2026 рисунок выделял крайние месяцы, а таблица показывала средние
    по окну: у `client-02.example` в таблице «102 478», а на кривой «68 961», и это
    читалось как ошибка сервиса. Владелец: «зачем нам средние?» Средние нужны
    методу (один месяц-выброс иначе делает рост из ничего), поэтому рисунок
    стал показывать то же, что таблица (Z32).
    """
    months = _months(6)
    svg = curves_svg(
        [_series("org_traffic", [36980.0, 40000.0, 52000.0, 61000.0, 74000.0, 83184.0], months)],
        period_start=months[0],
        window_a=months[:2],
        window_b=months[-2:],
        point_a={"org_traffic": 38_490.0},
        point_b={"org_traffic": 78_592.0},
    )

    # Разряды разделены НЕРАЗРЫВНЫМ пробелом: поиск с обычным ничего не найдёт.
    assert "38\u00a0490" in svg, "точка А не подписана своим значением"
    assert "78\u00a0592" in svg, "точка Б не подписана своим значением"
    # Подпись точки А растёт ВЛЕВО: справа от её окна идёт сама кривая.
    left = re.search(r'<text[^>]*x="([\d.]+)"[^>]*text-anchor="end"[^>]*>38\u00a0490</text>', svg)
    assert left, "подпись точки А не прижата влево — значит может лечь на кривую"


def test_point_label_rounds_half_like_the_table() -> None:
    """M128: подпись точки на графике округляет половину так же, как таблица А → Б (Z63).

    Свой `round` графика округлял половину к чётному: точка 1000,5 была «1 000» на
    кривой и «1 001» в таблице того же листа и в карточке. Подпись теперь печатает
    тот же форматтер, что таблица (`cases.format.number`).
    """
    months = _months(6)
    svg = curves_svg(
        [_series("org_traffic", [990.0, 1011.0, 1200.0, 1300.0, 1400.0, 1500.0], months)],
        period_start=months[0],
        window_a=months[:2],
        window_b=months[-2:],
        point_a={"org_traffic": 1000.5},
        point_b={"org_traffic": 1450.5},
    )

    assert ">1\u00a0001</text>" in svg
    assert ">1\u00a0451</text>" in svg
    assert ">1\u00a0000</text>" not in svg


def test_every_month_gets_a_tick_even_without_a_label() -> None:
    """Под каждым месяцем — риска, даже если подписи у него нет.

    Подписей на оси меньше, чем месяцев: они не влезают. Без рисок месяцы между
    подписями не видно вовсе — «9 и 11-й как будто и не видны» (15.09.2026).
    """
    months = _months(12)
    svg = curves_svg(
        [_series("org_traffic", [float(i + 1) * 100 for i in range(12)])], period_start=months[0]
    )

    base = 210.0 - 30.0  # _HEIGHT - _BOTTOM
    ticks = re.findall(rf'<line[^>]*y1="{base:.1f}"[^>]*y2="(?:18[0-9]|1[89][0-9])[.\d]*"', svg)
    assert len(ticks) >= 12, f"рисок меньше, чем месяцев: {len(ticks)}"


# --- Z28: подписи не наслаиваются друг на друга -----------------------------
#
# Мерка здесь СВОЯ, а не взятая у рисовальщика: оракул, считающий ширину той же
# функцией, что и код, зеленеет вместе с ошибкой в ней. Знак Arial ужат до
# 0,52 кегля (у цифры 0,556, у пробела 0,278) — оценка снизу, чтобы тест ловил
# настоящие столкновения, а не законную тесноту.


@dataclass(frozen=True)
class _Box:
    """Место, которое подпись занимает на холсте."""

    left: float
    right: float
    top: float
    bottom: float
    body: str
    size: float

    def hits(self, other: _Box) -> bool:
        return (
            self.left < other.right
            and other.left < self.right
            and self.top < other.bottom
            and other.top < self.bottom
        )


def _boxes(svg: str) -> list[_Box]:
    """Прямоугольники всех подписей рисунка."""
    boxes = []
    for found in re.finditer(r"<text ([^>]*)>([^<]*)</text>", svg):
        attributes, body = found.group(1), found.group(2)
        x = float(re.search(r'x="(-?[\d.]+)"', attributes).group(1))
        y = float(re.search(r'y="(-?[\d.]+)"', attributes).group(1))
        size = float(re.search(r'font-size="([\d.]+)"', attributes).group(1))
        anchor = re.search(r'text-anchor="(\w+)"', attributes)
        kind = anchor.group(1) if anchor else "start"
        width = len(body) * 0.52 * size
        left = x - width if kind == "end" else x - width / 2 if kind == "middle" else x
        boxes.append(_Box(left, left + width, y - size * 0.72, y + size * 0.05, body, size))
    return boxes


def _collisions(svg: str) -> list[tuple[str, str]]:
    boxes = _boxes(svg)
    return [
        (first.body, second.body) for first, second in combinations(boxes, 2) if first.hits(second)
    ]


def _point_centres(svg: str) -> list[float]:
    """Центры отметок А и Б: к ним подписи обязаны остаться близко."""
    return [
        float(found.group(1))
        for found in re.finditer(r'<circle cx="[\d.]+" cy="([\d.]+)" r="3\.4"', svg)
    ]


def test_value_labels_of_two_curves_do_not_overlap() -> None:
    """Близкие величины двух кривых не садятся друг на друга.

    Показано владельцем 15.09.2026 на готовых кейсах (Z28): на графике позиций
    две кривые, обе подписи старта прижаты влево к одному `x`, и при близких
    значениях тексты сливались в кашу — «41 152» поверх «39 880». То же справа
    у конечных величин.
    """
    months = _months(8)
    top10 = _series(
        KW_TOP10, [41_152.0, 41_600, 42_000, 42_400, 42_900, 43_200, 43_400, 43_600], months
    )
    top3 = _series(
        "kw_top3", [39_880.0, 40_100, 40_500, 40_900, 41_400, 41_700, 41_900, 42_100], months
    )

    svg = curves_svg([top10, top3], period_start=months[0])

    assert not _collisions(svg), f"подписи наслаиваются: {_collisions(svg)}"


def test_value_label_does_not_land_on_the_axis_label() -> None:
    """Подпись старта и деление шкалы делят левое поле — и расходятся.

    Второй механизм Z28: величина в точке старта уходит влево (справа от точки
    идёт кривая), а там же стоят подписи шкалы. Когда точка старта оказывается
    на высоте линии сетки, два числа встают одно на другое.
    """
    months = _months(6)
    # Старт почти на половине шкалы: деление шкалы встаёт на ту же высоту, но
    # числа разные — наложение видно как каша, а не как одна подпись.
    series = _series("refdomains", [42_300.0, 43_500, 44_000, 60_000, 75_000, 86_000], months)

    svg = curves_svg([series], period_start=months[0])

    assert not _collisions(svg), f"подписи наслаиваются: {_collisions(svg)}"


def test_labels_stay_next_to_their_points_when_nobody_is_in_the_way() -> None:
    """Раскладка не двигает то, что и так стоит свободно.

    Страж от перегиба: разводить подписи, которым никто не мешает, значит
    отрывать число от его точки — рисунок соврал бы про то, где измерено.
    """
    months = _months(6)
    svg = curves_svg(
        [_series("org_traffic", [10_000.0, 20_000, 30_000, 45_000, 60_000, 90_000], months)],
        period_start=months[0],
        window_a=months[:1],
        window_b=months[-1:],
        point_a={"org_traffic": 10_000.0},
        point_b={"org_traffic": 90_000.0},
    )

    centres = _point_centres(svg)
    values = [
        box for box in _boxes(svg) if box.body in {"10\u00a0000", "90\u00a0000"} and box.size >= 9
    ]
    assert len(values) == 2, "подписаны обе точки"
    for box in values:
        baseline = box.bottom - box.size * 0.05
        assert any(abs(baseline - 3.5 - centre) < 0.2 for centre in centres), (
            f"подпись {box.body!r} уехала от своей точки без причины"
        )


def test_spread_labels_stay_close_to_their_points() -> None:
    """Разведённая подпись остаётся у своей точки, а не уезжает на середину холста.

    Двенадцать единиц — это строка с просветом плюс обход деления шкалы, если
    оно попалось по дороге: больше значит, что подпись ищет себе место уже не
    рядом с точкой, и связь числа с кривой теряется.
    """
    months = _months(8)
    top10 = _series(
        KW_TOP10, [41_152.0, 41_600, 42_000, 42_400, 42_900, 43_200, 43_400, 43_600], months
    )
    top3 = _series(
        "kw_top3", [39_880.0, 40_100, 40_500, 40_900, 41_400, 41_700, 41_900, 42_100], months
    )

    svg = curves_svg([top10, top3], period_start=months[0])

    centres = _point_centres(svg)
    for box in _boxes(svg):
        if " " not in box.body or box.size < 9:
            continue  # деления шкалы кеглем 8 и подписи месяцев не двигаются
        baseline = box.bottom - box.size * 0.05
        assert min(abs(baseline - 3.5 - centre) for centre in centres) <= 12.0, (
            f"подпись {box.body!r} оторвана от точки больше чем на 12 единиц"
        )


def test_labels_never_leave_the_canvas() -> None:
    """Разведение не имеет права вытолкнуть подпись за рамку рисунка."""
    months = _months(4)
    # Обе кривые упираются в потолок шкалы: разводить некуда, кроме как вниз.
    svg = curves_svg(
        [
            _series(KW_TOP10, [99_000.0, 99_200, 99_400, 99_600], months),
            _series("kw_top3", [98_800.0, 98_900, 99_000, 99_100], months),
        ],
        period_start=months[0],
    )

    for box in _boxes(svg):
        assert box.top >= 0.0 and box.bottom <= 210.0, f"подпись {box.body!r} вышла за холст"


def test_labels_keep_the_order_of_their_values() -> None:
    """Выше стоит подпись большей величины — даже когда обеим тесно.

    У `client-08.example` обе кривые стартуют у самого дна шкалы: места под делением
    «0» не нашлось ни одной подписи, обе ушли вверх, и меньшая села выше
    большей. Рисунок начал говорить неправду о том, какая кривая где
    начинается, хотя наложения уже не было.
    """
    months = _months(6)
    svg = curves_svg(
        [
            _series(KW_TOP10, [8_286.0, 60_000, 180_000, 300_000, 420_000, 440_322], months),
            _series("kw_top3", [2_383.0, 20_000, 60_000, 90_000, 100_000, 101_470], months),
        ],
        period_start=months[0],
        window_a=months[:1],
        point_a={KW_TOP10: 8_286.0, "kw_top3": 2_383.0},
    )

    # Разряды разделены неразрывным пробелом — в разметке это `\xa0`.
    bigger, smaller = "8\u00a0286", "2\u00a0383"
    starts = {box.body: box.top for box in _boxes(svg) if box.body in {bigger, smaller}}
    assert len(starts) == 2, "подписаны обе точки старта"
    assert starts[bigger] < starts[smaller], "подпись большей величины обязана стоять выше"


def test_scale_makes_room_for_points_a_and_b() -> None:
    """Потолок шкалы считается и по точкам А и Б, а не только по месяцам.

    Крайние узлы кривой — это они: у `client-09.example` точка Б равна 454 при
    месячном максимуме 400, и кружок вылезал за верхнюю кромку холста
    (квартальный и годовой шаг, 16.09.2026).
    """
    months = _months(4)
    svg = curves_svg(
        [_series("org_traffic", [100.0, 300, 400, 380], months)],
        period_start=months[0],
        window_b=months[-2:],
        point_b={"org_traffic": 454.0},
    )

    tops = [
        float(found.group(1))
        for found in re.finditer(r'<circle cx="[\d.]+" cy="([\d.]+)" r="3\.4"', svg)
    ]
    assert tops, "отметка не нарисована"
    assert all(value >= 22.0 for value in tops), "отметка вышла за верхнюю кромку"


def test_window_band_does_not_swallow_the_chart() -> None:
    """После свёртки окно раздувается до периода — полосу тогда не рисуем.

    На годовом шаге полоса А закрывала половину рисунка и переставала значить
    «здесь усреднено»; остаётся одна буква у кромки.
    """
    months = _months(4)
    svg = curves_svg(
        [_series("org_traffic", [100.0, 200, 300, 400], months)],
        period_start=months[0],
        window_a=months,
    )

    assert ">А</text>" in svg, "буква окна осталась"
    wide = re.findall(r'<rect x="[\d.]+" y="22.0" width="([\d.]+)"', svg)
    assert all(float(width) <= (420.0 - 62.0 - 62.0) / 3 for width in wide), "полоса съела рисунок"
