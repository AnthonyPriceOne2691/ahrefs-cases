"""Десять ручных примеров отчёта №2281 от исходных рядов до печатного листа."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from xml.etree import ElementTree

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_card_pdf_fill import _print_html

from ahrefs_cases.api.routers import projects
from ahrefs_cases.api.schemas import ProjectCard
from ahrefs_cases.cases.builder import build_cases
from ahrefs_cases.cases.model import CaseData, CaseOutcome
from ahrefs_cases.classify.verdicts import classify_project
from ahrefs_cases.export.html_renderer import render_html
from ahrefs_cases.storage import Group, Metric, MetricSource
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset
from ahrefs_cases.storage.models.verdict import Verdict

NOV = date(2024, 11, 1)
DEC = date(2024, 12, 1)
JAN, FEB, MAR, APR, MAY, JUN = (date(2025, month, 1) for month in range(1, 7))
MONTHS = (JAN, FEB, MAR, APR, MAY, JUN)
WINTER = (NOV, DEC, JAN, FEB)
FIRST = (JAN, FEB)
LAST = (MAY, JUN)
SOURCE = MetricSource.FIXTURE
VERSION = "synthetic-hand-2281"
TRAFFIC = Metric.ORG_TRAFFIC.value


@dataclass(frozen=True, slots=True)
class Example:
    name: str
    traffic: tuple[int | None, ...]
    group: Group
    before: int | None
    after: int | None
    pct: int | None
    shown: str | None
    window_a: tuple[date, ...] = FIRST
    window_b: tuple[date, ...] = LAST
    months: tuple[date, ...] = MONTHS
    final_dr: int = 15
    confirmations: int | None = 2


# Ручные ожидания №2281. Слева месячные измерения, справа готовые ответы.
# None во входе означает отсутствие измерения. Ноль является измерением.
EXAMPLES = (
    Example("zero", (0, 0, 0, 0, 500, 500), Group.GOOD, 0, 500, None, "с нуля"),
    Example("fall", (100, 100, 100, 100, 80, 80), Group.POOR, 100, 80, -20, "-20\u00a0%"),
    Example(
        "missing-january",
        (None, 100, 100, 100, 120, 120),
        Group.MEDIUM,
        100,
        120,
        20,
        "+20\u00a0%",
        window_a=(FEB,),
    ),
    Example(
        "one-confirmation",
        (100, 100, 100, 100, 160, 160),
        Group.MEDIUM,
        100,
        160,
        60,
        "+60\u00a0%",
        final_dr=10,
        confirmations=1,
    ),
    Example(
        "two-confirmations",
        (100, 100, 100, 100, 160, 160),
        Group.GOOD,
        100,
        160,
        60,
        "+60\u00a0%",
    ),
    Example(
        "new-year",
        (100, 100, 130, 130),
        Group.MEDIUM,
        100,
        130,
        30,
        "+30\u00a0%",
        window_a=(NOV, DEC),
        window_b=(JAN, FEB),
        months=WINTER,
    ),
    Example("exact-58", (100, 100, 100, 100, 158, 158), Group.GOOD, 100, 158, 58, "+58\u00a0%"),
    Example(
        "new-domain",
        (200, 200, 200, 200, 240, 240),
        Group.MEDIUM,
        200,
        240,
        20,
        "+20\u00a0%",
    ),
    Example(
        "empty",
        (None, None, None, None, None, None),
        Group.INSUFFICIENT_DATA,
        None,
        None,
        None,
        None,
        window_a=(),
        window_b=(),
        confirmations=None,
    ),
    Example(
        "may-june",
        (100, 100, 100, 100, 100, 300),
        Group.GOOD,
        100,
        200,
        100,
        "+100\u00a0%",
    ),
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.0, "0\u00a0%"),
        (-0.04, "0\u00a0%"),
        (0.04, "0\u00a0%"),
        (12300.0, "+12\u00a0300\u00a0%"),
    ],
)
def test_percent_matches_hand_calculation(value: float, expected: str) -> None:
    from ahrefs_cases.cases.format import percent

    assert percent(value) == expected


def _ruleset() -> Ruleset:
    supporting = {
        "refdomains_growth_pct_min": 20.0,
        "kw_top10_growth_pct_min": 15.0,
        "kw_top3_growth_pct_min": 50.0,
        "dr_growth_abs_min": 5.0,
    }
    payload = {
        "version": VERSION,
        "windows": {
            "point_a_months": 2,
            "point_b_months": 2,
            "point_b_after_end_months": 0,
        },
        "groups": {
            "good": {
                "org_traffic": {"growth_pct_min": 58.0, "from_zero_abs_min": 500.0},
                "supporting_required": 2,
                "supporting": supporting,
            },
            "medium": {
                "org_traffic": {"growth_pct_min": 10.0, "from_zero_abs_min": 100.0},
                "supporting_required": 0,
                "supporting": supporting,
            },
        },
    }
    return Ruleset(version=VERSION, payload=payload, is_active=True)


async def _add_project(
    session: AsyncSession,
    domain: str,
    months: tuple[date, ...],
    traffic: tuple[int | None, ...],
    final_dr: int,
) -> Project:
    project = Project(
        domain=domain,
        period_start=months[0],
        period_end=months[-1],
        niche="travel",
        geo="US",
        service_type="seo",
        client="Synthetic",
        owner="Fixture",
        publishable=True,
    )
    session.add(project)
    await session.flush()
    for month, visits in zip(months, traffic, strict=True):
        if visits is None:
            continue
        last_pair = month in months[-2:]
        values = {
            Metric.ORG_TRAFFIC: visits,
            Metric.REFDOMAINS: 120 if last_pair else 100,
            Metric.DR: final_dr if last_pair else 10,
            Metric.KW_TOP3: 3,
            Metric.KW_TOP4_10: 7,
        }
        for metric, value in values.items():
            session.add(
                MetricPoint(
                    project_id=project.id,
                    metric=metric,
                    point_date=month,
                    value=float(value),
                    source=SOURCE,
                    country="US",
                )
            )
    await session.flush()
    return project


async def _old_domain(session: AsyncSession, ruleset: Ruleset) -> Project:
    # Один клиент и те же даты, но у старого домена собственная падающая серия.
    old = await _add_project(
        session,
        "old-domain.example",
        MONTHS,
        (900, 900, 900, 900, 90, 90),
        15,
    )
    decision = await classify_project(session, old, ruleset, source=SOURCE, today=date(2026, 1, 1))
    assert decision.group is Group.POOR
    return old


def _check_card(card: ProjectCard, example: Example) -> None:
    view = card.verdict
    assert view is not None
    assert view.ruleset_version == VERSION
    assert view.group == card.project.group == example.group.value
    assert view.source == card.series_source == SOURCE.value
    assert card.source_mismatch is None
    if example.group is Group.INSUFFICIENT_DATA:
        assert card.series == []
        assert view.comparison == []
        assert view.point_a == {}
        assert view.point_b == {}
        assert "project_kind" not in card.brief_known
        return

    series = next(row for row in card.series if row.metric == TRAFFIC)
    assert list(series.points) == [
        (month, value)
        for month, value in zip(example.months, example.traffic, strict=True)
        if value is not None
    ]
    assert view.point_a[TRAFFIC] == example.before
    assert view.point_b[TRAFFIC] == example.after
    row = view.comparison[0]
    assert row.subject == TRAFFIC
    assert row.label == "органический трафик"
    assert (row.before, row.after) == (example.before, example.after)
    assert (row.shown_before, row.shown_after) == (str(example.before), str(example.after))
    assert row.shown_growth == example.shown
    if example.pct is None:
        assert row.pct is None
        assert row.absolute == 500
    else:
        assert row.pct == pytest.approx(example.pct, abs=1e-10)
    checks = [r for r in view.reasons if r.subject == "good.supporting_required"]
    assert len(checks) == 1
    assert checks[0].fact == example.confirmations
    assert checks[0].threshold == 2
    if example.name == "missing-january":
        expected = "Рост существующего сайта (трафик в точке А, с 02.2025, — 100)"
        assert card.brief_known["project_kind"] == expected


def _check_marks(svg: str, example: Example) -> None:
    root = ElementTree.fromstring(svg)
    labels = {node.text: node for node in root.findall(".//{*}text")}
    assert "А" in labels
    assert "Б" in labels
    if example.name == "missing-january":
        assert "01.25" not in labels
        february = float(labels["02.25"].attrib["x"])
        assert float(labels["А"].attrib["x"]) == pytest.approx(february + 1.5, abs=0.1)
    if example.name == "new-year":
        assert "11.24" in labels
        assert "02.25" in labels


def _check_print(case: CaseData, card: ProjectCard, example: Example, graphs: list[str]) -> None:
    assert case.domain == card.project.domain
    assert case.group is example.group
    assert case.ruleset_version == VERSION
    assert case.window_a == example.window_a
    assert case.window_b == example.window_b
    assert case.shown.start == example.window_a[0]
    assert case.shown.end == example.window_b[-1]
    traffic = case.change(TRAFFIC)
    assert traffic is not None
    assert (traffic.before, traffic.after) == (example.before, example.after)
    assert traffic.label == "органический трафик"
    if example.pct is None:
        assert traffic.pct is None
    else:
        assert traffic.pct == pytest.approx(example.pct, abs=1e-10)

    html = render_html(case)
    brief, sheet = html.split("<!-- sheet -->", 1)
    group_name = {Group.GOOD: "хороший", Group.MEDIUM: "средний"}[example.group]
    weight = card.brief_known["result_weight"]
    assert f"группа «{group_name}»" in weight
    assert weight in brief
    assert card.brief_known["project_kind"] in brief
    assert f"органический трафик {example.shown}" in brief
    assert f'<div class="hero__value">{example.shown}</div>' in sheet
    assert f"{example.before} → {example.after} за" in sheet
    assert f"{example.window_a[0]:%m.%Y} — {example.window_b[-1]:%m.%Y}" in sheet
    assert card.verdict is not None
    assert card.verdict.points_note in sheet
    body = sheet.split("<table>", 1)[1].split("</table>", 1)[0]
    table = ElementTree.fromstring(f"<table>{body}</table>")
    printed = [
        tuple("".join(cell.itertext()).strip() for cell in row.findall("td"))
        for row in table.findall("tbody/tr")
    ]
    assert printed == [
        (row.label, row.shown_before, row.shown_after, row.shown_growth)
        for row in card.verdict.comparison
    ]
    assert len(graphs) == 2
    for svg in graphs:
        assert sheet.count(svg) == 1
    _print_html(html)


@pytest.mark.parametrize("example", EXAMPLES, ids=[example.name for example in EXAMPLES])
async def test_ten_projects_by_hand(db_session: AsyncSession, example: Example) -> None:
    ruleset = _ruleset()
    db_session.add(ruleset)
    await db_session.flush()
    old = await _old_domain(db_session, ruleset) if example.name == "new-domain" else None
    domain = f"{example.name}.example"
    project = await _add_project(
        db_session, domain, example.months, example.traffic, example.final_dr
    )
    decision = await classify_project(
        db_session, project, ruleset, source=SOURCE, today=date(2026, 1, 1)
    )
    await db_session.flush()
    assert decision.group is example.group
    stmt = select(Verdict).where(Verdict.project_id == project.id, Verdict.ruleset_id == ruleset.id)
    stored = (await db_session.execute(stmt)).scalar_one()
    assert stored.group is example.group
    assert stored.point_a["months"] == [month.isoformat() for month in example.window_a]
    assert stored.point_b["months"] == [month.isoformat() for month in example.window_b]
    assert projects._window(stored.point_a, forward=True) == list(example.window_a)
    assert projects._window(stored.point_b, forward=False) == list(example.window_b)

    rows = await projects.list_projects(db_session)
    card = await projects.project_card(project.id, db_session, source=SOURCE)
    assert [row for row in rows if row.id == project.id] == [card.project]
    assert card.project.domain == domain
    assert card.project.period_start == example.months[0]
    assert card.project.period_end == example.months[-1]
    assert card.project.group == example.group.value
    if old is not None:
        assert old.id != project.id
        assert {row.domain: row.group for row in rows} == {
            "old-domain.example": Group.POOR.value,
            "new-domain.example": Group.MEDIUM.value,
        }
        previous = await projects.project_card(old.id, db_session, source=SOURCE)
        assert previous.verdict is not None
        assert previous.verdict.point_a[TRAFFIC] == 900
        assert previous.verdict.point_b[TRAFFIC] == 90
    _check_card(card, example)

    blocks = await projects.project_charts(project.id, db_session, source=SOURCE)
    report = await build_cases(db_session, source=SOURCE, only=[project.id])
    assert report.ruleset_version == VERSION
    (attempt,) = report.attempts
    assert attempt.project_id == project.id
    assert attempt.domain == domain
    if example.group is Group.INSUFFICIENT_DATA:
        assert blocks == []
        assert attempt.outcome is CaseOutcome.INSUFFICIENT_DATA
        assert attempt.case is None
        assert "result_weight" not in card.brief_known
        return

    graphs = [block.svg for block in blocks]
    traffic_svg = next(svg for svg in graphs if "curve-fill-org_traffic" in svg)
    _check_marks(traffic_svg, example)
    if example.group is Group.POOR:
        assert attempt.outcome is CaseOutcome.NOT_ELIGIBLE
        assert attempt.case is None
        assert "result_weight" not in card.brief_known
        return

    assert attempt.outcome is CaseOutcome.BUILT, attempt.detail
    assert attempt.verdict_id == stored.id
    assert attempt.case is not None
    _check_print(attempt.case, card, example, graphs)
