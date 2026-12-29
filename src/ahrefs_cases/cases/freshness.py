"""Объясняет ли собранный файл сегодняшнюю группу — или уже нет.

Кейс печатает числа того расчёта, которым собран, и хранит их в `highlights`.
Экран показывает действующий вердикт. Между ними помещается пересчёт, и после
него файл начинает говорить о проекте не то же самое, что карточка: у
`client-01.example` 16.09.2026 на экране стояло «плохой, −99,9 %», а кнопка
отдавала прежний лист «+69 %» (Z30).

**Сверять по `verdict_id` бесполезно, и это главное в модуле.** Вердикт пишется
upsert'ом по паре «проект + версия порогов»: пересчёт той же версией
**перезаписывает строку**, оставляя тот же `id`. Формальная связь цела, числа
внутри другие. Поэтому сверяются сами числа — те, что напечатаны в файле,
против тех, что стоят в вердикте сейчас.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ahrefs_cases.cases.builder import CASE_GROUPS, keywords_total
from ahrefs_cases.cases.format import growth, number
from ahrefs_cases.cases.model import KW_TOTAL, Change
from ahrefs_cases.classify.deltas import delta_of
from ahrefs_cases.storage.models.case import Case
from ahrefs_cases.storage.models.verdict import Verdict


def missing_publication_warning(*, anonymized: bool, publishable: bool) -> bool:
    """Публичную сборку нельзя выдавать после отзыва разрешения.

    При обратном переходе предупреждение в прежнем файле выдаче не мешает.
    Каждая версия сохраняет собственную пометку на момент сборки.
    """
    return not anonymized and not publishable


def case_mismatch(case: Case, now: Verdict | None) -> str | None:
    """Почему файл больше не объясняет сегодняшнюю группу. `None` — объясняет.

    `gone` — вердикта проекта больше нет, `group` — кейс этой группе не
    положен, `verdict` — файл собран другим расчётом, `numbers` — расчёт тот
    же, а числа в файле другие (вердикт пересчитан поверх).
    """
    if now is None:
        return "gone"
    if now.group not in CASE_GROUPS:
        return "group"
    if case.verdict_id != now.id:
        return "verdict"
    return _numbers_mismatch(case, now)


def _numbers_mismatch(case: Case, now: Verdict) -> str | None:
    """Сверить напечатанные значения и рост с текущими точками вердикта."""
    printed = _printed(case.highlights)
    if not printed:
        return None
    before, after = _points(now)
    for subject, (was, became) in printed.items():
        if subject not in before or subject not in after:
            return "numbers"
        current = _shown(subject, before[subject], after[subject])
        if _shown(subject, was, became) != current:
            return "numbers"
    return None


def _printed(highlights: Mapping[str, Any]) -> dict[str, tuple[float, float]]:
    picked = highlights.get("picked", [])
    rows = picked if isinstance(picked, list) else []
    return {
        str(row["subject"]): (float(row["before"]), float(row["after"]))
        for row in rows
        if isinstance(row, dict) and {"subject", "before", "after"} <= row.keys()
    }


def _points(verdict: Verdict) -> tuple[dict[str, float], dict[str, float]]:
    """Числа вердикта по метрикам: измеренные и посчитанные лежат врозь."""

    def flat(point: Mapping[str, Any]) -> dict[str, float]:
        out: dict[str, float] = {}
        for key in ("values", "derived"):
            part = point.get(key, {})
            if isinstance(part, dict):
                out.update({str(name): float(value) for name, value in part.items()})
        # «Число ключей» — величина кейса, не классификации: вердикт её не хранит.
        # Считается из его же корзин той же функцией, что у сборки кейса; без
        # этого каждый кейс с числом ключей сверялся с пустотой и «устаревал»
        # с рождения — интерфейс прятал его кнопку скачивания.
        total = keywords_total(out)
        if total is not None:
            out.setdefault(KW_TOTAL, total)
        return out

    return flat(verdict.point_a), flat(verdict.point_b)


def _shown(subject: str, before: float, after: float) -> tuple[str, str, str]:
    """Сверяем обе подписи и рост по тем же правилам, что карточка и PDF.

    Одинаково округлённые точки могут скрывать смену знака процента.
    Допуск в единицу скрывал даже переход от нулевой базы к единице.
    """
    change = Change(subject=subject, delta=delta_of(before, after))
    return number(before), number(after), growth(change)
