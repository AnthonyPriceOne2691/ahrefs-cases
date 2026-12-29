"""Роль приложения в базе: строки — да, схема и сервер — нет (Z78).

Запускает `migrate` после миграций, под владельцем базы (`docker-compose.yml`):

    python -m ahrefs_cases.storage.app_role

Каждый запуск приводит роль к одному и тому же состоянию: атрибуты, пароль из
`APP_DB_PASSWORD`, права на таблицы, которые есть сейчас. Поэтому таблица новой
миграции получает права той же выкаткой, смена пароля — это правка `.env` и
повторный `migrate`, а база из старой копии снова пускает приложение
(`scripts/restore.sh`).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
import secrets
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from ahrefs_cases import config
from ahrefs_cases.logs import setup_logging

logger = logging.getLogger(__name__)

APP_ROLE = "cases_app"
"""То же имя — в `DATABASE_URL` боевого компоуза."""

_PASSWORD = re.compile(r"[0-9a-f]{32,}")
_SCRAM_ITERATIONS = 4096  # столько же берёт сам Postgres


def password_problem(password: str) -> str | None:
    """Чем пароль не годится — или `None`. Сам пароль в ответ не попадает."""
    if not password:
        return "APP_DB_PASSWORD не задан"
    if not _PASSWORD.fullmatch(password):
        # Компоуз вставляет его в DSN, и `@`, `/` или `:` сломали бы адрес базы.
        return "APP_DB_PASSWORD: нужен hex от 32 знаков (`openssl rand -hex 24`)"
    return None


def scram_verifier(password: str, salt: bytes) -> str:
    """Хеш пароля в том виде, в каком его хранит Postgres (RFC 5803).

    Считается здесь, а не на сервере: упавший запрос Postgres пишет в журнал
    целиком, и `PASSWORD '<пароль>'` остался бы там открытым текстом.
    """
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _SCRAM_ITERATIONS)
    stored_key = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server_key = hmac.digest(salted, b"Server Key", "sha256")
    encoded = [base64.b64encode(part).decode() for part in (salt, stored_key, server_key)]
    return f"SCRAM-SHA-256${_SCRAM_ITERATIONS}:{encoded[0]}${encoded[1]}:{encoded[2]}"


async def ensure_app_role(connection: AsyncConnection, password: str, *, role: str) -> None:
    """Создать роль или привести существующую к описанному состоянию.

    Всё — в транзакции вызывающего: приложение видит либо прежние права, либо
    новые, но не промежуток, где их уже сняли и ещё не выдали.
    """
    exists = await connection.scalar(
        text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": role}
    )
    verifier = scram_verifier(password, secrets.token_bytes(16))
    statements = [
        f"{'ALTER' if exists else 'CREATE'} ROLE {role} LOGIN NOSUPERUSER NOCREATEDB "
        f"NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{verifier}'",
        f"GRANT USAGE ON SCHEMA public TO {role}",
        f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}",
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}",
        # Отметку миграции приложение показывает в `/api/health`, но не ставит.
        f"REVOKE INSERT, UPDATE, DELETE ON alembic_version FROM {role}",
    ]
    for statement in statements:
        # Мимо разбора `text()`: двоеточие в хеше он принял бы за параметр.
        await connection.exec_driver_sql(statement)


async def _apply(password: str, role: str) -> None:
    engine = create_async_engine(config.storage.database_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await ensure_app_role(connection, password, role=role)
    finally:
        await engine.dispose()


def main(role: str = APP_ROLE) -> int:
    """Шаг `migrate`: 0 — роль готова, 1 — отказ с причиной, и api не поднимется."""
    setup_logging()
    password = config.storage.app_db_password.get_secret_value()
    problem = password_problem(password)
    if problem is not None:
        logger.error("app_role_refused", extra={"role": role, "reason": problem})
        return 1
    asyncio.run(_apply(password, role))
    logger.info("app_role_ready", extra={"role": role})
    return 0


if __name__ == "__main__":
    sys.exit(main())
