"""Справки о конце измерения: по какой день посчитан вердикт и почему не по концу работ.

Конец измерения (`collect.measurement.measure`) бывает раньше конца работ —
период ещё идёт (Z65), — и позже: точка Б через N месяцев после конца работ
(Z75). Позже — не всегда на столько, сколько просит версия порогов: месяцы после
конца работ ещё не прошли, или их срезала следующая кампания того же сайта.
Читатель вердикта обязан знать, по какой день посчитана точка Б, и справка
говорит это словами. Группу она не меняет (`decisive=False`, урок L18): вердикт
по прошедшей части законен.

Вынесено из `rules.py`, когда справок о конце стало несколько, а правила
упёрлись в предел длины файла.
"""

from __future__ import annotations

from datetime import date

from ahrefs_cases.classify.decision import EndFacts, Reason
from ahrefs_cases.collect.measurement import EndLimit


def end_notes(end: EndFacts | None, waiting: str = "") -> list[Reason]:
    """Справка о конце измерения — одна или ни одной.

    - мерить ещё нечего — причина теми же словами, что в журнале прогона (стенд 02.12):
      «посчитано по» назвало бы день раньше старта;
    - период работ ещё идёт — посчитано по последнему полному месяцу (Z65);
    - точка Б через N мес. после конца работ — окно эффекта прошло целиком (M203);
    - окно эффекта прошло не целиком — сколько месяцев из N (M205);
    - внутри окна началась следующая кампания сайта — посчитано по месяц перед ней (M211).

    Факт и порог — прошедшие и запрошенные месяцы после конца работ: на карточке
    они стоят в колонках «Факт» и «Порог». Версия без сдвига о нём молчит (M204).
    """
    if waiting:
        return [_note("period_ongoing", waiting)]
    if end is None:
        return []
    at = end.measured.at
    until = f"посчитано по {at:%d.%m.%Y}"
    if at < end.period_end:
        return [_note("period_ongoing", f"период работ ещё идёт: {until}")]
    if end.after_end_months == 0:
        return []
    return [_after_end(end, until)]


def _after_end(end: EndFacts, until: str) -> Reason:
    """Точка Б после конца работ: окно эффекта прошло целиком, не целиком или его срезала кампания."""
    asked = end.after_end_months
    went = _months_between(end.period_end, end.measured.at)
    if end.measured.limit is EndLimit.TARGET:
        text = f"точка Б — через {asked} мес. после конца работ: {until}"
        return _note("point_b_after_end", text, went, asked, passed=True)
    if end.next_start is not None and end.measured.limit is EndLimit.NEXT_CAMPAIGN:
        text = f"следующая кампания сайта началась {end.next_start:%d.%m.%Y}: {until}"
        return _note("next_campaign", text, went, asked)
    verb = "прошёл" if went == 1 else "прошло"
    text = f"после конца работ {verb} {went} мес. из {asked}: {until}"
    return _note("point_b_after_end", text, went, asked)


def _note(
    subject: str,
    note: str,
    fact: int | None = None,
    threshold: int | None = None,
    *,
    passed: bool = False,
) -> Reason:
    return Reason(
        subject=subject,
        fact=None if fact is None else float(fact),
        threshold=None if threshold is None else float(threshold),
        passed=passed,
        note=note,
        decisive=False,
    )


def _months_between(earlier: date, later: date) -> int:
    """Сколько месяцев от месяца `earlier` до месяца `later`."""
    return (later.year - earlier.year) * 12 + (later.month - earlier.month)
