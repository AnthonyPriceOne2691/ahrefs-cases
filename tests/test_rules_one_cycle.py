"""Смена порогов между чтениями не смешивает решения разных версий."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ahrefs_cases.api.routers import projects as api
from ahrefs_cases.classify.recalc import activate
from ahrefs_cases.classify.rulesets import active_ruleset, seed_thresholds
from ahrefs_cases.classify.thresholds import ThresholdsError
from ahrefs_cases.collect.fixtures.provider import AhrefsFixture
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.run_journal import STAGE1, open_run, system_user
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import Group, MetricSource
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset
from ahrefs_cases.storage.models.verdict import Verdict
from ahrefs_cases.workers import jobs

_COLUMNS = (
    "domain,period_start,period_end,niche,geo,service_type,"
    "work_volume,client,owner,publishable,target_mode,notes"
)


@pytest.fixture
async def projects(db_session: AsyncSession) -> list[Project]:
    rows = "\n".join(
        f"d{i}.example.com,2025-01-01,2026-06-30,fintech,US,seo,10,Acme,test,yes,subdomains,"
        for i in range(2)
    )
    await accept(db_session, parse_csv_text(f"{_COLUMNS}\n{rows}\n", origin="test"))
    await db_session.flush()
    result = list(await db_session.scalars(select(Project).order_by(Project.id)))
    assert len(result) == 2
    return result


@pytest.fixture
async def versions(db_session: AsyncSession) -> tuple[Ruleset, Ruleset]:
    first = await seed_thresholds(db_session)
    payload = dict(first.payload)
    payload["version"] = "0.2.0-strict"
    groups = dict(payload["groups"])  # type: ignore[call-overload]
    groups["good"] = {
        **groups["good"],
        "org_traffic": {"growth_pct_min": 10_000, "growth_abs_min": 10_000_000},
    }
    payload["groups"] = groups
    second = Ruleset(version="0.2.0-strict", payload=payload, is_active=False)
    db_session.add(second)
    await db_session.flush()
    return first, second


@pytest.fixture
async def sessions(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> async_sessionmaker[AsyncSession]:
    maker = async_sessionmaker(
        bind=await db_session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    monkeypatch.setattr(jobs, "get_sessionmaker", lambda: maker)
    monkeypatch.setattr(jobs, "work_lock", nullcontext)
    monkeypatch.setattr(jobs, "build_provider", AhrefsFixture)
    return maker


async def test_collect_keeps_window_version_for_all_projects_until_next_run(
    sessions: async_sessionmaker[AsyncSession],
    projects: list[Project],
    versions: tuple[Ruleset, Ruleset],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = versions
    original = jobs.collect_projects
    switched = False

    async def collect(session: AsyncSession, targets: list[Project], **kwargs: Any) -> Any:
        nonlocal switched
        # Окна уже выбраны. Смена действует до классификации обоих проектов.
        if not switched:
            await activate(session, second.version)
            switched = True
        return await original(
            session,
            targets,
            AhrefsFixture(),
            quota=FixtureQuota(),
            now=date(2026, 9, 15),
            **kwargs,
        )

    monkeypatch.setattr(jobs, "collect_projects", collect)
    expected: set[tuple[int, int]] = set()
    for version in (first, second):
        async with sessions() as session:
            author = await system_user(session)
            run = await open_run(session, author.id, len(projects), stage=STAGE1)
            run_id = run.id
            await session.commit()
        await jobs._run_guarded(run_id, jobs._collect(run_id, refresh=False))
        assert switched
        expected.update((project.id, version.id) for project in projects)
        async with sessions() as session:
            stmt = select(Verdict.project_id, Verdict.ruleset_id)
            saved = {(pid, rid) for pid, rid in await session.execute(stmt)}
            assert saved == expected
            assert (await active_ruleset(session)).id == second.id


async def test_cycle_keeps_version_across_child_sessions(
    sessions: async_sessionmaker[AsyncSession],
    versions: tuple[Ruleset, Ruleset],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = versions
    seen: list[int] = []

    async def step(*_args: Any, **_kwargs: Any) -> str:
        async with sessions() as session:
            seen.append((await active_ruleset(session)).id)
            if len(seen) == 1:
                await activate(session, second.version)
                await session.commit()
        return "готово"

    monkeypatch.setattr(jobs, "_cycle_open", AsyncMock(return_value=[1, 2]))
    monkeypatch.setattr(jobs, "_cycle_close", AsyncMock())
    monkeypatch.setattr(jobs, "_child", AsyncMock(side_effect=[11, 12, 13]))
    monkeypatch.setattr(jobs, "_succeeded", AsyncMock(return_value=True))
    monkeypatch.setattr(jobs, "_finish", AsyncMock())
    monkeypatch.setattr(jobs, "_collect", step)
    monkeypatch.setattr(jobs, "_stage2", step)
    monkeypatch.setattr(jobs, "_pack_file", step)
    await jobs._cycle(10)
    assert seen == [first.id, first.id, first.id]
    await jobs._run_guarded(14, step())
    assert seen[-1] == second.id


async def test_failure_releases_pinned_version(
    db_session: AsyncSession,
    versions: tuple[Ruleset, Ruleset],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = versions
    monkeypatch.setattr(jobs, "work_lock", nullcontext)
    monkeypatch.setattr(jobs, "_finish", AsyncMock())
    seen: list[int] = []

    async def fail() -> str:
        seen.append((await active_ruleset(db_session)).id)
        await activate(db_session, second.version)
        seen.append((await active_ruleset(db_session)).id)
        raise RuntimeError("сбой прогона")

    with pytest.raises(RuntimeError, match="сбой прогона"):
        await jobs._run_guarded(21, fail())
    assert seen == [first.id, first.id]
    assert (await active_ruleset(db_session)).id == second.id


async def test_card_reads_group_reason_and_version_together(
    db_session: AsyncSession,
    projects: list[Project],
    versions: tuple[Ruleset, Ruleset],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = versions
    project = projects[0]
    for version, group, score in ((first, Group.GOOD, 100), (second, Group.POOR, 5)):
        check = {
            "subject": "org_traffic",
            "fact": score,
            "threshold": 50,
            "passed": group is Group.GOOD,
            "decisive": True,
            "note": version.version,
        }
        db_session.add(
            Verdict(
                project_id=project.id,
                ruleset_id=version.id,
                group=group,
                score=score,
                reasons={"checks": [check]},
                source=MetricSource.FIXTURE,
            )
        )
    await db_session.flush()
    execute = db_session.execute
    reads: list[str] = []

    async def switch_after_read(statement: Any, *args: Any, **kwargs: Any) -> Any:
        result = await execute(statement, *args, **kwargs)
        sql = str(statement)
        if statement.is_select and "rulesets.is_active" in sql.partition("WHERE")[2]:
            reads.append(sql)
            if len(reads) == 1:
                await activate(db_session, second.version)
        return result

    monkeypatch.setattr(db_session, "execute", switch_after_read)
    card = await api.project_card(project.id, db_session, MetricSource.FIXTURE)
    assert card.verdict is not None
    assert card.project.group == card.verdict.group == Group.GOOD.value
    assert card.verdict.ruleset_version == first.version
    assert card.verdict.reasons[0].note == first.version
    assert card.verdict.score == card.verdict.reasons[0].fact == 100
    assert len(reads) == 1
    assert "verdicts" in reads[0]

    following = await api.project_card(project.id, db_session, MetricSource.FIXTURE)
    assert following.verdict is not None
    assert following.project.group == following.verdict.group == Group.POOR.value
    assert following.verdict.ruleset_version == second.version
    assert following.verdict.reasons[0].note == second.version
    assert following.verdict.score == following.verdict.reasons[0].fact == 5
    assert len(reads) == 2


async def test_card_distinguishes_missing_rules_from_missing_verdict(
    db_session: AsyncSession, projects: list[Project]
) -> None:
    pid = projects[0].id
    with pytest.raises(ThresholdsError, match="активной версии"):
        await api.project_card(pid, db_session, MetricSource.FIXTURE)
    await seed_thresholds(db_session)
    card = await api.project_card(pid, db_session, MetricSource.FIXTURE)
    assert card.verdict is None
    assert card.project.group is None
    assert card.project.score is None
    charts = await api.project_charts(pid, db_session, MetricSource.FIXTURE)
    assert isinstance(charts, list)
