"""Вердикт + серии → структура кейса.

Главное правило модуля: **числа А → Б берутся из записанного вердикта**, а не
считаются заново. Формула точек живёт в `classify/points.py`, формула дельт — в
`classify/deltas.py`; вторая копия любой из них разойдётся с первой ровно тогда,
когда пороги пересчитают новой версией, и клиент увидит в PDF не то число, по
которому проект попал в «хорошие». Поэтому `build_case` серию не принимает
вовсе: границы ему брать неоткуда, кроме вердикта.

Серия читается для двух других вещей. Первая — сказать, что вердикт от неё
отстал (`stale_subjects`). Вторая — **сверить**: числа вердикта обязаны
воспроизводиться по тем рядам, которые кейс кладёт рядом с ними на лист. Не
воспроизводятся — кейса нет (`numbers_mismatch`, `verdict_mismatch`): лист с
таблицей из одних данных и кривой из других уже уходил клиенту (Z10).

Сборка детерминирована вердиктом, Ahrefs не трогается, в базу ничего не
пишется.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from math import isclose
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.cases import highlights as highlights_module
from ahrefs_cases.cases import narrative as narrative_module
from ahrefs_cases.cases.model import (
    CASE_SUBJECTS,
    CHART_SUBJECTS,
    KW_TOTAL,
    CaseAttempt,
    CaseData,
    CaseOutcome,
    CaseReport,
    CaseSeries,
    Change,
    Period,
)
from ahrefs_cases.cases.screens import load_screens
from ahrefs_cases.classify import points as points_module
from ahrefs_cases.classify import verdicts as verdicts_module
from ahrefs_cases.classify.deltas import between
from ahrefs_cases.classify.points import KW_TOP10, Point, window_from
from ahrefs_cases.classify.recalc import ruleset_by_version
from ahrefs_cases.classify.rulesets import active_ruleset, thresholds_of
from ahrefs_cases.classify.series import MetricSeries, bought_countries, load_series
from ahrefs_cases.classify.thresholds import Windows
from ahrefs_cases.collect.run_journal import failure_reason
from ahrefs_cases.intake.normalize import to_unicode
from ahrefs_cases.storage._enums import Group, Metric, MetricSource, TargetMode
from ahrefs_cases.storage.geo import rows_note
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.verdict import Verdict

logger = logging.getLogger(__name__)

CASE_GROUPS = frozenset({Group.GOOD, Group.MEDIUM})
"""Кому положен кейс. Шаблон у «хороших» и «средних» пока один — решение ТЗ,
а не упрощение."""

_KEYWORD_BUCKETS = (
    Metric.KW_TOP3,
    Metric.KW_TOP4_10,
    Metric.KW_TOP11_20,
    Metric.KW_TOP21_50,
    Metric.KW_TOP51_PLUS,
)
_METRIC_SUBJECTS = frozenset(metric.value for metric in Metric)
"""Ключи кейса, за которыми стоит купленная метрика. Производные («топ-10»,
«число ключей») в него не входят: их никто не покупал, мы их посчитали."""


class VerdictFormatError(ValueError):
    """Точка вердикта не той формы, что писал `classify/verdicts.store`.

    Отдельная ошибка, а не `.get` с умолчанием: пустая точка и точка с чужими
    ключами выглядели бы одинаково — кейсом без чисел (урок L23).
    """


@dataclass(frozen=True, slots=True)
class VerdictView:
    """Вердикт в том виде, в каком его читает кейс."""

    group: Group
    ruleset_version: str
    point_a: Point
    point_b: Point
    source: MetricSource | None = None
    """По каким рядам посчитаны точки. `None` — вердикт старше 14.09.2026 и
    источника не помнит; кейс по такому не собирается (Z10)."""
    decided_on: date | None = None
    """День вердикта по часам процесса, как `date.today()` классификации: по нему сверка
    ставит точку Б периода, который ещё идёт (Z65). `None` — по концу периода, как до Z65."""

    @classmethod
    def of(cls, verdict: Verdict, version: str) -> VerdictView:
        """Версией, а не строкой `Ruleset`: кейсу нужно её имя, а не пороги."""
        decided: datetime | None = verdict.decided_at  # None — вердикт ещё не в базе
        return cls(
            group=verdict.group,
            ruleset_version=version,
            point_a=_point_from_json(verdict.point_a),
            point_b=_point_from_json(verdict.point_b),
            source=verdict.source,
            decided_on=decided.astimezone().date() if decided is not None else None,
        )


def build_case(
    project: Project,
    verdict: VerdictView,
    series: MetricSeries,
    *,
    geo_note: str | None = None,
) -> CaseData:
    """Структура кейса по одному проекту. Чистая функция: база уже прочитана.

    Серия здесь нужна только кривым: числа А → Б по-прежнему приходят из
    вердикта, и `_changes` серии не видит. `geo_note` — оговорка о стране рядов
    (`storage.geo.rows_note`): она нужна тексту кейса, поэтому приходит до него.
    """
    changes = _changes(verdict)
    anonymized = not project.publishable
    case = CaseData(
        title=_title(project),
        anonymized=anonymized,
        domain=project.domain,
        geo=project.geo,
        niche=project.niche,
        service=project.service_type,
        period=Period(start=project.period_start, end=project.period_end),
        work_volume=project.work_volume,
        group=verdict.group,
        ruleset_version=verdict.ruleset_version,
        changes=changes,
        highlights=highlights_module.pick(changes),
        series=chart_series(series),
        window_a=tuple(window_from(verdict.point_a.at, verdict.point_a.months_used, forward=True)),
        window_b=tuple(window_from(verdict.point_b.at, verdict.point_b.months_used, forward=False)),
        owner=project.owner or "",
        client=project.client or "",
        # Умолчание колонки ставит база при вставке; у проекта, собранного в памяти
        # (тесты, предпросмотр), режима ещё нет — тогда тот, что поставила бы база.
        target_mode=(project.target_mode or TargetMode.SUBDOMAINS).value,
        brief=dict(project.brief or {}),
        geo_note=geo_note,
    )
    # Текст собирается по готовой структуре и сверяется с её числами: собрать
    # его раньше значило бы считать те же величины второй раз.
    return replace(case, narrative=narrative_module.compose(case))


def _title(project: Project) -> str:
    """Как называем проект — доменом, у всех, в человеческом виде.

    До 07.10.2026 непубличный проект лист не называл никак, кроме ниши («сайт в
    нише X»). С тех пор лист — бриф для копирайтера (команда агентства), и домен
    ему нужен всегда; непубличность стала предупреждением в шапке, а не пропуском
    имени. В базе домен — канон (`xn--…`), таким его ждёт Ahrefs, а лист читает
    человек, поэтому здесь — `to_unicode`.
    """
    return to_unicode(project.domain)


def _changes(verdict: VerdictView) -> tuple[Change, ...]:
    """Изменения А → Б по метрикам, которые есть в **обеих** точках.

    Метрика, появившаяся только к концу периода, в кейс не попадает: сравнивать
    её не с чем, и подставить ноль значило бы объявить рост. Правило то же, что
    у дельт классификации, — потому что это и есть они.
    """
    deltas = between(_with_keywords_total(verdict.point_a), _with_keywords_total(verdict.point_b))
    by_subject = {metric.value: delta for metric, delta in deltas.by_metric.items()}
    by_subject.update(deltas.derived)
    return tuple(
        Change(subject=subject, delta=by_subject[subject])
        for subject in CASE_SUBJECTS
        if subject in by_subject
    )


def keywords_total(values: Mapping[Metric, float] | Mapping[str, float]) -> float | None:
    """«Число ключей» — сумма пяти корзин распределения, или `None`.

    Считается, только если есть **все пять**: сумма четырёх корзин выглядит как
    число ключей, но им не является, и занижение никак не видно в кейсе.
    Корзины не покупали — метрики в кейсе просто нет (урок L30).

    Одна функция на сборку кейса и сверку его свежести (`cases/freshness.py`):
    классификация этой величины не хранит, и сверка обязана считать её так же,
    как считала сборка, — иначе кейс с числом ключей «устаревал» с рождения
    (найдено 24.09.2026).
    """
    if any(bucket not in values for bucket in _KEYWORD_BUCKETS):
        return None
    return sum(values[bucket] for bucket in _KEYWORD_BUCKETS)


def _with_keywords_total(point: Point) -> Point:
    """Добавить к точке «число ключей» (`keywords_total`), если корзины есть все."""
    total = keywords_total(point.values)
    if total is None:
        return point
    return Point(
        at=point.at,
        values=point.values,
        derived={**point.derived, KW_TOTAL: total},
        months_used=point.months_used,
    )


def stale_subjects(verdict: VerdictView, series: MetricSeries) -> tuple[str, ...]:
    """Метрики, купленные после того, как вынесли вердикт.

    Нормальный порядок прогона даёт это сам: ступень кейса докупает DR и
    стоимость трафика только кандидатам, то есть **после** классификации. Числа
    в базе есть, в точках вердикта их нет, и кейс их не покажет. Ответ — не
    вторая формула границ внутри кейса, а бесплатный пересчёт; но сказать об
    этом обязан кто-то: кейс без строки про DR выглядит просто кейсом.
    """
    known = set(verdict.point_a.values) & set(verdict.point_b.values)
    return tuple(
        subject
        for subject in CASE_SUBJECTS
        if subject in _METRIC_SUBJECTS
        and series.get(Metric(subject))
        and Metric(subject) not in known
    )


_SAME_NUMBER = 1e-6
"""Насколько два числа считаются одним. Точка — среднее по тем же месяцам тем
же кодом, поэтому расхождение здесь либо нулевое, либо крупное: допуск нужен
только на то, что число съездило через JSONB и обратно."""


def numbers_mismatch(
    project: Project, verdict: VerdictView, series: MetricSeries, windows: Windows
) -> str | None:
    """Чем числа вердикта разошлись с рядами, которые показывают рядом с ними.

    Кейс уходит клиенту, и число в его таблице обязано быть сверено с данными
    механикой, а не совпадать по договорённости. Сверка **считает точки заново
    тем же кодом** (`classify.points`) по окнам той версии порогов, которой
    вынесен вердикт: вторая формула границ разошлась бы с первой на ближайшей
    правке окон, и кейс начал бы отказываться на ровном месте.

    Что сверяется: метрики, которые в вердикте **есть**. Купленная после
    решения метрика расхождением не считается — у неё свой канал
    (`stale_subjects`, урок L41), и молчать о ней нельзя ровно так же.

    `None` — числа сходятся. Строка — готовое объяснение человеку.

    Границы точек — то же правило, что у вердикта: `points.verdict_points` (Z65, Z67).
    """
    day = verdict.decided_on or date.max  # без дня — по концу периода, как до Z65
    fresh_a, fresh_b = points_module.verdict_points(
        series, project.period_start, project.period_end, windows, today=day
    )
    for name, stored, fresh in (("А", verdict.point_a, fresh_a), ("Б", verdict.point_b, fresh_b)):
        if stored.at != fresh.at:
            return (
                f"точка {name} вердикта стоит на {stored.at:%Y-%m}, "
                f"а период работ и ряды ставят её на {fresh.at:%Y-%m}"
            )
        diverged = _diverged(stored, fresh)
        if diverged:
            return f"точка {name} не сходится с рядом: {'; '.join(diverged)}"
    return None


def _diverged(stored: Point, fresh: Point) -> list[str]:
    """Метрики, чьё число вердикта не воспроизводится по серии, — с обоими числами.

    Оба числа названы, потому что действие человека зависит от их порядка:
    «1 058 129 против 35 394» — это разные источники, а «60 101 против 60 400»
    — докупленный в окно месяц.
    """
    lines = []
    for metric, value in sorted(stored.values.items(), key=lambda item: item[0].value):
        now = fresh.values.get(metric)
        if now is not None and isclose(value, now, rel_tol=_SAME_NUMBER):
            continue
        shown = "в ряду нет" if now is None else f"{now:,.0f}".replace(",", " ")
        lines.append(f"{metric.value} {value:,.0f}".replace(",", " ") + f" против {shown}")
    return lines


def chart_series(series: MetricSeries) -> tuple[CaseSeries, ...]:
    """Месячные ряды под кривые — только те метрики, что покупали.

    Публичная, потому что кривые нужны не только кейсу: веб-карточка рисует те
    же ряды тем же рисунком, и второй способ их собрать разошёлся бы с первым
    на первой же правке (например, на том, как считается «топ-10»).

    Отметка «старт работ» здесь не хранится: она одна на весь кейс и лежит в
    `case.period.start`. Дублировать её в каждом ряду значит завести второе
    место, где она может оказаться другой.
    """
    by_subject: dict[str, dict[date, float]] = {
        metric.value: dict(points) for metric, points in series.items()
    }
    top10 = _top10_by_month(series)
    if top10:
        by_subject[KW_TOP10] = top10
    return tuple(
        CaseSeries(subject=subject, points=tuple(sorted(by_subject[subject].items())))
        for subject in CHART_SUBJECTS
        if by_subject.get(subject)
    )


def _top10_by_month(series: MetricSeries) -> dict[date, float]:
    """Помесячный «топ-10» — сумма двух корзин по месяцам, где есть обе.

    Месяц с одной корзиной пропускается: сумма по половине данных была бы
    провалом на кривой в месяце, когда ничего не падало.
    """
    top3 = series.get(Metric.KW_TOP3, {})
    top4_10 = series.get(Metric.KW_TOP4_10, {})
    return {month: value + top4_10[month] for month, value in top3.items() if month in top4_10}


def _point_from_json(payload: Mapping[str, Any]) -> Point:
    """Точка вердикта из JSONB — строго по форме, которой её записали."""
    try:
        values = payload["values"]
        derived = payload["derived"]
        return Point(
            at=date.fromisoformat(str(payload["at"])),
            values={Metric(key): float(value) for key, value in values.items()},
            derived={str(key): float(value) for key, value in derived.items()},
            months_used=int(payload["months_used"]),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        message = f"точка вердикта не той формы: {exc}"
        raise VerdictFormatError(message) from exc


async def build_cases(
    session: AsyncSession,
    *,
    domain: str | None = None,
    version: str | None = None,
    source: MetricSource,
    only: Collection[int] | None = None,
) -> CaseReport:
    """Собрать кейсы по вердиктам версии порогов — по умолчанию действующей.

    Ничего не пишет и никуда не ходит: запись кейса приезжает вместе с текстом,
    а Ahrefs здесь нечего спрашивать — всё уже куплено ступенью кейса.

    Порядок — по домену, а у кампаний одного сайта — по началу периода: два
    запуска подряд обязаны давать одинаковый список, иначе его не сравнить
    глазами. Упавшая сборка одного проекта — его исход `failed` с причиной, а
    не конец сборки всех (Z54); упавший запрос к базе — конец, как прежде.
    """
    ruleset = await (ruleset_by_version(session, version) if version else active_ruleset(session))
    # Окна нужны сверке чисел: точки пересчитываются по окнам **той версии
    # порогов, которой вынесен вердикт**, а не действующей сейчас.
    windows = thresholds_of(ruleset).windows
    projects = await _projects(session, domain, only)
    verdicts = await _verdicts(session, ruleset.id)
    attempts: list[CaseAttempt] = []
    for project in projects:
        verdict = verdicts.get(project.id)
        try:
            attempt = await _attempt(
                session, project, verdict, ruleset.version, source=source, windows=windows
            )
        except SQLAlchemyError:
            # Сбой базы — не сбой кейса: упавший запрос рвёт транзакцию всем
            # следующим проектам, и «не собран» у каждого назвал бы чужую причину.
            raise
        except Exception as exc:
            # Сбой одного проекта — его исход, а не конец сборки всех (Z54).
            logger.exception(
                "case_build_failed", extra={"project_id": project.id, "domain": project.domain}
            )
            attempt = CaseAttempt(
                project.domain,
                CaseOutcome.FAILED,
                project_id=project.id,
                detail=failure_reason(exc),
            )
        attempts.append(attempt)
    return CaseReport(ruleset_version=ruleset.version, attempts=tuple(attempts))


async def _attempt(
    session: AsyncSession,
    project: Project,
    verdict: Verdict | None,
    version: str,
    *,
    source: MetricSource,
    windows: Windows,
) -> CaseAttempt:
    """Один проект: исход и, если кейс положен, сам кейс.

    Сюда сходятся все пути сборки — показать список, собрать PDF, собрать
    пачку, — поэтому обе проверки происхождения чисел стоят здесь, а не в
    вызывающих: правило, стоящее в обёртке, действует только на тех, кто зовёт
    обёртку (урок L127).
    """
    if verdict is None:
        return CaseAttempt(project.domain, CaseOutcome.NO_VERDICT, project_id=project.id)
    if verdict.group is Group.INSUFFICIENT_DATA:
        return CaseAttempt(project.domain, CaseOutcome.INSUFFICIENT_DATA, project_id=project.id)
    if verdict.group not in CASE_GROUPS:
        return CaseAttempt(project.domain, CaseOutcome.NOT_ELIGIBLE, project_id=project.id)

    # Источник спрашивается до чтения серии: он отвечает на вопрос «те ли это
    # вообще данные», а числа — только на «те ли они сейчас».
    mismatch = verdicts_module.source_mismatch(verdict.source, source)
    if mismatch is not None:
        return _mismatch(project, mismatch, rows=verdict.source)

    series = await load_series(session, project.id, source)
    view = VerdictView.of(verdict, version)
    diverged = numbers_mismatch(project, view, series, windows)
    if diverged is not None:
        return _mismatch(project, diverged, rows=verdict.source)

    note = rows_note(project.geo, await bought_countries(session, project.id, source))
    case = replace(
        build_case(project, view, series, geo_note=note),
        screenshots=await load_screens(session, project.id),
    )
    return CaseAttempt(
        domain=project.domain,
        outcome=CaseOutcome.BUILT,
        case=case,
        project_id=project.id,
        verdict_id=verdict.id,
        stale_subjects=stale_subjects(view, series),
    )


def _mismatch(project: Project, reason: str, *, rows: MetricSource | None) -> CaseAttempt:
    """Кейса нет, потому что его числа пришли бы из двух разных миров.

    Причина обязательна: «кейс не собран» без неё отправляет человека искать
    поломку там, где сработало правило (класс уроков L32, L34). Совет —
    переклассифицировать **по тем рядам, по которым вынесен вердикт**: это
    бесплатно (`classify` считает по купленному и в Ahrefs не ходит) и не
    переписывает ничего ни в каком режиме. Прежнее «по этому источнику»
    читалось как «по текущему режиму», а на проде в `fixture` такой пересчёт
    заменил бы живые вердикты фикстурными. Вердикт без записанного источника
    своих рядов не помнит — ему остаётся пересчёт по тем, из которых собирают.
    """
    if rows is None:
        advice = (
            "переклассифицируйте его по рядам, из которых собираете кейсы (`classify --source …`)"
        )
    else:
        advice = (
            f"переклассифицируйте по рядам «{rows.value}», по которым вынесен вердикт "
            f"(`classify --source {rows.value}`), а не по текущему режиму"
        )
    return CaseAttempt(
        domain=project.domain,
        outcome=CaseOutcome.VERDICT_MISMATCH,
        project_id=project.id,
        detail=f"{reason} — {advice}",
    )


async def _projects(
    session: AsyncSession, domain: str | None, only: Collection[int] | None = None
) -> list[Project]:
    """Проекты в порядке, который не зависит от того, как лежат строки.

    Одного домена мало: у двух кампаний одного сайта он один, и их взаимный
    порядок решала куча Postgres — строка проекта переезжает при каждом
    обновлении статуса. Чья кампания получала имя с «(2)», менялось от сборки к
    сборке (Z39). Раньше идёт кампания, начатая раньше; номер строки — на
    случай одинаковых периодов в разных режимах подсчёта.
    """
    stmt = select(Project).order_by(Project.domain, Project.period_start, Project.id)
    if domain is not None:
        stmt = stmt.where(Project.domain == domain)
    # `only` — проекты цикла по файлу: пачка прогона — их кейсы, а не всей базы.
    if only is not None:
        stmt = stmt.where(Project.id.in_(list(only)))
    return list((await session.execute(stmt)).scalars().all())


async def _verdicts(session: AsyncSession, ruleset_id: int) -> dict[int, Verdict]:
    stmt = select(Verdict).where(Verdict.ruleset_id == ruleset_id)
    return {verdict.project_id: verdict for verdict in (await session.execute(stmt)).scalars()}
