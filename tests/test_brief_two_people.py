"""№2466. Правки брифа из двух независимых транзакций PostgreSQL."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.api.routers.briefs import BriefPatch, edit_brief
from ahrefs_cases.intake import upsert
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.intake.drafts import ProjectDraft
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.user import User
from ahrefs_cases.storage.session import get_sessionmaker


@pytest.fixture
async def brief_project(migrated_db: None) -> AsyncIterator[tuple[int, str]]:
    """Обе сессии видят созданную строку. Убираем только свой проект."""
    factory = get_sessionmaker()
    domain = f"brief-{uuid4().hex}.example.com"
    async with factory.begin() as session:
        project = Project(
            domain=domain,
            period_start=date(2025, 1, 1),
            period_end=date(2025, 12, 1),
            niche="travel",
            geo="DE",
            service_type="seo",
            client="Fixture",
            owner="tester",
            publishable=True,
            work_volume=10,
            notes="",
            brief={"client_request": "исходный запрос"},
        )
        session.add(project)
        await session.flush()
        project_id = project.id
    try:
        yield project_id, domain
    finally:
        async with factory.begin() as session:
            await session.execute(
                delete(Project).where(Project.id == project_id, Project.domain == domain)
            )


async def _saved(project_id: int) -> dict[str, str]:
    async with get_sessionmaker()() as session:
        result = await session.execute(select(Project.brief).where(Project.id == project_id))
        return result.scalar_one()


async def test_edit_during_import(
    brief_project: tuple[int, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id, domain = brief_project
    factory = get_sessionmaker()
    original = upsert._load_existing
    edited = False

    async def load_then_edit(
        session: AsyncSession, drafts: list[ProjectDraft]
    ) -> dict[tuple[str, object, object], Project]:
        nonlocal edited
        existing = await original(session, drafts)
        assert existing[drafts[0].key].id == project_id
        # Импорт уже прочитал бриф. Карточка фиксирует правку до его UPDATE.
        async with factory.begin() as editor:
            await edit_brief(
                project_id,
                BriefPatch(fields={"goals": "рост заявок"}, nda=True),
                editor,
                User(full_name="Первый"),
            )
        edited = True
        return existing

    monkeypatch.setattr(upsert, "_load_existing", load_then_edit)
    table = parse_csv_text(
        "domain,period_start,period_end,niche,geo,service_type,work_volume,client,owner,"
        "publishable,site_type,client_request\n"
        f"{domain},2025-01-01,2025-12-01,travel,DE,seo,10,Fixture,tester,да,SaaS,\n",
        origin="test",
    )
    async with factory.begin() as importer:
        report = await accept(importer, table)
        assert report.updated == 1
        assert report.project_ids == (project_id,)
    assert edited
    assert await _saved(project_id) == {
        "client_request": "исходный запрос",
        "goals": "рост заявок",
        "prepared_by": "Первый",
        "site_type": "saas",
    }
    async with factory() as reader:
        stmt = select(Project.publishable).where(Project.id == project_id)
        assert await reader.scalar(stmt) is False


@pytest.mark.parametrize(
    ("second_fields", "expected"),
    [
        (
            {"works_done": "аудит"},
            {"goals": "рост", "works_done": "аудит", "client_request": "исходный запрос"},
        ),
        ({"goals": "продажи"}, {"goals": "продажи", "client_request": "исходный запрос"}),
        ({"client_request": "  "}, {"goals": "рост"}),
        ({"goals": ""}, {"client_request": "исходный запрос"}),
    ],
    ids=["different-fields", "last-write", "clear-other", "clear-latest"],
)
async def test_two_editors(
    brief_project: tuple[int, str], second_fields: dict[str, str], expected: dict[str, str]
) -> None:
    project_id, _ = brief_project
    factory = get_sessionmaker()
    async with factory.begin() as second:
        # Сохраняем ссылку на старый объект в identity map второй сессии.
        stale = await second.get(Project, project_id)
        assert stale is not None
        async with factory.begin() as first:
            await edit_brief(
                project_id,
                BriefPatch(fields={"goals": "рост"}),
                first,
                User(full_name="Первый"),
            )
        assert stale.brief == {"client_request": "исходный запрос"}
        response = await edit_brief(
            project_id, BriefPatch(fields=second_fields), second, User(full_name="Второй")
        )
        wanted = {**expected, "prepared_by": "Первый"}
        assert response.fields == wanted
        assert stale.brief == wanted
    assert await _saved(project_id) == wanted
