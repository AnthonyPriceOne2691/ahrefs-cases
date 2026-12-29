"""Классификация проекта: чтение серий, расчёт, запись вердикта.

Тонкий слой вокруг чистых функций. Сам ничего не решает: его дело — принести
данные, вызвать правила и сохранить результат вместе с версией порогов.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.classify import coverage as coverage_module
from ahrefs_cases.classify import points as points_module
from ahrefs_cases.classify import series as series_module
from ahrefs_cases.classify.decision import EndFacts, Reason
from ahrefs_cases.classify.deltas import between
from ahrefs_cases.classify.rules import Decision, Evidence, decide
from ahrefs_cases.classify.rulesets import active_ruleset, thresholds_of
from ahrefs_cases.collect.bought import bought_until
from ahrefs_cases.collect.cache import next_campaign_start
from ahrefs_cases.collect.measurement import measure, not_started, not_started_reason
from ahrefs_cases.storage._enums import Group, Metric, MetricSource, ProjectStatus
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.ruleset import Ruleset
from ahrefs_cases.storage.models.verdict import Verdict


@dataclass(frozen=True, slots=True)
class ClassifyReport:
    """Итог прогона классификации в числах для человека."""

    ruleset_version: str
    total: int
    by_group: dict[Group, int]

    def as_lines(self) -> list[str]:
        order = (Group.GOOD, Group.MEDIUM, Group.POOR, Group.INSUFFICIENT_DATA)
        counts = ", ".join(f"{group.value}: {self.by_group.get(group, 0)}" for group in order)
        return [
            f"пороги версии {self.ruleset_version}",
            f"проектов классифицировано: {self.total}",
            counts,
        ]


@dataclass(frozen=True, slots=True)
class Computed:
    """Посчитанный вердикт до записи: решение, точки и месяцы, по которым считали.

    Существует, чтобы расчёт можно было выполнить, **ничего не записав**:
    пересчёт по версии порогов (Ф3б) и предпросмотр «кто сменит группу» обязаны
    быть одним кодом. Два похожих расчёта разойдутся ровно тогда, когда
    заказчик доверится предпросмотру на калибровке.

    `months` отдаётся наружу, потому что по нему видно, за какие месяцы считали.
    Покрытие (`gap`) считается **здесь же**: живая проверка 13.09.2026 показала,
    что правило, стоящее в обёртке, обходится коротким путём — `classify_all`
    звал `compute_verdict` напрямую и выдавал группы там, где пересчёт
    отказывался считать вовсе.
    """

    decision: Decision
    period_start: date
    period_end: date
    point_a: points_module.Point
    point_b: points_module.Point
    months: tuple[date, ...]
    gap: coverage_module.CoverageGap
    """Чего не хватает под окна этой версии порогов. Пустой — хватает всего."""

    source: MetricSource
    """По каким рядам посчитано. Едет вместе с числами, а не рядом с ними:
    вердикт, не помнящий источника, нельзя сверить ни с чем (Z10)."""


async def compute_verdict(
    session: AsyncSession,
    project: Project,
    ruleset: Ruleset,
    *,
    source: MetricSource,
    today: date,
) -> Computed:
    """Посчитать вердикт и **не** записывать. Ahrefs не трогается.

    Чтение серии здесь есть, записи нет: это единственная асимметрия, которую
    предпросмотр себе позволяет — прочитать, чтобы показать.

    `today` — обязательным словом (L107): конец измерения — то же правило, что у
    сбора (`measurement.measure`), и без даты его не посчитать. Сдвиг точки Б —
    из версии порогов, следующая кампания сайта — из базы (Z75): сбор и вердикт
    спрашивают её одним запросом (`cache.next_campaign_start`). Так же — память
    сбора, по какой день куплен хвост после конца работ (`bought.bought_until`):
    по трафику, потому что месяцы вердикта — месяцы трафика.
    """
    thresholds = thresholds_of(ruleset)
    windows = thresholds.windows
    conflicts: set[tuple[Metric, date]] = set()
    series = await series_module.load_series(session, project.id, source, conflicts=conflicts)

    next_start = await next_campaign_start(session, project)
    after_end = windows.point_b_after_end_months
    end = measure(project.period_end, today, after_end_months=after_end, next_start=next_start)
    months = series_module.months_covered(series, Metric.ORG_TRAFFIC)
    point_a, point_b = points_module.verdict_points(
        series,
        project.period_start,
        project.period_end,
        windows,
        today=today,
        next_start=next_start,
    )
    # Месяцы после старта — до конца измерения: неполный текущий месяц, купленный
    # до правки Z65, в пригодность не идёт, как не идёт и в точку Б; месяцы после
    # конца работ, которые просит сдвиг, — идут (M207).
    after_start = [month for month in months if project.period_start <= month <= end.at]

    tail_until = await bought_until(session, project.id, (Metric.ORG_TRAFFIC,), source=source)
    gap = coverage_module.gap(
        months,
        period_start=project.period_start,
        period_end=project.period_end,
        measured_end=end.at,
        windows=windows,
        bought_until=tail_until,
    )
    decision = decide(
        between(point_a, point_b),
        point_b,
        months_after_start=len(after_start),
        max_gap_months=series_module.max_gap_months(months),
        thresholds=thresholds,
        evidence=Evidence(
            point_a=point_a,
            history_starts_at=months[0] if months else None,
            period_start=project.period_start,
            gap=gap,
            end=EndFacts(
                measured=end,
                period_end=project.period_end,
                after_end_months=after_end,
                next_start=next_start,
            ),
            waiting=not_started_reason(project.period_start, today)
            if not_started(project.period_start, project.period_end, today)
            else "",
        ),
    )
    if conflicts:
        decision = _conflicting_history(conflicts)
    return Computed(
        decision=decision,
        period_start=project.period_start,
        period_end=project.period_end,
        point_a=point_a,
        point_b=point_b,
        months=tuple(months),
        gap=gap,
        source=source,
    )


def _conflicting_history(conflicts: set[tuple[Metric, date]]) -> Decision:
    """По противоречивым значениям нельзя подтвердить группу проекта."""
    reasons = [
        Reason(
            subject="monthly_value_conflict",
            fact=None,
            threshold=None,
            passed=False,
            note=f"Разные значения метрики {metric.value} за месяц {month:%Y-%m}",
        )
        for metric, month in sorted(conflicts, key=lambda item: (item[1], item[0].value))
    ]
    return Decision(group=Group.INSUFFICIENT_DATA, score=0.0, reasons=reasons)


@dataclass(frozen=True, slots=True)
class Evaluated:
    """Проект, посчитанный по версии порогов, вместе с ответом «хватило ли данных».

    Общий шаг пересчёта и предпросмотра. Живёт здесь, а не в каждом из них,
    потому что иначе чтение серии, проверка покрытия и вызов правил оказались
    бы в двух местах — и разошлись бы ровно тогда, когда заказчик доверится
    предпросмотру на калибровке. Пересчёт добавляет к этому запись, предпросмотр
    — сравнение; сам расчёт один.
    """

    project: Project
    computed: Computed
    gap: coverage_module.CoverageGap

    @property
    def has_data(self) -> bool:
        """Хватило ли купленных месяцев под окна этой версии порогов."""
        return self.gap.is_empty


async def evaluate(
    session: AsyncSession,
    projects: Sequence[Project],
    ruleset: Ruleset,
    *,
    source: MetricSource,
    today: date,
) -> list[Evaluated]:
    """Посчитать вердикты по версии порогов и проверить покрытие. Без записи."""
    evaluated: list[Evaluated] = []
    for project in projects:
        computed = await compute_verdict(session, project, ruleset, source=source, today=today)
        # Покрытие уже посчитано расчётом вердикта: второй экземпляр той же
        # проверки разошёлся бы с первым при первой правке окон.
        evaluated.append(Evaluated(project=project, computed=computed, gap=computed.gap))
    return evaluated


async def classify_project(
    session: AsyncSession,
    project: Project,
    ruleset: Ruleset,
    *,
    source: MetricSource,
    today: date,
) -> Decision:
    """Вердикт одного проекта — посчитать и записать."""
    computed = await compute_verdict(session, project, ruleset, source=source, today=today)
    await store(session, project, ruleset, computed)
    return computed.decision


async def classify_projects(
    session: AsyncSession,
    projects: Sequence[Project],
    *,
    source: MetricSource,
    today: date,
) -> ClassifyReport:
    """Классифицировать список проектов по действующей версии порогов."""
    ruleset = await active_ruleset(session)
    by_group: dict[Group, int] = {}
    for project in projects:
        decision = await classify_project(session, project, ruleset, source=source, today=today)
        by_group[decision.group] = by_group.get(decision.group, 0) + 1
    await session.flush()
    return ClassifyReport(ruleset_version=ruleset.version, total=len(projects), by_group=by_group)


async def classify_all(
    session: AsyncSession, *, source: MetricSource, today: date
) -> ClassifyReport:
    projects = list((await session.execute(select(Project))).scalars().all())
    return await classify_projects(session, projects, source=source, today=today)


async def store(
    session: AsyncSession,
    project: Project,
    ruleset: Ruleset,
    computed: Computed,
) -> None:
    """Записать посчитанный вердикт. Повтор по той же версии обновляет его.

    Ключ `(project_id, ruleset_id)` — из модели Ф1: один проект на одной версии
    порогов имеет ровно один вердикт. Пересчёт по новой версии создаёт **новый**
    вердикт, не затирая старый: прошлые решения обязаны оставаться объяснимыми.
    """
    decision = computed.decision
    payload = {
        "project_id": project.id,
        "ruleset_id": ruleset.id,
        "group": decision.group,
        "score": decision.score,
        "reasons": {
            "checks": decision.reasons_json(),
            "sort_key": decision.sort_key,
            "work_period": [computed.period_start.isoformat(), computed.period_end.isoformat()],
        },
        "point_a": _point_json(computed.point_a),
        "point_b": _point_json(computed.point_b),
        "source": computed.source,
    }
    stmt = insert(Verdict).values(payload)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_verdict_project_ruleset",
        set_={
            "group": stmt.excluded.group,
            "score": stmt.excluded.score,
            "reasons": stmt.excluded.reasons,
            "point_a": stmt.excluded.point_a,
            "point_b": stmt.excluded.point_b,
            "source": stmt.excluded.source,
            # День пересчёта, а не первого решения: по нему сверка кейса
            # восстанавливает конец измерения (`measurement.measured_end`, Z65).
            "decided_at": func.now(),
        },
    )
    await session.scalars(stmt.returning(Verdict), execution_options={"populate_existing": True})
    project.status = ProjectStatus.CLASSIFIED


def period_note(project: Project, verdict: Verdict | None) -> str | None:
    """Сверить даты работ, независимо от сдвига окон измерения и даты загрузки."""
    if verdict is None:
        return None
    stored = verdict.reasons.get("work_period")
    current = [project.period_start.isoformat(), project.period_end.isoformat()]
    legacy_changed = verdict.reasons.get("period_changed") is True
    changed = legacy_changed if stored is None else stored != current
    return "посчитано по прежнему периоду" if changed else None


def source_mismatch(stored: MetricSource | None, shown: MetricSource) -> str | None:
    """Почему числа этого вердикта нельзя показывать рядом с этими рядами.

    Правило живёт у вердикта, а не у кейса, потому что потребителей два: лист,
    который уходит клиенту, и карточка на экране. Оба кладут рядом числа
    вердикта и кривые серий, и разойтись им достаточно один раз — в том
    потребителе, где проверку забыли завести (класс урока L127).

    `None` — сверять нечего, источники одни. Строка — готовое объяснение
    человеку: что с чем не сошлось и почему это не его опечатка.
    """
    if stored is None:
        return (
            "вердикт вынесен до того, как источник рядов стали записывать, "
            "и сверить его числа не с чем"
        )
    if stored is not shown:
        return f"вердикт вынесен по рядам «{stored.value}», а показаны «{shown.value}»"
    return None


def _point_json(point: points_module.Point) -> dict[str, object]:
    payload: dict[str, object] = {
        "at": point.at.isoformat(),
        "months_used": point.months_used,
        "values": {metric.value: value for metric, value in point.values.items()},
        "derived": dict(point.derived),
    }
    if point.months is not None:
        payload["months"] = [month.isoformat() for month in point.months]
    return payload
