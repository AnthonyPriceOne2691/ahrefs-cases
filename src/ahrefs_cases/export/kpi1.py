"""KPI 1 — число проектов, впервые получивших PDF в московском месяце."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.storage._enums import ArtifactFormat
from ahrefs_cases.storage.models.case import Case, CaseArtifact
from ahrefs_cases.storage.models.project import Project

_MOSCOW = ZoneInfo("Europe/Moscow")


async def count_first_pdfs(session: AsyncSession, year: int, month: int) -> int:
    """Посчитать первые PDF всех сохранившихся проектов, включая непубличные.

    Минимум берётся по всем версиям кейса за всю историю. Фильтр месяца
    применяется к минимуму, иначе пересборка попадёт в следующий месяц.
    Каждая кампания одного домена имеет собственный идентификатор проекта.
    """
    start = datetime(year, month, 1, tzinfo=_MOSCOW)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=_MOSCOW)
    else:
        end = datetime(year, month + 1, 1, tzinfo=_MOSCOW)

    first_pdf = func.min(CaseArtifact.built_at)
    projects = (
        select(Case.project_id)
        .join(Project, Project.id == Case.project_id)
        .join(CaseArtifact, CaseArtifact.case_id == Case.id)
        .where(CaseArtifact.fmt == ArtifactFormat.PDF)
        .group_by(Case.project_id)
        .having(first_pdf >= start, first_pdf < end)
        .subquery()
    )
    count = await session.scalar(select(func.count()).select_from(projects))
    return int(count or 0)
