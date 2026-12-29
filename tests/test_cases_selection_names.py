"""Имена и порядок PDF в ZIP выбранных кейсов."""

from __future__ import annotations

import hashlib
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.api import deps
from ahrefs_cases.api.routers import cases
from ahrefs_cases.storage import UserGroup
from ahrefs_cases.storage.models.case import Case, CaseArtifact
from ahrefs_cases.storage.models.user import User

_NAME = "магазин.example — Кейс v1.pdf"
_FIRST = b"%PDF-1.7\nfirst campaign\n%%EOF"
_SECOND = b"%PDF-1.7\nsecond campaign\n%%EOF"


def _artifact(directory: Path, case_id: int, name: str, content: bytes) -> CaseArtifact:
    path = directory / f"case-{case_id}.pdf"
    path.write_bytes(content)
    return CaseArtifact(
        case_id=case_id,
        path=str(path),
        filename=name,
        checksum=hashlib.sha256(content).hexdigest(),
    )


async def _selection(ids: list[int], *artifacts: CaseArtifact) -> list[tuple[str, bytes]]:
    session = AsyncMock(spec=AsyncSession)
    result = Mock()
    result.all.return_value = [
        (
            item,
            Case(id=item.case_id, project_id=100 + item.case_id, anonymized=False),
            True,
            "shop.example",
        )
        for item in artifacts
    ]
    session.execute.return_value = result
    app = FastAPI()
    app.include_router(cases.router)
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.current_user] = lambda: User(group=UserGroup.USER)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/cases/selection/download", params={"ids": ids})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        assert all(not item.is_dir() for item in archive.infolist())
        return [(item.filename, archive.read(item)) for item in archive.infolist()]


async def test_two_campaigns_keep_both_pdfs_in_selection_order(tmp_path: Path) -> None:
    first = _artifact(tmp_path, 51, _NAME, _FIRST)
    second = _artifact(tmp_path, 52, _NAME, _SECOND)
    # Порядок ответа базы обратен выбору человека. Повторный выбор не добавляет PDF.
    entries = await _selection([52, 51, 52], first, second)
    assert entries == [
        (_NAME, _SECOND),
        ("магазин.example — Кейс v1 (2).pdf", _FIRST),
    ]


async def test_selection_resolves_collisions_after_flattening(tmp_path: Path) -> None:
    first = _artifact(tmp_path, 51, "магазин/раздел — Кейс.pdf", _FIRST)
    second = _artifact(tmp_path, 52, "магазин\\раздел — Кейс.pdf", _SECOND)
    entries = await _selection([51, 52], second, first)
    assert entries == [
        ("магазин раздел — Кейс.pdf", _FIRST),
        ("магазин раздел — Кейс (2).pdf", _SECOND),
    ]
    assert all("/" not in name and "\\" not in name for name, _ in entries)


async def test_single_selection_keeps_original_name(tmp_path: Path) -> None:
    artifact = _artifact(tmp_path, 51, _NAME, _FIRST)
    assert await _selection([51], artifact) == [(_NAME, _FIRST)]


async def test_selection_skips_an_already_taken_counter(tmp_path: Path) -> None:
    first = _artifact(tmp_path, 51, _NAME, _FIRST)
    numbered = _artifact(tmp_path, 52, "магазин.example — Кейс v1 (2).pdf", _SECOND)
    third = _artifact(tmp_path, 53, _NAME, _FIRST)
    entries = await _selection([51, 52, 53], third, numbered, first)
    assert entries == [
        (_NAME, _FIRST),
        ("магазин.example — Кейс v1 (2).pdf", _SECOND),
        ("магазин.example — Кейс v1 (3).pdf", _FIRST),
    ]
