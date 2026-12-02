"""Подпись версии порогов называет файл сида и его версию (M153, Z68).

Прод с 24.09 сеял нейтральные умолчания, а экран порогов подписывал их «сид из
config/thresholds.example.yml (Приложение А)» — порогами ТЗ. Поэтому и не было
видно, что классификация шла не по ним (разбор 01.12).

Записанную на проде подпись меняет миграция `5a0e96d68001`. Код приложения она не
импортирует — миграция снимок, а код меняется, — поэтому её строку с подписью сида
сверяет тест здесь, а её действие на базе — `test_migrations.py`.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases import config
from ahrefs_cases.classify.rulesets import seed_note, seed_thresholds

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "5a0e96d68001_not_started_and_seed_note.py"
)
DEFAULT_NOTE = (
    "сид из config/thresholds.default.yml, версия 0.0.0-default — "
    "нейтральные умолчания, не пороги заказчика"
)


def seed_note_migration() -> ModuleType:
    """Модуль миграции по пути: каталог `versions` — не пакет."""
    spec = importlib.util.spec_from_file_location("seed_note_migration", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_seed_says_it_is_not_the_client_thresholds() -> None:
    """M153: нейтральные умолчания подписаны умолчаниями."""
    assert seed_note(Path("config/thresholds.default.yml"), "0.0.0-default") == DEFAULT_NOTE


def test_another_seed_names_its_file_and_version() -> None:
    """M153: файла ТЗ в репозитории нет (урок L21) — подпись считается по имени, а не по нему."""
    assert (
        seed_note(Path("config/thresholds.example.yml"), "0.1.0-draft")
        == "сид из config/thresholds.example.yml, версия 0.1.0-draft"
    )


def test_migration_writes_the_note_the_seed_writes() -> None:
    """M153: миграция ставит ту же строку, что сид, и узнаёт ту, что писал прежний код."""
    migration = seed_note_migration()

    assert migration.NEW_NOTE == DEFAULT_NOTE
    assert migration.OLD_NOTE == "сид из config/thresholds.example.yml (Приложение А)"


async def test_seed_writes_the_note(db_session: AsyncSession) -> None:
    """M153: засеянная версия по умолчанию подписана как умолчания, а не как пороги ТЗ."""
    ruleset = await seed_thresholds(db_session)

    assert config.classify.thresholds_seed_path.name == "thresholds.default.yml"
    assert ruleset.note == DEFAULT_NOTE
