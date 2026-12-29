"""Приём списка сохраняет многострочные заметки и сообщает о лишних ячейках."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook

from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.intake.validate import REQUIRED_COLUMNS, validate_table
from ahrefs_cases.intake.xlsx_source import read_xlsx

_HEADER = [*REQUIRED_COLUMNS, "notes"]


def _site(name: str) -> list[str]:
    return [
        f"{name}.example",
        "2025-01-01",
        "2025-12-31",
        "test",
        "US",
        "seo",
        "1",
        "A",
        "B",
        "yes",
    ]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_multiline_csv_keeps_notes_and_source_lines(newline: str) -> None:
    first = f"начало,{newline}продолжение"
    second = f"один{newline}два{newline}три"
    text = newline.join(
        [
            ",".join(_HEADER),
            ",".join([*_site("one"), f'"{first}"']),
            "",
            ",".join([*_site("two"), f'"{second}"']),
            ",".join(_site("three")),
        ]
    )
    table = parse_csv_text(text, origin="notes.csv")
    drafts, rejected, notices = validate_table(table)

    expected = [(2, first), (5, second), (8, "")]
    assert [(row.row_no, row.get("notes")) for row in table.data_rows()] == expected
    assert [(draft.row_no, draft.notes) for draft in drafts] == expected
    assert not rejected
    assert not notices


def test_csv_extra_cells_keep_short_rows_and_empty_tails() -> None:
    text = "\n".join(
        [
            ",".join(_HEADER),
            ",".join(_site("short")),
            ",".join([*_site("empty"), "", " ", ""]),
            ",".join([*_site("wide"), "заметка", "", "лишнее", "", "0"]),
        ]
    )
    table = parse_csv_text(text, origin="wide.csv")
    drafts, rejected, notices = validate_table(table)

    assert not rejected
    assert [(draft.row_no, draft.notes) for draft in drafts] == [(2, ""), (3, ""), (4, "заметка")]
    assert [(item.row_no, item.reason.value) for item in notices] == [(4, "extra_cells")]
    assert "13" in notices[0].detail
    assert "15" in notices[0].detail


def test_extra_cell_after_multiline_note_has_physical_row_number() -> None:
    text = "\n".join(
        [
            ";".join(_HEADER),
            ";".join([*_site("first"), '"раз\nдва"']),
            "",
            ";".join([*_site("next"), "текст", "лишнее"]),
        ]
    )
    drafts, rejected, notices = validate_table(parse_csv_text(text, origin="lines.csv"))

    assert not rejected
    assert [draft.row_no for draft in drafts] == [2, 5]
    assert [(item.row_no, item.reason.value) for item in notices] == [(5, "extra_cells")]
    assert "12" in notices[0].detail


def test_xlsx_extra_cell_and_empty_tails(tmp_path: Path) -> None:
    path = tmp_path / "wide.xlsx"
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(_HEADER)
    sheet.append(_site("short"))
    sheet.append([*_site("empty"), "", None, " "])
    sheet.append([*_site("wide"), "заметка", None, 0])
    sheet.append([None] * 13)
    book.save(path)
    book.close()

    drafts, rejected, notices = validate_table(read_xlsx(path))

    assert not rejected
    assert [(draft.row_no, draft.notes) for draft in drafts] == [(2, ""), (3, ""), (4, "заметка")]
    assert [(item.row_no, item.reason.value) for item in notices] == [(4, "extra_cells")]
    assert "13" in notices[0].detail
