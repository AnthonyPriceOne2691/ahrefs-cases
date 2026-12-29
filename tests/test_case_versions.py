"""Совместимость записей PostgreSQL с версией 72fad568edb7 в обе стороны.

Состав столбцов взят из storage/models и TimestampMixin прежней версии.
Форма JSONB взята из classify/decision.py, classify/verdicts.py, cases/store.py,
обработчиков карточки и библиотеки. Ожидания независимы от текущей ORM.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, TypedDict

from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import bindparam, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from tests.settled import SETTLED
from weasyprint import HTML

from ahrefs_cases.api.routers.cases import download_case, list_cases
from ahrefs_cases.api.routers.projects import project_card
from ahrefs_cases.cases.builder import build_cases
from ahrefs_cases.cases.model import CaseData, CaseOutcome
from ahrefs_cases.cases.store import store_artifact, store_case
from ahrefs_cases.classify.rulesets import seed_thresholds
from ahrefs_cases.classify.verdicts import classify_projects
from ahrefs_cases.collect.fixtures.provider import AhrefsFixture
from ahrefs_cases.collect.runner import collect_all, collect_case_data, collect_stage2
from ahrefs_cases.export.pdf_renderer import render_pdf
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import MetricSource
from ahrefs_cases.storage.models.case import Case, CaseArtifact
from ahrefs_cases.storage.models.project import Project

# Имена типов PostgreSQL из information_schema.columns.udt_name.
# Добавочные столбцы допустимы, прежние должны остаться читаемыми.
_TIMESTAMPS = {"created_at": "timestamptz", "updated_at": "timestamptz"}
_COLUMNS_72FAD568EDB7 = {
    "projects": {
        "id": "int4",
        "domain": "varchar",
        "target_mode": "target_mode",
        "period_start": "date",
        "period_end": "date",
        "niche": "varchar",
        "geo": "varchar",
        "service_type": "varchar",
        "client": "varchar",
        "owner": "varchar",
        "publishable": "bool",
        "work_volume": "int4",
        "notes": "text",
        "brief": "jsonb",
        "status": "project_status",
        **_TIMESTAMPS,
    },
    "metric_points": {
        "id": "int4",
        "project_id": "int4",
        "metric": "metric",
        "point_date": "date",
        "value": "float8",
        "source": "metric_source",
        "country": "varchar",
        "fetched_at": "timestamptz",
    },
    "rulesets": {
        "id": "int4",
        "version": "varchar",
        "payload": "jsonb",
        "is_active": "bool",
        "created_by": "int4",
        "note": "text",
        **_TIMESTAMPS,
    },
    "verdicts": {
        "id": "int4",
        "project_id": "int4",
        "ruleset_id": "int4",
        "group": "verdict_group",
        "score": "float8",
        "reasons": "jsonb",
        "point_a": "jsonb",
        "point_b": "jsonb",
        "source": "metric_source",
        "decided_at": "timestamptz",
    },
    "cases": {
        "id": "int4",
        "project_id": "int4",
        "verdict_id": "int4",
        "version": "int4",
        "template": "varchar",
        "anonymized": "bool",
        "highlights": "jsonb",
        "narrative": "text",
        "status": "case_status",
        **_TIMESTAMPS,
    },
    "case_artifacts": {
        "id": "int4",
        "case_id": "int4",
        "fmt": "artifact_format",
        "path": "varchar",
        "filename": "varchar",
        "checksum": "varchar",
        "built_at": "timestamptz",
    },
}
_SOURCE = MetricSource.FIXTURE


class _Point(TypedDict):
    at: str
    months_used: int
    values: dict[str, float]
    derived: dict[str, float]


class _Reason(TypedDict):
    subject: str
    fact: float | None
    threshold: float | None
    passed: bool
    note: str
    decisive: bool


class _Reasons(TypedDict):
    checks: list[_Reason]
    sort_key: float


class _Highlight(TypedDict):
    subject: str
    label: str
    before: float
    after: float
    pct: float | None
    shown: str


class _Highlights(TypedDict):
    picked: list[_Highlight]


class _PreviousSection(BaseModel):
    """Состав полей полного JSONB после model_dump в 72fad568edb7."""

    model_config = ConfigDict(extra="forbid", strict=True)


class _PreviousWindows(_PreviousSection):
    point_a_months: int = Field(ge=1, le=12)
    point_b_months: int = Field(ge=1, le=12)
    baseline: str
    pre_start_baseline_months: int = Field(ge=0, le=12)
    point_b_after_end_months: int = Field(ge=0, le=12)


class _PreviousEligibility(_PreviousSection):
    min_months_after_start: int = Field(ge=1, le=36)
    max_series_gap_months: int = Field(ge=0, le=24)
    min_traffic_point_b: float = Field(ge=0)


class _PreviousTraffic(_PreviousSection):
    growth_pct_min: float
    growth_abs_min: float | None
    growth_pct_max: float | None
    or_high_pct_low_abs: bool
    from_zero_abs_min: float | None = Field(gt=0)


class _PreviousSupporting(_PreviousSection):
    refdomains_growth_pct_min: float
    kw_top10_growth_pct_min: float
    kw_top3_growth_pct_min: float | None = Field(gt=0)
    dr_growth_abs_min: float | None = Field(gt=0)
    refdomains_from_zero_abs_min: float | None = Field(gt=0)
    kw_from_zero_abs_min: float | None = Field(gt=0)


class _PreviousGroup(_PreviousSection):
    org_traffic: _PreviousTraffic
    supporting_required: int = Field(ge=0, le=3)
    supporting: _PreviousSupporting
    min_months_after_start: int = Field(ge=1, le=36)


class _PreviousDuration(_PreviousSection):
    normalize_after_months: int = Field(ge=0, le=60)


class _PreviousGuards(_PreviousSection):
    end_vs_peak_min_pct: float = Field(ge=0, le=100)


class _PreviousWeights(_PreviousSection):
    org_traffic_growth_pct: float
    org_traffic_growth_abs: float
    kw_top3_growth_abs: float
    refdomains_growth_pct: float


class _PreviousScore(_PreviousSection):
    weights: _PreviousWeights


class _PreviousThresholds(_PreviousSection):
    version: str
    windows: _PreviousWindows
    eligibility: _PreviousEligibility
    groups: dict[str, _PreviousGroup]
    duration: _PreviousDuration
    guards: _PreviousGuards
    score: _PreviousScore


def _check_previous_thresholds(payload: object) -> None:
    thresholds = _PreviousThresholds.model_validate(payload)
    assert {"good", "medium"} <= thresholds.groups.keys()
    assert thresholds.duration.normalize_after_months == 0
    for group in thresholds.groups.values():
        available = 2 if group.supporting.dr_growth_abs_min is None else 3
        assert group.supporting_required <= available


async def _read_previous_columns(
    session: AsyncSession,
) -> dict[str, list[dict[str, Any]]]:
    """Прочитать физические строки по списку полей прежней версии."""
    result: dict[str, list[dict[str, Any]]] = {}
    types_query = text(
        "SELECT column_name, udt_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = :name"
    )
    for name, fields in _COLUMNS_72FAD568EDB7.items():
        columns = await session.execute(types_query, {"name": name})
        actual = {column.column_name: column.udt_name for column in columns}
        for key, kind in fields.items():
            assert actual.get(key) == kind, (name, key, kind, actual.get(key))
        projection = ", ".join(f'"{key}"' for key in fields)
        rows = await session.execute(text(f'SELECT {projection} FROM "{name}" ORDER BY id'))
        result[name] = [dict(row) for row in rows.mappings()]
        assert result[name], name
        for row in result[name]:
            assert fields.keys() <= row.keys()
            for key, value in row.items():
                if (name, key) not in {("projects", "work_volume"), ("rulesets", "created_by")}:
                    assert value is not None, (name, key)
    return result


def _pdf_digest(path: Path) -> str:
    content = path.read_bytes()
    assert content.startswith(b"%PDF-")
    assert content.rstrip().endswith(b"%%EOF")
    return hashlib.sha256(content).hexdigest()


async def _build_and_store(
    session: AsyncSession, project_id: int, directory: Path, version: int
) -> tuple[CaseData, Path]:
    report = await build_cases(session, source=_SOURCE, only=[project_id])
    (attempt,) = report.attempts
    assert attempt.outcome is CaseOutcome.BUILT, attempt.detail
    assert attempt.case is not None
    assert attempt.verdict_id is not None
    assert attempt.project_id == project_id
    row = await store_case(
        session, project_id=project_id, verdict_id=attempt.verdict_id, case=attempt.case
    )
    assert row.version == version
    case = replace(attempt.case, version=row.version)
    rendered = render_pdf(case, output_dir=directory)
    assert rendered.pages > 1
    artifact = await store_artifact(session, case_id=row.id, path=rendered.path)
    assert artifact.checksum == _pdf_digest(rendered.path)
    return case, rendered.path


async def test_current_records_match_previous_reader(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """Штатная запись проекта, рядов, решения, кейса и PDF → чтение по 72fad568edb7."""
    csv = (
        "domain,period_start,period_end,niche,geo,service_type,"
        "work_volume,client,owner,publishable,target_mode,notes\n"
        "d0.example.com,2025-01-01,2026-06-30,fintech,US,seo,"
        "10,Fixture,Tester,yes,subdomains,\n"
    )
    await accept(db_session, parse_csv_text(csv, origin="test"))
    day = date(2026, 9, 15)
    await collect_all(db_session, AhrefsFixture(), now=day)
    project = (await db_session.scalars(select(Project))).one()
    project_id = project.id
    await collect_stage2(db_session, [project_id], AhrefsFixture(), now=day)
    ruleset = await seed_thresholds(db_session)
    await classify_projects(db_session, [project], source=_SOURCE, today=SETTLED)
    await collect_case_data(db_session, [project_id], AhrefsFixture(), now=day)
    case, path = await _build_and_store(db_session, project_id, tmp_path, 1)
    db_session.expunge_all()

    records = await _read_previous_columns(db_session)
    (saved_project,) = records["projects"]
    (saved_rules,) = records["rulesets"]
    (decision,) = records["verdicts"]
    (saved_case,) = records["cases"]
    (file,) = records["case_artifacts"]
    assert saved_project["domain"] == "d0.example.com"
    assert saved_project["target_mode"] == "SUBDOMAINS"
    assert saved_project["status"] == "CASE_READY"
    TypeAdapter(dict[str, str]).validate_python(saved_project["brief"], strict=True)
    assert saved_rules["id"] == decision["ruleset_id"] == ruleset.id
    assert saved_rules["payload"]["version"] == saved_rules["version"] == case.ruleset_version
    _check_previous_thresholds(saved_rules["payload"])
    assert saved_rules["is_active"] is True
    assert saved_project["id"] == decision["project_id"] == saved_case["project_id"]
    assert saved_case["verdict_id"] == decision["id"]
    assert decision["group"] in {"GOOD", "MEDIUM"}
    assert decision["source"] == "FIXTURE"
    assert saved_case["status"] == "BUILT"
    assert saved_case["version"] == 1
    assert file["case_id"] == saved_case["id"]
    assert file["fmt"] == "PDF"
    assert file["filename"] == path.name
    assert file["path"] == str(path)
    assert file["checksum"] == _pdf_digest(path)

    metrics = {
        "ORG_TRAFFIC",
        "ORG_COST",
        "KW_TOP3",
        "KW_TOP4_10",
        "KW_TOP11_20",
        "KW_TOP21_50",
        "KW_TOP51_PLUS",
        "REFDOMAINS",
        "BACKLINKS",
        "DR",
        "PAGES",
        "SEARCH_VOLUME",
    }
    for point in records["metric_points"]:
        assert point["project_id"] == project_id
        assert point["source"] == "FIXTURE"
        assert point["metric"] in metrics
    for key in ("point_a", "point_b"):
        stored = TypeAdapter(_Point).validate_python(decision[key], strict=True)
        assert date.fromisoformat(stored["at"]).isoformat() == stored["at"]
        assert stored["months_used"] > 0
        assert "org_traffic" in stored["values"]
        assert stored["values"].keys() <= {metric.lower() for metric in metrics}
    reasons = TypeAdapter(_Reasons).validate_python(decision["reasons"], strict=True)
    assert reasons["checks"]
    highlights = TypeAdapter(_Highlights).validate_python(saved_case["highlights"], strict=True)
    assert highlights["picked"]
    for item in highlights["picked"]:
        change = case.change(item["subject"])
        assert change is not None
        assert (item["before"], item["after"]) == (change.before, change.after)


async def _insert_previous(session: AsyncSession, table: str, **values: Any) -> int:
    """Вставка только прежних полей, без конструкторов и умолчаний нынешней ORM."""
    fields = _COLUMNS_72FAD568EDB7[table]
    assert values.keys() <= fields.keys()
    names = ", ".join(f'"{key}"' for key in values)
    params = ", ".join(f":{key}" for key in values)
    statement = text(f'INSERT INTO "{table}" ({names}) VALUES ({params}) RETURNING id')
    for key in values:
        if fields[key] == "jsonb":
            statement = statement.bindparams(bindparam(key, type_=JSONB()))
    row_id = await session.scalar(statement, values)
    assert isinstance(row_id, int)
    return row_id


def _previous_point(at: date, traffic: float) -> _Point:
    return {
        "at": at.isoformat(),
        "months_used": 2,
        "values": {"org_traffic": traffic},
        "derived": {},
    }


def _previous_pdf(directory: Path) -> Path:
    path = directory / "legacy.example — Кейс v1.pdf"
    HTML(string="<p>legacy.example 1000 → 2000</p>").write_pdf(target=path)
    return path


async def _write_previous_records(
    session: AsyncSession,
    path: Path,
    digest: str,
) -> tuple[int, int]:
    start, end = date(2025, 1, 1), date(2025, 12, 1)
    stamp = datetime(2026, 2, 1, tzinfo=UTC)
    project_id = await _insert_previous(
        session,
        "projects",
        domain="legacy.example",
        target_mode="SUBDOMAINS",
        period_start=start,
        period_end=end,
        niche="fintech",
        geo="US",
        service_type="seo",
        client="Fixture",
        owner="Tester",
        publishable=True,
        work_volume=10,
        notes="",
        brief={},
        status="CASE_READY",
        created_at=stamp,
        updated_at=stamp,
    )
    version = "fixture-72fad568edb7"
    groups = {
        name: {
            "org_traffic": {"growth_pct_min": minimum},
            "supporting_required": 0,
            "supporting": {"refdomains_growth_pct_min": 10.0, "kw_top10_growth_pct_min": 10.0},
        }
        for name, minimum in (("good", 50.0), ("medium", 20.0))
    }
    ruleset_id = await _insert_previous(
        session,
        "rulesets",
        version=version,
        payload={
            "version": version,
            "windows": {"point_a_months": 2, "point_b_months": 2, "point_b_after_end_months": 0},
            "groups": groups,
        },
        is_active=True,
        created_by=None,
        note="fixture",
        created_at=stamp,
        updated_at=stamp,
    )
    for month in range(1, 13):
        await _insert_previous(
            session,
            "metric_points",
            project_id=project_id,
            metric="ORG_TRAFFIC",
            point_date=date(2025, month, 1),
            value=1000.0 if month <= 6 else 2000.0,
            source="FIXTURE",
            country="US",
            fetched_at=stamp,
        )
    reason = {
        "subject": "org_traffic",
        "fact": 100.0,
        "threshold": 50.0,
        "passed": True,
        "decisive": True,
        "note": "fixture",
    }
    verdict_id = await _insert_previous(
        session,
        "verdicts",
        project_id=project_id,
        ruleset_id=ruleset_id,
        group="GOOD",
        score=1000.0,
        reasons={"checks": [reason], "sort_key": 1000.0},
        point_a=_previous_point(start, 1000.0),
        point_b=_previous_point(end, 2000.0),
        source="FIXTURE",
        decided_at=stamp,
    )
    highlight = {
        "subject": "org_traffic",
        "label": "Трафик",
        "before": 1000.0,
        "after": 2000.0,
        "pct": 100.0,
        "shown": "1 000 → 2 000 (+100 %)",
    }
    case_id = await _insert_previous(
        session,
        "cases",
        project_id=project_id,
        verdict_id=verdict_id,
        version=1,
        template="default",
        anonymized=False,
        highlights={"picked": [highlight]},
        narrative="Трафик вырос с 1000 до 2000.",
        status="BUILT",
        created_at=stamp,
        updated_at=stamp,
    )
    await _insert_previous(
        session,
        "case_artifacts",
        case_id=case_id,
        fmt="PDF",
        path=str(path),
        filename=path.name,
        checksum=digest,
        built_at=stamp,
    )
    return project_id, case_id


def _prepare_pdf_collision(directory: Path) -> tuple[Path, str, Path, str]:
    original = _previous_pdf(directory)
    occupied = directory / "legacy.example — Кейс v2.pdf"
    HTML(string="<p>Другая кампания того же домена</p>").write_pdf(target=occupied)
    return original, _pdf_digest(original), occupied, _pdf_digest(occupied)


def _existing_pdf_digest(path: Path) -> str:
    assert path.is_file()
    return _pdf_digest(path)


def _check_pdf_directory(directory: Path, expected: dict[Path, str]) -> None:
    assert set(directory.iterdir()) == set(expected)
    for path, digest in expected.items():
        assert _pdf_digest(path) == digest


async def _assert_verified_download(
    session: AsyncSession, case_id: int, source: Path, digest: str
) -> None:
    """Проверить копию до отправки и сохранность исходного PDF после неё."""
    expected = await asyncio.to_thread(source.read_bytes)
    response = await download_case(case_id, session)
    copy_path = Path(response.path)
    same_file = await asyncio.to_thread(copy_path.samefile, source)
    copy_digest = await asyncio.to_thread(_pdf_digest, copy_path)

    # Отправка через ASGI завершает ответ и запускает штатную фоновую очистку.
    transport = ASGITransport(app=response)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        delivered = await client.get("/")

    assert copy_path != source
    assert not same_file
    assert response.filename == source.name
    assert delivered.status_code == 200
    assert delivered.headers["content-type"] == "application/pdf"
    assert delivered.content == expected
    assert hashlib.sha256(delivered.content).hexdigest() == copy_digest == digest
    assert not await asyncio.to_thread(copy_path.exists)
    assert await asyncio.to_thread(source.read_bytes) == expected


async def test_library_paginates_cases_and_downloads_the_displayed_pdf(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """Одна строка на кейс даже при нескольких файлах с одинаковым временем."""
    original, original_digest, first, first_digest = await asyncio.to_thread(
        _prepare_pdf_collision, tmp_path
    )
    project_id, original_id = await _write_previous_records(db_session, original, original_digest)
    previous = await db_session.get(Case, original_id)
    assert previous is not None
    stamp = datetime(2026, 3, 1, tzinfo=UTC)
    current = Case(
        project_id=project_id,
        verdict_id=previous.verdict_id,
        version=2,
        anonymized=False,
        highlights=previous.highlights,
        status=previous.status,
        created_at=stamp,
        updated_at=stamp,
    )
    db_session.add(current)
    await db_session.flush()
    case_id = current.id
    (empty,) = await list_cases(db_session, project_id=project_id)
    assert (empty.id, empty.filename, empty.checksum) == (case_id, None, None)

    chosen = tmp_path / "chosen.pdf"
    older = tmp_path / "older.pdf"
    await asyncio.to_thread(HTML(string="<p>Выбранная сборка</p>").write_pdf, target=chosen)
    await asyncio.to_thread(HTML(string="<p>Ранняя сборка</p>").write_pdf, target=older)
    chosen_digest = await asyncio.to_thread(_pdf_digest, chosen)
    older_digest = await asyncio.to_thread(_pdf_digest, older)
    assert len({first_digest, chosen_digest, older_digest}) == 3
    first_row = await store_artifact(db_session, case_id=case_id, path=first)
    first_row.built_at = stamp
    chosen_row = await store_artifact(db_session, case_id=case_id, path=chosen)
    chosen_row.built_at = stamp
    older_row = await store_artifact(db_session, case_id=case_id, path=older)
    older_row.built_at = datetime(2026, 2, 28, tzinfo=UTC)
    await db_session.flush()
    assert first_row.id < chosen_row.id < older_row.id
    db_session.expunge_all()

    (latest,) = await list_cases(db_session, project_id=project_id)
    assert (latest.id, latest.filename, latest.checksum) == (case_id, chosen.name, chosen_digest)
    (page_one,) = await list_cases(db_session, all_versions=True, limit=1, offset=0)
    (page_two,) = await list_cases(db_session, all_versions=True, limit=1, offset=1)
    assert page_one == latest
    assert (page_two.id, page_two.filename, page_two.checksum) == (
        original_id,
        original.name,
        original_digest,
    )
    assert await list_cases(db_session, all_versions=True, limit=1, offset=2) == []
    await _assert_verified_download(db_session, page_one.id, chosen, chosen_digest)
    await _assert_verified_download(db_session, page_two.id, original, original_digest)

    artifacts = (await db_session.scalars(select(CaseArtifact).order_by(CaseArtifact.id))).all()
    expected = {
        original: original_digest,
        first: first_digest,
        chosen: chosen_digest,
        older: older_digest,
    }
    assert [(row.path, row.checksum) for row in artifacts] == [
        (str(path), digest) for path, digest in expected.items()
    ]
    await asyncio.to_thread(_check_pdf_directory, tmp_path, expected)


async def test_previous_reader_finds_numbered_pdf_from_current_build(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """Чтение по правилам 72fad568edb7 после столкновения имён при новой сборке."""
    original, original_digest, occupied, occupied_digest = await asyncio.to_thread(
        _prepare_pdf_collision, tmp_path
    )
    project_id, original_id = await _write_previous_records(db_session, original, original_digest)
    numbered = tmp_path / "legacy.example — Кейс v2 (2).pdf"

    case, path = await _build_and_store(db_session, project_id, tmp_path, 2)
    assert case.version == 2
    assert path == numbered
    digest = await asyncio.to_thread(_pdf_digest, path)
    assert digest not in {original_digest, occupied_digest}
    db_session.expunge_all()

    records = await _read_previous_columns(db_session)
    (saved,) = [
        row for row in records["cases"] if row["project_id"] == project_id and row["version"] == 2
    ]
    assert saved["id"] != original_id
    # Прежний обработчик выбирает последний артефакт по case_id и built_at.
    # Путь берётся из записи без повторного вычисления имени по домену.
    query = text(
        "SELECT path, filename, checksum, fmt FROM case_artifacts "
        "WHERE case_id = :case_id ORDER BY built_at DESC LIMIT 1"
    )
    result = await db_session.execute(query, {"case_id": saved["id"]})
    artifact = result.mappings().one()
    assert artifact["fmt"] == "PDF"
    assert artifact["filename"] == numbered.name
    assert artifact["path"] == str(path)
    previous_reader_path = Path(artifact["path"])
    previous_digest = await asyncio.to_thread(_existing_pdf_digest, previous_reader_path)
    assert previous_digest == artifact["checksum"] == digest

    await _assert_verified_download(db_session, saved["id"], previous_reader_path, digest)
    previous = await db_session.execute(query, {"case_id": original_id})
    old_artifact = previous.mappings().one()
    assert old_artifact["path"] == str(original)
    assert old_artifact["filename"] == original.name
    assert old_artifact["checksum"] == original_digest
    await asyncio.to_thread(
        _check_pdf_directory,
        tmp_path,
        {original: original_digest, occupied: occupied_digest, numbered: digest},
    )


async def test_current_reader_rebuilds_previous_records_without_overwriting_pdf(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """Запись по составу 72fad568edb7 → карточка, библиотека и новая версия PDF."""
    original = _previous_pdf(tmp_path)
    digest = _pdf_digest(original)
    project_id, case_id = await _write_previous_records(db_session, original, digest)
    db_session.expunge_all()

    card = await project_card(project_id, db_session, source=_SOURCE)
    assert card.project.domain == "legacy.example"
    assert card.project.group == "good"
    assert card.series_source == "fixture"
    assert card.source_mismatch is None
    assert card.verdict is not None
    assert card.verdict.ruleset_version == "fixture-72fad568edb7"
    assert card.verdict.source == "fixture"
    assert card.verdict.point_a == {"org_traffic": 1000.0}
    assert card.verdict.point_b == {"org_traffic": 2000.0}
    (reason,) = card.verdict.reasons
    assert (reason.subject, reason.fact, reason.threshold) == ("org_traffic", 100.0, 50.0)
    assert reason.passed is True
    assert reason.decisive is True
    (series,) = card.series
    assert series.metric == "org_traffic"
    assert series.points == [
        (date(2025, month, 1), 1000.0 if month <= 6 else 2000.0) for month in range(1, 13)
    ]
    (previous,) = await list_cases(db_session, project_id=project_id)
    assert (previous.id, previous.version, previous.checksum) == (case_id, 1, digest)
    assert previous.outdated is None
    await _assert_verified_download(db_session, case_id, original, digest)
    assert _pdf_digest(original) == digest

    rebuilt, path = await _build_and_store(db_session, project_id, tmp_path, 2)
    assert path != original
    assert rebuilt.domain == card.project.domain
    traffic = rebuilt.change("org_traffic")
    assert traffic is not None
    assert (traffic.before, traffic.after) == (1000.0, 2000.0)
    db_session.expunge_all()
    history = await list_cases(db_session, all_versions=True, project_id=project_id)
    assert {row.version: row.checksum for row in history} == {1: digest, 2: _pdf_digest(path)}
    assert len(history) == 2
    stored = (
        await db_session.scalars(select(CaseArtifact).where(CaseArtifact.case_id == case_id))
    ).one()
    assert stored.path == str(original)
    assert stored.filename == original.name
    assert stored.checksum == digest
    assert _pdf_digest(original) == digest
    await _assert_verified_download(db_session, case_id, original, digest)
