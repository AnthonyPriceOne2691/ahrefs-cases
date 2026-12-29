"""KPI 1 — ручной подсчёт первых PDF двенадцати синтетических проектов."""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.export.kpi1 import count_first_pdfs
from ahrefs_cases.export.removal import delete_rows
from ahrefs_cases.storage._enums import ArtifactFormat, CaseStatus, Group, MetricSource
from ahrefs_cases.storage.models.case import Case, CaseArtifact
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset
from ahrefs_cases.storage.models.verdict import Verdict


async def _campaign(
    session: AsyncSession, ruleset_id: int, number: int
) -> tuple[Project, Case]:
    domain = "pair.example" if number in (5, 6) else f"campaign-{number}.example"
    project = Project(
        domain=domain,
        period_start=date(2024 if number == 5 else 2025, 1, 1),
        period_end=date(2025, 12, 1),
        niche="fintech",
        geo="US",
        service_type="seo",
        client="Example",
        owner="tester",
        publishable=number != 9,
    )
    session.add(project)
    await session.flush()
    verdict = Verdict(
        project_id=project.id,
        ruleset_id=ruleset_id,
        group=Group.GOOD,
        source=MetricSource.FIXTURE,
    )
    session.add(verdict)
    await session.flush()
    case = Case(
        project_id=project.id,
        verdict_id=verdict.id,
        version=1,
        anonymized=not project.publishable,
        status=CaseStatus.BUILT,
    )
    session.add(case)
    await session.flush()
    return project, case


def _artifact(
    case: Case, at: datetime, fmt: ArtifactFormat = ArtifactFormat.PDF
) -> CaseArtifact:
    name = f"case-{case.id}-{at:%Y%m%d%H%M}.{fmt.value}"
    return CaseArtifact(case_id=case.id, fmt=fmt, path=name, filename=name, built_at=at)


async def test_first_pdf_month_for_twelve_projects(db_session: AsyncSession) -> None:
    """Время задано в UTC, ожидаемые месяцы определены вручную по Москве."""
    ruleset = Ruleset(version="kpi1-fixture", payload={})
    db_session.add(ruleset)
    await db_session.flush()
    projects: dict[int, Project] = {}
    cases: dict[int, Case] = {}
    for number in range(1, 13):
        projects[number], cases[number] = await _campaign(db_session, ruleset.id, number)

    assert projects[5].domain == projects[6].domain
    assert projects[5].id != projects[6].id
    assert not projects[9].publishable
    assert await count_first_pdfs(db_session, 2026, 2) == 0

    january = datetime(2026, 1, 15, 12, tzinfo=UTC)
    february = datetime(2026, 2, 15, 12, tzinfo=UTC)
    march = datetime(2026, 3, 10, 12, tzinfo=UTC)
    second_version = Case(
        project_id=projects[3].id,
        verdict_id=cases[3].verdict_id,
        version=2,
        status=CaseStatus.BUILT,
    )
    db_session.add(second_version)
    await db_session.flush()

    db_session.add_all(
        [
            # В Москве 31 января 23:30 и 1 февраля 00:30.
            _artifact(cases[1], datetime(2026, 1, 31, 20, 30, tzinfo=UTC)),
            _artifact(cases[2], datetime(2026, 1, 31, 21, 30, tzinfo=UTC)),
            # Более позднюю версию записываем первой, чтобы проверить минимум времени.
            _artifact(second_version, february),
            _artifact(cases[3], january),
            _artifact(cases[4], february),
            _artifact(cases[4], datetime(2026, 2, 20, tzinfo=UTC)),
            _artifact(cases[4], march),
            _artifact(cases[5], february),
            _artifact(cases[6], february),
            # У проекта 7 есть готовый кейс без файла, у 8 только HTML.
            _artifact(cases[8], february, ArtifactFormat.HTML),
            _artifact(cases[9], february),
            _artifact(cases[10], february),
            # HTML не определяет месяц первого PDF. Обе границы ровно в полночь МСК.
            _artifact(cases[11], january, ArtifactFormat.HTML),
            _artifact(cases[11], datetime(2026, 1, 31, 21, tzinfo=UTC)),
            _artifact(cases[12], datetime(2026, 2, 28, 21, tzinfo=UTC)),
        ]
    )
    await db_session.flush()
    assert await count_first_pdfs(db_session, 2026, 2) == 7
    await delete_rows(db_session, projects[10])
    await db_session.flush()

    # Январь — 1, 3. Февраль — 2, 4, 5, 6, 9, 11. Март — 12.
    assert await count_first_pdfs(db_session, 2026, 1) == 2
    assert await count_first_pdfs(db_session, 2026, 2) == 6
    assert await count_first_pdfs(db_session, 2026, 3) == 1
    assert await count_first_pdfs(db_session, 2026, 4) == 0
    assert await count_first_pdfs(db_session, 2025, 2) == 0


async def test_first_pdf_at_new_year(db_session: AsyncSession) -> None:
    ruleset = Ruleset(version="kpi1-new-year", payload={})
    db_session.add(ruleset)
    await db_session.flush()
    _, december = await _campaign(db_session, ruleset.id, 1)
    _, january = await _campaign(db_session, ruleset.id, 2)
    db_session.add_all(
        [
            _artifact(december, datetime(2026, 12, 31, 20, 59, tzinfo=UTC)),
            _artifact(january, datetime(2026, 12, 31, 21, tzinfo=UTC)),
        ]
    )
    await db_session.flush()
    assert await count_first_pdfs(db_session, 2026, 12) == 1
    assert await count_first_pdfs(db_session, 2027, 1) == 1
