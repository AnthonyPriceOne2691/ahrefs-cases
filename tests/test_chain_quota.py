"""Строка 51. Причина отказа и постановка полного цикла в очередь."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.api import deps
from ahrefs_cases.api.routers import runs
from ahrefs_cases.api.schemas import RunEstimate
from ahrefs_cases.collect.quota import QuotaVerdict
from ahrefs_cases.storage import UserGroup
from ahrefs_cases.storage.models.user import User


def _estimate(verdict: QuotaVerdict, left: int | None) -> RunEstimate:
    return RunEstimate(
        projects=1,
        units_estimated=1200,
        requests_planned=3,
        requests_cached=0,
        scheme_lines=[],
        quota_left=left,
        quota_reserved=0,
        verdict=verdict.value,
        may_start=verdict is QuotaVerdict.OK,
        reason="",
    )


async def _post_chain(session: AsyncSession) -> Response:
    app = FastAPI()
    app.include_router(runs.router)
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.current_user] = lambda: User(id=7, group=UserGroup.USER)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/api/runs/chain", json={"project_ids": [51]})


@pytest.mark.parametrize(
    ("verdict", "left"),
    [(QuotaVerdict.UNKNOWN, None), (QuotaVerdict.NOT_ENOUGH, 100)],
    ids=["unknown", "not_enough"],
)
async def test_chain_refuses_before_creating_run_or_queue(
    monkeypatch: pytest.MonkeyPatch, verdict: QuotaVerdict, left: int | None
) -> None:
    session = AsyncMock(spec=AsyncSession)
    estimate = AsyncMock(return_value=_estimate(verdict, left))
    claim = AsyncMock()
    open_run = AsyncMock()
    queue = Mock()
    queue.enqueue = AsyncMock()
    build_queue = Mock(return_value=queue)
    monkeypatch.setattr(runs, "cycle_estimate", estimate)
    monkeypatch.setattr(runs, "claim_start", claim)
    monkeypatch.setattr(runs, "open_run", open_run)
    monkeypatch.setattr(runs, "build_queue", build_queue)

    response = await _post_chain(session)

    assert response.status_code == 409
    estimate.assert_awaited_once_with(session, [51])
    claim.assert_not_called()
    open_run.assert_not_called()
    session.add.assert_not_called()
    session.commit.assert_not_called()
    build_queue.assert_not_called()
    queue.enqueue.assert_not_called()
    detail = response.json()["detail"].lower()
    if verdict is QuotaVerdict.UNKNOWN:
        assert "остаток" in detail
        assert "неизвестен" in detail
        assert "не хватает" not in detail
    else:
        assert "не хватает units" in detail
        assert "1200" in detail
        assert "неизвестен" not in detail


async def test_chain_with_sufficient_quota_enqueues_once(monkeypatch: pytest.MonkeyPatch) -> None:
    session = AsyncMock(spec=AsyncSession)
    estimate = AsyncMock(return_value=_estimate(QuotaVerdict.OK, 10000))
    claim = AsyncMock()
    run = SimpleNamespace(id=81, params_snapshot={}, units_estimated=0)
    open_run = AsyncMock(return_value=run)
    queue = Mock()
    queue.enqueue = AsyncMock(return_value="fixture-job")
    monkeypatch.setattr(runs, "cycle_estimate", estimate)
    monkeypatch.setattr(runs, "claim_start", claim)
    monkeypatch.setattr(runs, "open_run", open_run)
    monkeypatch.setattr(runs, "build_queue", Mock(return_value=queue))

    response = await _post_chain(session)

    assert response.status_code == 202
    assert response.json() == {"run_id": 81, "queued_as": "fixture-job"}
    estimate.assert_awaited_once_with(session, [51])
    claim.assert_awaited_once_with(session)
    open_run.assert_awaited_once()
    key = open_run.await_args.kwargs["job_key"]
    assert key
    open_run.assert_awaited_once_with(
        session, started_by=7, projects_total=1, stage=runs.CYCLE, job_key=key
    )
    assert run.units_estimated == 1200
    assert run.params_snapshot["projects"] == [51]
    session.commit.assert_awaited_once_with()
    queue.enqueue.assert_awaited_once_with(runs.chain_job, 81, key=key)
