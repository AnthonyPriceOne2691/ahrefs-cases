"""Точка Б через N месяцев после конца работ (Z75): конец измерения, сбор, вердикт, сверка кейса.

Примеры приёмки поставки `point-b-after-end` — M203–M211 из `delivery/active/spec.md`. Конец
измерения и окна сбора — чистые функции; план сбора, вердикт и сверка кейса — на базе: сдвиг
приходит из версии порогов, а соседняя кампания — из списка проектов.

«Сегодня» везде задано явно — 09.12.2026, день, когда писались примеры (урок L107).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.cases.builder import VerdictView, numbers_mismatch
from ahrefs_cases.classify.coverage import gap
from ahrefs_cases.classify.decision import EndFacts
from ahrefs_cases.classify.end_notes import end_notes
from ahrefs_cases.classify.points import point_a, point_b, verdict_points, window_b
from ahrefs_cases.classify.rulesets import seed_thresholds
from ahrefs_cases.classify.series import MetricSeries
from ahrefs_cases.classify.thresholds import Windows, load_seed
from ahrefs_cases.classify.verdicts import Computed, compute_verdict
from ahrefs_cases.classify.windows import point_windows
from ahrefs_cases.collect.endpoints import METRICS_HISTORY
from ahrefs_cases.collect.measurement import EndLimit, measure, measured_end
from ahrefs_cases.collect.plan import build_stage1_plan
from ahrefs_cases.collect.scheme import CollectScheme, PointWindows, choose_scheme
from ahrefs_cases.storage._enums import Group, Metric, MetricSource
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset

TODAY = date(2026, 12, 9)
LAST_FULL = date(2026, 11, 30)
"""Последний полный месяц до `TODAY`."""
FEB, MAY = date(2026, 2, 1), date(2026, 5, 31)
"""Период работ M203: февраль–май 2026."""
_SOURCE = MetricSource.FIXTURE
_SHIFTED = PointWindows(point_months=2, after_end_months=3)


def _months(first: date, count: int) -> list[date]:
    return [
        date(first.year + (first.month - 1 + i) // 12, (first.month - 1 + i) % 12 + 1, 1)
        for i in range(count)
    ]


def _traffic(months: list[date]) -> MetricSeries:
    """Трафик растёт на 100 в месяц от 1000 — среднее любого окна видно по его месяцам."""
    return {Metric.ORG_TRAFFIC: {month: 1000.0 + 100.0 * i for i, month in enumerate(months)}}


# --- Конец измерения (M203–M207, M211) ----------------------------------------


@pytest.mark.parametrize(
    ("period_end", "after_end", "next_start", "expected"),
    [
        (MAY, 3, None, date(2026, 8, 31)),  # M203
        (MAY, 0, None, MAY),  # M204: как до поставки
        (date(2026, 10, 31), 3, None, LAST_FULL),  # M205: прошёл 1 мес. из 3
        (date(2027, 3, 31), 3, None, LAST_FULL),  # M206: работы идут
        (date(2026, 4, 30), 3, None, date(2026, 7, 31)),  # M207: апрель + 3 — июль
        (date(2026, 5, 15), 3, None, date(2026, 8, 31)),  # конец внутри месяца
        (MAY, 3, date(2026, 7, 1), date(2026, 6, 30)),  # M211
        (MAY, 3, date(2026, 7, 15), date(2026, 6, 30)),  # июль уже чужой
        (MAY, 3, date(2026, 6, 1), MAY),  # сразу следом
        (MAY, 3, date(2026, 4, 1), MAY),  # не раньше конца работ
        (MAY, 3, date(2026, 10, 1), date(2026, 8, 31)),  # после окна — не мешает
    ],
)
def test_measurement_ends_after_the_works(
    period_end: date, after_end: int, next_start: date | None, expected: date
) -> None:
    """M203–M207, M211: N месяцев после конца работ, до последнего полного и до соседней кампании."""
    assert (
        measured_end(period_end, TODAY, after_end_months=after_end, next_start=next_start)
        == expected
    )


def test_shifted_point_b_window() -> None:
    """Сдвиг, последний полный месяц и следующая кампания задают одно окно для Б и покрытия."""
    windows = Windows(point_a_months=2, point_b_months=2, point_b_after_end_months=3)
    months = _months(FEB, 11)
    series = _traffic(months)
    july, august, september, october, november = _months(date(2026, 7, 1), 5)
    september_end = date(2026, 9, 30)
    october_end = date(2026, 10, 31)
    cases = (
        (MAY, None, date(2026, 8, 31), EndLimit.TARGET, [july, august], 1550.0),
        (september_end, None, LAST_FULL, EndLimit.TODAY, [october, november], 1850.0),
        (
            september_end,
            date(2026, 11, 15),
            october_end,
            EndLimit.NEXT_CAMPAIGN,
            [september, october],
            1750.0,
        ),
    )
    for period_end, next_start, expected_end, limit, expected_months, traffic in cases:
        end = measure(period_end, TODAY, after_end_months=3, next_start=next_start)
        _, point = verdict_points(
            series, FEB, period_end, windows, today=TODAY, next_start=next_start
        )
        assert end.at == expected_end
        assert end.limit is limit
        assert point.at == expected_end
        assert window_b(point.at, windows) == expected_months
        assert point.months_used == 2
        assert point.get(Metric.ORG_TRAFFIC) == traffic

        stored = [month for month in months if month <= period_end]
        expected_missing = tuple(month for month in expected_months if month > period_end)
        for bought_until, missing in ((None, expected_missing), (expected_end, ())):
            coverage = gap(
                stored,
                period_start=FEB,
                period_end=period_end,
                measured_end=point.at,
                windows=windows,
                bought_until=bought_until,
            )
            assert coverage.point_b == missing
            assert coverage.months == missing
            assert coverage.is_empty is (not missing)


# --- Сбор: смета и докупка (M208, M209, M211) ---------------------------------


def test_history_runs_through_the_months_after_the_works() -> None:
    """M208: история продлена до конца измерения — 7 строк, 77 units; без сдвига — 4 и 50."""
    kwargs: dict[str, Any] = {
        "period_start": FEB,
        "period_end": MAY,
        "spec": METRICS_HISTORY,
        "max_history_months": 24,
        "mode": "auto",
        "today": TODAY,
        "next_start": None,
    }
    shifted = choose_scheme(windows=_SHIFTED, **kwargs)
    plain = choose_scheme(windows=PointWindows(point_months=2), **kwargs)

    assert shifted.scheme is CollectScheme.FULL_HISTORY
    (window,) = shifted.windows
    assert (window.date_from, window.date_to, window.rows) == (FEB, date(2026, 8, 31), 7)
    assert shifted.units == 77
    assert (plain.windows[0].rows, plain.units) == (4, 50)


def _new_project(domain: str, start: date, end: date, **extra: Any) -> Project:
    return Project(
        domain=domain,
        niche="фин",
        geo="US",
        service_type="seo",
        period_start=start,
        period_end=end,
        client="Заказчик",
        owner="владелец",
        publishable=True,
        **extra,
    )


async def _project(
    session: AsyncSession, domain: str, start: date, end: date, *, stored: int = 0
) -> Project:
    """Проект и его трафик за `stored` месяцев от начала периода."""
    project = _new_project(domain, start, end)
    session.add(project)
    await session.flush()
    for month, value in _traffic(_months(start, stored))[Metric.ORG_TRAFFIC].items():
        session.add(
            MetricPoint(
                project_id=project.id,
                metric=Metric.ORG_TRAFFIC,
                point_date=month,
                value=value,
                source=_SOURCE,
                fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    await session.flush()
    return project


async def test_collected_project_buys_only_the_tail(db_session: AsyncSession) -> None:
    """M209: куплено по май — докупается июнь–август: 3 строки, минимум запроса 50 units."""
    project = await _project(db_session, "tail.example", FEB, MAY, stored=4)

    plan = await build_stage1_plan(
        db_session, [project], source=_SOURCE, now=TODAY, windows=_SHIFTED
    )

    (task,) = plan.tasks
    assert (task.request.date_from, task.request.date_to) == (date(2026, 6, 1), date(2026, 8, 31))
    assert (task.expected_rows(), task.estimated_units()) == (3, 50)


async def test_plan_stops_before_the_next_campaign(db_session: AsyncSession) -> None:
    """M211: сбор первой кампании не заходит в месяцы следующей — по 30.06.2026."""
    first = await _project(db_session, "twin-pb.example", FEB, MAY)
    second = await _project(db_session, "twin-pb.example", date(2026, 7, 1), date(2026, 12, 31))

    plan = await build_stage1_plan(
        db_session, [first, second], source=_SOURCE, now=TODAY, windows=_SHIFTED
    )

    ends = {
        project.id: max(
            task.request.date_to or TODAY for task in plan.tasks if task.project_id == project.id
        )
        for project in (first, second)
    }
    assert ends == {first.id: date(2026, 6, 30), second.id: LAST_FULL}


async def test_collection_windows_carry_the_version_shift(db_session: AsyncSession) -> None:
    """M208: сдвиг действующей версии доходит до сбора тем же путём, что окна точек."""
    seed = await seed_thresholds(db_session)
    seed.is_active = False
    await db_session.flush()
    db_session.add(Ruleset(version="pb-3", payload=_payload(3), is_active=True))
    await db_session.flush()

    windows = await point_windows(db_session)

    assert windows.after_end_months == 3


# --- Вердикт (M203–M207, M210, M211) ------------------------------------------


def _payload(after_end: int | None) -> dict[str, Any]:
    payload = load_seed().model_dump(mode="json")
    payload["windows"].pop("point_b_after_end_months", None)
    if after_end is not None:
        payload["windows"]["point_b_after_end_months"] = after_end
    return payload


async def _verdict(
    session: AsyncSession, project: Project, *, after_end: int | None = 3
) -> Computed:
    version = f"pb-{after_end}-{project.id}"
    ruleset = Ruleset(version=version, payload=_payload(after_end), is_active=False)
    session.add(ruleset)
    await session.flush()
    return await compute_verdict(session, project, ruleset, source=_SOURCE, today=TODAY)


def _notes(computed: Computed, subject: str) -> list[str]:
    return [reason.note for reason in computed.decision.reasons if reason.subject == subject]


async def test_point_b_moves_three_months_past_the_works(db_session: AsyncSession) -> None:
    """M203: точка Б — июль и август, точка А — февраль и март, справка без влияния на группу."""
    project = await _project(db_session, "after.example", FEB, MAY, stored=7)

    computed = await _verdict(db_session, project)

    assert computed.point_b.at == date(2026, 8, 31)
    assert computed.point_b.get(Metric.ORG_TRAFFIC) == 1550.0, "июль 1500 и август 1600"
    assert computed.point_a.get(Metric.ORG_TRAFFIC) == 1050.0, "февраль 1000 и март 1100"
    assert _notes(computed, "point_b_after_end") == [
        "точка Б — через 3 мес. после конца работ: посчитано по 31.08.2026"
    ]
    note = next(r for r in computed.decision.reasons if r.subject == "point_b_after_end")
    assert (note.fact, note.threshold, note.passed, note.decisive) == (3.0, 3.0, True, False)


@pytest.mark.parametrize("after_end", [None, 0])
async def test_version_without_the_shift_counts_as_before(
    db_session: AsyncSession, after_end: int | None
) -> None:
    """M204: версия без поля и с 0 — точка Б на конце работ, апрель и май; справки нет."""
    project = await _project(db_session, f"plain-{after_end}.example", FEB, MAY, stored=7)

    computed = await _verdict(db_session, project, after_end=after_end)

    assert computed.point_b.at == MAY
    assert computed.point_b.get(Metric.ORG_TRAFFIC) == 1250.0, "апрель 1200 и май 1300"
    assert _notes(computed, "point_b_after_end") == []


async def test_effect_window_not_over_yet(db_session: AsyncSession) -> None:
    """M205: кончилась 31.10 — точка Б по ноябрь, «прошёл 1 мес. из 3»."""
    project = await _project(
        db_session, "recent.example", date(2026, 8, 1), date(2026, 10, 31), stored=4
    )

    computed = await _verdict(db_session, project)

    assert computed.point_b.at == LAST_FULL
    assert computed.point_b.get(Metric.ORG_TRAFFIC) == 1250.0, "октябрь 1200 и ноябрь 1300"
    assert _notes(computed, "point_b_after_end") == [
        "после конца работ прошёл 1 мес. из 3: посчитано по 30.11.2026"
    ]


async def test_ongoing_period_says_what_it_said(db_session: AsyncSession) -> None:
    """M206: работы идут — справка прежняя, о сдвиге ни слова."""
    project = await _project(
        db_session, "running.example", date(2026, 6, 1), date(2027, 3, 31), stored=6
    )

    computed = await _verdict(db_session, project)

    assert _notes(computed, "period_ongoing") == ["период работ ещё идёт: посчитано по 30.11.2026"]
    assert _notes(computed, "point_b_after_end") == []


@pytest.mark.parametrize(("after_end", "blocked"), [(3, False), (0, True)])
async def test_short_campaign_counts_the_months_after_it(
    db_session: AsyncSession, after_end: int, blocked: bool
) -> None:
    """M207: два месяца работ и три после — пять месяцев после старта; без сдвига — два."""
    project = await _project(
        db_session, f"short-{after_end}.example", date(2026, 3, 1), date(2026, 4, 30), stored=5
    )

    computed = await _verdict(db_session, project, after_end=after_end)

    assert computed.point_b.at == (date(2026, 7, 31) if after_end else date(2026, 4, 30))
    assert bool(_notes(computed, "months_after_start")) is blocked


async def test_months_after_the_works_are_unbought_not_missing(db_session: AsyncSession) -> None:
    """M210: ряды по май — «не куплены» июль и август; точка Б по маю не считается."""
    project = await _project(db_session, "unbought.example", FEB, MAY, stored=4)

    computed = await _verdict(db_session, project)

    assert computed.decision.group is Group.INSUFFICIENT_DATA
    assert _notes(computed, "unbought_months") == [
        "не куплены месяцы, которые просит версия порогов — точка Б: 2026-07, 2026-08"
    ]
    assert computed.point_b.get(Metric.ORG_TRAFFIC) is None
    assert _notes(computed, "history_truncated") == []


async def test_half_bought_window_b_does_not_blame_ahrefs(db_session: AsyncSession) -> None:
    """M210, половина окна: куплено по июль — не куплен август; «нет в данных Ahrefs» не звучит."""
    project = await _project(db_session, "half.example", FEB, MAY, stored=6)

    computed = await _verdict(db_session, project)

    assert computed.decision.group is Group.INSUFFICIENT_DATA
    assert _notes(computed, "unbought_months") == [
        "не куплены месяцы, которые просит версия порогов — точка Б: 2026-08"
    ]
    assert _notes(computed, "point_b_months_used") == []


async def test_next_campaign_cuts_the_effect_window(db_session: AsyncSession) -> None:
    """M211: первая кампания — по июнь, справка о соседе; вторая — как без соседа."""
    first = await _project(db_session, "twin-verdict.example", FEB, MAY, stored=7)
    second = await _project(
        db_session, "twin-verdict.example", date(2026, 7, 1), date(2026, 12, 31), stored=5
    )

    computed = await _verdict(db_session, first)
    later = await _verdict(db_session, second)

    assert computed.point_b.at == date(2026, 6, 30)
    assert computed.point_b.get(Metric.ORG_TRAFFIC) == 1350.0, "май 1300 и июнь 1400"
    assert _notes(computed, "next_campaign") == [
        "следующая кампания сайта началась 01.07.2026: посчитано по 30.06.2026"
    ]
    assert _notes(later, "next_campaign") == []
    assert _notes(later, "period_ongoing") == ["период работ ещё идёт: посчитано по 30.11.2026"]


@pytest.mark.parametrize(
    ("period_end", "next_start", "note", "went"),
    [
        (date(2026, 9, 30), None, "после конца работ прошло 2 мес. из 3", 2.0),
        (date(2026, 11, 30), None, "после конца работ прошло 0 мес. из 3", 0.0),
        (MAY, date(2026, 6, 1), "следующая кампания сайта началась 01.06.2026", 0.0),
    ],
)
def test_end_note_says_how_much_of_the_effect_window_passed(
    period_end: date, next_start: date | None, note: str, went: float
) -> None:
    """Справка о конце: прошедшие и запрошенные месяцы — в колонках «Факт» и «Порог»."""
    end = measure(period_end, TODAY, after_end_months=3, next_start=next_start)
    facts = EndFacts(measured=end, period_end=period_end, after_end_months=3, next_start=next_start)

    (reason,) = end_notes(facts)

    subject = "next_campaign" if next_start else "point_b_after_end"
    assert (reason.subject, reason.note) == (subject, f"{note}: посчитано по {end.at:%d.%m.%Y}")
    assert (reason.fact, reason.threshold, reason.passed) == (went, 3.0, False)


# --- Сверка кейса (M211) -------------------------------------------------------


def test_case_check_uses_the_same_end_as_the_verdict() -> None:
    """M211: сверка ставит точку Б тем же правилом и с той же соседней кампанией, что вердикт."""
    windows = Windows(point_a_months=2, point_b_months=2, point_b_after_end_months=3)
    project = _new_project("twin-check.example", FEB, MAY, id=1)
    series = _traffic(_months(FEB, 7))
    view = VerdictView(
        group=Group.MEDIUM,
        ruleset_version="test",
        point_a=point_a(series, FEB, windows),
        point_b=point_b(series, date(2026, 6, 30), windows),
        source=_SOURCE,
        decided_on=TODAY,
    )

    assert numbers_mismatch(project, view, series, windows, next_start=date(2026, 7, 1)) is None
    moved = numbers_mismatch(project, view, series, windows, next_start=None)
    assert moved is not None and "2026-08" in moved, "без соседа точка Б уехала бы на август"
