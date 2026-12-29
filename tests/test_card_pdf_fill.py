"""Строка 51. Заливка одной измеренной кривой в карточке и печатном PDF."""

from __future__ import annotations

import re
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_cases_charts import _project

from ahrefs_cases.api.routers import projects
from ahrefs_cases.cases.builder import VerdictView, build_case
from ahrefs_cases.classify.points import Point
from ahrefs_cases.export import pdf_renderer
from ahrefs_cases.export.html_renderer import render_html
from ahrefs_cases.storage import Group, Metric, MetricSource

_LINE = "M62.0,123.6 L160.7,67.1 L259.3,95.4 L358.0,38.9"
_CONTOUR = f"{_LINE} L358.0,180.0 L62.0,180.0 Z"
_FILL = 'fill="url(#curve-fill-org_traffic)"'


def _check_card(svg: str) -> None:
    root = ElementTree.fromstring(svg)
    gradients = root.findall("{*}defs/{*}linearGradient")
    assert len(gradients) == 1
    gradient = gradients[0]
    assert gradient.get("id") == "curve-fill-org_traffic"
    stops = gradient.findall("{*}stop")
    assert [stop.get("offset") for stop in stops] == ["0%", "100%"]
    assert [stop.get("stop-color") for stop in stops] == ["#2a78d6", "#fcfcfb"]
    assert all(stop.get("stop-opacity") == "1" for stop in stops)
    paths = root.findall("{*}path")
    fills = [path for path in paths if path.get("fill") == "url(#curve-fill-org_traffic)"]
    assert len(fills) == 1, "В карточке отсутствует заливка кривой"
    assert fills[0].get("d") == _CONTOUR
    assert float(fills[0].get("opacity", "1")) > 0
    assert any(path.get("d") == _LINE and path.get("fill") == "none" for path in paths)


def _print_html(html: str) -> bytes:
    document = pdf_renderer.HTML(string=html, url_fetcher=pdf_renderer._DenyNetwork()).render()
    content = document.write_pdf(uncompressed_pdf=True)
    assert len(document.pages) > 1
    assert content.startswith(b"%PDF-")
    assert content.rstrip().endswith(b"%%EOF")
    return content


# Координаты независимы от расчёта масштаба в продукте. Последние два узла
# возвращают заливку к основанию с обеих сторон графика.
_PDF_LINE = (
    rb"(?<!\S)62(?:\.0+)?\s+123\.60*\s+m\s+160\.70*\s+67\.10*\s+l\s+"
    rb"259\.30*\s+95\.40*\s+l\s+358(?:\.0+)?\s+38\.90*\s+l\b"
)
_PDF_CONTOUR = re.compile(
    _PDF_LINE + rb"\s+358(?:\.0+)?\s+180(?:\.0+)?\s+l\s+62(?:\.0+)?\s+180(?:\.0+)?\s+l\s+h\b"
)
_PAINT = re.compile(rb"(?<!\S)(?:f\*?|F|B\*?|b\*?|S|s|n)(?!\S)")


def _check_pdf_fill(content: bytes) -> None:
    """Заливка должна завершать именно проверяемый путь в одном потоке PDF."""
    for stream in re.findall(rb"\bstream\r?\n(.*?)\r?\nendstream\b", content, re.DOTALL):
        for contour in _PDF_CONTOUR.finditer(stream):
            paint = _PAINT.search(stream, contour.end())
            if paint is None:
                continue
            between = stream[contour.end() : paint.start()]
            # Не засчитываем заливку посторонней фигуры или области отсечения.
            if re.search(rb"(?<!\S)(?:re|l|c|v|y|W\*?)(?!\S)", between):
                continue
            if paint.group() in {b"f", b"f*", b"F", b"B", b"B*", b"b", b"b*"}:
                return
    raise AssertionError("В PDF отсутствует заливка замкнутого контура трафика")


async def test_card_pdf_fill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Один проект, четыре месяца, одинаковый контур в карточке и печати."""
    months = tuple(date(2025, month, 1) for month in range(3, 7))
    traffic = (1200.0, 2400.0, 1800.0, 3000.0)
    metric = Metric.ORG_TRAFFIC
    series = {metric: dict(zip(months, traffic, strict=True))}
    project = _project(
        id=51,
        domain="fill.example",
        period_start=months[0],
        period_end=months[-1],
    )

    def point(index: int) -> Point:
        return Point(at=months[index], values={metric: traffic[index]}, derived={}, months_used=1)

    def payload(index: int) -> dict[str, object]:
        return {
            "at": months[index].isoformat(),
            "months_used": 1,
            "values": {metric.value: traffic[index]},
            "derived": {},
        }

    verdict = VerdictView(
        group=Group.GOOD, ruleset_version="2026-09-A", point_a=point(0), point_b=point(-1)
    )
    case = build_case(project, verdict, series)
    assert case.domain == project.domain
    assert {row.subject: dict(row.points) for row in case.series} == {metric.value: series[metric]}

    # Изолированы только чтения хранилища. Обработчик карточки, построение
    # графика, шаблон и печать выполняются штатными функциями.
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = project
    stored = SimpleNamespace(point_a=payload(0), point_b=payload(-1))
    ruleset = SimpleNamespace(version=verdict.ruleset_version)
    monkeypatch.setattr(projects, "_active_verdict", AsyncMock(return_value=(ruleset, stored)))
    load = AsyncMock(return_value=series)
    monkeypatch.setattr(projects, "load_series", load)
    blocks = await projects.project_charts(project.id, session, source=MetricSource.FIXTURE)
    load.assert_awaited_once_with(session, project.id, MetricSource.FIXTURE)
    assert len(blocks) == 1
    svg = blocks[0].svg
    _check_card(svg)

    html = render_html(case)
    sheet = html.split("<!-- sheet -->", 1)[1]
    assert project.domain in html
    assert sheet.count(svg) == 1
    assert html.count(_FILL) == 1
    content = _print_html(html)
    _check_pdf_fill(content)

    # Отрицательный контроль сохраняет градиент в defs и обводку кривой.
    # Убирается только применение заливки к проверяемому контуру.
    without_fill = svg.replace(_FILL, 'fill="none"', 1)
    assert without_fill != svg
    assert _LINE in without_fill
    with pytest.raises(AssertionError, match="В карточке отсутствует заливка"):
        _check_card(without_fill)
    control = _print_html(html.replace(svg, without_fill, 1))
    assert re.search(_PDF_LINE, control), "В контрольном PDF должна оставаться кривая"
    with pytest.raises(AssertionError, match="В PDF отсутствует заливка"):
        _check_pdf_fill(control)
