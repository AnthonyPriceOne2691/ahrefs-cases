"""Точка Б через N месяцев: купленный, но пустой хвост после конца работ (Z75).

Примеры приёмки поставки `point-b-tail` — M216 и M217 из `delivery/active/spec.md`. Сбор идёт
настоящим прогоном шага 1 (`collect_projects`) с провайдером, у которого сайт пропал после
кампании: строк позже заданного месяца нет, каждый запрос записан. Проверяется то, что видит
человек, — запросы, смета, вердикт, — а не то, где сервис помнит купленное.

«Сегодня» задано явно — 09.12.2026, день примеров (урок L107).
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.classify.thresholds import load_seed
from ahrefs_cases.classify.verdicts import Computed, compute_verdict
from ahrefs_cases.collect.endpoints import EndpointSpec
from ahrefs_cases.collect.measurement import shift_months
from ahrefs_cases.collect.plan import build_stage1_plan
from ahrefs_cases.collect.provider import HistoryPoint, HistoryRequest, HistoryResult
from ahrefs_cases.collect.quota import FixtureQuota
from ahrefs_cases.collect.runner import collect_projects
from ahrefs_cases.collect.scheme import PointWindows
from ahrefs_cases.storage._enums import Group, Metric, MetricSource
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset

TODAY = date(2026, 12, 9)
FEB, MAY, AUG = date(2026, 2, 1), date(2026, 5, 31), date(2026, 8, 31)
"""M203: работы — февраль–май 2026, конец измерения — 31.08.2026, через три месяца."""
AUG_START, OCT = date(2026, 8, 1), date(2026, 10, 31)
"""M205: работы — август–октябрь 2026."""
JAN_10 = date(2027, 1, 10)
"""Прогон M217: конец измерения — 31.12.2026, последний полный месяц."""
_SOURCE = MetricSource.FIXTURE
_SHIFTED = PointWindows(point_months=2, after_end_months=3)
_QUOTA = FixtureQuota(left=200_000)


class _GoneAfter:
    """Ahrefs, у которого сайт пропал после `last`: строк позже нет, каждый запрос записан.

    Свой провайдер, а не `AhrefsFixture`: фикстура в этой же поставке учится продолжать ряд
    после конца работ, а примеры говорят о сайте, который пропал, — от таблицы сценариев они
    зависеть не должны. Трафик — 1000 в месяце `first` и +100 в каждом следующем, как в рядах
    спеки; units — по модели endpoint'а, как у фикстуры.
    """

    source = MetricSource.FIXTURE

    def __init__(self, first: date, last: date) -> None:
        self._first = first
        self._last = last
        self.asked: list[tuple[str, date, date | None]] = []

    async def fetch_history(self, spec: EndpointSpec, request: HistoryRequest) -> HistoryResult:
        self.asked.append((request.target, request.date_from, request.date_to))
        end = min(request.date_to or self._last, self._last)
        points = tuple(
            HistoryPoint(at=month, values=dict.fromkeys(spec.metrics.values(), self._value(month)))
            for month in _months(request.date_from, end)
        )
        units = spec.estimate_units(len(points)) if points else 0
        return HistoryResult(
            endpoint=spec.name,
            target=request.target,
            points=points,
            units_estimated=units,
            units_actual=units,
            source=self.source,
            units_per_row=spec.row_units() if points else None,
        )

    def windows(self, domain: str) -> list[tuple[date, date | None]]:
        """Окна запросов по домену — в порядке прогонов."""
        return [(start, end) for target, start, end in self.asked if target == domain]

    def _value(self, month: date) -> float:
        passed = (month.year - self._first.year) * 12 + month.month - self._first.month
        return 1000.0 + 100.0 * passed


def _months(first: date, last: date) -> list[date]:
    """Первые числа месяцев — от месяца `first` по месяц `last` включительно."""
    months: list[date] = []
    cursor = shift_months(first, 0)
    while cursor <= last:
        months.append(cursor)
        cursor = shift_months(cursor, 1)
    return months


async def _project(
    session: AsyncSession, domain: str, start: date, end: date, *, rows_through: date | None = None
) -> Project:
    """Проект; `rows_through` — его трафик в базе с начала периода по этот месяц, без хвоста."""
    project = Project(
        domain=domain,
        niche="фин",
        geo="US",
        service_type="seo",
        period_start=start,
        period_end=end,
        client="Заказчик",
        owner="владелец",
        publishable=True,
    )
    session.add(project)
    await session.flush()
    stored = _months(start, rows_through) if rows_through is not None else []
    for passed, month in enumerate(stored):
        session.add(
            MetricPoint(
                project_id=project.id,
                metric=Metric.ORG_TRAFFIC,
                point_date=month,
                value=1000.0 + 100.0 * passed,
                source=_SOURCE,
                fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    await session.flush()
    return project


async def _collect(
    session: AsyncSession, projects: list[Project], provider: _GoneAfter, now: date
) -> None:
    """Прогон шага 1 под версию со сдвигом точки Б на 3 мес."""
    await collect_projects(session, projects, provider, now=now, quota=_QUOTA, windows=_SHIFTED)


async def _gone_after_the_works(
    session: AsyncSession, provider: _GoneAfter, domain: str
) -> Project:
    """M216: первый прогон шага 1 купил историю по август, Ahrefs вернул строки по май."""
    project = await _project(session, domain, FEB, MAY)
    await _collect(session, [project], provider, TODAY)
    assert [end for _start, end in provider.windows(domain)] == [AUG], "куплено по август"
    return project


async def _verdict(session: AsyncSession, project: Project) -> Computed:
    """Вердикт по версии со сдвигом точки Б на 3 мес. — не действующей, как на калибровке."""
    payload = load_seed().model_dump(mode="json")
    payload["windows"]["point_b_after_end_months"] = 3
    ruleset = Ruleset(version=f"tail-{project.id}", payload=payload, is_active=False)
    session.add(ruleset)
    await session.flush()
    return await compute_verdict(session, project, ruleset, source=_SOURCE, today=TODAY)


def _notes(computed: Computed, subject: str) -> list[str]:
    return [reason.note for reason in computed.decision.reasons if reason.subject == subject]


# --- M216: купленный пустой хвост --------------------------------------------


async def test_empty_tail_is_not_bought_again(db_session: AsyncSession) -> None:
    """M216: смета проекта — 0 units; второй и третий прогоны шага 1 Ahrefs по нему не спрашивают.

    Положительный контроль (L250): соседний проект с теми же строками по май, но без купленного
    хвоста, в той же смете и в тех же прогонах хвост покупает — запросы считаются, и план их
    делает, когда купленного не помнит.
    """
    provider = _GoneAfter(FEB, MAY)
    gone = await _gone_after_the_works(db_session, provider, "gone.example")
    control = await _project(db_session, "control.example", FEB, MAY, rows_through=MAY)

    plan = await build_stage1_plan(
        db_session, [gone, control], source=_SOURCE, now=TODAY, windows=_SHIFTED
    )
    units = {
        project.domain: sum(
            task.estimated_units() for task in plan.tasks if task.project_id == project.id
        )
        for project in (gone, control)
    }
    assert units == {"gone.example": 0, "control.example": 50}

    for _run in range(2):
        await _collect(db_session, [gone, control], provider, TODAY)

    assert len(provider.windows("gone.example")) == 1, "второй и третий прогоны — без запросов"
    assert provider.windows("control.example")[0] == (date(2026, 6, 1), AUG), "контроль: хвост"


async def test_empty_tail_reads_as_no_data_not_unbought(db_session: AsyncSession) -> None:
    """M216: купленный пустой хвост — «нет у Ahrefs»; «не куплены месяцы» не звучит.

    Группу решают строки, что есть: в окне точки Б трафика нет — сравнивать не с чем. Контроль:
    у проекта, чей хвост не покупали, «не куплены месяцы» остаётся (M210) — граница сдвигается
    только там, где хвост действительно купили.
    """
    gone = await _gone_after_the_works(db_session, _GoneAfter(FEB, MAY), "gone-verdict.example")
    control = await _project(db_session, "unbought.example", FEB, MAY, rows_through=MAY)

    computed = await _verdict(db_session, gone)
    unbought = await _verdict(db_session, control)

    assert computed.decision.group is Group.INSUFFICIENT_DATA
    assert "нет трафика в одной из точек: сравнивать не с чем" in _notes(computed, "org_traffic")
    assert _notes(computed, "unbought_months") == []
    assert _notes(unbought, "unbought_months") == [
        "не куплены месяцы, которые просит версия порогов — точка Б: 2026-07, 2026-08"
    ]


# --- M217: докупается только новый полный месяц ------------------------------


@pytest.mark.parametrize(
    "runs",
    [(TODAY,), (date(2026, 11, 15), TODAY)],
    ids=["one-request", "tail-separately"],
)
async def test_only_the_new_full_month_is_bought(
    db_session: AsyncSession, runs: tuple[date, ...]
) -> None:
    """M217: в декабре куплено по ноябрь, строк после октября нет — 10.01.2027 только декабрь.

    К «куплено по ноябрь» ведут два пути: одним запросом в декабре (Ahrefs отдал строки по
    октябрь) и хвостом отдельно — проект собран в ноябре, в декабре докуплен ноябрь, и Ahrefs
    вернул пустоту. Смета и прогон — один план: 1 строка, 50 units, ноябрь второй раз не идёт.
    """
    provider = _GoneAfter(AUG_START, OCT)
    project = await _project(db_session, "recent-gone.example", AUG_START, OCT)
    for now in runs:
        await _collect(db_session, [project], provider, now)
    assert provider.windows("recent-gone.example")[-1][1] == date(2026, 11, 30), "по ноябрь"

    plan = await build_stage1_plan(
        db_session, [project], source=_SOURCE, now=JAN_10, windows=_SHIFTED
    )

    (task,) = plan.tasks
    assert (task.request.date_from, task.request.date_to) == (date(2026, 12, 1), date(2026, 12, 31))
    assert (task.expected_rows(), task.estimated_units()) == (1, 50)

    asked = len(provider.asked)
    await _collect(db_session, [project], provider, JAN_10)
    assert provider.asked[asked:] == [
        ("recent-gone.example", date(2026, 12, 1), date(2026, 12, 31))
    ], "ноябрь второй раз не покупается"
