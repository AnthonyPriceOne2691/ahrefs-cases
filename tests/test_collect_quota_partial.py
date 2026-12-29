"""Неполный ответ о квоте рабочего пространства запрещает платный сбор."""

from __future__ import annotations

from datetime import date

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.collect.ahrefs_transport import AhrefsTransport
from ahrefs_cases.collect.endpoints import EndpointSpec
from ahrefs_cases.collect.fixtures.provider import AhrefsFixture
from ahrefs_cases.collect.provider import HistoryRequest, HistoryResult
from ahrefs_cases.collect.quota import LiveQuota, QuotaVerdict, preflight
from ahrefs_cases.collect.runner import collect_all
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import RunStatus
from ahrefs_cases.storage.models.run import Run

_LIMIT = "units_limit_workspace"
_USED = "units_usage_workspace"
_PARTIAL = [(_LIMIT, 200_000, _USED), (_USED, 0, _LIMIT)]


def _client(field: str, value: int) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v3/subscription-info/limits-and-usage"
        envelope = {"units_limit_api_key": 200_000, "units_usage_api_key": 0, field: value}
        return httpx.Response(200, json={"limits_and_usage": envelope})

    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://api.ahrefs.test",
    )


class CountingFixture(AhrefsFixture):
    """Считаем обращения за историей независимо от счётчиков отчёта."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def fetch_history(self, spec: EndpointSpec, request: HistoryRequest) -> HistoryResult:
        self.calls += 1
        return await super().fetch_history(spec, request)


@pytest.mark.parametrize(("field", "value", "missing"), _PARTIAL)
async def test_partial_workspace_quota_is_unknown(field: str, value: int, missing: str) -> None:
    async with _client(field, value) as client:
        state = await preflight(
            LiveQuota(AhrefsTransport(client)), needed=100, reserved=0, uncounted=0
        )

    assert state.verdict is QuotaVerdict.UNKNOWN
    assert state.left is None
    assert not state.may_start
    assert missing in state.reason


@pytest.mark.parametrize(("field", "value", "missing"), _PARTIAL)
async def test_partial_workspace_stops_collection_before_first_request(
    db_session: AsyncSession, field: str, value: int, missing: str
) -> None:
    text = (
        "domain,period_start,period_end,niche,geo,service_type,work_volume,client,owner,publishable\n"
        "d0.example.com,2025-01-01,2026-06-30,test,US,seo,10,A,B,yes\n"
    )
    intake = await accept(db_session, parse_csv_text(text, origin="quota.csv"))
    assert intake.accepted == 1
    provider = CountingFixture()

    async with _client(field, value) as client:
        report = await collect_all(
            db_session,
            provider,
            now=date(2026, 9, 15),
            quota=LiveQuota(AhrefsTransport(client)),
        )

    assert report.units_estimated > 0
    assert provider.calls == 0
    assert report.status == RunStatus.FAILED.value
    assert report.requests_made == 0
    assert report.units_spent == 0
    assert report.points_written == 0
    assert "неизвестен" in report.error
    assert missing in report.error
    assert any(report.error in line for line in report.as_lines())

    run = await db_session.get(Run, report.run_id)
    assert run is not None
    assert run.status is RunStatus.FAILED
    assert run.started_at is None
    assert run.finished_at is not None
    assert run.error == report.error
    assert run.units_actual == 0
