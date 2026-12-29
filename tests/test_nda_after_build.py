"""№2337. Пометка проекта после сборки и выдача каждой версии кейса."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import date
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.api import deps
from ahrefs_cases.api.routers import cases
from ahrefs_cases.cases.store import store_artifact
from ahrefs_cases.classify.rulesets import seed_thresholds
from ahrefs_cases.storage import UserGroup
from ahrefs_cases.storage._enums import CaseStatus, Group, MetricSource
from ahrefs_cases.storage.models.case import Case
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.user import User
from ahrefs_cases.storage.models.verdict import Verdict

DOMAIN = "campaign.example"
WARNING = "Проект стал непубличным. Пересоберите кейс: в файле нет предупреждения"
PUBLIC_PDF = b"%PDF-1.7\npublic campaign\n%%EOF"
WARNED_PDF = b"%PDF-1.7\npublication warning\n%%EOF"


@pytest.fixture
async def client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(cases.router)
    app.dependency_overrides[deps.get_session] = lambda: db_session
    app.dependency_overrides[deps.current_user] = lambda: User(group=UserGroup.USER)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def _campaign(session: AsyncSession, year: int, ruleset_id: int) -> tuple[Project, Verdict]:
    project = Project(
        domain=DOMAIN,
        period_start=date(year, 1, 1),
        period_end=date(year, 12, 1),
        niche="fixture",
        geo="US",
        service_type="seo",
        client="Fixture",
        owner="Tester",
        publishable=True,
    )
    session.add(project)
    await session.flush()
    verdict = Verdict(
        project_id=project.id,
        ruleset_id=ruleset_id,
        group=Group.GOOD,
        score=1.0,
        reasons={},
        point_a={"values": {"org_traffic": 100}},
        point_b={"values": {"org_traffic": 200}},
        source=MetricSource.FIXTURE,
    )
    session.add(verdict)
    await session.flush()
    return project, verdict


async def _build(
    session: AsyncSession, directory: Path, project: Project, verdict: Verdict, version: int
) -> Case:
    case = Case(
        project_id=project.id,
        verdict_id=verdict.id,
        version=version,
        anonymized=not project.publishable,
        status=CaseStatus.BUILT,
        highlights={},
    )
    session.add(case)
    await session.flush()
    path = directory / f"{project.domain}-{project.id}-v{version}.pdf"
    await asyncio.to_thread(path.write_bytes, WARNED_PDF if case.anonymized else PUBLIC_PDF)
    await store_artifact(session, case_id=case.id, path=path)
    return case


async def test_list_reads_current_permission_without_changing_history(
    db_session: AsyncSession, client: AsyncClient, tmp_path: Path
) -> None:
    rules = await seed_thresholds(db_session)
    project, verdict = await _campaign(db_session, 2024, rules.id)
    old = await _build(db_session, tmp_path, project, verdict, 1)
    url = f"/api/cases?project_id={project.id}"
    before = await client.get(url)
    assert before.status_code == 200
    (original,) = before.json()
    assert original["anonymized"] is False
    assert original["outdated"] is None
    assert original["domain"] == DOMAIN
    assert original["filename"] == f"{DOMAIN}-{project.id}-v1.pdf"
    project.publishable = False
    await db_session.flush()
    current = await client.get(url)
    assert current.status_code == 200
    assert current.json() == [{**original, "anonymized": True}]
    warned = await _build(db_session, tmp_path, project, verdict, 2)
    history = await client.get(f"{url}&all_versions=true")
    assert history.status_code == 200
    assert {row["id"]: row["anonymized"] for row in history.json()} == {
        old.id: True,
        warned.id: True,
    }
    project.publishable = True
    await db_session.flush()
    restored = await client.get(f"{url}&all_versions=true")
    assert restored.status_code == 200
    assert {row["id"]: row["anonymized"] for row in restored.json()} == {
        old.id: False,
        warned.id: False,
    }
    assert all(row["outdated"] is None for row in restored.json())
    await db_session.refresh(old)
    await db_session.refresh(warned)
    assert old.anonymized is False
    assert warned.anonymized is True


async def test_download_checks_requested_version_and_allows_permission_restored(
    db_session: AsyncSession, client: AsyncClient, tmp_path: Path
) -> None:
    rules = await seed_thresholds(db_session)
    project, verdict = await _campaign(db_session, 2024, rules.id)
    old = await _build(db_session, tmp_path, project, verdict, 1)
    url = f"/api/cases/{old.id}/download"
    first = await client.get(url)
    assert first.status_code == 200
    assert first.content == PUBLIC_PDF
    project.publishable = False
    await db_session.flush()
    blocked = await client.get(url)
    assert blocked.status_code == 409
    assert blocked.json() == {"detail": WARNING}
    warned = await _build(db_session, tmp_path, project, verdict, 2)
    warned_url = f"/api/cases/{warned.id}/download"
    fresh = await client.get(warned_url)
    assert fresh.status_code == 200
    assert fresh.content == WARNED_PDF
    assert (await client.get(url)).status_code == 409
    project.publishable = True
    await db_session.flush()
    restored = await client.get(url)
    assert restored.status_code == 200
    assert restored.content == PUBLIC_PDF
    assert restored.headers["content-disposition"] == first.headers["content-disposition"]
    still_warned = await client.get(warned_url)
    assert still_warned.status_code == 200
    assert still_warned.content == WARNED_PDF


async def test_selection_rejects_only_unsafe_campaign_of_same_domain(
    db_session: AsyncSession, client: AsyncClient, tmp_path: Path
) -> None:
    rules = await seed_thresholds(db_session)
    project, verdict = await _campaign(db_session, 2024, rules.id)
    twin, other_verdict = await _campaign(db_session, 2025, rules.id)
    old = await _build(db_session, tmp_path, project, verdict, 1)
    other = await _build(db_session, tmp_path, twin, other_verdict, 1)
    project.publishable = False
    await db_session.flush()
    url = "/api/cases/selection/download"
    blocked = await client.get(url, params={"ids": [other.id, old.id]})
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert WARNING in detail
    assert DOMAIN in detail
    assert f"№{project.id}" in detail
    assert f"№{twin.id}" not in detail
    allowed = await client.get(f"/api/cases/{other.id}/download")
    assert allowed.status_code == 200
    assert allowed.content == PUBLIC_PDF
    warned = await _build(db_session, tmp_path, project, verdict, 2)
    safe = await client.get(url, params={"ids": [other.id, warned.id]})
    assert safe.status_code == 200
    with ZipFile(BytesIO(safe.content)) as archive:
        assert archive.namelist() == [f"{DOMAIN}-{twin.id}-v1.pdf", f"{DOMAIN}-{project.id}-v2.pdf"]
        assert [archive.read(name) for name in archive.namelist()] == [PUBLIC_PDF, WARNED_PDF]
    mixed = await client.get(url, params={"ids": [warned.id, old.id]})
    assert mixed.status_code == 409
    project.publishable = True
    await db_session.flush()
    restored = await client.get(url, params={"ids": [old.id, warned.id]})
    assert restored.status_code == 200
    with ZipFile(BytesIO(restored.content)) as archive:
        assert [archive.read(name) for name in archive.namelist()] == [PUBLIC_PDF, WARNED_PDF]
