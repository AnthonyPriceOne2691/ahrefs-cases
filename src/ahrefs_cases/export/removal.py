"""Что удаление проекта уносит с собой: строки, файлы кейсов и отдачу пачки.

Строки уносит каскад схемы (`ON DELETE CASCADE`: точки, вердикты всех версий,
кейсы, артефакты). Здесь — два вопроса, которых каскад не решает: какие PDF
уходят с диска и можно ли после этого отдавать пачку ZIP. Журналы не
трогаются: у строки прогона ссылка становится `NULL`, домен и расход остаются,
а журнал расхода — единственный след оплаты (урок L202).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.cases.freshness import missing_publication_warning
from ahrefs_cases.export.archive import _packed_pdfs
from ahrefs_cases.storage.models import Case, CaseArtifact, MetricPoint, Project, RunItem, Verdict

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProjectTrace:
    """След проекта до удаления: строки по таблицам и файлы его кейсов."""

    metric_points: int
    verdicts: int
    cases: int
    run_items: int
    twin_campaigns: int
    artifacts: tuple[tuple[str, str], ...]
    """Путь и sha256 каждого артефакта его кейсов."""


async def trace_of(session: AsyncSession, project: Project) -> ProjectTrace:
    """Что тянется за проектом. Вторая кампания сайта — не его: у неё свои копии
    месяцев (`cache.share_twin_points`), и они остаются."""

    async def count(*where: Any) -> int:
        return int(await session.scalar(select(func.count()).where(*where)) or 0)

    artifacts = await session.execute(
        select(CaseArtifact.path, CaseArtifact.checksum)
        .join(Case, Case.id == CaseArtifact.case_id)
        .where(Case.project_id == project.id)
    )
    return ProjectTrace(
        metric_points=await count(MetricPoint.project_id == project.id),
        verdicts=await count(Verdict.project_id == project.id),
        cases=await count(Case.project_id == project.id),
        run_items=await count(RunItem.project_id == project.id),
        twin_campaigns=await count(
            Project.domain == project.domain,
            Project.target_mode == project.target_mode,
            Project.id != project.id,
        ),
        artifacts=tuple((path, checksum) for path, checksum in artifacts.all()),
    )


async def delete_rows(session: AsyncSession, project: Project) -> None:
    """Одним оператором — остальное уносит каскад. Явный порядок «от детей»
    обязан помнить `cases → verdicts` (`RESTRICT`) — вторая копия схемы."""
    await session.execute(delete(Project).where(Project.id == project.id))


async def own_files(
    session: AsyncSession, project_id: int, trace: ProjectTrace, output_dir: Path
) -> list[Path]:
    """PDF проекта, которые можно стереть: из каталога выгрузки и ничьи больше.

    Файл бывает общим — одинаковый кейс не дублируется на диске
    (`pdf_renderer._same_content`), пачка пишет одну ссылку двум кейсам (Z39).
    """
    names = {Path(path).name for path, _ in trace.artifacts}
    if not names:
        return []
    others = await session.execute(
        select(CaseArtifact.path)
        .join(Case, Case.id == CaseArtifact.case_id)
        .where(CaseArtifact.filename.in_(names), Case.project_id != project_id)
    )
    return await asyncio.to_thread(
        _unshared, [path for path, _ in trace.artifacts], list(others.scalars()), output_dir
    )


def _unshared(paths: Sequence[str], others: Sequence[str], output_dir: Path) -> list[Path]:
    """Сверка по разрешённому пути: `data/out/x.pdf` и `/app/data/out/x.pdf` — один
    файл. Относительный путь — от рабочего каталога, как у скачивания кейса."""
    root = output_dir.resolve()
    taken = {Path(path).resolve() for path in others}
    own: list[Path] = []
    for raw in dict.fromkeys(paths):
        path = Path(raw).resolve()
        if not path.is_relative_to(root):
            logger.info("project_file_outside_output", extra={"path": raw})
            continue
        if path not in taken and path.is_file():
            own.append(path)
    return own


def remove_files(paths: Sequence[Path]) -> int:
    """Стереть файлы — **после** коммита: откат не оставит кейсов без файлов.
    Не стёрся — в лог с путём: строки уже ушли, файл без строки — мусор."""
    removed = 0
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("project_file_not_removed", extra={"path": str(path), "error": str(exc)})
            continue
        removed += 1
    return removed


@dataclass(frozen=True, slots=True)
class PackCheck:
    """Число PDF и результат сверки с артефактами по одному чтению архива."""

    count: int | None
    deleted: bool = False
    publication_revoked: bool = False

    @property
    def unusable(self) -> bool:
        return not self.count


def _pack_contents(pack: Path) -> tuple[int | None, frozenset[str]]:
    try:
        pdfs = _packed_pdfs(pack)
    except (RuntimeError, EOFError, ValueError, zlib.error) as exc:
        # Зашифрованные записи и ошибки распаковки могут не дать BadZipFile.
        logger.warning("pack_unreadable", extra={"path": str(pack), "error": str(exc)})
        return None, frozenset()
    if pdfs is None:
        return None, frozenset()
    return len(pdfs), frozenset(hashlib.sha256(pdf).hexdigest() for pdf in pdfs)


async def check_pack(session: AsyncSession, pack: Path, *, without: int | None = None) -> PackCheck:
    """Сверить PDF по содержимому. Без читаемых PDF выдача запрещена."""
    count, sums = await asyncio.to_thread(_pack_contents, pack)
    if not sums:
        return PackCheck(count)
    stmt = (
        select(CaseArtifact.checksum, Case.anonymized, Project.publishable)
        .select_from(CaseArtifact)
        .join(Case, Case.id == CaseArtifact.case_id)
        .join(Project, Project.id == Case.project_id)
        .where(CaseArtifact.checksum.in_(sums))
    )
    if without is not None:
        stmt = stmt.where(Case.project_id != without)
    # Одинаковый PDF бывает у нескольких кампаний. Проверяем каждую запись,
    # даже если у другой кампании с той же суммой разрешение осталось.
    found: set[str] = set()
    revoked = False
    for checksum, anonymized, publishable in (await session.execute(stmt)).all():
        found.add(checksum)
        if missing_publication_warning(anonymized=anonymized, publishable=publishable):
            revoked = True
    return PackCheck(count, deleted=bool(sums - found), publication_revoked=revoked)


async def holds_deleted_case(
    session: AsyncSession, pack: Path, *, without: int | None = None
) -> bool:
    """Предпросмотр удаления учитывает только подтверждённое исчезновение PDF."""
    return (await check_pack(session, pack, without=without)).deleted
