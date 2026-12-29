"""Изменение периода работ видно рядом с сохранённой группой проекта."""

from __future__ import annotations

from datetime import date

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState

from ahrefs_cases.api.routers.projects import list_projects, project_card
from ahrefs_cases.classify.recalc import recalc
from ahrefs_cases.classify.rulesets import seed_thresholds
from ahrefs_cases.classify.verdicts import classify_project
from ahrefs_cases.export.html_renderer import POINTS_NOTE
from ahrefs_cases.intake.accept import accept, read_upload
from ahrefs_cases.storage import Group, Metric, MetricSource
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.units_ledger import UnitsLedger
from ahrefs_cases.storage.models.verdict import Verdict

SOURCE = MetricSource.FIXTURE
TODAY = date(2026, 10, 1)
JUNE = "2026-06-30"
APRIL = "2026-04-30"
START = "2025-01-01"
NOTE = "посчитано по прежнему периоду"
DOMAIN = "period.example.com"


async def _upload(session: AsyncSession, end: str, start: str = START) -> int:
    data = (
        "domain,period_start,period_end,niche,geo,service_type,"
        "work_volume,client,owner,publishable\n"
        f"{DOMAIN},{start},{end},test,US,seo,10,Synthetic,Fixture,yes\n"
    )
    report = await accept(session, read_upload("period.csv", data.encode()))
    assert report.accepted == 1
    assert not report.rejections
    assert not report.notices
    return report.project_ids[0]


async def _check_views(
    session: AsyncSession, project_id: int, end: str, expected: str | None
) -> None:
    rows = await list_projects(session, query=DOMAIN)
    assert len(rows) == 1
    card = await project_card(project_id, session, source=SOURCE)
    assert rows[0] == card.project
    assert card.project.id == project_id
    assert card.project.period_end == date.fromisoformat(end)
    assert rows[0].model_dump()["period_note"] == expected
    assert card.model_dump()["project"]["period_note"] == expected
    assert card.verdict is not None
    assert card.verdict.group == rows[0].group
    assert (NOTE in card.verdict.points_note) == (expected is not None)
    assert card.verdict.points_note.endswith(POINTS_NOTE)
    if expected is None:
        assert card.verdict.points_note == POINTS_NOTE
    assert card.source_mismatch is None


async def test_period_change_and_free_recalculation(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Повторная загрузка и пересчёт не должны обращаться к Ahrefs")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    ruleset = await seed_thresholds(db_session)
    project_id = await _upload(db_session, JUNE)
    project = await db_session.get_one(Project, project_id)
    for index in range(18):
        db_session.add(
            MetricPoint(
                project_id=project_id,
                metric=Metric.ORG_TRAFFIC,
                point_date=date(2025 + index // 12, index % 12 + 1, 1),
                value=1000.0 + index * 100.0,
                source=SOURCE,
                country="US",
            )
        )
    await db_session.flush()
    points = select(MetricPoint.__table__).order_by(MetricPoint.id)
    before = (await db_session.execute(points)).all()
    assert len(before) == 18
    await classify_project(db_session, project, ruleset, source=SOURCE, today=TODAY)
    await db_session.flush()
    verdict = (await db_session.scalars(select(Verdict))).one()
    original_id = verdict.id
    original_group = verdict.group
    original_point = dict(verdict.point_b)
    assert original_group is Group.MEDIUM
    assert await _upload(db_session, JUNE) == project_id
    await _check_views(db_session, project_id, JUNE, None)

    for _ in range(2):
        assert await _upload(db_session, APRIL) == project_id
        await _check_views(db_session, project_id, APRIL, NOTE)
        assert verdict.group is original_group
        assert verdict.point_b == original_point
        assert verdict.reasons["work_period"] == [START, JUNE]

    assert await _upload(db_session, JUNE) == project_id
    await _check_views(db_session, project_id, JUNE, None)
    assert await _upload(db_session, APRIL) == project_id
    report = await recalc(db_session, ruleset.version, [project], source=SOURCE, today=TODAY)
    assert report.recalculated == 1
    await _check_views(db_session, project_id, APRIL, None)
    await db_session.refresh(verdict)
    assert verdict.id == original_id
    assert verdict.reasons["work_period"] == [START, APRIL]
    assert verdict.point_b != original_point
    assert await _upload(db_session, APRIL) == project_id
    await _check_views(db_session, project_id, APRIL, None)
    assert (await db_session.execute(points)).all() == before
    assert (await db_session.scalars(select(UnitsLedger))).all() == []


async def test_legacy_verdict_survives_reload_until_recalculated(db_session: AsyncSession) -> None:
    ruleset = await seed_thresholds(db_session)
    project_id = await _upload(db_session, JUNE)
    project = await db_session.get_one(Project, project_id)
    verdict = Verdict(
        project_id=project_id,
        ruleset_id=ruleset.id,
        group=Group.GOOD,
        score=250.0,
        source=SOURCE,
        reasons={"checks": [], "sort_key": 250},
        point_a={"at": START, "months_used": 1, "values": {"org_traffic": 100}},
        point_b={"at": "2026-06-01", "months_used": 1, "values": {"org_traffic": 350}},
    )
    db_session.add(verdict)
    await db_session.flush()
    assert await _upload(db_session, JUNE) == project_id
    await _check_views(db_session, project_id, JUNE, None)
    assert await _upload(db_session, APRIL) == project_id
    await _check_views(db_session, project_id, APRIL, NOTE)
    assert verdict.reasons["sort_key"] == 250
    assert verdict.group is Group.GOOD
    assert "work_period" not in verdict.reasons
    await recalc(db_session, ruleset.version, [project], source=SOURCE, today=TODAY)
    await _check_views(db_session, project_id, APRIL, None)
    assert "period_changed" not in verdict.reasons


async def test_campaign_pages_break_domain_ties_by_project_id(db_session: AsyncSession) -> None:
    await seed_thresholds(db_session)
    first = await _upload(db_session, JUNE)
    second = await _upload(db_session, "2024-12-31", "2024-01-01")
    assert first < second
    queries: list[str] = []

    def capture(state: ORMExecuteState) -> None:
        if state.is_select:
            sql = " ".join(str(state.statement).split())
            if "FROM projects" in sql and "ORDER BY" in sql:
                queries.append(sql)

    event.listen(db_session.sync_session, "do_orm_execute", capture)
    try:
        pages = [
            await list_projects(db_session, query=DOMAIN, limit=1, offset=offset)
            for offset in range(3)
        ]
    finally:
        event.remove(db_session.sync_session, "do_orm_execute", capture)
    assert [[row.id for row in page] for page in pages] == [[first], [second], []]
    assert len(queries) == 3
    assert all("ORDER BY projects.domain, projects.id" in sql for sql in queries)
    assert all(row.group is None and row.period_note is None for page in pages for row in page)
