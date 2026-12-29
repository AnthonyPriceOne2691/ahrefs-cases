"""Строка 51. Восстановление записей и файлов кейсов в изолированной тестовой базе."""

from __future__ import annotations

import asyncio
import hashlib
import re
import tarfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import asyncpg
import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.storage import screenshots
from ahrefs_cases.storage._enums import LedgerKind, RunItemOutcome, RunStatus
from ahrefs_cases.storage.models import (
    Base,
    ProjectScreenshot,
    Ruleset,
    Run,
    RunItem,
    UnitsLedger,
    User,
)

_TABLES = frozenset(
    {
        "users",
        "projects",
        "runs",
        "run_items",
        "units_ledger",
        "metric_points",
        "rulesets",
        "verdicts",
        "cases",
        "case_artifacts",
        "project_screenshots",
    }
)


@asynccontextmanager
async def _temporary_directory(parent: Path) -> AsyncIterator[Path]:
    directory = await asyncio.to_thread(TemporaryDirectory, dir=parent)
    try:
        root = Path(directory.name)
        assert await asyncio.to_thread(root.is_dir)
        yield root
    finally:
        await asyncio.to_thread(directory.cleanup)


def _make_screenshot(root: Path, project_id: int, user_id: int) -> ProjectScreenshot:
    raw = BytesIO()
    Image.new("RGB", (64, 32), "#2a78d6").save(raw, format="PNG")
    image = screenshots.prepare(raw.getvalue())
    assert image.mime == "image/png"
    key = screenshots.save(root / "screenshots", project_id, image)
    return ProjectScreenshot(
        project_id=project_id,
        uploaded_by=user_id,
        kind="ahrefs",
        caption="Синтетический снимок",
        storage_key=key,
        mime=image.mime,
        width=image.width,
        height=image.height,
        size_bytes=len(image.content),
        checksum=image.checksum,
    )


async def _seed(session: AsyncSession, root: Path) -> None:
    """Две версии одного кейса, журнал прогона и снимок с настоящими связями."""
    from tests.test_case_versions import (
        _build_and_store,
        _pdf_digest,
        _previous_pdf,
        _write_previous_records,
    )

    directory = root / "cases"
    await asyncio.to_thread(directory.mkdir)
    first = await asyncio.to_thread(_previous_pdf, directory)
    digest = await asyncio.to_thread(_pdf_digest, first)
    project_id, _ = await _write_previous_records(session, first, digest)
    _, second = await _build_and_store(session, project_id, directory, 2)
    assert first != second
    assert await asyncio.to_thread(_pdf_digest, first) == digest
    assert await asyncio.to_thread(_pdf_digest, second) != digest

    user = User(email="restore@example.invalid", password_hash="", is_active=False)
    session.add(user)
    await session.flush()
    ruleset = (await session.scalars(select(Ruleset))).one()
    ruleset.created_by = user.id
    run = Run(
        started_by=user.id,
        status=RunStatus.DONE,
        projects_total=1,
        projects_ok=1,
        units_actual=12,
        params_snapshot={"provider": "fixture", "metrics": ["org_traffic"]},
    )
    session.add(run)
    await session.flush()
    session.add_all(
        [
            RunItem(
                run_id=run.id,
                project_id=project_id,
                outcome=RunItemOutcome.OK,
                units_actual=12,
            ),
            UnitsLedger(
                run_id=run.id,
                kind=LedgerKind.SPENT,
                endpoint="fixture",
                target="legacy.example",
                units_actual=12,
                rows=12,
            ),
            await asyncio.to_thread(_make_screenshot, root, project_id, user.id),
        ]
    )
    await session.flush()
    session.expunge_all()


async def _snapshot(pg: asyncpg.Connection, schema: str) -> dict[str, list[str]]:
    """Сравниваем все поля физических строк независимо от порядка столбцов ORM."""
    assert schema.isidentifier()
    result = {}
    for name in sorted(_TABLES):
        rows = await pg.fetch(f'SELECT to_jsonb(t)::text FROM "{schema}"."{name}" t ORDER BY id')
        result[name] = [row[0] for row in rows]
    return result


async def _foreign_keys(pg: asyncpg.Connection, schema: str) -> set[tuple[str, ...]]:
    """Сверить столбцы обеих сторон и фактическую схему каждой ссылки PostgreSQL."""
    rows = await pg.fetch(
        """
        SELECT child.relname AS child_table, local_col.attname AS child_column,
               parent_ns.nspname AS parent_schema, parent.relname AS parent_table,
               remote_col.attname AS parent_column, fk.convalidated AS valid,
               fk.confdeltype::text AS on_delete, fk.confupdtype::text AS on_update
        FROM pg_constraint fk
        JOIN pg_class child ON child.oid = fk.conrelid
        JOIN pg_namespace child_ns ON child_ns.oid = child.relnamespace
        JOIN pg_class parent ON parent.oid = fk.confrelid
        JOIN pg_namespace parent_ns ON parent_ns.oid = parent.relnamespace
        CROSS JOIN LATERAL unnest(fk.conkey, fk.confkey) AS keys(local_id, remote_id)
        JOIN pg_attribute local_col
          ON local_col.attrelid = child.oid AND local_col.attnum = keys.local_id
        JOIN pg_attribute remote_col
          ON remote_col.attrelid = parent.oid AND remote_col.attnum = keys.remote_id
        WHERE fk.contype = 'f' AND child_ns.nspname = $1
          AND child.relname::text = ANY($2::text[])
        """,
        schema,
        sorted(_TABLES),
    )
    links = set()
    for row in rows:
        assert row["valid"], row["child_table"]
        assert row["parent_schema"] == schema, (row["child_table"], row["child_column"])
        assert row["parent_table"] in _TABLES
        links.add(
            (
                row["child_table"],
                row["child_column"],
                row["parent_table"],
                row["parent_column"],
                row["on_delete"],
                row["on_update"],
            )
        )
    expected = {
        (table.name, key.parent.name, key.column.table.name, key.column.name)
        for table in Base.metadata.sorted_tables
        for key in table.foreign_keys
    }
    assert expected
    assert {link[:4] for link in links} == expected
    return links


async def _dump_tables(pg: asyncpg.Connection, source: str) -> dict[str, bytes]:
    tables = Base.metadata.sorted_tables
    assert {table.name for table in tables} == _TABLES
    assert len(tables) == 11
    copies = {}
    for table in tables:
        output = BytesIO()
        await pg.copy_from_table(
            table.name,
            schema_name=source,
            columns=list(table.columns.keys()),
            output=output,
            format="binary",
        )
        copies[table.name] = output.getvalue()
    return copies


async def _restore_tables(pg: asyncpg.Connection, target: str, copies: dict[str, bytes]) -> None:
    """Родительские таблицы загружаются первыми, ограничения остаются включёнными."""
    assert copies.keys() == _TABLES
    empty = await _snapshot(pg, target)
    assert not any(empty.values())
    for table in Base.metadata.sorted_tables:
        await pg.copy_to_table(
            table.name,
            schema_name=target,
            columns=list(table.columns.keys()),
            source=BytesIO(copies[table.name]),
            format="binary",
        )


def _pack(root: Path) -> bytes:
    archive = BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                bundle.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)
    return archive.getvalue()


def _unpack(data: bytes, root: Path) -> None:
    root.mkdir()
    assert not any(root.iterdir())
    with tarfile.open(fileobj=BytesIO(data), mode="r:gz") as bundle:
        names = bundle.getnames()
        assert len(names) == len(set(names))
        assert all(member.isfile() for member in bundle.getmembers())
        bundle.extractall(root, filter="data")


async def _file_index(pg: asyncpg.Connection, schema: str, root: Path) -> dict[Path, str]:
    """Список файлов строится только по восстановленным записям обеих таблиц."""
    assert schema.isidentifier()
    records = await pg.fetch(
        f"""
        SELECT a.path, a.filename, a.checksum, a.fmt::text AS fmt, c.version,
               c.project_id, v.project_id AS verdict_project
        FROM "{schema}".case_artifacts a
        JOIN "{schema}".cases c ON c.id = a.case_id
        JOIN "{schema}".verdicts v ON v.id = c.verdict_id
        ORDER BY c.version
        """
    )
    assert [row["version"] for row in records] == [1, 2]
    assert len({row["project_id"] for row in records}) == 1
    index = {}
    for row in records:
        assert row["project_id"] == row["verdict_project"]
        assert row["fmt"] == "PDF"
        path = Path(row["path"]).relative_to(root)
        assert path.name == row["filename"]
        assert path.suffix == ".pdf"
        assert path not in index, path
        index[path] = row["checksum"]

    images = await pg.fetch(f'SELECT * FROM "{schema}".project_screenshots')
    assert len(images) == 1
    for row in images:
        assert row["project_id"] == records[0]["project_id"]
        assert row["mime"] == "image/png"
        path = Path("screenshots") / row["storage_key"]
        assert path.suffix == ".png"
        assert path not in index, path
        index[path] = row["checksum"]
    assert len(index) == 3
    assert all(not path.is_absolute() and ".." not in path.parts for path in index)
    return index


def _check_files(root: Path, index: dict[Path, str]) -> None:
    from tests.test_case_versions import _pdf_digest

    actual = {path.relative_to(root) for path in root.rglob("*") if path.is_file()}
    missing = index.keys() - actual
    unexpected = actual - index.keys()
    if missing:
        raise AssertionError(f"Отсутствует файл {min(missing)}")
    if unexpected:
        raise AssertionError(f"Лишний файл {min(unexpected)}")
    for path, digest in index.items():
        content = (root / path).read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            raise AssertionError(f"Подменён файл {path}")
        if path.suffix == ".pdf":
            assert _pdf_digest(root / path) == digest, path
        else:
            key = path.relative_to("screenshots").as_posix()
            assert screenshots.read(root / "screenshots", key) == content, path
            screenshots.ensure_intact(content, "image/png")


def _check_damage_detection(root: Path, index: dict[Path, str]) -> None:
    """Проверить диагностику каждого файла, включая замену с сохранением размера."""
    for path in index:
        target = root / path
        original = target.read_bytes()
        target.unlink()
        with pytest.raises(AssertionError, match=re.escape(f"Отсутствует файл {path}")):
            _check_files(root, index)
        target.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        with pytest.raises(AssertionError, match=re.escape(f"Подменён файл {path}")):
            _check_files(root, index)
        target.write_bytes(original)

    extra = Path("cases") / "unregistered.pdf"
    (root / extra).write_bytes((root / next(iter(index))).read_bytes())
    with pytest.raises(AssertionError, match=re.escape(f"Лишний файл {extra}")):
        _check_files(root, index)
    (root / extra).unlink()
    _check_files(root, index)


async def test_restore_contents(db_session: AsyncSession, tmp_path: Path) -> None:
    """COPY и tar восстанавливают все строки, связи и файлы в пустые места."""
    connection = await db_session.connection()
    raw = await connection.get_raw_connection()
    pg = raw.driver_connection
    assert isinstance(pg, asyncpg.Connection)
    assert pg.is_in_transaction()
    source = await pg.fetchval("SELECT current_schema()")
    target = f"restore_{uuid4().hex}"
    assert source != target
    assert await pg.fetchval("SELECT to_regnamespace($1)::oid", target) is None

    async with _temporary_directory(tmp_path) as work:
        async with _temporary_directory(work) as root:
            await _seed(db_session, root)
            before = await _snapshot(pg, source)
            assert all(before.values())
            links = await _foreign_keys(pg, source)
            copies = await _dump_tables(pg, source)
            archive = await asyncio.to_thread(_pack, root)

        # Исходных файлов уже нет. Возвращаем тот же корень для абсолютных путей PDF.
        assert not await asyncio.to_thread(root.exists)
        savepoint = await connection.begin_nested()
        try:
            await pg.execute(f'CREATE SCHEMA "{target}"')
            await pg.execute(f'SET LOCAL search_path TO "{target}"')
            assert await pg.fetchval("SELECT current_schema()") == target
            await connection.run_sync(Base.metadata.create_all, checkfirst=False)
            assert await _foreign_keys(pg, target) == links
            await _restore_tables(pg, target, copies)
            after = await _snapshot(pg, target)
            for name in sorted(_TABLES):
                assert len(after[name]) == len(before[name]), name
                assert after[name] == before[name], name
            assert len(after["cases"]) == len(after["case_artifacts"]) == 2
            assert len(after["project_screenshots"]) == 1
            index = await _file_index(pg, target, root)
            await asyncio.to_thread(_unpack, archive, root)
            await asyncio.to_thread(_check_files, root, index)
            await asyncio.to_thread(_check_damage_detection, root, index)
        finally:
            await savepoint.rollback()

        assert await pg.fetchval("SELECT current_schema()") == source
        assert await pg.fetchval("SELECT to_regnamespace($1)::oid", target) is None
        assert await _snapshot(pg, source) == before
    assert not await asyncio.to_thread(root.exists)
