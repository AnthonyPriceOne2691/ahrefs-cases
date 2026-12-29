"""Предпросмотр «кто сменит группу».

Примеры приёмки поставки `f3b-preview`: E2 (ничего не записано), E3 (тот же
ответ, что у пересчёта), E8 (изменений нет — словами), E8a (проект без
вердикта), E9b (нехватка данных показана отдельно).

Версии порогов собираются в тесте, а не читаются из клиентского файла (урок
L21), и отличаются настолько, чтобы группа менялась заведомо, а не по шуму на
пороге (урок L19).
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.settled import SETTLED

from ahrefs_cases.classify.preview import preview
from ahrefs_cases.classify.recalc import activate, recalc
from ahrefs_cases.classify.rulesets import seed_thresholds
from ahrefs_cases.classify.thresholds import load_seed
from ahrefs_cases.classify.verdicts import classify_all
from ahrefs_cases.intake.accept import accept
from ahrefs_cases.intake.csv_source import parse_csv_text
from ahrefs_cases.storage._enums import Group, Metric, MetricSource, ProjectStatus
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset
from ahrefs_cases.storage.models.verdict import Verdict

COLUMNS = (
    "domain,period_start,period_end,niche,geo,service_type,"
    "work_volume,client,owner,publishable,target_mode,notes"
)
PERIOD_START = date(2025, 1, 1)
PERIOD_END = date(2025, 12, 1)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Предпросмотр не имеет права обращаться к Ahrefs: смена порогов бесплатна."""

    async def forbidden(*_args: object, **_kwargs: object) -> None:
        message = "предпросмотр не имеет права обращаться к Ahrefs"
        raise AssertionError(message)

    monkeypatch.setattr(httpx.AsyncClient, "request", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)


async def _project(session: AsyncSession, domain: str) -> Project:
    row = (
        f"{domain},{PERIOD_START.isoformat()},{PERIOD_END.isoformat()},"
        "fintech,US,seo,10,Acme,i.petrov,yes,subdomains,"
    )
    await accept(session, parse_csv_text(f"{COLUMNS}\n{row}\n", origin="test"))
    return (await session.execute(select(Project).where(Project.domain == domain))).scalars().one()


async def _series(session: AsyncSession, project: Project, growth: float) -> None:
    """Ровный рост в `growth` раз за год — форма заведомо не на границе порога."""
    step = (1000.0 * growth - 1000.0) / 11
    for index, month in enumerate(range(1, 13)):
        session.add(
            MetricPoint(
                project_id=project.id,
                metric=Metric.ORG_TRAFFIC,
                point_date=date(2025, month, 1),
                value=1000.0 + step * index,
                source=MetricSource.FIXTURE,
                fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
    await session.flush()


async def _ruleset(session: AsyncSession, version: str, **overrides: object) -> Ruleset:
    """Версия порогов: пороги групп можно подвинуть, чтобы группа сменилась заведомо."""
    payload = load_seed().model_dump(mode="json")
    payload["version"] = version
    for key, value in overrides.items():
        if key == "medium_growth_pct":
            payload["groups"]["medium"]["org_traffic"]["growth_pct_min"] = value
        elif key == "medium_supporting":
            payload["groups"]["medium"]["supporting_required"] = value
        elif key == "baseline_months":
            payload["windows"]["pre_start_baseline_months"] = value
    ruleset = Ruleset(version=version, payload=payload, is_active=False, note="тестовая версия")
    session.add(ruleset)
    await session.flush()
    return ruleset


async def _classified(session: AsyncSession, domain: str, growth: float) -> Project:
    project = await _project(session, domain)
    await _series(session, project, growth)
    await seed_thresholds(session)
    await classify_all(session, source=MetricSource.FIXTURE, today=SETTLED)
    return project


async def _delayed_growth(session: AsyncSession, project: Project) -> None:
    """Трафик достигает порога хороших только через два месяца после конца работ."""
    months = [date(2025, month, 1) for month in range(1, 13)]
    months.extend((date(2026, 1, 1), date(2026, 2, 1)))
    for month in months:
        baseline = month < date(2025, 3, 1)
        traffic = 600.0 if month > PERIOD_END else 200.0
        values = {
            Metric.ORG_TRAFFIC: 0.0 if baseline else traffic,
            Metric.REFDOMAINS: 10.0 if baseline else 20.0,
            Metric.DR: 20.0 if baseline else 27.0,
        }
        for metric, value in values.items():
            session.add(
                MetricPoint(
                    project_id=project.id,
                    metric=metric,
                    point_date=month,
                    value=value,
                    source=MetricSource.FIXTURE,
                    fetched_at=datetime(2026, 3, 1, tzinfo=UTC),
                )
            )
    await session.flush()


async def test_three_rules_meet_in_preview(db_session: AsyncSession) -> None:
    """Рост с нуля, сдвиг точки Б и два подтверждения вместе дают good без записи."""
    project = await _project(db_session, "delayed.example.com")
    await _delayed_growth(db_session, project)
    today = date(2026, 4, 1)
    before_status = project.status
    status = select(Project.status).where(Project.id == project.id)
    verdicts = select(func.count()).select_from(Verdict)
    assert await db_session.scalar(verdicts) == 0

    # Без сдвига трафик равен 200. После сдвига он равен 600.
    # Ссылочные домены выросли на 100 %, DR вырос на 7 пунктов.
    cases = (
        ("2026-09-P9", 2, 500.0, 5.0, Group.GOOD),
        ("2026-09-P10", 0, 500.0, 5.0, Group.MEDIUM),
        ("2026-09-P11", 2, None, 5.0, Group.MEDIUM),
        ("2026-09-P12", 2, 500.0, 10.0, Group.MEDIUM),
    )
    for version, shift, zero_min, dr_min, expected in cases:
        thresholds = load_seed()
        thresholds.version = version
        thresholds.windows.point_a_months = 2
        thresholds.windows.point_b_months = 2
        thresholds.windows.point_b_after_end_months = shift
        thresholds.windows.pre_start_baseline_months = 0
        thresholds.good.org_traffic.from_zero_abs_min = zero_min
        thresholds.good.supporting.refdomains_growth_pct_min = 50.0
        thresholds.good.supporting.dr_growth_abs_min = dr_min
        thresholds.good.supporting_required = 2
        thresholds.medium.org_traffic.from_zero_abs_min = 100.0
        thresholds.medium.supporting_required = 0
        payload = thresholds.model_dump(mode="json")
        db_session.add(
            Ruleset(version=version, payload=payload, is_active=False, note="тестовая версия")
        )
        await db_session.flush()

        report = await preview(db_session, version, source=MetricSource.FIXTURE, today=today)

        assert report.total == 1
        assert report.missing_data == (), version
        assert report.changes == ()
        assert report.unchanged == 0
        assert len(report.first_time) == 1
        change = report.first_time[0]
        assert change.domain == project.domain
        assert change.before is None
        assert change.after is expected, version
        await db_session.flush()
        assert await db_session.scalar(verdicts) == 0, version
        assert await db_session.scalar(status) is before_status, version


async def test_preview_writes_nothing(db_session: AsyncSession) -> None:
    """E2: предпросмотр показывает «было → стало» и **не пишет в базу**.

    Проверяется счётом строк и статусов до и после, а не отсутствием вызова
    записи в коде: «не пишет» — свойство поведения, и читать его надо из базы.
    """
    project = await _classified(db_session, "quiet.example.com", growth=1.5)
    softer = await _ruleset(db_session, "2026-09-P1", medium_growth_pct=5.0)
    before_rows = (await db_session.execute(select(func.count()).select_from(Verdict))).scalar_one()
    before_status = project.status

    report = await preview(db_session, softer.version, source=MetricSource.FIXTURE, today=SETTLED)

    after_rows = (await db_session.execute(select(func.count()).select_from(Verdict))).scalar_one()
    assert after_rows == before_rows, "предпросмотр не создал ни одной строки"
    assert project.status is before_status, "статус проекта не тронут"
    assert report.total == 1
    assert "ничего не записано" in report.as_lines()[0]


async def test_preview_matches_what_recalc_will_do(db_session: AsyncSession) -> None:
    """E3: предпросмотр даёт тот же ответ, что даст пересчёт.

    Не «похожий», а тот же: оба идут через `verdicts.evaluate`. Если однажды
    разойдутся — заказчик утвердит порог по предпросмотру и получит другие
    группы, а заметит это на кейсах.
    """
    await _classified(db_session, "same1.example.com", growth=1.5)
    project2 = await _project(db_session, "same2.example.com")
    await _series(db_session, project2, growth=1.05)
    await classify_all(db_session, source=MetricSource.FIXTURE, today=SETTLED)
    version = await _ruleset(db_session, "2026-09-P2", medium_growth_pct=20.0)

    shown = await preview(db_session, version.version, source=MetricSource.FIXTURE, today=SETTLED)
    await recalc(db_session, version.version, source=MetricSource.FIXTURE, today=SETTLED)

    stored = {
        row.domain: row.group
        for row in (
            await db_session.execute(
                select(Project.domain, Verdict.group)
                .join(Verdict, Verdict.project_id == Project.id)
                .where(Verdict.ruleset_id == version.id)
            )
        ).all()
    }
    previewed = {change.domain: change.after for change in (*shown.changes, *shown.first_time)}
    for domain, group in previewed.items():
        assert stored[domain] is group, f"предпросмотр и пересчёт разошлись на {domain}"
    assert len(stored) == shown.total == 2
    assert len(shown.changes) + len(shown.first_time) + shown.unchanged == shown.total


async def test_no_changes_is_said_in_words(db_session: AsyncSession) -> None:
    """E8: если ничего не меняется — так и сказано.

    «Изменений нет» и «нечего показывать» читаются одинаково, а значат разное:
    второе может означать опечатку в версии или пустую базу.
    """
    await _classified(db_session, "stable.example.com", growth=1.5)
    same = await _ruleset(db_session, "2026-09-P3")

    report = await preview(db_session, same.version, source=MetricSource.FIXTURE, today=SETTLED)

    assert report.changes == ()
    assert report.unchanged == 1
    assert "изменений нет" in "\n".join(report.as_lines())


async def test_project_without_verdict_is_shown_not_hidden(db_session: AsyncSession) -> None:
    """E8a: проект без вердикта показан как «нет вердикта → группа».

    Спрятать его среди «без изменений» значит не заметить, что часть списка
    вообще не классифицирована, — а на калибровке это половина разбора.
    """
    await seed_thresholds(db_session)
    fresh = await _project(db_session, "fresh.example.com")
    await _series(db_session, fresh, growth=1.5)
    version = await _ruleset(db_session, "2026-09-P4")

    report = await preview(db_session, version.version, source=MetricSource.FIXTURE, today=SETTLED)

    assert report.changes == ()
    assert [change.domain for change in report.first_time] == ["fresh.example.com"]
    assert report.first_time[0].before is None
    assert "нет вердикта →" in "\n".join(report.as_lines())


async def test_missing_data_is_shown_apart_from_unchanged(db_session: AsyncSession) -> None:
    """E9b: нехватка месяцев объясняет переход в группу insufficient_data."""
    project = await _classified(db_session, "gap.example.com", growth=1.5)
    history = select(Verdict.__table__).order_by(Verdict.id)
    before = (await db_session.execute(history)).all()
    (previous,) = before
    assert previous.group is not Group.INSUFFICIENT_DATA
    demanding = await _ruleset(db_session, "2026-09-P5", baseline_months=3)

    report = await preview(
        db_session, demanding.version, source=MetricSource.FIXTURE, today=SETTLED
    )

    await db_session.flush()
    assert (await db_session.execute(history)).all() == before
    assert report.total == 1
    assert report.first_time == ()
    assert report.unchanged == 0
    (change,) = report.changes
    assert change.domain == project.domain
    assert change.before is previous.group
    assert change.after is Group.INSUFFICIENT_DATA
    assert report.directions() == {f"{previous.group.value} → insufficient_data": 1}
    assert [item.domain for item in report.missing_data] == ["gap.example.com"]
    assert "2024-10" in report.missing_data[0].reason
    text = "\n".join(report.as_lines())
    assert "изменений нет" not in text
    assert change.as_line() in text
    assert "из них не хватает данных 1" in text
    assert report.missing_data[0].reason in text


async def test_missing_months_first_verdict_and_repeat(db_session: AsyncSession) -> None:
    """Первый вердикт с нехваткой месяцев после активации сохраняет группу."""
    await seed_thresholds(db_session)
    project = await _project(db_session, "first-gap.example.com")
    await _series(db_session, project, growth=1.5)
    version = await _ruleset(db_session, "2026-09-P13", baseline_months=3)
    source = MetricSource.FIXTURE
    status = select(Project.status).where(Project.id == project.id)
    original_status = await db_session.scalar(status)
    history = select(Verdict.__table__).order_by(Verdict.id)
    assert (await db_session.execute(history)).all() == []

    first = await preview(db_session, version.version, source=source, today=SETTLED)

    await db_session.flush()
    assert (await db_session.execute(history)).all() == []
    assert await db_session.scalar(status) is original_status
    assert first.total == 1
    assert first.changes == ()
    assert first.unchanged == 0
    (change,) = first.first_time
    assert change.domain == project.domain
    assert change.before is None
    assert change.after is Group.INSUFFICIENT_DATA
    (missing,) = first.missing_data
    assert missing.domain == project.domain
    assert "2024-10" in missing.reason
    text = "\n".join(first.as_lines())
    assert "изменений нет" not in text
    assert "нет вердикта → insufficient_data" in text
    assert missing.reason in text

    written = await recalc(db_session, version.version, source=source, today=SETTLED)
    assert written.recalculated == written.total == first.total
    assert tuple(written.skipped) == first.missing_data
    (saved,) = (await db_session.execute(history)).all()
    assert saved.project_id == project.id
    assert saved.ruleset_id == version.id
    assert saved.group is change.after
    await activate(db_session, version.version)

    repeated = await preview(db_session, version.version, source=source, today=SETTLED)

    assert repeated.changes == ()
    assert repeated.first_time == ()
    assert repeated.unchanged == repeated.total == 1
    assert repeated.missing_data == first.missing_data
    assert "изменений нет" in "\n".join(repeated.as_lines())
    await db_session.flush()
    assert (await db_session.execute(history)).all() == [saved]


async def test_directions_count_projects_and_are_stable(db_session: AsyncSession) -> None:
    """Сводка «откуда куда» считает проекты и не прыгает между запусками.

    Счёт по парам групп вместо проектов дал бы число, которого нет ни у кого на
    экране (урок L13), а нестабильный порядок сделал бы два вывода калибровки
    несравнимыми глазами.
    """
    for index in range(3):
        project = await _project(db_session, f"move{index}.example.com")
        await _series(db_session, project, growth=1.5)
    await seed_thresholds(db_session)
    await classify_all(db_session, source=MetricSource.FIXTURE, today=SETTLED)
    strict = await _ruleset(db_session, "2026-09-P6", medium_growth_pct=200.0)

    first = await preview(db_session, strict.version, source=MetricSource.FIXTURE, today=SETTLED)
    second = await preview(db_session, strict.version, source=MetricSource.FIXTURE, today=SETTLED)

    assert sum(first.directions().values()) == len(first.changes)
    assert list(first.directions()) == list(second.directions())
    assert [change.domain for change in first.changes] == [
        change.domain for change in second.changes
    ]


async def test_status_of_projects_stays_untouched(db_session: AsyncSession) -> None:
    """E2, вторая половина: предпросмотр не двигает статусы проектов.

    `store` ставит `ProjectStatus.CLASSIFIED`; предпросмотр обязан оставить
    статус прежним, иначе воронка шага 2 увидит проект классифицированным по
    версии, которую никто не применял.
    """
    project = await _project(db_session, "status.example.com")
    await _series(db_session, project, growth=1.5)
    version = await _ruleset(db_session, "2026-09-P7")
    before = project.status

    await preview(db_session, version.version, source=MetricSource.FIXTURE, today=SETTLED)

    assert project.status is before, "статус остался тем, каким был до предпросмотра"
    assert project.status is not ProjectStatus.CLASSIFIED


async def test_preview_after_recalc_reports_no_changes(db_session: AsyncSession) -> None:
    """Устойчивость E3: если версию уже применили и активировали — изменений нет.

    Проверяет, что «было» берётся по активной версии, а не по последнему
    вердикту во времени: иначе после активации предпросмотр той же версии
    показывал бы изменения, которых нет.
    """
    await _classified(db_session, "applied.example.com", growth=1.5)
    version = await _ruleset(db_session, "2026-09-P8", medium_growth_pct=20.0)
    await recalc(db_session, version.version, source=MetricSource.FIXTURE, today=SETTLED)
    for ruleset in (await db_session.execute(select(Ruleset))).scalars().all():
        ruleset.is_active = ruleset.id == version.id
    await db_session.flush()

    report = await preview(db_session, version.version, source=MetricSource.FIXTURE, today=SETTLED)

    assert report.changes == ()
    assert report.first_time == ()
    assert report.unchanged == 1
