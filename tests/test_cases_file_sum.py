"""Строка 51. Целостность PDF при скачивании одного кейса и выборки."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import tempfile
from io import BytesIO
from pathlib import Path
from threading import get_ident
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.api import deps
from ahrefs_cases.api.routers import cases
from ahrefs_cases.cases import store
from ahrefs_cases.storage import UserGroup
from ahrefs_cases.storage.models.case import Case, CaseArtifact
from ahrefs_cases.storage.models.user import User

_ORIGINAL = b"%PDF-1.7\noriginal\n%%EOF"
_REPLACEMENT = b"%PDF-1.7\nreplaced\n%%EOF"
_SINGLE = "/api/cases/51/download"
_SELECTION = "/api/cases/selection/download?ids=51&ids=52"


def _artifact(directory: Path, case_id: int, content: bytes) -> CaseArtifact:
    path = directory / f"case-{case_id}.pdf"
    path.write_bytes(content)
    return CaseArtifact(
        case_id=case_id,
        path=str(path),
        filename=path.name,
        checksum=hashlib.sha256(content).hexdigest(),
    )


@pytest.fixture
def temporary_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "temporary"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


async def _read_artifact(artifact: CaseArtifact) -> bytes:
    return await asyncio.to_thread(Path(artifact.path).read_bytes)


async def _assert_clean(directory: Path) -> None:
    entries = await asyncio.to_thread(lambda: list(directory.iterdir()))
    assert entries == []


async def _download(url: str, *artifacts: CaseArtifact) -> Response:
    session = AsyncMock(spec=AsyncSession)
    result = Mock()
    result.all.return_value = [
        (
            item,
            Case(id=item.case_id, project_id=item.case_id, anonymized=False),
            True,
            "sum.example",
        )
        for item in artifacts
    ]
    session.execute.return_value = result
    app = FastAPI()
    app.include_router(cases.router)
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.current_user] = lambda: User(group=UserGroup.USER)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(url)


def _check_conflict(response: Response, caplog: pytest.LogCaptureFixture, case_id: int) -> None:
    assert response.status_code == 409
    detail = response.json()["detail"].lower()
    assert "кейс" in detail
    assert "пересобрать" in detail
    assert "/" not in detail
    assert "\\" not in detail
    assert any(
        record.name == cases.__name__
        and record.levelno >= logging.WARNING
        and record.getMessage() == "case_checksum_mismatch"
        and getattr(record, "case_id", None) == case_id
        for record in caplog.records
    )


async def test_intact_pdf_uses_checksum_outside_event_loop(
    tmp_path: Path, temporary_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = _artifact(tmp_path, 51, _ORIGINAL)
    original_checksum = store.checksum
    loop_thread = get_ident()
    calls: list[int] = []

    def observe(path: Path) -> str:
        calls.append(get_ident())
        return original_checksum(path)

    monkeypatch.setattr(store, "checksum", observe)
    response = await _download(_SINGLE, artifact)
    assert response.status_code == 200
    assert response.content == _ORIGINAL
    assert response.headers["content-type"] == "application/pdf"
    assert artifact.filename in response.headers["content-disposition"]
    assert len(calls) == 1
    assert loop_thread not in calls
    await _assert_clean(temporary_files)
    assert await _read_artifact(artifact) == _ORIGINAL


@pytest.mark.parametrize("damaged", [_ORIGINAL[:9], _REPLACEMENT], ids=["truncated", "replaced"])
async def test_changed_pdf_is_rejected(
    tmp_path: Path, temporary_files: Path, caplog: pytest.LogCaptureFixture, damaged: bytes
) -> None:
    assert len(_REPLACEMENT) == len(_ORIGINAL)
    artifact = _artifact(tmp_path, 51, _ORIGINAL)
    await asyncio.to_thread(Path(artifact.path).write_bytes, damaged)
    response = await _download(_SINGLE, artifact)
    _check_conflict(response, caplog, 51)
    assert str(tmp_path) not in response.text
    assert await _read_artifact(artifact) == damaged
    await _assert_clean(temporary_files)


async def test_selection_rejects_one_corrupt_pdf_and_removes_archive(
    tmp_path: Path, temporary_files: Path, caplog: pytest.LogCaptureFixture
) -> None:
    first = _artifact(tmp_path, 51, _ORIGINAL)
    second = _artifact(tmp_path, 52, _REPLACEMENT)
    await asyncio.to_thread(Path(second.path).write_bytes, _ORIGINAL)
    response = await _download(_SELECTION, first, second)
    _check_conflict(response, caplog, 52)
    assert str(tmp_path) not in response.text
    await _assert_clean(temporary_files)
    assert await _read_artifact(first) == _ORIGINAL
    assert await _read_artifact(second) == _ORIGINAL


async def test_intact_selection_checks_each_pdf_in_worker_and_cleans_up(
    tmp_path: Path, temporary_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _artifact(tmp_path, 51, _ORIGINAL)
    second = _artifact(tmp_path, 52, _REPLACEMENT)
    original_checksum = store.checksum
    loop_thread = get_ident()
    checked: list[str] = []

    def observe(path: Path) -> str:
        assert get_ident() != loop_thread
        digest = original_checksum(path)
        checked.append(digest)
        return digest

    monkeypatch.setattr(store, "checksum", observe)
    response = await _download(_SELECTION, first, second)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert checked == [first.checksum, second.checksum]
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.namelist() == [first.filename, second.filename]
        assert archive.read(first.filename) == _ORIGINAL
        assert archive.read(second.filename) == _REPLACEMENT
    await _assert_clean(temporary_files)


@pytest.mark.parametrize("url", [_SINGLE, _SELECTION])
async def test_missing_pdf_still_returns_404(
    tmp_path: Path, temporary_files: Path, url: str
) -> None:
    first = _artifact(tmp_path, 51, _ORIGINAL)
    second = _artifact(tmp_path, 52, _REPLACEMENT)
    await asyncio.to_thread(Path(first.path).unlink)
    response = await _download(url, first, second)
    assert response.status_code == 404
    assert str(tmp_path) not in response.text
    await _assert_clean(temporary_files)


@pytest.mark.parametrize("url", [_SINGLE, _SELECTION])
async def test_source_replaced_after_checksum_cannot_change_response(
    tmp_path: Path, temporary_files: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    first = _artifact(tmp_path, 51, _ORIGINAL)
    second = _artifact(tmp_path, 52, _REPLACEMENT)
    original_checksum = store.checksum

    def replace_after_check(path: Path) -> str:
        digest = original_checksum(path)
        if digest == first.checksum:
            Path(first.path).write_bytes(_REPLACEMENT)
        return digest

    monkeypatch.setattr(store, "checksum", replace_after_check)
    response = await _download(url, first, second)
    assert response.status_code == 200
    assert await _read_artifact(first) == _REPLACEMENT
    if url == _SINGLE:
        assert response.content == _ORIGINAL
    else:
        with ZipFile(BytesIO(response.content)) as archive:
            assert archive.read(first.filename) == _ORIGINAL
            assert archive.read(second.filename) == _REPLACEMENT
    await _assert_clean(temporary_files)
