"""Чтение списка проектов из XLSX.

`data_only=True` обязателен: без него ячейка с формулой отдаёт саму формулу
(`=CONCAT(...)`), и домен превращается в строку, которую нормализация честно
забракует — а причина будет выглядеть как ошибка отдела, а не как наша.

Значения приводятся к строкам здесь, в одном месте: Excel хранит даты числами, а
объём работ — float'ом, и `120.0` вместо `120` дошло бы до отчёта.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import IO, Any
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.utils.cell import get_column_letter, range_boundaries
from openpyxl.xml.functions import iterparse

from ahrefs_cases.intake.rejections import UnfitSourceError
from ahrefs_cases.intake.rows import RawTable, table_from_matrix


def read_xlsx(path: Path) -> RawTable:
    """Книга на диске → сырая таблица. Имя файла становится происхождением."""
    with path.open("rb") as stream:
        return read_xlsx_stream(stream, origin=str(path))


def read_xlsx_stream(stream: IO[bytes], origin: str) -> RawTable:
    """Первый лист книги → сырая таблица.

    Читаем именно первый лист, а не лист по имени: имя у каждого отдела своё
    («Лист1», «домены», «Sheet1»), а порядок один.

    Поток, а не только путь: книга приходит и телом HTTP-запроса (экран
    загрузки Ф6), и писать её на диск ради `openpyxl` значило бы заводить
    временные файлы и убирать их за собой — при том, что читатель и так
    работает с потоком.
    """
    try:
        with closing(load_workbook(filename=stream, read_only=True, data_only=True)) as workbook:
            titles = [sheet.title for sheet in workbook.worksheets]
            sheet = workbook.worksheets[0]
            cells = [list(row) for row in sheet.iter_rows(values_only=True)]
            sheet_path = sheet._worksheet_path
        missing = _uncached_formulas(stream, cells)
        merged = _merged_positions(stream, sheet_path, cells)
    # Ловится любое исключение, и это решение, а не небрежность: openpyxl на
    # чужом файле отвечает чем придётся — `BadZipFile` на PDF и CSV, `KeyError`
    # на документе Word, `ParseError` на обрезанном листе, — и каждый не
    # пойманный тип был пятисоткой человеку. Внутри блока только чтение книги;
    # приведение ячеек, то есть наш код, стоит снаружи и так не прячется.
    except Exception as exc:
        raise UnfitSourceError(
            f"не читается как книга Excel ({type(exc).__name__}). Если это CSV или "
            "старый .xls, сохраните список как .csv или .xlsx."
        ) from exc

    if 1 in missing:
        addresses = ", ".join(address for _, address in missing[1])
        raise UnfitSourceError(
            f"в шапке формула без сохранённого значения ({addresses}). "
            "Пересчитайте и сохраните книгу в Excel."
        )
    rows = [[_cell_to_str(cell) for cell in row] for row in cells]
    table = table_from_matrix(origin, rows, where=_sheet_note(titles))
    if not missing and not merged:
        return table

    annotated = list(table.rows)
    for number in missing.keys() | merged.keys():
        positions = missing.get(number, [])
        formulas = tuple(
            (_column_name(table.columns, index), address) for index, address in positions
        )
        covered = tuple(
            (_column_name(table.columns, index), f"{titles[0]}!{address}")
            for index, address in merged.get(number, [])
        )
        annotated[number - 2] = replace(
            annotated[number - 2], uncached_formulas=formulas, merged_cells=covered
        )
    return replace(table, rows=tuple(annotated))


def _merged_positions(
    stream: IO[bytes], sheet_path: str, cells: list[list[Any]]
) -> dict[int, list[tuple[int, str]]]:
    """Прочитать диапазоны первого листа без разворачивания всей книги в памяти.

    В режиме read_only openpyxl отдаёт покрытые ячейки пустыми. Путь берём у
    выбранного листа, поскольку его номер в архиве может отличаться от первого.
    Ограничиваем обход фактическими строками и шириной шапки.
    """
    merged: dict[int, list[tuple[int, str]]] = {}
    if not cells:
        return merged
    stream.seek(0)
    merge_tag = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}mergeCell"
    with ZipFile(stream) as archive, archive.open(sheet_path) as source:
        for _, element in iterparse(source, events=("end",)):
            if element.tag == merge_tag:
                left, top, right, bottom = range_boundaries(element.attrib["ref"])
                for number in range(max(2, top), min(len(cells), bottom) + 1):
                    first = left + 1 if number == top else left
                    for column in range(first, min(len(cells[0]), right) + 1):
                        address = f"{get_column_letter(column)}{number}"
                        merged.setdefault(number, []).append((column - 1, address))
            element.clear()
    return merged


def _column_name(columns: tuple[str, ...], index: int) -> str:
    if index < len(columns) and columns[index]:
        return columns[index]
    return "extra_cells"


def _uncached_formulas(
    stream: IO[bytes], cells: list[list[Any]]
) -> dict[int, list[tuple[int, str]]]:
    """Второй проход отличает формулу без результата от пустой ячейки.

    В таблицу попадают только сохранённые значения. Текст формулы не нужен.
    Номер строки начинается с единицы, индекс колонки — с нуля.
    """
    missing: dict[int, list[tuple[int, str]]] = {}
    stream.seek(0)
    with closing(load_workbook(filename=stream, read_only=True, data_only=False)) as book:
        sheet = book.worksheets[0]
        for number, row in enumerate(sheet.iter_rows(), start=1):
            for index, cell in enumerate(row):
                if cell.data_type == "f" and cells[number - 1][index] is None:
                    address = f"{sheet.title}!{cell.coordinate}"
                    missing.setdefault(number, []).append((index, address))
    return missing


def _sheet_note(titles: list[str]) -> str:
    """Какой лист прочитан и какие ещё есть — для отказа, если списка на нём нет.

    Лист в книге один — фраза не нужна: искать список больше негде.
    """
    if len(titles) < 2:
        return ""
    others = ", ".join(f"«{title}»" for title in titles[1:])
    return (
        f"Читается первый лист книги — «{titles[0]}», а в книге есть ещё {others}: "
        "список должен лежать на первом листе."
    )


def _cell_to_str(value: Any) -> str:
    """Ячейка → строка в том виде, в каком её ждёт валидация.

    Дата приводится к ISO, целое число без дробной части — к целому. Иначе
    `2025-01-01 00:00:00` и `120.0` уехали бы в правила, где их пришлось бы
    разбирать второй раз, уже не зная, что это пришло из Excel.
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()
