"""Роль приложения на настоящей базе: строки — да, схема и сервер — нет (M222, M226).

Роль общая на весь кластер Postgres, поэтому у тестов своё имя, и они убирают её
за собой. Запреты проверяются в транзакции, которая откатывается: провались
запрет, `DROP TABLE` жил бы только до конца теста.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from pydantic import SecretStr
from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from ahrefs_cases import config
from ahrefs_cases.storage import app_role
from ahrefs_cases.storage.models._base import Base

_ROLE = "cases_app_probe"
_FIRST = "a1" * 24
_SECOND = "b2" * 24
_NO_RIGHT = "42501"  # insufficient_privilege


@asynccontextmanager
async def _connect(password: str | None = None) -> AsyncIterator[AsyncConnection]:
    """Соединение владельца — или роли приложения, если назван её пароль."""
    url = make_url(config.storage.database_url)
    if password is not None:
        url = url.set(username=_ROLE, password=password)
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()
        for _ in range(3):  # транспорт asyncpg закрывается через цикл, как в conftest
            await asyncio.sleep(0)


async def _as_owner(*statements: str) -> None:
    async with _connect() as db:
        for statement in statements:
            await db.exec_driver_sql(statement)
        await db.commit()


async def _set_up(password: str) -> None:
    async with _connect() as db:
        await app_role.ensure_app_role(db, password, role=_ROLE)
        await db.commit()


async def _drop_role() -> None:
    async with _connect() as db:
        known = await db.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": _ROLE})
    if known:
        await _as_owner(f"DROP OWNED BY {_ROLE}", f"DROP ROLE {_ROLE}")


async def _rights() -> set[tuple[str, str]]:
    """Что роли выдано: `(таблица или последовательность, право)`."""
    query = text(
        "SELECT c.relname, a.privilege_type FROM pg_class c, aclexplode(c.relacl) a"
        " JOIN pg_roles r ON r.oid = a.grantee WHERE r.rolname = :r"
    )
    async with _connect() as db:
        return {(row[0], row[1]) for row in await db.execute(query, {"r": _ROLE})}


@pytest.fixture
async def role(migrated_db: None) -> AsyncIterator[None]:
    await _drop_role()
    await _set_up(_FIRST)
    yield
    await _drop_role()


@pytest.mark.usefixtures("role")
async def test_the_role_works_with_rows_of_every_table() -> None:
    """M222: чтение, вставка, правка и удаление — в каждой таблице продукта.

    Права Postgres проверяет до первой строки, поэтому запросы без строк отвечают
    на вопрос целиком и ничего не меняют.
    """
    async with _connect(_FIRST) as db:
        for table in Base.metadata.sorted_tables:
            column = next(iter(table.columns)).name
            for statement in (
                f'SELECT * FROM "{table.name}" LIMIT 0',
                f'INSERT INTO "{table.name}" SELECT * FROM "{table.name}" WHERE false',
                f'UPDATE "{table.name}" SET "{column}" = "{column}" WHERE false',
                f'DELETE FROM "{table.name}" WHERE false',
            ):
                await db.exec_driver_sql(statement)
        numbers = await db.execute(
            text(
                "SELECT sequencename, has_sequence_privilege(quote_ident(sequencename), 'USAGE')"
                " FROM pg_sequences WHERE schemaname = 'public'"
            )
        )
        usable = {row[0]: row[1] for row in numbers}
        attributes = await db.execute(
            text(
                "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls"
                " FROM pg_roles WHERE rolname = current_user"
            )
        )
        extra = attributes.one()
        await db.rollback()

    assert usable and all(usable.values()), usable
    assert not any(extra), extra


@pytest.mark.usefixtures("role")
@pytest.mark.parametrize(
    "statement",
    [
        pytest.param("CREATE TABLE app_role_probe (id int)", id="create-table"),
        pytest.param("DROP TABLE projects", id="drop-table"),
        pytest.param("ALTER TABLE projects ADD COLUMN probe int", id="alter-table"),
        pytest.param("CREATE ROLE app_role_probe", id="create-role"),
        pytest.param("COPY (SELECT 1) TO PROGRAM 'true'", id="run-a-program"),
        pytest.param("SELECT pg_read_file('/etc/hostname')", id="read-a-file"),
        pytest.param("UPDATE alembic_version SET version_num = version_num", id="migration-mark"),
    ],
)
async def test_the_role_cannot_touch_the_schema_or_the_server(statement: str) -> None:
    """M222: схема, роли, программы и файлы сервера, отметка миграции — отказ в правах."""
    async with _connect(_FIRST) as db:
        with pytest.raises(DBAPIError) as refused:
            await db.exec_driver_sql(statement)
        await db.rollback()

    assert getattr(refused.value.orig, "sqlstate", None) == _NO_RIGHT, refused.value


@pytest.mark.usefixtures("role")
async def test_a_new_table_and_a_new_password_take_one_more_run() -> None:
    """M226: после миграции с таблицей и смены пароля `migrate` возвращает всё на место."""
    await _as_owner("CREATE TABLE app_role_probe (id serial PRIMARY KEY)")
    try:
        async with _connect(_FIRST) as db:
            with pytest.raises(DBAPIError) as refused:
                await db.exec_driver_sql("SELECT * FROM app_role_probe")
            await db.rollback()
        assert getattr(refused.value.orig, "sqlstate", None) == _NO_RIGHT

        await _set_up(_SECOND)
        async with _connect(_SECOND) as db:
            await db.exec_driver_sql("INSERT INTO app_role_probe DEFAULT VALUES")
            rows = await db.scalar(text("SELECT count(*) FROM app_role_probe"))
            await db.rollback()
        assert rows == 1
        with pytest.raises(Exception, match="password authentication failed"):
            async with _connect(_FIRST):
                pass
    finally:
        await _as_owner("DROP TABLE app_role_probe")


@pytest.mark.usefixtures("role")
async def test_one_more_run_without_changes_changes_nothing() -> None:
    """M226: повторный запуск оставляет роли ровно те же права."""
    before = await _rights()
    await _set_up(_FIRST)

    assert before and await _rights() == before


def test_the_migrate_step_sets_the_role_up_or_says_why_not(
    migrated_db: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """M226: шаг `migrate` с негодным паролем отказывает словами — и не называет сам пароль."""
    monkeypatch.setattr(app_role, "setup_logging", lambda: None)
    caplog.set_level("INFO")
    caplog.set_level("INFO", logger="sqlalchemy.engine")  # и тексты запросов

    monkeypatch.setattr(config.storage, "app_db_password", SecretStr("with@sign"))
    assert app_role.main(_ROLE) == 1
    assert "openssl rand -hex" in caplog.records[-1].__dict__["reason"]

    monkeypatch.setattr(config.storage, "app_db_password", SecretStr(_FIRST))
    try:
        assert app_role.main(_ROLE) == 0
        assert caplog.records[-1].message == "app_role_ready"
    finally:
        asyncio.run(_drop_role())
    said = " ".join(str(record.__dict__) for record in caplog.records)
    assert "SCRAM-SHA-256$" in said, "запросов в журнале не видно — искать в нём нечего"
    assert "with@sign" not in said and _FIRST not in said


def test_the_hash_is_the_one_postgres_stores() -> None:
    """M222: хеш пароля сверен с эталоном RFC 7677 — в базу уходит он, а не пароль."""
    salt = base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ==")

    assert app_role.scram_verifier("pencil", salt) == (
        "SCRAM-SHA-256$4096:W22ZaJ0SNY7soEsUEjb6gQ=="
        "$WG5d8oPm3OtcPnkdi4Uo7BkeZkBFzpcXkuLmtbsT4qY="
        ":wfPLwcE6nTWhTAmQ7tl2KeoiWGPlZqQxSrmfPwDl2dU="
    )
