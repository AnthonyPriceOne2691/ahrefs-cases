"""№2578. Расход прерванного прогона восстанавливается из сохранённых списаний."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from rq.job import JobStatus
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_collect_resilience import COLUMNS, CountingFixture, isolated_run_session

from ahrefs_cases import config
from ahrefs_cases.api.run_rows import journal_context, run_row
from ahrefs_cases.collect.budget import (
    record_cached,
    reserve,
    reserved_units,
    run_spend,
    spend_summary,
)
from ahrefs_cases.collect.execute import execute_tasks
from ahrefs_cases.collect.fetch import TaskOutcome
from ahrefs_cases.collect.plan import build_stage1_plan
from ahrefs_cases.collect.purchases import bought_metrics
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.run_journal import (
    CYCLE,
    STAGE1,
    open_run,
    start_run,
    store_outcome,
    system_user,
)
from ahrefs_cases.collect.run_reaper import reap_stale_runs
from ahrefs_cases.collect.runner import collect_all
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import LedgerKind, MetricSource, RunItemOutcome, RunStatus
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run
from ahrefs_cases.storage.models.units_ledger import UnitsLedger
from ahrefs_cases.workers import reaper

TODAY = date(2026, 7, 1)
JOB = "interrupted-2578"


async def _running(session: AsyncSession, key: str = JOB, stage: str = STAGE1) -> Run:
    author = await system_user(session)
    run = await open_run(session, author.id, 2, stage=stage, job_key=key)
    await start_run(session, run)
    old = datetime.now(UTC) - timedelta(seconds=max(config.ahrefs.run_stale_sec, 60) + 120)
    run.created_at = old
    run.started_at = old
    await session.flush()
    return run


def _vanished(key: str) -> tuple[reaper.Liveness, str]:
    assert key == JOB
    return reaper.judge(reaper.JobState(True, JobStatus.STARTED.value, worker_alive=False))


async def _month_spend(session: AsyncSession, moment: datetime) -> int:
    first = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    following = (first + timedelta(days=32)).replace(day=1)
    stmt = select(func.coalesce(func.sum(UnitsLedger.units_actual), 0)).where(
        UnitsLedger.kind == LedgerKind.SPENT,
        UnitsLedger.created_at >= first,
        UnitsLedger.created_at < following,
    )
    return int((await session.execute(stmt)).scalar_one())


@pytest.mark.parametrize("key", [JOB, ""], ids=["worker", "age"])
@pytest.mark.parametrize("units", [0, 50])
async def test_interrupted_cost_matches_ledger(
    db_session: AsyncSession, key: str, units: int
) -> None:
    run = await _running(db_session, key)
    now = datetime.now(UTC)
    await reserve(db_session, run.id, 500)
    await record_cached(db_session, run.id, "metrics-history", "cached.example.com")
    if units:
        db_session.add(
            UnitsLedger(
                run_id=run.id,
                kind=LedgerKind.SPENT,
                endpoint="metrics-history",
                target="paid.example.com",
                units_estimated=120,
                units_actual=units,
                rows=2,
                created_at=now,
            )
        )
    await db_session.flush()
    assert run.units_actual == 0
    assert await reserved_units(db_session) == 500
    assert await run_spend(db_session, run.id) == units
    assert await _month_spend(db_session, now) == units

    if key:
        assert await reaper.close_orphans(db_session, _vanished, now) == [run.id]
    else:
        assert await reap_stale_runs(db_session, now=now) == [run.id]
    await db_session.refresh(run)
    assert run.status is RunStatus.FAILED
    assert run.finished_at == now
    assert run.error
    assert run.units_actual == run_row(run).units_actual == units
    assert await reserved_units(db_session) == 0
    assert await reaper.close_orphans(db_session, _vanished, now) == []
    assert await reap_stale_runs(db_session, now=now) == []
    assert await _month_spend(db_session, now) == units
    summary = await spend_summary(db_session)
    assert (summary.live, summary.conditional) == (0, units)


async def test_interrupted_cycle_counts_each_step_once(db_session: AsyncSession) -> None:
    parent = await _running(db_session, stage=CYCLE)
    child = await _running(db_session)
    db_session.add(
        UnitsLedger(
            run_id=child.id,
            kind=LedgerKind.SPENT,
            endpoint="metrics-history",
            target="cycle.example.com",
            units_actual=50,
            rows=2,
        )
    )
    await db_session.flush()
    closed = await reaper.close_orphans(db_session, _vanished, datetime.now(UTC))
    assert set(closed) == {parent.id, child.id}
    await db_session.refresh(parent)
    await db_session.refresh(child)
    journal = await journal_context(db_session, [parent])
    assert child.units_actual == 50
    assert parent.units_actual == 0
    assert run_row(parent, journal=journal).units_actual == 50
    assert (await spend_summary(db_session)).conditional == 50


@pytest.mark.parametrize("paid_error", [False, True], ids=["unfinished", "paid-error"])
async def test_retry_buys_only_missing_after_worker_loss(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, paid_error: bool
) -> None:
    monkeypatch.setattr(config.ahrefs, "collect_scheme", "history")
    monkeypatch.setattr(config.ahrefs, "history_lead_months", 0)
    provider = CountingFixture()
    domains = ["d0.example.com", "d1.example.com"]
    rows = "\n".join(
        f"{domain},2026-05-01,2026-06-30,fintech,US,seo,10,Acme,test,yes,subdomains,"
        for domain in domains
    )
    async with isolated_run_session(db_session) as session:
        intake = await accept(session, parse_csv_text(f"{COLUMNS}\n{rows}\n", origin="cost.csv"))
        assert intake.accepted == 2
        projects = list(await session.scalars(select(Project).order_by(Project.id)))
        plan = await build_stage1_plan(session, projects, source=MetricSource.FIXTURE, now=TODAY)
        assert len(plan.tasks) == 2
        first, missing = plan.tasks
        run = await _running(session)
        await reserve(session, run.id, 200)
        await session.commit()
        assert await execute_tasks(session, provider, run, [first]) > 0
        assert provider.calls == [first.domain]
        assert await run_spend(session, run.id) == 50
        if paid_error:
            charge = await provider.fetch_history(missing.spec, missing.request)
            assert charge.units_actual == 50
            await store_outcome(
                session,
                run,
                TaskOutcome(
                    task=missing,
                    outcome=RunItemOutcome.FAILED,
                    reason="синтетическая ошибка разбора оплаченного ответа",
                    failed_charge=charge,
                ),
            )
            await session.commit()
            assert await bought_metrics(session, missing.domain) is None

        expected = 100 if paid_error else 50
        assert await reserved_units(session) == 200
        assert await run_spend(session, run.id) == expected
        assert await reaper.close_orphans(session, _vanished, datetime.now(UTC)) == [run.id]
        await session.commit()
        await session.refresh(run)
        assert run.status is RunStatus.FAILED
        assert "исчез" in run.error
        assert run_row(run).units_actual == expected
        assert await reserved_units(session) == 0
        assert (await spend_summary(session)).conditional == expected
        before = len(provider.calls)
        retry = await collect_all(session, provider, now=TODAY, quota=FixtureQuota(left=200_000))
        assert retry.status == RunStatus.DONE.value
        assert retry.run_id != run.id
        assert provider.calls[before:] == [missing.domain]
        assert retry.requests_saved == 1
        assert retry.requests_made == 1
        assert retry.units_spent == 50
        assert await run_spend(session, run.id) == expected
        assert (await spend_summary(session)).conditional == expected + 50
        assert await reserved_units(session) == 0
