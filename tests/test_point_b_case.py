"""Точка Б после конца работ в кейсе: лист, рисунок, текст, бриф и карточка (M212–M215, Z75).

Кейс собирается настоящим путём — вердикт по версии порогов со сдвигом, затем `build_cases`:
что поставило конец измерения, кейс узнаёт при сборке, а не из рук теста. Группа вердикта —
не предмет этих примеров: вердикт записан «средним», чтобы кейс был положен.

Лист проверяется текстом без разметки. Рисунок — координатами, снятыми с самого SVG: место
месяца на оси — по его риске под осью, своей меркой, а не функцией раскладки рисунка.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.sheet_pages import sheet_pages

from ahrefs_cases.api.routers.projects import project_charts
from ahrefs_cases.cases.builder import build_cases
from ahrefs_cases.cases.model import CaseData
from ahrefs_cases.classify.thresholds import load_seed
from ahrefs_cases.classify.verdicts import classify_project
from ahrefs_cases.export.brief_sheet import brief_sections
from ahrefs_cases.export.html_renderer import ATTRIBUTION, charts, render_html
from ahrefs_cases.storage._enums import Group, Metric, MetricSource
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset
from ahrefs_cases.storage.models.verdict import Verdict

TODAY = date(2026, 12, 9)
DECIDED = datetime(2026, 12, 9, 12, tzinfo=UTC)
"""День вердикта: по нему сборка кейса ставит конец измерения, как сверка чисел."""
FEB, MAY = date(2026, 2, 1), date(2026, 5, 31)
"""Период работ M203, M204 и первой кампании M211."""
AUG, OCT = date(2026, 8, 1), date(2026, 10, 31)
"""Период работ M205."""
SOURCE = MetricSource.FIXTURE
NB = chr(0xA0)
"""Неразрывный пробел между числом и знаком: его печатает форматирование роста."""
DR_BY_MONTH = {
    date(2026, 2, 1): 40.0,
    date(2026, 3, 1): 40.0,
    date(2026, 4, 1): 42.0,
    date(2026, 5, 1): 44.0,
    date(2026, 6, 1): 46.0,
    date(2026, 7, 1): 47.0,
    date(2026, 8, 1): 47.0,
}
"""Domain Rating из умолчаний спеки: 40 в феврале и марте, 42, 44, 46, 47 в июле и августе."""


def _months(first: date, count: int) -> list[date]:
    return [
        date(first.year + (first.month - 1 + i) // 12, (first.month - 1 + i) % 12 + 1, 1)
        for i in range(count)
    ]


async def _project(
    session: AsyncSession, domain: str, start: date, end: date, *, months: int, dr: bool = False
) -> Project:
    """Проект и ряды: трафик 1000 в первом месяце периода и +100 в каждом следующем."""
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
    rows = [
        (Metric.ORG_TRAFFIC, m, 1000.0 + 100.0 * i) for i, m in enumerate(_months(start, months))
    ]
    if dr:
        rows.extend((Metric.DR, month, value) for month, value in DR_BY_MONTH.items())
    for metric, month, value in rows:
        session.add(
            MetricPoint(
                project_id=project.id,
                metric=metric,
                point_date=month,
                value=value,
                source=SOURCE,
                fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    await session.flush()
    return project


def _payload(version: str, after_end: int | None) -> dict[str, Any]:
    payload = load_seed().model_dump(mode="json") | {"version": version}
    payload["windows"].pop("point_b_after_end_months", None)
    if after_end is not None:
        payload["windows"]["point_b_after_end_months"] = after_end
    return payload


async def _case(
    session: AsyncSession, project: Project, *, after_end: int | None = 3, active: bool = False
) -> CaseData:
    """Вердикт по версии со сдвигом `after_end` и кейс по нему — путём сборки кейсов."""
    version = f"pbc-{after_end}-{project.id}"
    ruleset = Ruleset(version=version, payload=_payload(version, after_end), is_active=active)
    session.add(ruleset)
    await session.flush()
    await classify_project(session, project, ruleset, source=SOURCE, today=TODAY)
    await session.execute(
        update(Verdict)
        .where(Verdict.project_id == project.id, Verdict.ruleset_id == ruleset.id)
        .values(group=Group.MEDIUM, decided_at=DECIDED)
    )
    await session.flush()
    report = await build_cases(session, version=version, source=SOURCE, only=[project.id])
    (attempt,) = report.attempts
    if attempt.case is None:
        pytest.fail(f"кейс не собран: {attempt.detail}")
    return attempt.case


def _sheet(case: CaseData) -> str:
    """Текст листа «Динамика» без разметки — то, что прочтёт человек."""
    html = render_html(case)
    sheet = html.split("<!-- sheet -->", 1)[1].split("<!-- /sheet -->", 1)[0]
    return re.sub(r"[ \t\r\n]+", " ", re.sub(r"<[^>]+>", " ", sheet))


def _growth(case: CaseData) -> str:
    rows = {row.label: row.value for section in brief_sections(case) for row in section.rows}
    return rows["Процент роста показателей"]


_TICK = re.compile(r'<line x1="([\d.]+)" y1="[\d.]+" x2="\1" y2="[\d.]+" stroke="#898781"')
_LABEL = re.compile(r'<text x="[\d.]+" [^>]*>(\d\d\.\d\d)</text>')
_DASH = re.compile(r'<line x1="([\d.]+)"[^>]*stroke-dasharray="3 2.5"')
_RECT = re.compile(r'<rect x="([\d.]+)" y="[\d.]+" width="([\d.]+)" [^>]*opacity="([\d.]+)"')


def _axis(svg: str) -> list[float]:
    """Места месяцев на оси слева направо — по рискам под осью: риска есть у каждого месяца."""
    return sorted(float(x) for x in _TICK.findall(svg))


def _rects(svg: str, opacity: str) -> list[tuple[float, float]]:
    """Прямоугольники заливки с данной прозрачностью: (левый край, правый край)."""
    return [
        (float(x), float(x) + float(width))
        for x, width, alpha in _RECT.findall(svg)
        if alpha == opacity
    ]


def _near(left: tuple[float, ...] | list[float], right: tuple[float, ...] | list[float]) -> bool:
    return len(left) == len(right) and all(
        abs(a - b) < 0.2 for a, b in zip(left, right, strict=True)
    )


# --- Лист «Динамика» (M212) ------------------------------------------------------


async def test_sheet_says_the_growth_is_counted_three_months_after_the_works(
    db_session: AsyncSession,
) -> None:
    """M212: подпись листа называет конец измерения и причину — прошло три месяца."""
    project = await _project(db_session, "after-sheet.example", FEB, MAY, months=7, dr=True)

    case = await _case(db_session, project)

    assert "Динамика показана по 08.2026: через 3 мес. после конца работ." in _sheet(case)


async def test_chart_runs_to_the_end_of_measurement_and_mutes_the_months_after_the_works(
    db_session: AsyncSession,
) -> None:
    """M212: ось февраль–август, июнь–август приглушены, пунктир конца работ на мае, окна А и Б."""
    project = await _project(db_session, "after-chart.example", FEB, MAY, months=7, dr=True)
    case = await _case(db_session, project)

    svg = charts(case)[0]["svg"]
    feb, mar, _apr, may, jun, jul, aug = _axis(svg)

    assert _LABEL.findall(svg)[0] == "02.26"
    assert _LABEL.findall(svg)[-1] == "08.26"
    shades = _rects(svg, "0.04")
    assert len(shades) == 1, f"приглушены месяцы после конца работ, до старта — нечего: {shades}"
    assert _near(shades[0], (jun, aug)), "июнь–август приглушены"
    assert _near(sorted(float(x) for x in _DASH.findall(svg)), [feb, may])
    assert "конец работ" in svg
    assert _near(_rects(svg, "0.05")[0], (feb, mar)), "окно А — февраль и март"
    assert _near(_rects(svg, "0.05")[1], (jul, aug)), "окно Б — июль и август"


async def test_marks_of_a_short_period_do_not_collide(db_session: AsyncSession) -> None:
    """M212, короткий период: два месяца работ — «старт работ» и «конец работ» соседи на оси."""
    from tests.test_cases_charts import _collisions

    project = await _project(
        db_session, "short-chart.example", date(2026, 3, 1), date(2026, 4, 30), months=5
    )
    case = await _case(db_session, project)

    svg = charts(case)[0]["svg"]
    assert "конец работ" in svg
    assert _collisions(svg) == []


async def test_sheet_with_the_months_after_the_works_stays_one_page(
    db_session: AsyncSession,
) -> None:
    """M212: подпись, предложение текста и пометки рисунка не уводят лист на вторую страницу.

    Худший случай по высоте — оба графика ТЗ и Domain Rating. Лист мерит растеризатор, а не
    догадка «должно поместиться».
    """
    project = await _project(db_session, "after-page.example", FEB, MAY, months=7, dr=True)
    for metric, first in ((Metric.KW_TOP3, 50.0), (Metric.KW_TOP4_10, 120.0)):
        for i, month in enumerate(_months(FEB, 7)):
            db_session.add(
                MetricPoint(
                    project_id=project.id,
                    metric=metric,
                    point_date=month,
                    value=first + 3.0 * i,
                    source=SOURCE,
                    fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
                )
            )
    await db_session.flush()
    case = await _case(db_session, project)

    html = render_html(case)

    assert html.count("<svg") == 2, "оба графика ТЗ — худший случай по высоте"
    assert "Динамика показана по 08.2026: через 3 мес. после конца работ." in _sheet(case)
    assert "Рост посчитан через 3 мес. после конца работ" in case.narrative
    assert sheet_pages(html) == 1


# --- Неполное окно и следующая кампания (M213) ----------------------------------


async def test_unfinished_effect_window_says_how_much_of_it_passed(
    db_session: AsyncSession,
) -> None:
    """M213: работы кончились в октябре — по ноябрь, прошёл 1 мес. из 3; подпись и текст."""
    project = await _project(db_session, "recent-sheet.example", AUG, OCT, months=4)

    case = await _case(db_session, project)

    assert "Динамика показана по 11.2026: после конца работ прошёл 1 мес. из 3." in _sheet(case)
    assert (
        "октябрь 2026. После конца работ прошёл 1 мес. из 3: рост посчитан по ноябрь 2026 "
        "включительно."
    ) in case.narrative


async def test_next_campaign_of_the_site_ends_the_shown_months(db_session: AsyncSession) -> None:
    """M213: первая кампания сайта — по июнь, с июля у сайта следующая; подпись и текст."""
    first = await _project(db_session, "twin-case.example", FEB, MAY, months=7)
    await _project(db_session, "twin-case.example", date(2026, 7, 1), date(2026, 12, 31), months=5)

    case = await _case(db_session, first)

    assert "Динамика показана по 06.2026: с 07.2026 у сайта следующая кампания." in _sheet(case)
    assert (
        "май 2026. Рост посчитан по июнь 2026 включительно: с июля 2026 у сайта шла следующая "
        "кампания."
    ) in case.narrative


# --- Текст кейса и бриф (M214) ---------------------------------------------------


async def test_text_and_brief_name_the_months_after_the_works(db_session: AsyncSession) -> None:
    """M214: текст M203 — через 3 мес.; бриф M203 и M205 — хвост «через K мес. после конца»."""
    after = await _project(db_session, "after-text.example", FEB, MAY, months=7, dr=True)
    recent = await _project(db_session, "recent-brief.example", AUG, OCT, months=4)

    shifted, unfinished = await _case(db_session, after), await _case(db_session, recent)

    assert (
        "май 2026. Рост посчитан через 3 мес. после конца работ — по август 2026 включительно."
    ) in shifted.narrative
    assert _growth(shifted) == (
        f"органический трафик +48{NB}%; Domain Rating +7{NB}пунктов — через 3 мес. после конца работ"
    )
    assert _growth(unfinished) == f"органический трафик +19{NB}% — через 1 мес. после конца работ"


@pytest.mark.parametrize("after_end", [None, 0])
async def test_version_without_the_shift_shows_the_case_as_before(
    db_session: AsyncSession, after_end: int | None
) -> None:
    """M214: версия без поля и с 0 — бриф без хвоста, подпись и текст как до поставки (M204)."""
    project = await _project(
        db_session, f"plain-case-{after_end}.example", FEB, MAY, months=7, dr=True
    )

    case = await _case(db_session, project, after_end=after_end)

    assert _growth(case) == f"органический трафик +19{NB}%; Domain Rating +3{NB}пункта"
    assert ATTRIBUTION in _sheet(case)
    assert "после конца работ" not in case.narrative
    assert "Работы ещё идут" not in case.narrative


# --- Карточка (M215) -------------------------------------------------------------


async def test_card_draws_the_same_picture_as_the_sheet(db_session: AsyncSession) -> None:
    """M215: график карточки — тот же рисунок, что на листе (M212), с пунктиром конца работ."""
    project = await _project(db_session, "after-card.example", FEB, MAY, months=7, dr=True)
    case = await _case(db_session, project, active=True)

    card = await project_charts(project.id, db_session, source=SOURCE)

    assert [block.svg for block in card] == [block["svg"] for block in charts(case)]
    assert "конец работ" in card[0].svg
