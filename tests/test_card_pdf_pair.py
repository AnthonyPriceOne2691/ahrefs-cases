"""Пример 51. Карточка и PDF одного запуска с проверкой цветов и файлов."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_card_pdf_fill import _FILL, _check_card, _check_pdf_fill, _print_html
from tests.test_cases_charts import _project

from ahrefs_cases.api.routers import projects
from ahrefs_cases.cases.builder import VerdictView, build_case
from ahrefs_cases.classify.points import Point
from ahrefs_cases.export.html_renderer import render_html
from ahrefs_cases.storage import Group, Metric, MetricSource

_EXAMPLE = 51
_RGB_PAIR = re.compile(rb"/C0\s*\[([^\]]+)\]\s*/C1\s*\[([^\]]+)\]")


def _rgb(values: bytes) -> str:
    channels = [float(value) for value in values.split()]
    assert len(channels) == 3
    assert all(0 <= channel <= 1 for channel in channels)
    return "#" + "".join(f"{round(channel * 255):02x}" for channel in channels)


def _gradients(pdf: bytes) -> Counter[tuple[str, str]]:
    """Цвета интерполяции RGB в несжатом PDF WeasyPrint."""
    return Counter(
        (_rgb(start), _rgb(end))
        for start, end in _RGB_PAIR.findall(pdf)
        if len(start.split()) == len(end.split()) == 3
    )


def _check_colors(svg: str, html: str, pdf: bytes) -> None:
    _check_card(svg)
    _check_pdf_fill(pdf)
    root = ElementTree.fromstring(svg)
    stops = root.findall("{*}defs/{*}linearGradient/{*}stop")
    start, end = (stop.attrib["stop-color"].lower() for stop in stops)
    assert start != end

    # Печатаем контроль с тем же шаблоном, оставляя фон, подписи и обводку.
    # Разность исключает градиенты прочих элементов документа.
    assert html.count(_FILL) == 1
    control = _print_html(html.replace(_FILL, 'fill="none"', 1))
    with pytest.raises(AssertionError, match="В PDF отсутствует заливка"):
        _check_pdf_fill(control)
    actual = _gradients(pdf)
    remaining = _gradients(control)
    assert actual - remaining == Counter({(start, end): 1})
    assert not remaining - actual


def _save_pair(directory: Path, project_id: int, svg: str, pdf: bytes) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    card = directory / "card.svg"
    document = directory / "case.pdf"
    manifest = directory / "pair.json"
    card_bytes = svg.encode("utf-8")
    card.write_bytes(card_bytes)
    document.write_bytes(pdf)
    assert card.read_bytes() == card_bytes
    assert document.read_bytes() == pdf
    pair = {
        "project_id": project_id,
        "card_sha256": hashlib.sha256(card_bytes).hexdigest(),
        "pdf_sha256": hashlib.sha256(pdf).hexdigest(),
    }
    manifest.write_text(json.dumps(pair, indent=2) + "\n", encoding="utf-8")
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert saved["project_id"] == _EXAMPLE
    assert saved["card_sha256"] == hashlib.sha256(card.read_bytes()).hexdigest()
    assert saved["pdf_sha256"] == hashlib.sha256(document.read_bytes()).hexdigest()


async def _render_pair(
    monkeypatch: pytest.MonkeyPatch, months: tuple[date, ...]
) -> tuple[str, str, bytes]:
    """Один набор измерений проходит через обработчик карточки и печать кейса."""
    traffic = (1200.0, 2400.0, 1800.0, 3000.0)
    metric = Metric.ORG_TRAFFIC
    series = {metric: dict(zip(months, traffic, strict=True))}
    project = _project(
        id=_EXAMPLE,
        domain="fill.example",
        period_start=months[0],
        period_end=months[-1],
    )

    def point(index: int) -> Point:
        return Point(at=months[index], values={metric: traffic[index]}, derived={}, months_used=1)

    def payload(value: Point) -> dict[str, object]:
        return {
            "at": value.at.isoformat(),
            "months_used": value.months_used,
            "values": {key.value: item for key, item in value.values.items()},
            "derived": dict(value.derived),
        }

    verdict = VerdictView(
        group=Group.GOOD,
        ruleset_version="2026-09-A",
        point_a=point(0),
        point_b=point(-1),
        source=MetricSource.FIXTURE,
    )
    case = build_case(project, verdict, series)
    assert case.domain == project.domain
    assert {row.subject: dict(row.points) for row in case.series} == {metric.value: series[metric]}

    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = project
    stored = SimpleNamespace(point_a=payload(verdict.point_a), point_b=payload(verdict.point_b))
    ruleset = SimpleNamespace(version=verdict.ruleset_version)
    monkeypatch.setattr(projects, "_active_verdict", AsyncMock(return_value=(ruleset, stored)))
    load = AsyncMock(return_value=series)
    monkeypatch.setattr(projects, "load_series", load)
    blocks = await projects.project_charts(project.id, session, source=MetricSource.FIXTURE)
    load.assert_awaited_once_with(session, project.id, MetricSource.FIXTURE)
    assert len(blocks) == 1
    svg = blocks[0].svg
    html = render_html(case)
    assert project.domain in html
    assert html.split("<!-- sheet -->", 1)[1].count(svg) == 1
    return svg, html, _print_html(html)


async def test_card_pdf_pair(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    months = tuple(date(2025, month, 1) for month in range(3, 7))
    svg, html, pdf = await _render_pair(monkeypatch, months)
    _check_colors(svg, html, pdf)

    destination = os.environ.get("CASE_PAIR_DIR")
    directory = Path(destination) if destination else tmp_path
    _save_pair(directory, _EXAMPLE, svg, pdf)


async def test_card_pdf_pair_with_missing_month(monkeypatch: pytest.MonkeyPatch) -> None:
    """Май отсутствует в обоих форматах. Апрель и июнь не соединяются."""
    months = tuple(date(2025, month, 1) for month in (3, 4, 6, 7))
    svg, html, pdf = await _render_pair(monkeypatch, months)
    paths = ElementTree.fromstring(svg).findall("{*}path")
    (stroke,) = [node for node in paths if node.get("stroke-width") == "2.4"]
    assert stroke.get("d") == "M62.0,123.6 L136.0,67.1 M284.0,95.4 L358.0,38.9"
    assert html.count(_FILL) == 2
    fills = [node.attrib["d"] for node in paths if node.get("fill", "").startswith("url(")]
    assert fills == [
        "M62.0,123.6 L136.0,67.1 L136.0,180.0 L62.0,180.0 Z",
        "M284.0,95.4 L358.0,38.9 L358.0,180.0 L284.0,180.0 Z",
    ]
    # Векторные команды печати проверяются независимо от разбора SVG.
    left = rb"62(?:\.0+)?\s+123\.60*\s+m\s+136(?:\.0+)?\s+67\.10*\s+l"
    right = rb"284(?:\.0+)?\s+95\.40*\s+m\s+358(?:\.0+)?\s+38\.90*\s+l"
    assert re.search(left + rb"\s+" + right, pdf)
    assert not re.search(rb"136(?:\.0+)?\s+67\.10*\s+l\s+284(?:\.0+)?\s+95\.40*\s+l", pdf)
    for line, end, start in ((left, b"136", b"62"), (right, b"358", b"284")):
        base = rb"(?:\.0+)?\s+180(?:\.0+)?\s+l\s+"
        assert re.search(line + rb"\s+" + end + base + start + base + rb"h\b", pdf)
    assert _gradients(pdf)[("#2a78d6", "#fcfcfb")] >= 2
