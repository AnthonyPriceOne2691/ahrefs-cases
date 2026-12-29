"""№2337. Отзыв разрешения после сборки пачки и копии прогона."""

from __future__ import annotations

import asyncio
import csv
from collections.abc import AsyncIterator
from io import BytesIO, StringIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_cases_archive import _case
from tests.test_nda_after_build import PUBLIC_PDF, _build, _campaign

from ahrefs_cases import config
from ahrefs_cases.api import deps
from ahrefs_cases.api.routers import alerts, cases, runs
from ahrefs_cases.cases.store import store_artifact, store_case
from ahrefs_cases.classify.rulesets import seed_thresholds
from ahrefs_cases.export.archive import ToPack, keep_run_pack, pack
from ahrefs_cases.export.removal import holds_deleted_case
from ahrefs_cases.storage import UserGroup
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run
from ahrefs_cases.storage.models.user import User
from ahrefs_cases.storage.models.verdict import Verdict

WARNING = "в пачке кейс, который стал непубличным — пересоберите кейсы"
STATE = "/api/cases/pack"
DOWNLOAD = "/api/cases/pack/download"


@pytest.fixture
async def client(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(config.export, "output_dir", tmp_path)
    app = FastAPI()
    app.include_router(cases.router)
    app.include_router(runs.router)
    app.dependency_overrides[deps.get_session] = lambda: db_session
    app.dependency_overrides[deps.current_user] = lambda: User(group=UserGroup.USER)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def _keep(session: AsyncSession, directory: Path, author: User) -> str:
    run = Run(started_by=author.id)
    session.add(run)
    await session.flush()
    kept = await asyncio.to_thread(keep_run_pack, directory, run.id, None)
    assert kept is not None
    assert kept.cases == 1
    run.params_snapshot = {"pack": kept.path}
    await session.flush()
    return f"/api/runs/{run.id}/pack"


async def _pack_version(
    session: AsyncSession, directory: Path, project: Project, verdict: Verdict, version: int
) -> bytes:
    data = _case(
        title=project.domain,
        domain=project.domain,
        anonymized=not project.publishable,
        version=version,
    )
    wanted = ToPack(project.id, project.domain, data)
    bundle = await asyncio.to_thread(pack, [wanted], output_dir=directory, name="day.zip")
    (item,) = bundle.packed
    row = await store_case(session, project_id=project.id, verdict_id=verdict.id, case=item.case)
    assert row.version == version
    await store_artifact(session, case_id=row.id, path=item.path)
    return await asyncio.to_thread(bundle.path.read_bytes)


async def _blocked(client: AsyncClient, url: str) -> None:
    response = await client.get(url)
    assert response.status_code == 409
    assert response.json() == {"detail": WARNING}


async def _available(client: AsyncClient, url: str, expected: bytes) -> None:
    response = await client.get(url)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.content == expected


async def test_revocation_blocks_day_and_copy_until_rebuilt(
    db_session: AsyncSession, client: AsyncClient, tmp_path: Path
) -> None:
    rules = await seed_thresholds(db_session)
    project, verdict = await _campaign(db_session, 2024, rules.id)
    author = User(
        email="pack@example.test",
        full_name="Fixture",
        password_hash="unused",
        group=UserGroup.USER,
    )
    db_session.add(author)
    await db_session.flush()
    original = await _pack_version(db_session, tmp_path, project, verdict, 1)
    old_copy = await _keep(db_session, tmp_path, author)
    await _available(client, DOWNLOAD, original)
    await _available(client, old_copy, original)
    project.publishable = False
    await db_session.flush()
    state = await client.get(STATE)
    assert state.status_code == 200
    assert state.json()["exists"] is True
    assert state.json()["outdated"] == "publication_revoked"
    assert state.json()["note"] == WARNING
    await _blocked(client, DOWNLOAD)
    await _blocked(client, old_copy)
    (alert,) = await alerts._ready_bundle(db_session)
    assert alert.kind == "cases_pack_blocked"
    assert alert.severity == "warning"
    assert WARNING in alert.message
    assert "готов" not in alert.message.lower()
    rebuilt = await _pack_version(db_session, tmp_path, project, verdict, 2)
    new_copy = await _keep(db_session, tmp_path, author)
    assert rebuilt != original
    with ZipFile(BytesIO(rebuilt)) as archive:
        listing = archive.read("кейсы.csv").decode("utf-8-sig")
        _, headers, row = list(csv.reader(StringIO(listing), delimiter=";"))
        assert row[headers.index("можно публиковать")] == "нет"
        assert row[headers.index("домен")] == project.domain
        assert archive.read(row[headers.index("файл")]).startswith(b"%PDF-")
    assert (await client.get(STATE)).json()["outdated"] is None
    await _available(client, DOWNLOAD, rebuilt)
    await _available(client, new_copy, rebuilt)
    await _blocked(client, old_copy)
    (ready,) = await alerts._ready_bundle(db_session)
    assert ready.kind == "cases_ready"
    project.publishable = True
    await db_session.flush()
    await _available(client, old_copy, original)
    await _available(client, new_copy, rebuilt)


@pytest.mark.parametrize("revoked_index", [0, 1])
async def test_shared_pdf_checks_every_campaign_by_content(
    db_session: AsyncSession, client: AsyncClient, tmp_path: Path, revoked_index: int
) -> None:
    rules = await seed_thresholds(db_session)
    campaigns = []
    for year in (2024, 2025):
        project, verdict = await _campaign(db_session, year, rules.id)
        await _build(db_session, tmp_path, project, verdict, 1)
        campaigns.append(project)
    path = tmp_path / "day.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("renamed.PDF", PUBLIC_PDF)
    original = await asyncio.to_thread(path.read_bytes)
    await _available(client, DOWNLOAD, original)
    revoked = campaigns[revoked_index]
    revoked.publishable = False
    await db_session.flush()
    await _blocked(client, DOWNLOAD)
    assert not await holds_deleted_case(db_session, path)
    assert not await holds_deleted_case(db_session, path, without=revoked.id)
    revoked.publishable = True
    await db_session.flush()
    await _available(client, DOWNLOAD, original)


async def test_one_unsafe_pdf_blocks_mixed_pack_only(
    db_session: AsyncSession, client: AsyncClient, tmp_path: Path
) -> None:
    rules = await seed_thresholds(db_session)
    project, verdict = await _campaign(db_session, 2024, rules.id)
    await _build(db_session, tmp_path, project, verdict, 1)
    other, other_verdict = await _campaign(db_session, 2025, rules.id)
    other.publishable = False
    await db_session.flush()
    safe = await _pack_version(db_session, tmp_path, other, other_verdict, 1)
    project.publishable = False
    await db_session.flush()
    await _available(client, DOWNLOAD, safe)
    with ZipFile(tmp_path / "day.zip", "a") as archive:
        archive.writestr("another.pdf", PUBLIC_PDF)
    await _blocked(client, DOWNLOAD)
    state = (await client.get(STATE)).json()
    assert state["note"] == WARNING
    assert state["outdated"] == "publication_revoked"
