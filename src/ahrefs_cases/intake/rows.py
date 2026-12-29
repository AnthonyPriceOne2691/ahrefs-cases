"""Сырая таблица входа: один формат для CSV, XLSX и Google Sheet.

Три источника сводятся к одному типу до всякой проверки. Иначе валидация,
нормализация и отчёт существовали бы в трёх похожих экземплярах, и требование
«источник не влияет на результат» (пример B2) проверялось бы тремя тестами
вместо одного, а расходились бы они молча.

Значения — строки. Приведение типов (даты, числа, флаги) живёт в `validate.py`:
XLSX отдал бы `datetime`, CSV — строку, и разница просочилась бы в правила.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass

_HEADER_ROW_NO = 1


@dataclass(frozen=True, slots=True)
class RawRow:
    """Строка источника с её номером — тем, который человек видит в Excel.

    Нумерация с единицы и включает заголовок: отчёт «строка 47» должен
    приводить к той самой строке, а не к соседней.
    """

    row_no: int
    values: Mapping[str, str]
    extra_cells: tuple[int, ...] = ()
    """Номера заполненных ячеек правее последнего заголовка, начиная с единицы."""
    uncached_formulas: tuple[tuple[str, str], ...] = ()
    """Поле и адрес каждой формулы Excel без сохранённого значения."""
    merged_cells: tuple[tuple[str, str], ...] = ()
    """Поле и адрес ячейки, скрытой объединением. Верхняя левая сохраняет значение."""

    def get(self, column: str) -> str:
        """Значение колонки без окружающих пробелов; нет колонки — пустая строка.

        Отсутствие колонки не ошибка этого уровня: её ловит `validate.py` один
        раз на таблицу (`MISSING_COLUMN`), а не по разу на каждой из ста строк.
        """
        return self.values.get(column, "").strip()

    def is_blank(self) -> bool:
        """Пустая строка в конце выгрузки — не брак, а хвост файла.

        Excel охотно отдаёт сотню пустых строк после данных. Считать их
        отклонёнными значило бы утопить настоящие семь отказов в отчёте.
        """
        return (
            not self.extra_cells
            and not self.uncached_formulas
            and not any(value.strip() for value in self.values.values())
        )


@dataclass(frozen=True, slots=True)
class RawTable:
    """Прочитанный источник целиком.

    `origin` — что именно читали (путь файла или ссылка): в отчёте о приёме без
    этого не отличить два одинаковых списка из разных отделов.
    """

    origin: str
    columns: tuple[str, ...]
    rows: tuple[RawRow, ...]
    where: str = ""
    """Какой лист прочитан — фразой для отказа, если списка на нём не нашлось.

    Книга читается с первого листа, таблица по ссылке — с листа из `gid`, и
    когда список лежит на соседнем, «нет колонок» без этой фразы отправляет
    человека чинить шапку, которая в порядке. У CSV лист один — пусто."""

    def data_rows(self) -> tuple[RawRow, ...]:
        return tuple(row for row in self.rows if not row.is_blank())


def build_rows(columns: tuple[str, ...], values: list[list[str]]) -> tuple[RawRow, ...]:
    """Матрица значений → строки с номерами, начиная со второй (первая — заголовок).

    Короткая строка (Excel обрезает хвостовые пустые ячейки) дополняется пустыми
    значениями: иначе `dict(zip(...))` тихо потерял бы последние колонки, и
    «нет значения» стало бы неотличимо от «нет колонки».
    """
    return _numbered_rows(columns, enumerate(values, start=_HEADER_ROW_NO + 1))


def _numbered_rows(
    columns: tuple[str, ...], records: Iterable[tuple[int, list[str]]]
) -> tuple[RawRow, ...]:
    """Excel дополняет шапку пустыми ячейками до ширины самой длинной строки."""
    width = len(columns)
    while width and not columns[width - 1]:
        width -= 1
    rows: list[RawRow] = []
    for row_no, cells in records:
        extra = tuple(i for i, cell in enumerate(cells[width:], start=width + 1) if cell.strip())
        padded = cells[:width] + [""] * (width - len(cells))
        values = dict(zip(columns[:width], padded, strict=True))
        rows.append(RawRow(row_no=row_no, values=values, extra_cells=extra))
    return tuple(rows)


def table_from_records(
    origin: str, records: Iterator[tuple[int, list[str]]], where: str = ""
) -> RawTable:
    """Первая запись задаёт шапку, остальные сохраняют номера строк источника."""
    header = next(records, None)
    if header is None:
        return RawTable(origin=origin, columns=(), rows=(), where=where)
    columns = normalize_columns(header[1])
    rows = _numbered_rows(columns, records)
    return RawTable(origin=origin, columns=columns, rows=rows, where=where)


def normalize_columns(header: list[str]) -> tuple[str, ...]:
    """Заголовки к нижнему регистру без пробелов по краям.

    `Domain `, `DOMAIN` и `domain` — одна колонка: список правят руками в Excel,
    и требовать точного регистра значило бы браковать файл целиком из-за формы
    заголовка.
    """
    return tuple(column.strip().lower() for column in header)


def table_from_matrix(origin: str, values: list[list[str]], where: str = "") -> RawTable:
    """Матрица «заголовок + строки» → сырая таблица. Одна сборка на все источники.

    Сборка была написана дважды — в читателе CSV и в читателе XLSX, — и пока
    они отличались мелочью (`str(path)` против имени), это читалось как две
    разные функции. Стоило обоим начать принимать происхождение параметром, как
    совпадение стало дословным: заголовок, нормализация, нумерация строк. Место
    для этого знания одно, здесь.
    """
    if not values:
        return RawTable(origin=origin, columns=(), rows=(), where=where)
    columns = normalize_columns(values[0])
    return RawTable(
        origin=origin, columns=columns, rows=build_rows(columns, values[1:]), where=where
    )
