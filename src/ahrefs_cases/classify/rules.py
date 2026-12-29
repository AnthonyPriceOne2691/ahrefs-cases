"""Пороги + дельты → группа, объяснение и score.

Каждое условие возвращает запись `Reason`: метрика, факт, порог, сработало или
нет. Объяснение строится **тем же проходом**, что и решение, а не вторым
обходом тех же правил: два места разошлись бы при первой правке порога, и
экран Ф6 показывал бы не то, по чему вынесен вердикт.

`insufficient_data` считается раньше групп: «нет данных» и «плохой результат»
ведут к разным действиям — докупить историю против не делать кейс.
"""

from __future__ import annotations

import math
from datetime import date
from types import MappingProxyType
from typing import NamedTuple

from ahrefs_cases.classify.coverage import CoverageGap
from ahrefs_cases.classify.decision import Decision, Evidence, Reason
from ahrefs_cases.classify.deltas import Delta, Deltas
from ahrefs_cases.classify.end_notes import end_notes
from ahrefs_cases.classify.points import Point
from ahrefs_cases.classify.thresholds import GroupRule, Thresholds, TrafficRule, Windows
from ahrefs_cases.storage._enums import Group, Metric

_TRAFFIC = Metric.ORG_TRAFFIC

PCT_SUFFIX, FROM_ZERO_SUFFIX = "_pct", "_from_zero"
REFDOMAINS_CHECK = "refdomains_pct"
TOP10_CHECK = "kw_top10_pct"
TOP3_CHECK = "kw_top3_pct"
DR_CHECK = "dr_abs"

SUPPORTING_METRICS = MappingProxyType(
    {
        REFDOMAINS_CHECK: Metric.REFDOMAINS,
        TOP10_CHECK: Metric.KW_TOP3,
        TOP3_CHECK: Metric.KW_TOP3,
        DR_CHECK: Metric.DR,
    }
)
"""Условие подтверждающей метрики → метрика, историю которой для него покупают.

Нужно тем, кто объясняет ПУСТОЕ условие: прочерк в факте означает либо
«историю не покупали» (шаг 2 платится только кандидатам), либо «купили, а
Ahrefs не отдал». Различает их журнал расхода (`collect.purchases`), но
связать условие с метрикой он может только отсюда: в записанном вердикте от
метрики остаётся имя правила.

`kw_top10` собирается из двух корзин одним запросом `keywords-history`, поэтому
достаточно спросить про `KW_TOP3`: куплены они всегда вместе.
"""


def _meets_threshold(fact: float | None, threshold: float | None) -> bool:
    """Учитываем погрешность вычисления средних и дельт только при сравнении.

    На границе 100 → 158 получается 57,99999999999999 %. Исходное значение
    остаётся в объяснении и score. У нулевого порога абсолютного допуска нет.
    """
    if fact is None or threshold is None:
        return False
    return fact >= threshold or math.isclose(fact, threshold, rel_tol=1e-9)


def decide(
    deltas: Deltas,
    point_b: Point,
    *,
    months_after_start: int,
    max_gap_months: int,
    thresholds: Thresholds,
    evidence: Evidence | None = None,
) -> Decision:
    """Вердикт по проекту. Чистая функция: ни базы, ни сети, ни времени.

    `evidence` — чем считали: точка А, начало истории, границы периода и
    непокупленные месяцы (`classify/coverage.py`). Последние делают вердикт
    невозможным, а не неточным:
    точка считается по тем месяцам окна, которые есть, и вердикт по половине
    окна выглядит настоящим. Приходит строкой, потому что правило не про
    арифметику дельт, а про то, что человеку **делать** — докупить.
    """
    facts = evidence or Evidence()
    blockers = _eligibility(deltas, point_b, months_after_start, max_gap_months, thresholds)
    short_windows = _short_windows(facts.point_a, point_b, thresholds.windows, facts.gap)
    unbought = facts.gap.describe() if facts.gap is not None else ""
    if unbought:
        blockers.append(
            Reason(
                subject="unbought_months",
                fact=None,
                threshold=None,
                passed=False,
                note=f"не куплены месяцы, которые просит версия порогов — {unbought}",
            )
        )
    truncated = [
        *_truncated_history(
            facts.history_starts_at,
            facts.period_start,
            facts.point_a.at if facts.point_a is not None else None,
        ),
        *end_notes(facts.end, facts.waiting),
        *short_windows,
    ]
    if blockers:
        return Decision(group=Group.INSUFFICIENT_DATA, score=0.0, reasons=[*blockers, *truncated])

    traffic = deltas.metric(_TRAFFIC)
    if traffic is None:  # pragma: no cover — отсечено eligibility выше
        message = "нет дельты трафика после проверки пригодности"
        raise AssertionError(message)

    good_reasons = _check_group(deltas, thresholds.good, months_after_start, name="good")
    if _satisfied(good_reasons):
        return _decided(Group.GOOD, [*good_reasons, *truncated], deltas, thresholds)

    medium_reasons = _check_group(deltas, thresholds.medium, months_after_start, name="medium")
    if _satisfied(medium_reasons):
        return _decided(
            Group.MEDIUM, [*good_reasons, *medium_reasons, *truncated], deltas, thresholds
        )

    return _decided(Group.POOR, [*good_reasons, *medium_reasons, *truncated], deltas, thresholds)


def _short_windows(
    point_a: Point | None, point_b: Point, windows: Windows, gap: CoverageGap | None
) -> list[Reason]:
    """Сообщить, по скольким месяцам окна усреднён органический трафик.

    Отсутствующий месяц окна не обнуляет точку, а просто не участвует в среднем
    (`points._average`). Для дыры в данных Ahrefs это правильно, но человеку
    нужно знать: «рост 151 %» по одному месяцу из двух и по двум из двух — не
    одно и то же утверждение.

    Молчания здесь не было заметно, пока о том же случае говорило правило
    покрытия — оно просто **запрещало** вердикт. Когда 13.09.2026 запрет сняли
    (месяц внутри периода — свойство данных Ahrefs, а не пробел в покупке),
    оказалось, что сказать об усечённом окне больше некому:
    `_truncated_history` молчит при отставании в один месяц, а окно точки как
    раз два. Запись справочная — группу она не меняет.

    Точку, в окне которой есть непокупленные месяцы, справка обходит: «нет в
    данных Ahrefs» было бы о них неправдой, а сказано о них уже блокером
    `unbought_months` — докупить (Z75: вердикт после сбора, но до докупки хвоста).
    """
    reasons: list[Reason] = []
    for point, asked, name, unbought in (
        (point_a, windows.point_a_months, "point_a_months_used", gap.point_a if gap else ()),
        (point_b, windows.point_b_months, "point_b_months_used", gap.point_b if gap else ()),
    ):
        if unbought:
            continue
        if point is None or point.get(_TRAFFIC) is None or not 0 < point.months_used < asked:
            continue
        reasons.append(
            Reason(
                subject=name,
                fact=float(point.months_used),
                threshold=float(asked),
                passed=True,
                note=f"точка посчитана по {point.months_used} мес. из {asked}: "
                "за остальные месяцы окна нет данных Ahrefs о трафике",
                decisive=False,
            )
        )
    return reasons


def _truncated_history(
    history_starts_at: date | None,
    period_start: date | None,
    anchored_at: date | None = None,
) -> list[Reason]:
    """История начинается позже старта работ — точка А не про старт.

    Так бывает, когда период работ длиннее доступной глубины
    (`AHREFS_MAX_HISTORY_MONTHS` минус запас) или когда Ahrefs просто не знает
    домен так давно. Молчать об этом нельзя: точка А тогда взята не от начала
    работ, и «рост А → Б» отвечает на другой вопрос, чем думает читатель кейса.

    Запись справочная — группу она не меняет. Решать, годится ли такой кейс,
    будет человек, а его дело — узнать (Z5 в docs/FINDINGS.md).

    Отставание в месяц обычно молчит: о нём говорит `_short_windows` («точка А
    по одному месяцу из двух»). Но если точку А перенесли на первый месяц истории
    (`points.point_a_anchor`, Z67), окно у неё полное, и сказать больше некому —
    тогда запись есть при любом отставании (урок L129).
    """
    if history_starts_at is None or period_start is None:
        return []
    months_late = (history_starts_at.year - period_start.year) * 12 + (
        history_starts_at.month - period_start.month
    )
    moved = anchored_at is not None and anchored_at != period_start
    if months_late <= 1 and not moved:
        return []
    return [
        Reason(
            subject="history_truncated",
            fact=float(months_late),
            threshold=1.0,
            passed=False,
            note=(
                "история начинается позже старта работ: точка А посчитана не от начала "
                "периода, и «рост А → Б» описывает не весь срок работ"
            ),
            decisive=False,
        )
    ]


def _satisfied(reasons: list[Reason]) -> bool:
    """Группа выполнена, если выполнены все **решающие** условия."""
    return all(reason.passed for reason in reasons if reason.decisive)


def _eligibility(
    deltas: Deltas,
    point_b: Point,
    months_after_start: int,
    max_gap_months: int,
    thresholds: Thresholds,
) -> list[Reason]:
    """Причины, по которым классифицировать нельзя вовсе."""
    rules = thresholds.eligibility
    blockers: list[Reason] = []

    if months_after_start < rules.min_months_after_start:
        blockers.append(
            Reason(
                subject="months_after_start",
                fact=float(months_after_start),
                threshold=float(rules.min_months_after_start),
                passed=False,
                note="слишком короткая история после старта работ",
            )
        )
    if max_gap_months > rules.max_series_gap_months:
        blockers.append(
            Reason(
                subject="series_gap_months",
                fact=float(max_gap_months),
                threshold=float(rules.max_series_gap_months),
                passed=False,
                note="дыра в данных длиннее допустимой — серия недостоверна",
            )
        )
    if deltas.metric(_TRAFFIC) is None:
        blockers.append(
            Reason(
                subject="org_traffic",
                fact=None,
                threshold=None,
                passed=False,
                note="нет трафика в одной из точек: сравнивать не с чем",
            )
        )
    traffic_b = point_b.get(_TRAFFIC)
    if rules.min_traffic_point_b > 0 and not _meets_threshold(traffic_b, rules.min_traffic_point_b):
        blockers.append(
            Reason(
                subject="traffic_point_b",
                fact=traffic_b,
                threshold=rules.min_traffic_point_b,
                passed=False,
                note="трафик в точке Б ниже минимального для кейса",
            )
        )
    return blockers


def _check_group(
    deltas: Deltas, rule: GroupRule, months_after_start: int, *, name: str
) -> list[Reason]:
    """Условия одной группы: главная метрика, подтверждающие, длительность."""
    reasons = _traffic(deltas.metric(_TRAFFIC), rule.org_traffic, name=name)
    reasons.extend(_supporting(deltas, rule, name=name))
    reasons.append(
        Reason(
            subject=f"{name}.months_after_start",
            fact=float(months_after_start),
            threshold=float(rule.min_months_after_start),
            passed=months_after_start >= rule.min_months_after_start,
            note="месяцев данных после старта работ",
        )
    )
    return reasons


def _traffic(traffic: Delta | None, rule: TrafficRule, *, name: str) -> list[Reason]:
    """Условие главной метрики: рост в процентах и прирост — или рост с нуля (Z69).

    От нуля процента нет (`deltas.delta_of`). Порог роста с нуля задан — решает
    прирост, а процент и прирост к нулю не применимы и в объяснение не идут: там
    они читались бы проваленными. Порога нет — проект в группу не проходит, как
    до порога, и запись процента говорит почему, а не стоит прочерком.
    """
    pct = traffic.pct if traffic else None
    absolute = traffic.absolute if traffic else 0.0
    from_zero = traffic is not None and pct is None
    if from_zero and rule.from_zero_abs_min is not None:
        return [
            Reason(
                subject=f"{name}.org_traffic_from_zero",
                fact=absolute,
                threshold=rule.from_zero_abs_min,
                passed=_meets_threshold(absolute, rule.from_zero_abs_min),
                note="рост с нуля: в точке А трафика не было — прирост визитов в месяц",
            )
        ]
    note = "рост органического трафика в процентах"
    if from_zero:
        note = "в точке А трафика не было: процента нет, а порога роста с нуля в версии нет"
    reasons = [
        Reason(
            subject=f"{name}.org_traffic_pct",
            fact=pct,
            threshold=rule.growth_pct_min,
            passed=_meets_threshold(pct, rule.growth_pct_min),
            note=note,
        )
    ]
    if rule.growth_abs_min is not None:
        reasons.append(
            Reason(
                subject=f"{name}.org_traffic_abs",
                fact=absolute,
                threshold=rule.growth_abs_min,
                passed=_meets_threshold(absolute, rule.growth_abs_min),
                note="абсолютный прирост визитов в месяц",
            )
        )
    return reasons


def _supporting(deltas: Deltas, rule: GroupRule, *, name: str) -> list[Reason]:
    """Подтверждающие метрики: ссылочное, позиции и — если версия задаёт порог — DR.

    В «хорошие» — только при главной метрике **И** нужном числе подтверждающих
    (прямое требование ТЗ; «две из трёх» — решение Z71). Сколько
    именно нужно, говорит `supporting_required` той же группы: у «средних» оно
    равно нулю, и это разобрано в спеке — иначе проект с сильным ростом трафика
    и без ссылочного не попадал бы ни в одну группу.

    Считаются метрики, а не записи: у метрики ключей их до двух — топ-10 и
    топ-3, — и засчитана она, если сработала любая. Записи топ-3 и DR есть только
    у версии с их порогом: прочерк условия, которого версия не задаёт, читался бы
    проваленным (L18), а объяснения прежних вердиктов менялись бы без смены версии.
    """
    supporting = rule.supporting
    keys = _FromZero(supporting.kw_from_zero_abs_min, "ключей")
    keywords = [
        _pct_check(
            f"{name}.{TOP10_CHECK}",
            deltas.top10(),
            supporting.kw_top10_growth_pct_min,
            "рост числа ключей в топ-10",
            keys,
        )
    ]
    if supporting.kw_top3_growth_pct_min is not None:
        keywords.append(
            _pct_check(
                f"{name}.{TOP3_CHECK}",
                deltas.metric(Metric.KW_TOP3),
                supporting.kw_top3_growth_pct_min,
                "рост числа ключей в топ-3",
                keys,
            )
        )
    metrics = [
        [
            _pct_check(
                f"{name}.{REFDOMAINS_CHECK}",
                deltas.metric(Metric.REFDOMAINS),
                supporting.refdomains_growth_pct_min,
                "рост ссылающихся доменов",
                _FromZero(supporting.refdomains_from_zero_abs_min, "доменов"),
            )
        ],
        keywords,
    ]
    if supporting.dr_growth_abs_min is not None:
        metrics.append([_dr_check(f"{name}.{DR_CHECK}", deltas, supporting.dr_growth_abs_min)])

    satisfied = sum(1 for records in metrics if any(record.passed for record in records))
    checks = [record for records in metrics for record in records]
    checks.append(
        Reason(
            subject=f"{name}.supporting_required",
            fact=float(satisfied),
            threshold=float(rule.supporting_required),
            passed=satisfied >= rule.supporting_required,
            note="сколько подтверждающих метрик сработало",
        )
    )
    return checks


class _FromZero(NamedTuple):
    """Порог роста с нуля подтверждающей метрики (Z72) и в чём считается её прирост."""

    threshold: float | None
    unit: str


def _pct_check(
    subject: str, delta: Delta | None, threshold: float, note: str, from_zero: _FromZero
) -> Reason:
    """Подтверждающая метрика в процентах, а с нуля — приростом в штуках (Z72).

    От нуля процента нет (`deltas.delta_of`). Порог роста с нуля задан — решает
    прирост; нет — метрика не засчитана, как до порога (M163), но запись называет
    прирост, а не стоит пустой: точки куплены, и пустой факт карточка прочла бы
    «нет данных». Дельты нет вовсе — факт пуст, и причину называет журнал расхода (Z25).
    """
    if delta is not None and delta.pct is None:
        why = (
            "процента от нуля нет, а порога роста с нуля в версии нет"
            if from_zero.threshold is None
            else "в точке А их не было"
        )
        return Reason(
            subject=f"{subject.removesuffix(PCT_SUFFIX)}{FROM_ZERO_SUFFIX}",
            fact=delta.absolute,
            threshold=from_zero.threshold,
            passed=_meets_threshold(delta.absolute, from_zero.threshold),
            note=f"{note} с нуля: {why} — прирост, {from_zero.unit}",
            decisive=False,
        )
    return Reason(
        subject=subject,
        fact=delta.pct if delta else None,
        threshold=threshold,
        passed=_meets_threshold(delta.pct if delta else None, threshold),
        note=note,
        decisive=False,
    )


def _dr_check(subject: str, deltas: Deltas, threshold: float) -> Reason:
    """DR — прирост в пунктах: от DR 0 он есть и засчитывается, как любой другой (M172)."""
    dr = deltas.metric(Metric.DR)
    return Reason(
        subject=subject,
        fact=dr.absolute if dr else None,
        threshold=threshold,
        passed=_meets_threshold(dr.absolute if dr else None, threshold),
        note="рост DR (Domain Rating), пунктов",
        decisive=False,
    )


def _decided(
    group: Group, reasons: list[Reason], deltas: Deltas, thresholds: Thresholds
) -> Decision:
    traffic = deltas.metric(_TRAFFIC)
    return Decision(
        group=group,
        score=_score(deltas, thresholds),
        reasons=reasons,
        sort_key=traffic.absolute if traffic else 0.0,
    )


def _score(deltas: Deltas, thresholds: Thresholds) -> float:
    """Взвешенная оценка «какой из них лучше» внутри группы.

    Группа отвечает на «годится ли в кейс», score — на «покажи топ-N». В
    правилах он не участвует: иначе сумма весов начала бы подменять пороги,
    которые утверждает заказчик.
    """
    weights = thresholds.score.weights
    traffic = deltas.metric(_TRAFFIC)
    refdomains = deltas.metric(Metric.REFDOMAINS)
    top3 = deltas.metric(Metric.KW_TOP3)
    return (
        weights.org_traffic_growth_pct * ((traffic.pct or 0.0) if traffic else 0.0)
        + weights.org_traffic_growth_abs * (traffic.absolute if traffic else 0.0)
        + weights.kw_top3_growth_abs * (top3.absolute if top3 else 0.0)
        + weights.refdomains_growth_pct * ((refdomains.pct or 0.0) if refdomains else 0.0)
    )
