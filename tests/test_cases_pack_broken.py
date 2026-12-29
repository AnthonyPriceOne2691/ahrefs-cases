"""Строка 51. Проверка выдачи пачки дня и независимой копии прогона."""

from __future__ import annotations

import asyncio
import hashlib
import zlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi import HTTPException
from fastapi.responses import FileResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases import config
from ahrefs_cases.api.routers import alerts, cases, runs
from ahrefs_cases.export.removal import holds_deleted_case
from ahrefs_cases.storage.models.run import Run

PDF = b"%PDF-1.7 synthetic case\n%%EOF"
KEPT = "runs/7/copy.zip"


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(config.export, "output_dir", tmp_path)
    (tmp_path / KEPT).parent.mkdir(parents=True)
    db = AsyncMock(spec=AsyncSession)
    db.get.return_value = Run(id=7, params_snapshot={"pack": KEPT})
    rows = MagicMock()
    rows.all.return_value = [(hashlib.sha256(PDF).hexdigest(), False, True)]
    db.execute.return_value = rows
    return db


def _write(path: Path, kind: str) -> None:
    if kind == "broken":
        path.write_bytes(b"not a zip")
        return
    with ZipFile(path, "w") as archive:
        if kind == "csv":
            archive.writestr("кейсы.csv", "список")
        elif kind == "valid":
            archive.writestr("первый.PDF", PDF)
            archive.writestr("второй.pdf", PDF)
        elif kind == "damaged":
            archive.writestr("кейс.pdf", PDF)
        elif kind == "deflate":
            archive.writestr("case.pdf", PDF, compress_type=ZIP_DEFLATED)
    if kind == "damaged":
        path.write_bytes(path.read_bytes().replace(PDF, b"X" * len(PDF)))
    elif kind == "deflate":
        data = bytearray(path.read_bytes())
        # В локальном заголовке ZIP за фиксированными 30 байтами идут имя и допполя.
        name_size = int.from_bytes(data[26:28], "little")
        extra_size = int.from_bytes(data[28:30], "little")
        offset = 30 + name_size + extra_size
        # BTYPE=11 зарезервирован в DEFLATE и вызывает ошибку распаковки.
        data[offset] |= 0b110
        path.write_bytes(data)
        with ZipFile(path) as archive, pytest.raises(zlib.error):
            archive.read("case.pdf")


@pytest.mark.parametrize("kind", ["broken", "empty", "csv", "damaged", "deflate"])
async def test_unusable_pack_is_not_ready(tmp_path: Path, session: AsyncMock, kind: str) -> None:
    _write(tmp_path / "кейсы.zip", kind)
    state = await cases.pack_state(session)
    assert not state.exists
    assert state.outdated is None
    assert "соберите пачку кейсов заново" in state.note
    reason = "нет PDF" if kind in {"empty", "csv"} else "не читается"
    assert reason in state.note
    (alert,) = await alerts._ready_bundle(session)
    assert alert.kind == "cases_pack_blocked"
    assert alert.severity == "warning"
    assert state.note in alert.message
    with pytest.raises(HTTPException) as error:
        await cases.download_pack(session)
    assert error.value.status_code == 409
    assert error.value.detail == state.note
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("kind", ["broken", "empty", "csv", "damaged", "deflate"])
async def test_run_copy_checked_separately(tmp_path: Path, session: AsyncMock, kind: str) -> None:
    _write(tmp_path / "кейсы.zip", "valid")
    _write(tmp_path / KEPT, kind)
    with pytest.raises(HTTPException) as error:
        await runs.download_run_pack(7, session)
    assert error.value.status_code == 409
    assert "соберите пачку кейсов заново" in error.value.detail
    assert "удалённого" not in error.value.detail
    current = await cases.download_pack(session)
    assert current.status_code == 200
    await _assert_daily_download(current, tmp_path / "кейсы.zip")


async def _assert_daily_download(response: FileResponse, source: Path) -> None:
    expected = await asyncio.to_thread(source.read_bytes)
    copy = Path(response.path)
    independent = not await asyncio.to_thread(copy.samefile, source)
    transport = ASGITransport(app=response)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        delivered = await client.get("/")
    assert independent
    assert response.filename == source.name
    assert delivered.status_code == 200
    assert delivered.content == expected
    assert not await asyncio.to_thread(copy.exists)
    assert await asyncio.to_thread(source.read_bytes) == expected


async def test_good_pack_keeps_both_entries(tmp_path: Path, session: AsyncMock) -> None:
    path = tmp_path / "кейсы.zip"
    _write(path, "valid")
    _write(tmp_path / KEPT, "valid")
    state = await cases.pack_state(session)
    assert state.exists
    assert state.outdated is None
    assert state.filename == path.name
    (alert,) = await alerts._ready_bundle(session)
    assert alert.kind == "cases_ready"
    assert alert.severity == "good"
    assert "кейсов внутри — 2" in alert.message
    current = await cases.download_pack(session)
    kept = await runs.download_run_pack(7, session)
    assert current.status_code == kept.status_code == 200
    await _assert_daily_download(current, path)
    assert kept.path == tmp_path / KEPT
    assert not await holds_deleted_case(session, path, without=23)


async def test_deleted_case_keeps_its_reason(tmp_path: Path, session: AsyncMock) -> None:
    path = tmp_path / "кейсы.zip"
    _write(path, "valid")
    _write(tmp_path / KEPT, "valid")
    session.execute.return_value.all.return_value = []
    assert await holds_deleted_case(session, path, without=23)
    state = await cases.pack_state(session)
    assert state.exists
    assert state.outdated == "project_deleted"
    assert state.note == cases.PACK_OF_DELETED
    (alert,) = await alerts._ready_bundle(session)
    assert alert.kind == "cases_pack_blocked"
    assert alert.severity == "warning"
    assert cases.PACK_OF_DELETED in alert.message
    with pytest.raises(HTTPException) as current:
        await cases.download_pack(session)
    assert current.value.status_code == 409
    assert current.value.detail == cases.PACK_OF_DELETED
    with pytest.raises(HTTPException) as kept:
        await runs.download_run_pack(7, session)
    assert kept.value.status_code == 409
    assert kept.value.detail == runs.RUN_PACK_OF_DELETED


async def test_missing_pack_stays_missing(session: AsyncMock) -> None:
    assert not (await cases.pack_state(session)).exists
    assert await alerts._ready_bundle(session) == []
    with pytest.raises(HTTPException) as current:
        await cases.download_pack(session)
    assert current.value.status_code == 404
    with pytest.raises(HTTPException) as kept:
        await runs.download_run_pack(7, session)
    assert kept.value.status_code == 404
