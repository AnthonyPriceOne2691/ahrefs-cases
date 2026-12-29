"""Формулы Excel без сохранённого результата видны в отчёте приёма."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from ahrefs_cases.intake.rejections import UnfitSourceError
from ahrefs_cases.intake.validate import REQUIRED_COLUMNS, validate_table
from ahrefs_cases.intake.xlsx_source import read_xlsx, read_xlsx_stream

_TITLE = "Список проектов"
_HEADER = [*REQUIRED_COLUMNS, "notes"]


def _project(name: str, volume: object) -> list[object]:
    return [
        f"{name}.example",
        "2025-01-01",
        "2025-12-31",
        "test",
        "US",
        "seo",
        volume,
        "A",
        "B",
        "yes",
    ]


def _book(rows: list[list[object]]) -> bytes:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = _TITLE
    for row in rows:
        sheet.append(row)
    book.create_sheet("Другой лист")["A1"] = "=1+1"
    buffer = BytesIO()
    book.save(buffer)
    book.close()
    return buffer.getvalue()


def _with_cached_zero(data: bytes) -> bytes:
    """Имитируем сохранённый Excel результат одной конкретной формулы."""
    output = BytesIO()
    with ZipFile(BytesIO(data)) as source, ZipFile(output, "w") as target:
        for entry in source.infolist():
            content = source.read(entry)
            if entry.filename == "xl/worksheets/sheet1.xml":
                marker = b"<f>7-7</f><v></v>"
                assert content.count(marker) == 1
                content = content.replace(marker, b"<f>7-7</f><v>0</v>")
            target.writestr(entry, content)
    return output.getvalue()


def test_uncached_formula_distinct_from_zero_and_blank(tmp_path: Path) -> None:
    data = _with_cached_zero(
        _book(
            [
                _HEADER,
                _project("formula", "=4+5"),
                _project("zero", 0),
                _project("blank", None),
                _project("cached", "=7-7"),
                [*_project("notes", 3), "=2+2"],
            ]
        )
    )
    path = tmp_path / "projects.xlsx"
    path.write_bytes(data)
    stream = BytesIO(data)
    table = read_xlsx_stream(stream, origin=str(path))
    assert not stream.closed
    assert table == read_xlsx(path)

    drafts, rejected, notices = validate_table(table)

    assert not rejected
    assert [draft.work_volume for draft in drafts] == [None, 0, None, 0, 3]
    assert drafts[-1].notes == ""
    assert [(item.row_no, item.field) for item in notices] == [(2, "work_volume"), (6, "notes")]
    for item, address in zip(notices, ("G2", "K6"), strict=True):
        assert item.reason.value == "formula_without_value"
        assert f"{_TITLE}!{address}" in item.detail
        assert "формул" in item.detail.lower()
        assert "=4+5" not in item.detail


def test_formula_only_row_is_not_a_blank_tail(tmp_path: Path) -> None:
    path = tmp_path / "only.xlsx"
    path.write_bytes(_book([_HEADER, [], ["=1+1"], [None] * 11]))
    table = read_xlsx(path)

    assert [row.row_no for row in table.data_rows()] == [3]
    drafts, rejected, notices = validate_table(table)
    assert not drafts
    assert not notices
    domain = [item for item in rejected if item.field == "domain"]
    assert len(domain) == 1
    assert domain[0].reason.value == "formula_without_value"
    assert f"{_TITLE}!A3" in domain[0].detail


def test_required_formula_rejects_only_affected_row() -> None:
    bad = _project("bad", 10)
    bad[4] = "=1+1"
    data = _book([_HEADER, bad, _project("good", 2)])
    table = read_xlsx_stream(BytesIO(data), origin="geo.xlsx")

    drafts, rejected, notices = validate_table(table)

    assert [draft.row_no for draft in drafts] == [3]
    assert not notices
    assert [(item.row_no, item.field) for item in rejected] == [(2, "geo")]
    assert f"{_TITLE}!E2" in rejected[0].detail


def test_multiple_formulas_include_cells_beyond_header() -> None:
    row = [*_project("wide", "=1+1"), None, "=3+4"]
    table = read_xlsx_stream(BytesIO(_book([_HEADER, row])), origin="wide.xlsx")

    drafts, rejected, notices = validate_table(table)

    assert len(drafts) == 1
    assert not rejected
    assert [item.field for item in notices] == ["work_volume", "extra_cells"]
    assert f"{_TITLE}!G2" in notices[0].detail
    assert f"{_TITLE}!L2" in notices[1].detail


def test_uncached_header_formula_names_the_cell() -> None:
    header = ["=1+1", *_HEADER[1:]]
    data = _book([header, _project("one", 1)])
    with pytest.raises(UnfitSourceError, match="Список проектов!A1"):
        read_xlsx_stream(BytesIO(data), origin="header.xlsx")
