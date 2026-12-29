"""Одна негодная ячейка не прерывает приём остальных проектов."""

from __future__ import annotations

from io import BytesIO

import pytest
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.intake.accept import accept, read_upload
from ahrefs_cases.intake.rejections import RejectReason, UnfitSourceError
from ahrefs_cases.intake.rows import table_from_matrix
from ahrefs_cases.intake.validate import REQUIRED_COLUMNS, validate_table
from ahrefs_cases.storage._enums import TargetMode
from ahrefs_cases.storage.models.project import Project

_HEADER = [*REQUIRED_COLUMNS, "target_mode"]


def _row(index: int) -> list[str]:
    return [
        f"site{index}.example",
        "2025-01-01",
        "2025-12-31",
        "тест",
        "US",
        "seo",
        "10",
        "А",
        "Б",
        "yes",
        "exact",
    ]


@pytest.mark.parametrize("raw", ["1e309", "inf", "-inf", "NaN", "2147483648", "-2147483649"])
def test_invalid_volume_is_only_a_notice(raw: str) -> None:
    rows = [_row(index) for index in range(100)]
    rows[49][_HEADER.index("work_volume")] = raw
    drafts, rejected, notices = validate_table(table_from_matrix("volume", [_HEADER, *rows]))

    assert len(drafts) == 100
    assert not rejected
    assert drafts[49].work_volume is None
    assert drafts[48].work_volume == drafts[50].work_volume == 10
    assert len(notices) == 1
    notice = notices[0]
    assert (notice.row_no, notice.field) == (51, "work_volume")
    assert notice.reason is RejectReason.BAD_NUMBER
    assert notice.detail == raw


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("-2147483648", -2147483648), ("2147483647", 2147483647), ("120.0", 120), ("0", 0)],
)
def test_valid_integer_boundaries(raw: str, expected: int) -> None:
    row = _row(1)
    row[_HEADER.index("work_volume")] = raw
    drafts, rejected, notices = validate_table(table_from_matrix("limits", [_HEADER, row]))
    assert not rejected
    assert not notices
    assert [draft.work_volume for draft in drafts] == [expected]


@pytest.mark.parametrize(
    ("field", "limit"),
    [("niche", 120), ("service_type", 120), ("client", 255), ("owner", 255)],
)
async def test_one_long_cell_rejects_only_its_row(
    db_session: AsyncSession, field: str, limit: int
) -> None:
    rows = [_row(index) for index in range(100)]
    column = _HEADER.index(field)
    rows[48][column] = "я" * limit
    rows[49][column] = "я" * (limit + 1)
    report = await accept(db_session, table_from_matrix("length", [_HEADER, *rows]))

    assert report.accepted == report.created == 99
    assert report.updated == 0
    assert report.rejected_rows == len(report.rejections) == 1
    assert not report.notices
    error = report.rejections[0]
    assert (error.row_no, error.field) == (51, field)
    assert error.reason is RejectReason.TOO_LONG
    assert str(limit) in error.detail
    saved = (await db_session.scalars(select(Project))).all()
    expected_domains = {row[0] for i, row in enumerate(rows) if i != 49}
    assert {project.domain for project in saved} == expected_domains
    assert {project.id for project in saved} == set(report.project_ids)
    boundary = next(project for project in saved if project.domain == rows[48][0])
    assert getattr(boundary, field) == "я" * limit


async def test_overflow_does_not_abort_database_write(db_session: AsyncSession) -> None:
    rows = [_row(index) for index in range(100)]
    rows[49][_HEADER.index("work_volume")] = "2147483648"
    report = await accept(db_session, table_from_matrix("overflow", [_HEADER, *rows]))
    assert report.accepted == report.created == 100
    assert not report.rejections
    assert len(report.notices) == 1
    assert report.notices[0].row_no == 51
    assert report.notices[0].reason is RejectReason.BAD_NUMBER
    saved = (await db_session.scalars(select(Project))).all()
    assert len(saved) == 100
    assert [p.domain for p in saved if p.work_volume is None] == [rows[49][0]]


@pytest.mark.parametrize(("column", "field"), [("K", "target_mode"), ("H", "client")])
def test_merged_cell_rejects_only_covered_row(column: str, field: str) -> None:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "Проекты"
    sheet.append(_HEADER)
    sheet.append(_row(1))
    sheet.append(_row(2))
    last = _row(3)
    last[-1] = ""
    sheet.append(last)
    sheet.merge_cells(f"{column}2:{column}3")
    book.create_sheet("Другой лист").merge_cells("A2:A4")
    output = BytesIO()
    book.save(output)
    book.close()

    table = read_upload("merged.xlsx", output.getvalue())
    drafts, rejected, notices = validate_table(table)
    assert not notices
    assert [(draft.row_no, draft.target_mode) for draft in drafts] == [
        (2, TargetMode.EXACT),
        (4, TargetMode.SUBDOMAINS),
    ]
    assert len(rejected) == 1
    error = rejected[0]
    assert (error.row_no, error.field) == (3, field)
    assert error.reason.value == "merged_cell"
    assert f"Проекты!{column}3" in error.detail
    assert "объединённая ячейка, разъедините" in error.detail


async def test_empty_sheet_refuses_file_before_write(db_session: AsyncSession) -> None:
    book = Workbook(write_only=True)
    book.create_sheet("Пустой лист")
    output = BytesIO()
    book.save(output)
    book.close()

    table = read_upload("empty.xlsx", output.getvalue())
    assert not table.columns
    assert not table.rows
    with pytest.raises(UnfitSourceError, match="нет ни одной строки"):
        await accept(db_session, table)

    assert (await db_session.scalars(select(Project))).all() == []
