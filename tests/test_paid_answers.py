"""№2381. Сбой записи одного ответа сохраняет предыдущие покупки той же порции."""

from __future__ import annotations

from datetime import date

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_collect_resilience import COLUMNS, CountingFixture, isolated_run_session

from ahrefs_cases import config
from ahrefs_cases.collect import bought, cache, execute
from ahrefs_cases.collect.ahrefs_transport import AhrefsTransport
from ahrefs_cases.collect.budget import reserved_units, run_spend, spend_summary
from ahrefs_cases.collect.endpoints import METRICS_HISTORY
from ahrefs_cases.collect.fetch import TaskOutcome
from ahrefs_cases.collect.live import AhrefsLive
from ahrefs_cases.collect.purchases import bought_metrics
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.run_journal import fates, open_run, system_user
from ahrefs_cases.collect.runner import collect_all, collect_projects
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import LedgerKind, Metric, ProjectStatus, RunItemOutcome, RunStatus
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


async def _paid_project(session: AsyncSession) -> Project:
    row = "paid.example.com,2026-03-01,2026-05-31,fintech,US,seo,10,Acme,test,yes,subdomains,"
    intake = await accept(session, parse_csv_text(f"{COLUMNS}\n{row}\n", origin="paid.csv"))
    assert intake.accepted == 1
    return (await session.scalars(select(Project))).one()


@pytest.mark.parametrize(
    "payload",
    [
        {"items": []},
        {"metrics": [{"date": "2026-05-01", "traffic": 10}]},
        {"metrics": [{"date": "2026-05-01", "org_traffic": "invalid"}]},
        {"metrics": [None]},
    ],
    ids=["wrong-key", "wrong-fields", "invalid-value", "invalid-row"],
)
async def test_paid_invalid_response_is_spent_but_not_bought(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]
) -> None:
    """Ошибка формы учитывается в расходе и оставляет запрос доступным для повтора."""
    monkeypatch.setattr(config.ahrefs, "collect_scheme", "history")
    monkeypatch.setattr(config.ahrefs, "empty_confirmations", 1)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["target"])
        return httpx.Response(
            200,
            json=payload if len(calls) == 1 else {"metrics": []},
            headers={
                "x-api-units-cost-total-actual": "50",
                "x-api-units-cost-total": "63",
                "x-api-units-cost-row": "11",
            },
        )

    async with isolated_run_session(db_session) as session:
        project = await _paid_project(session)
        user = await system_user(session)
        run = await open_run(session, user.id, 1)
        # Только синтетическая запись журнала для проверки разделения расходов.
        run.params_snapshot = {**run.params_snapshot, "provider": "live"}
        quota = FixtureQuota(left=200_000)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.ahrefs.test"
        ) as client:
            provider = AhrefsLive(AhrefsTransport(client))
            report = await collect_projects(
                session, [project], provider, run=run, now=_NOW, quota=quota
            )
            assert calls == [project.domain]
            assert report.status == RunStatus.PARTIAL.value
            assert report.projects_failed == 1
            assert report.points_written == 0
            assert await session.scalar(select(MetricPoint.id)) is None
            assert project.status is ProjectStatus.FAILED
            item = (await session.scalars(select(RunItem))).one()
            assert item.outcome is RunItemOutcome.FAILED
            assert item.reason
            assert item.units_actual == run.units_actual == report.units_spent == 50
            assert await run_spend(session, run.id) == 50
            fate = await fates(session, run.id, limit=1)
            assert len(fate) == 1
            assert fate[0].units_actual == 50
            summary = await spend_summary(session)
            assert (summary.live, summary.conditional) == (50, 0)
            spent = select(UnitsLedger).where(UnitsLedger.kind == LedgerKind.SPENT)
            entry = (await session.scalars(spent)).one()
            assert entry.run_id == run.id
            assert entry.endpoint == METRICS_HISTORY.name
            assert entry.target == project.domain
            assert (entry.units_actual, entry.units_estimated, entry.units_per_row) == (50, 63, 11)
            assert entry.rows is None
            assert await bought_metrics(session, project.domain) is None
            assert await cache.empty_since(session, project) is None
            assert bought.TAIL_KEY not in run.params_snapshot

            retry = await collect_all(session, provider, now=_NOW, quota=quota)
            assert calls == [project.domain, project.domain]
            assert retry.requests_made == 1
            assert retry.units_spent == 50
            assert retry.projects_skipped == 1
            assert await bought_metrics(session, project.domain) == {Metric.ORG_TRAFFIC}


@pytest.mark.parametrize("status", [None, 401, 503], ids=["network", "4xx", "5xx"])
async def test_transport_failure_has_no_confirmed_spend(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: int | None
) -> None:
    """Сетевой сбой и ошибочные HTTP-статусы не создают строк расхода."""
    monkeypatch.setattr(config.ahrefs, "collect_scheme", "history")

    async def no_wait(_seconds: float) -> None:
        pass

    monkeypatch.setattr("ahrefs_cases.collect.ahrefs_transport.asyncio.sleep", no_wait)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["target"])
        if status is None:
            raise httpx.ConnectError("синтетический отказ соединения", request=request)
        return httpx.Response(status, json={"error": "synthetic"})

    async with isolated_run_session(db_session) as session:
        project = await _paid_project(session)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.ahrefs.test"
        ) as client:
            provider = AhrefsLive(AhrefsTransport(client))
            report = await collect_all(session, provider, now=_NOW, quota=FixtureQuota())
        assert calls and set(calls) == {project.domain}
        assert report.status == RunStatus.PARTIAL.value
        assert report.projects_failed == 1
        assert report.units_spent == report.points_written == 0
        item = (await session.scalars(select(RunItem))).one()
        assert item.outcome is RunItemOutcome.FAILED
        assert item.units_actual == 0
        assert await run_spend(session, report.run_id) == 0
        spent = select(UnitsLedger.id).where(UnitsLedger.kind == LedgerKind.SPENT)
        assert await session.scalar(spent) is None
        assert await bought_metrics(session, project.domain) is None
