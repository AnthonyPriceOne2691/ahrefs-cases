"""№2466. Права действующей сессии и сохранность данных после отказа API."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.owned_rows import active_versions, delete_owned, drop_ruleset, own_active_ruleset

from ahrefs_cases import config
from ahrefs_cases.api import security
from ahrefs_cases.api.deps import get_session, rights_of_user
from ahrefs_cases.api.main import app
from ahrefs_cases.cases.store import store_artifact
from ahrefs_cases.storage import Group, MetricSource, RunItemOutcome, RunStatus, UserGroup
from ahrefs_cases.storage import models as db
from ahrefs_cases.storage import session as storage_session
from ahrefs_cases.storage._enums import CaseStatus, ProjectStatus
from ahrefs_cases.storage.models.screenshot import ProjectScreenshot

LOGIN = "/api/auth/login"
ME = "/api/auth/me"
INITIAL = "synthetic-initial-2466"
REPLACEMENT = "synthetic-replacement-2466"
DOMAIN = f"other-{uuid4().hex}.people.example"
OWNER = "other@people.example"
RULESET = f"people-{uuid4().hex}"


@pytest.fixture
async def db_session(migrated_db: None) -> AsyncIterator[AsyncSession]:
    """Приложение и подготовка данных работают в независимых транзакциях PostgreSQL."""
    factory = storage_session.get_sessionmaker()
    emails: list[str] = []
    try:
        async with factory() as session:
            session.info["people_emails"] = emails
            yield session
    finally:
        async with factory.begin() as cleanup:
            await delete_owned(cleanup, domains=(DOMAIN,), emails=tuple(emails))
            await drop_ruleset(cleanup, RULESET)
        async with factory() as check:
            projects = select(db.Project.id).where(db.Project.domain == DOMAIN)
            people = select(db.User.id).where(db.User.email.in_(emails))
            assert await check.scalar(projects) is None
            assert await check.scalar(people) is None


@pytest.fixture
async def client(
    migrated_db: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[AsyncClient]:
    """Штатное приложение с временными каталогами и тестовой подписью."""
    monkeypatch.setattr(config.auth, "jwt_secret", uuid4().hex)
    monkeypatch.setattr(config.export, "output_dir", tmp_path)
    monkeypatch.setattr(config.export, "screenshots_dir", tmp_path / "screens")
    transport = ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as http:
            yield http


@pytest.fixture
async def project(db_session: AsyncSession) -> db.Project:
    row = db.Project(
        domain=DOMAIN,
        period_start=date(2025, 1, 1),
        period_end=date(2025, 12, 1),
        niche="travel",
        geo="DE",
        service_type="seo",
        client="Fixture",
        owner=OWNER,
        publishable=True,
        brief={"goals": "исходная цель"},
    )
    if not await active_versions(db_session):
        await own_active_ruleset(db_session, RULESET)
    db_session.add(row)
    await db_session.commit()
    async with storage_session.get_sessionmaker()() as check:
        stored = await check.get(db.Project, row.id)
        assert stored is not None
        assert stored.domain == DOMAIN
    return row


async def _person(
    session: AsyncSession, group: UserGroup = UserGroup.USER, **rights: bool
) -> db.User:
    person = db.User(
        email=f"{uuid4().hex}@people.example",
        password_hash=security.hash_password(INITIAL),
        group=group,
        permissions=rights,
    )
    session.info["people_emails"].append(person.email)
    session.add(person)
    await session.commit()
    return person


async def _login(client: AsyncClient, person: db.User, password: str = INITIAL) -> dict[str, str]:
    response = await client.post(LOGIN, json={"email": person.email, "password": password})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _unchanged(session: AsyncSession, project: db.Project) -> None:
    await session.refresh(project)
    assert project.domain == DOMAIN
    assert project.owner == OWNER
    assert project.brief == {"goals": "исходная цель"}
    assert project.publishable is True


async def test_disabled_open_tab(
    client: AsyncClient, db_session: AsyncSession, project: db.Project
) -> None:
    person = await _person(db_session)
    headers = await _login(client, person)
    path = f"/api/projects/{project.id}"
    assert (await client.get(path, headers=headers)).status_code == 200
    person.is_active = False
    await db_session.commit()
    response = await client.patch(f"{path}/brief", headers=headers, json={"nda": True})
    assert response.status_code == 401
    assert (await client.get(path, headers=headers)).status_code == 401
    await db_session.refresh(person)
    assert person.is_active is False
    await _unchanged(db_session, project)


async def test_group_change_in_open_tab(
    client: AsyncClient, db_session: AsyncSession, project: db.Project
) -> None:
    engineer = await _person(db_session, UserGroup.ENGINEER)
    catalog = await client.get("/api/users/rights", headers=await _login(client, engineer))
    assert catalog.status_code == 200
    groups = catalog.json()["groups"]
    assert "delete_projects" in groups["admin"]
    assert "delete_projects" not in groups["user"]
    assert all("edit_briefs" in groups[group.value] for group in UserGroup)
    person = await _person(db_session, UserGroup.ADMIN)
    headers = await _login(client, person)
    path = f"/api/projects/{project.id}"
    assert (await client.get(f"{path}/deletion", headers=headers)).status_code == 200
    person.group = UserGroup.USER
    await db_session.commit()
    assert (await client.delete(path, headers=headers)).status_code == 403
    current = await client.get(ME, headers=headers)
    assert current.status_code == 200
    assert "delete_projects" not in current.json()["rights"]
    await db_session.refresh(person)
    assert person.group == UserGroup.USER
    await _unchanged(db_session, project)


async def _active_managers(session: AsyncSession) -> dict[int, db.User]:
    stmt = select(db.User).where(db.User.is_active.is_(True), db.User.deleted_at.is_(None))
    users = await session.scalars(stmt.execution_options(populate_existing=True))
    return {user.id: user for user in users if "manage_users" in rights_of_user(user)}


@asynccontextmanager
async def _isolated_managers(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncSession]:
    """Коммиты запросов завершают только точки сохранения внутри общей транзакции."""
    snapshot = select(
        db.User.id,
        db.User.email,
        db.User.full_name,
        db.User.group,
        db.User.is_active,
        db.User.deleted_at,
        db.User.permissions,
    ).order_by(db.User.id)
    async with storage_session.get_engine().connect() as connection:
        transaction = await connection.begin()
        before = (await connection.execute(snapshot)).all()
        factory = async_sessionmaker(
            connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )

        async def request_session() -> AsyncIterator[AsyncSession]:
            async with factory.begin() as session:
                yield session

        try:
            with monkeypatch.context() as patch:
                patch.setitem(app.dependency_overrides, get_session, request_session)
                async with factory() as session:
                    session.info["people_emails"] = []
                    for user in (await _active_managers(session)).values():
                        user.is_active = False
                    await session.commit()
                    assert await _active_managers(session) == {}
                    yield session
        finally:
            assert transaction.is_active, "запрос завершил внешнюю транзакцию"
            await transaction.rollback()
            assert (await connection.execute(snapshot)).all() == before


async def _assert_last_manager(
    client: AsyncClient, session: AsyncSession, manager: db.User, headers: dict[str, str]
) -> None:
    assert set(await _active_managers(session)) == {manager.id}
    assert (await client.get("/api/users/rights", headers=headers)).status_code == 200
    response = await client.delete(f"/api/users/{manager.id}", headers=headers)
    assert response.status_code == 409
    assert "свою учётную запись" in response.json()["detail"]
    await session.refresh(manager)
    assert manager.is_active is True
    assert manager.deleted_at is None
    assert manager.group == UserGroup.ENGINEER
    assert set(await _active_managers(session)) == {manager.id}
    assert (await client.get("/api/users/rights", headers=headers)).status_code == 200


async def test_last_manager_keeps_access(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Единственный управляющий сохраняет доступ после отказа в самоудалении."""
    async with _isolated_managers(monkeypatch) as session:
        manager = await _person(session, UserGroup.ENGINEER)
        headers = await _login(client, manager)
        await _assert_last_manager(client, session, manager, headers)


async def test_last_manager_after_other_users(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Пользователи прежнего сценария остаются в базе со своими правами."""
    outsider = await _person(db_session, UserGroup.ADMIN)
    delegated = await _person(db_session, manage_users=True)
    reader = await _person(db_session)
    previous = set(await _active_managers(db_session))
    assert {outsider.id, delegated.id} <= previous
    assert reader.id not in previous

    async with _isolated_managers(monkeypatch) as session:
        first = await _person(session, UserGroup.ENGINEER)
        second = await _person(session, UserGroup.ENGINEER)
        assert set(await _active_managers(session)) == {first.id, second.id}
        headers = await _login(client, second)
        removed = await client.delete(f"/api/users/{first.id}", headers=headers)
        assert removed.status_code == 204
        assert await session.scalar(select(db.User.id).where(db.User.id == first.id)) is None
        await _assert_last_manager(client, session, second, headers)

    assert set(await _active_managers(db_session)) == previous
    await db_session.refresh(reader)
    assert reader.is_active is True
    assert reader.group == UserGroup.USER
    assert reader.permissions == {}


async def test_project_number_respects_read_permission(
    client: AsyncClient, db_session: AsyncSession, project: db.Project
) -> None:
    reader = await _person(db_session)
    assert reader.email != project.owner
    path = f"/api/projects/{project.id}"
    headers = await _login(client, reader)
    card = await client.get(path, headers=headers)
    assert card.status_code == 200
    assert card.json()["project"]["id"] == project.id
    assert card.json()["project"]["domain"] == DOMAIN
    assert (await client.get("/api/projects/0", headers=headers)).status_code == 404
    denied = await _person(db_session, read=False)
    refused = await client.get(path, headers=await _login(client, denied))
    assert refused.status_code == 403
    assert DOMAIN not in refused.text
    await _unchanged(db_session, project)


async def test_running_project_cannot_be_deleted(
    client: AsyncClient, db_session: AsyncSession, project: db.Project
) -> None:
    person = await _person(db_session, UserGroup.ADMIN)
    headers = await _login(client, person)
    project.status = ProjectStatus.COLLECTING
    run = db.Run(started_by=person.id, status=RunStatus.RUNNING, projects_total=1)
    db_session.add(run)
    await db_session.flush()
    item = db.RunItem(run_id=run.id, project_id=project.id, outcome=RunItemOutcome.OK)
    db_session.add(item)
    await db_session.commit()
    response = await client.delete(f"/api/projects/{project.id}", headers=headers)
    assert response.status_code == 409
    assert f"прогон {run.id}" in response.json()["detail"]
    await _unchanged(db_session, project)
    await db_session.refresh(run)
    await db_session.refresh(item)
    assert project.status == ProjectStatus.COLLECTING
    assert run.status == RunStatus.RUNNING
    assert (item.run_id, item.project_id) == (run.id, project.id)


async def test_screenshot_permissions(
    client: AsyncClient, db_session: AsyncSession, project: db.Project
) -> None:
    author = await _person(db_session)
    viewer = await _person(db_session, edit_briefs=False)
    denied = await _person(db_session, read=False)
    path = f"/api/projects/{project.id}/screenshots"
    buffer = BytesIO()
    Image.new("RGB", (320, 200), "white").save(buffer, format="PNG")
    raw = buffer.getvalue()
    viewer_headers = await _login(client, viewer)
    refused = await client.post(path, headers=viewer_headers, content=raw)
    assert refused.status_code == 403
    shots = select(ProjectScreenshot).where(ProjectScreenshot.project_id == project.id)
    assert await db_session.scalar(shots) is None
    upload = await client.post(path, headers=await _login(client, author), content=raw)
    assert upload.status_code == 201
    shot_id = upload.json()["id"]
    shot = f"/api/screenshots/{shot_id}"
    image = f"{shot}/image"
    assert (await client.get(image, headers=viewer_headers)).status_code == 200
    blocked = await client.get(image, headers=await _login(client, denied))
    assert blocked.status_code == 403
    assert not blocked.content.startswith(b"\x89PNG")
    assert (await client.delete(shot, headers=viewer_headers)).status_code == 403
    row = (await db_session.scalars(shots)).one()
    assert (row.id, row.project_id, row.uploaded_by) == (shot_id, project.id, author.id)
    assert (await client.get(image, headers=viewer_headers)).status_code == 200


async def test_pack_requires_read(
    client: AsyncClient, db_session: AsyncSession, project: db.Project, tmp_path: Path
) -> None:
    reader = await _person(db_session)
    denied = await _person(db_session, read=False)
    active = select(db.Ruleset.id).where(db.Ruleset.is_active.is_(True))
    ruleset_id = (await db_session.scalars(active)).one()
    verdict = db.Verdict(
        project_id=project.id, ruleset_id=ruleset_id, group=Group.GOOD, source=MetricSource.FIXTURE
    )
    db_session.add(verdict)
    await db_session.flush()
    case = db.Case(
        project_id=project.id, verdict_id=verdict.id, anonymized=False, status=CaseStatus.BUILT
    )
    db_session.add(case)
    await db_session.flush()
    pdf = tmp_path / f"{DOMAIN} — Кейс.pdf"
    pdf.write_bytes(b"%PDF-1.7\nfixture\n%%EOF")
    artifact = await store_artifact(db_session, case_id=case.id, path=pdf)
    await db_session.commit()
    digest = artifact.checksum
    archive = tmp_path / "кейсы-2026-09-11.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.write(pdf, arcname=pdf.name)
        manifest = f"домен;группа;файл\r\n{DOMAIN};good;{pdf.name}\r\n"
        bundle.writestr("кейсы.csv", manifest.encode("utf-8-sig"))
    path = "/api/cases/pack/download"
    allowed = await client.get(path, headers=await _login(client, reader))
    assert allowed.status_code == 200
    assert allowed.content == archive.read_bytes()
    refused = await client.get(path, headers=await _login(client, denied))
    assert refused.status_code == 403
    assert not refused.content.startswith(b"PK")
    await db_session.refresh(artifact)
    await db_session.refresh(case)
    assert (artifact.case_id, artifact.checksum) == (case.id, digest)
    assert case.project_id == project.id
    assert archive.read_bytes() == allowed.content


async def test_old_password_after_replacement(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    person = await _person(db_session)
    await _login(client, person)
    changed = security.hash_password(REPLACEMENT)
    person.password_hash = changed
    await db_session.commit()
    refused = await client.post(LOGIN, json={"email": person.email, "password": INITIAL})
    assert refused.status_code == 401
    assert "access_token" not in refused.json()
    headers = await _login(client, person, REPLACEMENT)
    assert (await client.get(ME, headers=headers)).status_code == 200
    await db_session.refresh(person)
    assert person.password_hash == changed
    assert person.is_active is True


async def test_brief_personal_denial(
    client: AsyncClient, db_session: AsyncSession, project: db.Project
) -> None:
    person = await _person(db_session, UserGroup.ENGINEER, edit_briefs=False)
    headers = await _login(client, person)
    current = await client.get(ME, headers=headers)
    assert current.status_code == 200
    assert "edit_briefs" not in current.json()["rights"]
    response = await client.patch(
        f"/api/projects/{project.id}/brief",
        headers=headers,
        json={"fields": {"goals": "замена"}, "nda": True},
    )
    assert response.status_code == 403
    await _unchanged(db_session, project)
    await db_session.refresh(person)
    assert person.permissions == {"edit_briefs": False}
