"""исход «работы ещё не начались»; подпись сида порогов называет файл и версию

Revision ID: 5a0e96d68001
Revises: f3a4b5c6d7e8
Create Date: 2026-12-02 17:00:00.000000

Две правки поставки `run-1011-fixes` — разбор прогона 10.11.

1. `SKIPPED_NOT_STARTED` в перечне исходов журнала прогона (Z65, M149). Проект, который
   мерить ещё нечего, пропускается своим словом, а не «нет данных»: по «нет данных» кэш
   помнит пустой домен и не спрашивает его `empty_retry_days`.
2. Подпись версии нейтральных умолчаний (Z68). Сид писал «сид из
   config/thresholds.example.yml (Приложение А)» при любом файле, и экран порогов
   подписывал умолчания порогами ТЗ. Меняется только строка `0.0.0-default` и только со
   старой подписью: подпись, которую поправил человек, миграция не трогает.

Откат на ступень назад возвращает прежнюю подпись. Значение перечня в Postgres не
удаляется (`DROP VALUE` не существует) — как у a8b9c0d1e2f3; откаченный код его не пишет.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Идентификаторы ревизий alembic — имена, а не секреты (см. соседние миграции).
revision: str = "5a0e96d68001"  # pragma: allowlist secret
down_revision: str | None = "f3a4b5c6d7e8"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ENUM = "run_item_outcome"
_VALUE = "SKIPPED_NOT_STARTED"
"""Имя члена `RunItemOutcome`, а не значение: `sa.Enum` хранит в Postgres имена (L12)."""

_VERSION = "0.0.0-default"
OLD_NOTE = "сид из config/thresholds.example.yml (Приложение А)"
NEW_NOTE = (
    "сид из config/thresholds.default.yml, версия 0.0.0-default — "
    "нейтральные умолчания, не пороги заказчика"
)
"""Та же строка, что даёт `rulesets.seed_note` сиду по умолчанию: сверяет тест миграции.
Код приложения миграция не импортирует — она снимок, а код меняется."""


def upgrade() -> None:
    """`ADD VALUE` вне транзакции — как у `SKIPPED_ABORTED` (7b21c4e9d0a3)."""
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TYPE {_ENUM} ADD VALUE IF NOT EXISTS '{_VALUE}'")
    _replace_note(OLD_NOTE, NEW_NOTE)


def downgrade() -> None:
    """Подпись — обратно; значение перечня остаётся (см. докстринг модуля)."""
    _replace_note(NEW_NOTE, OLD_NOTE)


def _replace_note(old: str, new: str) -> None:
    op.execute(
        sa.text(
            "UPDATE rulesets SET note = :new WHERE version = :version AND note = :old"
        ).bindparams(new=new, version=_VERSION, old=old)
    )
