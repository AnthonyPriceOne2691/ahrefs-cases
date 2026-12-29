"""Выдача пачки кейсов по HTTP.

Примеры приёмки поставки `web-cases`: E9 (пачка есть), E10 (пачки нет — это
ответ, а не ошибка), E11 (скачивание без архива — `404`), E12 (скачивание
отдаёт тот самый файл).

Каталог выгрузки подменяется на временный: тест не должен ни видеть настоящую
пачку дев-стенда, ни оставлять свою рядом с ней.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from email.message import Message
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession
from tests.owned_rows import delete_owned, drop_ruleset

from ahrefs_cases.api import security
from ahrefs_cases.api.main import app
from ahrefs_cases.cases.store import store_artifact
from ahrefs_cases.storage import Group, MetricSource, UserGroup
from ahrefs_cases.storage._enums import CaseStatus
from ahrefs_cases.storage.models.case import Case
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset
from ahrefs_cases.storage.models.user import User
from ahrefs_cases.storage.models.verdict import Verdict

PASSWORD = "очень-длинный-пароль"
EMAIL = "packer@test.local"


@pytest.fixture(scope="module")
def writer() -> Iterator[Callable[[Callable[..., object]], None]]:
    """Своя сессия для записи мимо приложения — один цикл на модуль (урок L51)."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from ahrefs_cases import config

    loop = asyncio.new_event_loop()
    engine = create_async_engine(config.storage.database_url)

    def run(action: Callable[..., object]) -> None:
        async def _apply() -> None:
            async with AsyncSession(engine) as session:
                await action(session)
                await session.commit()

        loop.run_until_complete(_apply())

    try:
        yield run
    finally:
        loop.run_until_complete(engine.dispose())
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()


@pytest.fixture(autouse=True)
def jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    from ahrefs_cases import config

    monkeypatch.setattr(config.auth, "jwt_secret", "тестовый-секрет-подписи")


@pytest.fixture
def out_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Каталог выгрузки на время теста. Настоящий остаётся нетронутым."""
    from ahrefs_cases import config

    target = tmp_path / "out"
    target.mkdir()
    monkeypatch.setattr(config.export, "output_dir", target)
    return target


@pytest.fixture
def reader(
    migrated_db: None,
    writer: Callable[[Callable[..., object]], None],
) -> Iterator[None]:
    """Человек с правом `read`: пачка закрыта тем же правом, что и библиотека."""

    async def _cleanup(session: object) -> None:
        await delete_owned(session, emails=(EMAIL,))  # type: ignore[arg-type]

    async def _seed(session: object) -> None:
        session.add(  # type: ignore[attr-defined]
            User(
                email=EMAIL,
                full_name="Забирающий пачку",
                password_hash=security.hash_password(PASSWORD),
                group=UserGroup.USER,
            )
        )

    writer(_cleanup)
    writer(_seed)
    yield
    writer(_cleanup)


@pytest.fixture
def client(reader: None) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _token(client: TestClient) -> dict[str, str]:
    response = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_pack_needs_a_token(client: TestClient, out_dir: Path) -> None:
    """Выдача результата закрыта так же, как всё остальное чтение."""
    assert client.get("/api/cases/pack").status_code == 401


def test_missing_pack_is_an_answer(client: TestClient, out_dir: Path) -> None:
    """E10: пачки нет — код 200 и слова почему.

    `404` здесь означал бы «выдача сломана», а сломано ничего: кейсы просто
    ещё не собирали, и человеку нужен следующий шаг, а не код ошибки.
    """
    body = client.get("/api/cases/pack", headers=_token(client)).json()

    assert body["exists"] is False
    assert body["filename"] is None
    assert "собер" in body["note"].lower()


def _write_pack(path: Path, pdfs: dict[str, bytes]) -> bytes:
    rows = ["домен;группа;файл"]
    with ZipFile(path, "w") as bundle:
        for name, content in pdfs.items():
            bundle.writestr(name, content)
            domain = name.split(" — ", 1)[0]
            rows.append(f"{domain};good;{name}")
        manifest = ("\r\n".join(rows) + "\r\n").encode("utf-8-sig")
        bundle.writestr("кейсы.csv", manifest)
    return manifest


def test_pack_reports_the_newest_archive(
    client: TestClient, out_dir: Path, pack_pdfs: dict[str, bytes]
) -> None:
    """E9: имя, размер и время сборки — свежего архива, а не первого попавшегося."""
    old = out_dir / "кейсы-2026-09-21.zip"
    first = next(iter(pack_pdfs))
    _write_pack(old, {first: pack_pdfs[first]})
    fresh = out_dir / "кейсы-2026-09-11.zip"
    _write_pack(fresh, pack_pdfs)
    # Время файла, а не имя: сборка одного дня переписывает архив того же имени,
    # и «свежий по алфавиту» разошёлся бы с «собранным последним».
    older, newer = 1_757_000_000, 1_757_600_000
    os.utime(old, (older, older))
    os.utime(fresh, (newer, newer))

    body = client.get("/api/cases/pack", headers=_token(client)).json()

    assert body["exists"] is True
    assert body["outdated"] is None
    assert body["filename"] == "кейсы-2026-09-11.zip"
    assert body["size_bytes"] == fresh.stat().st_size
    assert body["built_at"] == datetime.fromtimestamp(newer, tz=UTC).isoformat().replace(
        "+00:00", "Z"
    )


def test_broken_pack_requires_rebuild(client: TestClient, out_dir: Path) -> None:
    """Сигнатуры ZIP недостаточно для готовности и скачивания пачки."""
    (out_dir / "кейсы-2026-09-11.zip").write_bytes(b"PK\x03\x04broken")
    headers = _token(client)
    state = client.get("/api/cases/pack", headers=headers)
    download = client.get("/api/cases/pack/download", headers=headers)

    assert state.status_code == 200
    body = state.json()
    assert body["exists"] is False
    assert body["outdated"] is None
    assert "архив не читается" in body["note"]
    assert "соберите пачку кейсов заново" in body["note"]
    assert download.status_code == 409
    assert download.json()["detail"] == body["note"]


def test_pack_download_without_archive_is_404(client: TestClient, out_dir: Path) -> None:
    """E11: пустой файл вместо архива читался бы как испорченная пачка."""
    response = client.get("/api/cases/pack/download", headers=_token(client))

    assert response.status_code == 404
    assert "прогоном" in response.json()["detail"]


@pytest.fixture
def pack_pdfs(
    migrated_db: None,
    out_dir: Path,
    writer: Callable[[Callable[..., object]], None],
) -> Iterator[dict[str, bytes]]:
    """Два PDF с собственными кейсами и суммами, видимыми сессии API."""
    version = "fixture-api-pack-download"
    sources = {
        "pack-one.example": b"%PDF-1.7\nalpha\n%%EOF",
        "pack-two.example": b"%PDF-1.7\nbeta\n%%EOF",
    }
    paths = {domain: out_dir / f"{domain} — Кейс.pdf" for domain in sources}
    for domain, path in paths.items():
        path.write_bytes(sources[domain])

    async def _cleanup(session: AsyncSession) -> None:
        await delete_owned(session, domains=tuple(sources))
        await drop_ruleset(session, version)

    async def _seed(session: AsyncSession) -> None:
        ruleset = Ruleset(version=version, payload={}, is_active=False, note="Тест выдачи пачки")
        session.add(ruleset)
        await session.flush()
        for domain, path in paths.items():
            project = Project(
                domain=domain,
                period_start=date(2025, 1, 1),
                period_end=date(2025, 12, 1),
                niche="fintech",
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
                ruleset_id=ruleset.id,
                group=Group.GOOD,
                source=MetricSource.FIXTURE,
            )
            session.add(verdict)
            await session.flush()
            case = Case(
                project_id=project.id,
                verdict_id=verdict.id,
                version=1,
                anonymized=False,
                status=CaseStatus.BUILT,
            )
            session.add(case)
            await session.flush()
            artifact = await store_artifact(session, case_id=case.id, path=path)
            assert artifact.checksum == hashlib.sha256(sources[domain]).hexdigest()

    writer(_cleanup)
    try:
        writer(_seed)
        yield {path.name: sources[domain] for domain, path in paths.items()}
    finally:
        writer(_cleanup)


def test_pack_download_returns_the_file(
    client: TestClient, out_dir: Path, pack_pdfs: dict[str, bytes]
) -> None:
    """E12: отдаётся тот самый ZIP и под тем же именем, что лежит на диске."""
    archive = out_dir / "кейсы-2026-09-11.zip"
    manifest = _write_pack(archive, pack_pdfs)
    expected = {**pack_pdfs, "кейсы.csv": manifest}

    response = client.get("/api/cases/pack/download", headers=_token(client))

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.content == archive.read_bytes()
    with ZipFile(BytesIO(response.content)) as downloaded:
        assert downloaded.namelist() == list(expected)
        for name, content in expected.items():
            assert downloaded.read(name) == content
    disposition = Message()
    disposition["Content-Disposition"] = response.headers["content-disposition"]
    assert disposition.get_content_disposition() == "attachment"
    assert disposition.get_filename() == archive.name


def test_pack_word_does_not_become_a_case_id(client: TestClient, out_dir: Path) -> None:
    """Маршрут `pack` объявлен выше `/{case_id}`: иначе выдача стала бы `422`.

    Ловушка уже срабатывала на смете прогона, и стоит она дёшево ровно до тех
    пор, пока про неё помнит тест, а не человек.
    """
    assert client.get("/api/cases/pack", headers=_token(client)).status_code == 200
