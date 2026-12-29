"""Версии порогов в базе: сид, активная версия, чтение.

Пороги — единственное, что в этом сервисе правят люди без деплоя, и каждая
правка обязана быть версией: вердикт хранит `ruleset_id`, иначе через месяц на
вопрос «почему тут medium» ответить нечем.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases import config
from ahrefs_cases.classify.thresholds import Thresholds, ThresholdsError, load_seed, parse
from ahrefs_cases.storage.models.ruleset import Ruleset

DEFAULT_SEED_NAME = "thresholds.default.yml"
"""Сид нейтральных умолчаний из репозитория (`config/classify.py`) — не пороги заказчика."""


def seed_note(source: Path, version: str) -> str:
    """Подпись версии, засеянной из файла: какой файл и какая версия (Z68).

    Раньше подпись была строкой «сид из config/thresholds.example.yml
    (Приложение А)» при **любом** файле. Прод с 24.09 сеял нейтральные умолчания,
    а экран порогов подписывал их порогами ТЗ — поэтому никто и не заметил, что
    классификация идёт не по ним (разбор 01.12).
    """
    shown = f"{source.parent.name}/{source.name}" if source.parent.name else source.name
    note = f"сид из {shown}, версия {version}"
    if source.name == DEFAULT_SEED_NAME:
        note += " — нейтральные умолчания, не пороги заказчика"
    return note


async def seed_thresholds(session: AsyncSession, path: Path | None = None) -> Ruleset:
    """Записать пороги из файла как версию, если такой версии ещё нет.

    Идемпотентно **по версии**, а не по содержимому: если файл поправили, не
    сменив `version`, база остаётся прежней. Это не недосмотр — иначе сид
    молча переписывал бы пороги, по которым уже вынесены вердикты, и они
    перестали бы объясняться.
    """
    source = path or config.classify.thresholds_seed_path
    seed = load_seed(source)
    existing = await by_version(session, seed.version)
    if existing is not None:
        return existing

    ruleset = Ruleset(
        version=seed.version,
        payload=seed.model_dump(mode="json"),
        is_active=await _count(session) == 0,
        note=seed_note(source, seed.version),
    )
    session.add(ruleset)
    await session.flush()
    return ruleset


async def by_version(session: AsyncSession, version: str) -> Ruleset | None:
    stmt = select(Ruleset).where(Ruleset.version == version)
    return (await session.execute(stmt)).scalar_one_or_none()


NO_ACTIVE_RULESET = (
    "в базе нет активной версии порогов. Засейте её "
    "(`seed_thresholds`) — классифицировать по умолчаниям нельзя: "
    "эти пороги никто не утверждал."
)


@dataclass(slots=True)
class _RunRules:
    ruleset_id: int | None = None


_run_rules: ContextVar[_RunRules | None] = ContextVar("run_rules", default=None)


@contextmanager
def ruleset_scope() -> Iterator[None]:
    """Закрепить первый выбор порогов до завершения прогона.

    Последовательные ступени цикла наследуют выбор родителя. Между сессиями
    передаётся только идентификатор неизменяемой версии. Первый выбор делается
    после штатного засева порогов, когда они действительно понадобились.
    """
    if _run_rules.get() is not None:
        yield
        return
    marker = _run_rules.set(_RunRules())
    try:
        yield
    finally:
        _run_rules.reset(marker)


async def active_ruleset(session: AsyncSession) -> Ruleset:
    """Версия порогов прогона или действующая версия вне прогона.

    Отсутствие активной версии — ошибка, а не повод взять дефолты: вердикты по
    неутверждённым порогам выглядят как настоящие и расходятся с экспертной
    оценкой молча.
    """
    scope = _run_rules.get()
    if scope is not None and scope.ruleset_id is not None:
        return await session.get_one(Ruleset, scope.ruleset_id)
    stmt = select(Ruleset).where(Ruleset.is_active.is_(True)).order_by(Ruleset.id.desc())
    ruleset = (await session.execute(stmt)).scalars().first()
    if ruleset is None:
        raise ThresholdsError(NO_ACTIVE_RULESET)
    if scope is not None:
        scope.ruleset_id = ruleset.id
    return ruleset


def thresholds_of(ruleset: Ruleset) -> Thresholds:
    """Пороги версии как типы."""
    return parse(dict(ruleset.payload))


async def _count(session: AsyncSession) -> int:
    from sqlalchemy import func

    stmt = select(func.count()).select_from(Ruleset)
    return int((await session.execute(stmt)).scalar_one())
