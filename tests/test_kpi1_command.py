"""Выгрузка KPI 1 через командную строку и штатную запись кейсов."""

from __future__ import annotations

import asyncio
import csv
import runpy
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_cli_exit_codes import _env_that_counts_the_child
from weasyprint import HTML

from ahrefs_cases.cases.model import CaseData, Period
from ahrefs_cases.cases.store import store_artifact, store_case
from ahrefs_cases.cli import kpi1
from ahrefs_cases.export.removal import delete_rows
from ahrefs_cases.storage._enums import Group, MetricSource
from ahrefs_cases.storage.models.case import Case, CaseArtifact
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset
from ahrefs_cases.storage.models.verdict import Verdict
from ahrefs_cases.storage.session import get_sessionmaker

_ROOT = Path(__file__).resolve().parents[1]
_MONTH = "2020-02"


def _args(path: Path, month: str, project: str) -> list[str]:
    return ["--month", month, "--project", project, "--output", str(path)]


def _run(path: Path, month: str, project: str) -> subprocess.CompletedProcess[str]:
    env = _env_that_counts_the_child()
    env["PYTHONPATH"] = str(_ROOT / "src")
    return subprocess.run(
        [sys.executable, "-m", "ahrefs_cases.cli.kpi1", *_args(path, month, project)],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )


def _pdf(path: Path, number: int) -> None:
    HTML(string=f"<p>Кейс {number}</p>").write_pdf(target=path)


async def _store(session: AsyncSession, rules: Ruleset, folder: Path, number: int) -> Project:
    project = Project(
        domain=f"{rules.version}-{number}.example",
        period_start=date(2019, 1, 1),
        period_end=date(2019, 12, 1),
        niche="fintech",
        geo="US",
        service_type="seo",
        client="Fixture",
        owner="Tester",
        publishable=number != 2,
    )
    session.add(project)
    await session.flush()
    verdict = Verdict(
        project_id=project.id,
        ruleset_id=rules.id,
        group=Group.GOOD,
        source=MetricSource.FIXTURE,
    )
    session.add(verdict)
    await session.flush()
    data = CaseData(
        title=project.domain,
        domain=project.domain,
        anonymized=not project.publishable,
        geo=project.geo,
        niche=project.niche,
        service=project.service_type,
        period=Period(project.period_start, project.period_end),
        work_volume=None,
        group=Group.GOOD,
        ruleset_version=rules.version,
        changes=(),
    )
    case = await store_case(session, project_id=project.id, verdict_id=verdict.id, case=data)
    path = folder / f"case-{number}.pdf"
    await asyncio.to_thread(_pdf, path, number)
    artifact = await store_artifact(session, case_id=case.id, path=path)
    # Фиксируем время синтетической сборки независимо от дня запуска теста.
    artifact.built_at = datetime(2020, 2, number, 12, tzinfo=UTC)
    await session.flush()
    return project


async def _seed(folder: Path) -> tuple[int, tuple[int, ...]]:
    async with get_sessionmaker()() as session:
        rules = Ruleset(version=f"kpi1-{uuid4().hex}", payload={})
        session.add(rules)
        await session.flush()
        projects = [await _store(session, rules, folder, n) for n in range(1, 4)]
        ids = tuple(project.id for project in projects)
        await delete_rows(session, projects[2])
        await session.commit()
        return rules.id, ids


async def _cleanup(rules_id: int, ids: tuple[int, ...]) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(delete(Project).where(Project.id.in_(ids)))
        await session.execute(delete(Ruleset).where(Ruleset.id == rules_id))
        await session.commit()


@pytest.fixture
def campaigns(migrated_db: None, tmp_path: Path) -> Iterator[tuple[int, ...]]:
    # Дочерний процесс видит только зафиксированные данные. Убираем только свои строки.
    rules_id, ids = asyncio.run(_seed(tmp_path))
    try:
        yield ids
    finally:
        asyncio.run(_cleanup(rules_id, ids))


async def _snapshot(ids: tuple[int, ...]) -> list[tuple[object, ...]]:
    async with get_sessionmaker()() as session:
        query = (
            select(
                Project.id,
                Project.status,
                Project.updated_at,
                Case.id,
                Case.version,
                Case.updated_at,
                CaseArtifact.id,
                CaseArtifact.built_at,
                CaseArtifact.checksum,
            )
            .select_from(Project)
            .join(Case, Case.project_id == Project.id)
            .join(CaseArtifact, CaseArtifact.case_id == Case.id)
            .where(Project.id.in_(ids))
            .order_by(Project.id, CaseArtifact.id)
        )
        return [tuple(row) for row in await session.execute(query)]


def test_command_counts_surviving_projects(campaigns: tuple[int, ...], tmp_path: Path) -> None:
    before = asyncio.run(_snapshot(campaigns))
    assert [row[0] for row in before] == list(campaigns[:2])
    path = tmp_path / "Кейсы за месяц.csv"
    first = _run(path, _MONTH, "Кейсы")
    assert first.returncode == 0, first.stderr
    assert str(path) in first.stdout
    assert "неполный" not in first.stdout
    content = path.read_bytes()
    assert content == "Кейсы,2020-02,2\n".encode()

    again = _run(path, _MONTH, "Кейсы")
    assert again.returncode == 0, again.stderr
    assert path.read_bytes() == content
    assert asyncio.run(_snapshot(campaigns)) == before


def test_empty_month_and_csv_quoting(migrated_db: None, tmp_path: Path) -> None:
    path = tmp_path / "empty.csv"
    name = 'Кейсы, отдел "SEO"'
    assert kpi1.main(_args(path, "2020-01", name)) == 0
    assert path.read_bytes() == '"Кейсы, отдел ""SEO""",2020-01,0\n'.encode()
    with path.open(encoding="utf-8", newline="") as stream:
        assert list(csv.reader(stream)) == [[name, "2020-01", "0"]]


def test_current_month_is_marked_only_on_screen(
    migrated_db: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    month = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m")
    path = tmp_path / "current.csv"
    assert kpi1.main(_args(path, month, "Кейсы")) == 0
    assert "неполный месяц" in capsys.readouterr().out
    assert path.read_bytes() == f"Кейсы,{month},0\n".encode()


@pytest.mark.parametrize(
    ("month", "name", "reason"),
    [
        ("9999-12", "Кейсы", "Будущий месяц"),
        ("2020-13", "Кейсы", "ГГГГ-ММ"),
        ("2020-2", "Кейсы", "ГГГГ-ММ"),
        (_MONTH, "", "Имя проекта"),
        (_MONTH, "   ", "Имя проекта"),
        (_MONTH, "Кейсы\nSEO", "одну строку"),
    ],
)
def test_command_rejects_invalid_input(
    tmp_path: Path, month: str, name: str, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "keep.csv"
    path.write_bytes(b"previous\n")
    result = _run(path, month, name)
    assert result.returncode == 2
    assert reason in result.stderr
    assert "Traceback" not in result.stderr
    assert path.read_bytes() == b"previous\n"

    with pytest.raises(SystemExit) as stopped:
        kpi1.main(_args(path, month, name))
    assert stopped.value.code == 2
    captured = capsys.readouterr()
    assert reason in captured.err
    assert "Traceback" not in captured.err
    assert path.read_bytes() == b"previous\n"


def test_output_error_is_reported(migrated_db: None, tmp_path: Path) -> None:
    result = _run(tmp_path, _MONTH, "Кейсы")
    assert result.returncode == 1
    assert "Не удалось записать CSV" in result.stderr
    assert "Traceback" not in result.stderr


def test_entry_point_returns_write_error(
    migrated_db: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Каталог вместо файла вызывает ошибку записи после штатного чтения базы."""
    argv = [kpi1.__file__, *_args(tmp_path, _MONTH, "Кейсы")]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(kpi1.__file__, run_name="__main__")
    assert stopped.value.code == 1
    captured = capsys.readouterr()
    assert "Не удалось записать CSV" in captured.err
    assert str(tmp_path) in captured.err
    assert "Traceback" not in captured.err
    assert tmp_path.is_dir()


def test_database_error_preserves_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def unavailable(month: date) -> int:
        raise ConnectionError("fixture")

    monkeypatch.setattr(kpi1, "_count", unavailable)
    path = tmp_path / "keep.csv"
    path.write_bytes(b"previous\n")
    assert kpi1.main(_args(path, _MONTH, "Кейсы")) == 1
    assert "Не удалось прочитать" in capsys.readouterr().err
    assert path.read_bytes() == b"previous\n"
