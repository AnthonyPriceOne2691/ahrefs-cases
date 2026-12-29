"""Настройки хранилища и очереди."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr

from ahrefs_cases.config._base import Settings

_DEV_DSN = "postgresql+asyncpg://cases:cases@localhost:5432/cases"


class StorageSettings(Settings):
    """Postgres и Redis. Дефолты — дев-окружение из docker-compose.dev.yml."""

    database_url: str = Field(_DEV_DSN, validation_alias="DATABASE_URL")
    redis_url: str = Field("redis://localhost:6379/0", validation_alias="REDIS_URL")
    queue_name: str = Field("cases", validation_alias="QUEUE_NAME")
    worker_concurrency: int = Field(1, ge=1, le=2, validation_alias="WORKER_CONCURRENCY")
    """Прогонов одновременно. Верхняя граница 2 — не осторожность, а арифметика:
    параллельные прогоны делят одну квоту Ahrefs и ломают смету (см.
    docs/IMPLEMENTATION_V3.md §3)."""

    queue_backend: Literal["inline", "redis"] = Field("inline", validation_alias="QUEUE_BACKEND")
    """Где выполняются задачи. `inline` — прямо в вызывающем процессе (машина
    разработчика без Redis), `redis` — очередь RQ и отдельный воркер.

    Дефолт `inline`, а не `redis`, по той же причине, что `fixture` у провайдера
    Ahrefs: разработка должна работать из коробки, а серверное поведение
    включается осознанно, переменной окружения."""

    echo_sql: bool = Field(False, validation_alias="DB_ECHO_SQL")

    app_db_password: SecretStr = Field(SecretStr(""), validation_alias="APP_DB_PASSWORD")
    """Пароль роли приложения. Нужен одному `migrate` (`storage/app_role.py`): он
    заводит роль под владельцем базы. Само приложение получает его внутри
    `DATABASE_URL`; в дев-стенде роли нет, и пусто здесь — норма."""
