"""Выгрузка числа первых PDF для Статистики.

python -m ahrefs_cases.cli.kpi1 --month 2026-01 --project Кейсы --output kpi.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import re
import sys
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ahrefs_cases.export.kpi1 import count_first_pdfs
from ahrefs_cases.storage.session import dispose_engine, get_sessionmaker

logger = logging.getLogger(__name__)
_MOSCOW = ZoneInfo("Europe/Moscow")


def _month(value: str) -> date:
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value) or value.startswith("0000-"):
        raise argparse.ArgumentTypeError("Укажите существующий месяц в формате ГГГГ-ММ")
    return date.fromisoformat(f"{value}-01")


def _project(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("Имя проекта в Статистике не может быть пустым")
    if "\n" in value or "\r" in value:
        raise argparse.ArgumentTypeError("Имя проекта должно занимать одну строку")
    return value


async def _count(month: date) -> int:
    try:
        async with get_sessionmaker()() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            return await count_first_pdfs(session, month.year, month.month)
    finally:
        await dispose_engine()


def _write(path: Path, project: str, month: date, count: int) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow((project, month.isoformat()[:7], count))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Первые PDF проектов за месяц по Москве")
    parser.add_argument("--month", required=True, type=_month, help="Месяц в формате ГГГГ-ММ")
    parser.add_argument("--project", required=True, type=_project, help="Имя проекта в Статистике")
    parser.add_argument("--output", required=True, type=Path, help="Путь к файлу CSV")
    args = parser.parse_args(argv)
    current = datetime.now(_MOSCOW).date().replace(day=1)
    if args.month > current:
        parser.error("Будущий месяц выгрузить нельзя")

    try:
        count = asyncio.run(_count(args.month))
    except (SQLAlchemyError, OSError) as exc:
        logger.warning("kpi1_read_failed", extra={"error_type": type(exc).__name__})
        print("Не удалось прочитать данные о PDF из базы", file=sys.stderr)
        return 1
    try:
        _write(args.output, args.project, args.month, count)
    except OSError as exc:
        logger.warning("kpi1_write_failed", extra={"error_type": type(exc).__name__})
        print(f"Не удалось записать CSV в {args.output}", file=sys.stderr)
        return 1

    note = " (неполный месяц)" if args.month == current else ""
    print(f"{args.month.isoformat()[:7]}{note} — первых PDF: {count}. Файл: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
