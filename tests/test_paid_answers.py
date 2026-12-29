"""№2381. Сбой записи одного ответа сохраняет предыдущие покупки той же порции."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_collect_resilience import COLUMNS, CountingFixture, isolated_run_session

from ahrefs_cases import config
from ahrefs_cases.collect import execute
from ahrefs_cases.collect.budget import reserved_units, run_spend
from ahrefs_cases.collect.fetch import TaskOutcome
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.runner import collect_all
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import LedgerKind, RunItemOutcome, RunStatus
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run, RunItem
from ahrefs_cases.storage.models.units_ledger import UnitsLedger

_DOMAINS = [f"d{i}.example.com" for i in range(3)]
_NOW = date(2026, 7, 1)


async def test_paid_answer_survives_second_storage_failure(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Три покупки в одной порции, вторая запись падает, повтор докупает две."""
    monkeypatch.setattr(config.ahrefs, "collect_scheme", "history")
    monkeypatch.setattr(config.ahrefs, "history_lead_months", 0)
    monkeypatch.setattr(config.ahrefs, "checkpoint_every", 3)
    monkeypatch.setattr(config.ahrefs, "max_parallel", 3)
    provider = CountingFixture()
    quota = FixtureQuota(left=200_000)
    original = execute.store_outcome
    attempted: list[TaskOutcome] = []

    async def fail_second(session: AsyncSession, run: Run, item: TaskOutcome) -> int:
        attempted.append(item)
        if len(attempted) == 2:
            raise RuntimeError("сбой записи второго оплаченного ответа")
        return await original(session, run, item)

    rows = "\n".join(
        f"{domain},2026-05-01,2026-06-30,fintech,US,seo,10,Acme,test,yes,subdomains,"
        for domain in _DOMAINS
    )
    async with isolated_run_session(db_session) as session:
        intake = await accept(session, parse_csv_text(f"{COLUMNS}\n{rows}\n", origin="paid.csv"))
        assert intake.accepted == 3
        with monkeypatch.context() as patch:
            patch.setattr(execute, "store_outcome", fail_second)
            with pytest.raises(RuntimeError, match="сбой записи второго оплаченного ответа"):
                await collect_all(session, provider, now=_NOW, quota=quota)

        assert len(attempted) == 2
        assert sorted(provider.calls) == sorted(_DOMAINS)
        first = attempted[0]
        assert first.result is not None
        assert first.result.units_actual == 50
        assert first.result.points
        assert attempted[1].result is not None
        assert attempted[1].result.units_actual == 50
        domain = first.task.domain
        failed = (await session.scalars(select(Run))).one()
        assert failed.status is RunStatus.FAILED
        assert failed.finished_at is not None
        assert "сбой записи второго оплаченного ответа" in failed.error
        assert await reserved_units(session) == 0

        # Снимок базы до повторного запуска исключает восстановление за счёт докупки.
        saved_units = await run_spend(session, failed.id)
        saved_items = list(await session.scalars(select(RunItem)))
        spent = select(UnitsLedger).where(UnitsLedger.kind == LedgerKind.SPENT)
        saved_spend = list(await session.scalars(spent))
        points = select(Project.domain, MetricPoint.point_date, MetricPoint.value).join(
            MetricPoint, MetricPoint.project_id == Project.id
        )
        saved_points = list((await session.execute(points)).all())

        retry = await collect_all(session, provider, now=_NOW, quota=quota)
        assert len(provider.calls) == 5
        assert sorted(provider.calls[3:]) == sorted(set(_DOMAINS) - {domain})
        assert retry.status == RunStatus.DONE.value
        assert retry.requests_made == 2
        assert retry.requests_saved == 1
        assert retry.units_spent == 100
        assert failed.units_actual == saved_units == 50
        assert len(saved_items) == 1
        assert saved_items[0].run_id == failed.id
        assert saved_items[0].raw_domain == domain
        assert saved_items[0].outcome is RunItemOutcome.OK
        assert saved_items[0].units_actual == 50
        assert len(saved_spend) == 1
        assert saved_spend[0].run_id == failed.id
        assert saved_spend[0].target == domain
        assert saved_spend[0].units_actual == 50
        expected = [
            (domain, point.at, value)
            for point in first.result.points
            for value in point.values.values()
        ]
        assert sorted(saved_points) == sorted(expected)
        assert await reserved_units(session) == 0
