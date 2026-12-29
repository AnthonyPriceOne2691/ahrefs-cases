"""Длинные значения в печатном брифе и на листе «Динамика»."""

from __future__ import annotations

from dataclasses import replace
from itertools import combinations
from pathlib import Path

import pytest
from tests.sheet_pages import sheet_pages
from tests.test_brief_sheet import WIDE_FONT
from tests.test_cases_pdf import _case
from weasyprint import HTML
from weasyprint.formatting_structure import boxes

from ahrefs_cases.cases.model import CaseData
from ahrefs_cases.cases.narrative import compose
from ahrefs_cases.export.html_renderer import NDA_WARNING, render_html
from ahrefs_cases.export.pdf_renderer import render_pdf

DOMAIN = "w" * 63
GEO = "DE,AT,CH,NL,BE,LU,FR,IT,ES,PT"
EPSILON = 0.01  # Погрешность координат в пикселях при переводе из миллиметров.


def _long_case() -> CaseData:
    case = _case(
        title=DOMAIN,
        domain=DOMAIN,
        niche="Ш" * 200,
        client="Ж" * 100,
        owner="Ю" * 100,
        geo=GEO,
        anonymized=True,
    )
    return replace(case, narrative=compose(case))


def _rect(box: boxes.Box) -> tuple[float, float, float, float]:
    left, top = box.content_box_x(), box.content_box_y()
    return left, top, left + box.width, top + box.height


def _check_page(page: boxes.PageBox, number: int) -> str:
    left, top, right, bottom = _rect(page)
    # Номер страницы печатается в нижнем поле отдельно от содержимого документа.
    texts = [
        box
        for child in page.children
        if not isinstance(child, boxes.MarginBox)
        for box in child.descendants()
        if isinstance(box, boxes.TextBox) and box.text.strip()
    ]
    assert texts, number
    for box in texts:
        x1, y1, x2, y2 = _rect(box)
        detail = (number, _rect(box), _rect(page), box.text)
        assert left - EPSILON <= x1 < x2 <= right + EPSILON, detail
        assert top - EPSILON <= y1 < y2 <= bottom + EPSILON, detail

    for first, second in combinations(texts, 2):
        ax, ay, ar, ab = _rect(first)
        bx, by, br, bb = _rect(second)
        width = min(ar, br) - max(ax, bx)
        height = min(ab, bb) - max(ay, by)
        assert width <= EPSILON or height <= EPSILON, (
            number,
            first.text,
            second.text,
            _rect(first),
            _rect(second),
        )
    return "".join(box.text for box in texts)


@pytest.mark.parametrize("wide", [False, True], ids=["default", "wide"])
def test_long_names_fit_without_overlap(wide: bool) -> None:
    case = _long_case()
    document = HTML(string=render_html(case)).render(stylesheets=[WIDE_FONT] if wide else [])
    pages = [_check_page(page._page_box, i) for i, page in enumerate(document.pages, 1)]
    text = "".join("".join(pages).split())
    assert text.count(DOMAIN) >= 2
    assert text.count(case.niche) >= 2
    assert case.client in text
    assert case.owner in text
    screens = "ещё не загружены: снимите по ссылкам ниже и загрузите в карточку проекта"
    assert "".join(screens.split()) in text
    assert "".join(NDA_WARNING.split()) in text
    assert "".join(case.geo_label.split()) in text
    for country in GEO.split(","):
        assert f"({country})" in text, country


def test_ordinary_case_keeps_page_count() -> None:
    html = render_html(_case())
    assert len(HTML(string=html).render().pages) == 3
    assert sheet_pages(html) == 1


def test_long_domain_keeps_both_pdf_files(tmp_path: Path) -> None:
    case = _long_case()
    first = render_pdf(case, output_dir=tmp_path).path
    original = first.read_bytes()
    second = render_pdf(replace(case, owner="Я" * 100), output_dir=tmp_path).path

    assert first != second
    assert first.read_bytes() == original
    assert second.read_bytes() != original
    assert set(tmp_path.iterdir()) == {first, second}
    for path in (first, second):
        assert path.name.startswith(DOMAIN)
        assert len(path.name.encode("utf-8")) <= 255
        content = path.read_bytes()
        assert content.startswith(b"%PDF-")
        assert content.rstrip().endswith(b"%%EOF")
