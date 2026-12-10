"""Что возвращает классификация: решение, объяснение по условиям и чем считали.

Типы живут отдельно от правил (`classify/rules.py`): правила меняются с каждым
новым условием — третья подтверждающая метрика (Z71) вывела их за предел длины
файла, — а форма записи вердикта меняется редко, и её читают карточка, пересчёт
и запись вердикта. `rules` импортирует эти типы, поэтому прежние импорты
`from ahrefs_cases.classify.rules import Decision` работают как работали.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ahrefs_cases.classify.coverage import CoverageGap
from ahrefs_cases.classify.points import Point
from ahrefs_cases.collect.measurement import MeasuredEnd
from ahrefs_cases.storage._enums import Group


@dataclass(frozen=True, slots=True)
class Reason:
    """Одно проверенное условие в человеческом виде."""

    subject: str
    fact: float | None
    threshold: float | None
    passed: bool
    note: str = ""
    decisive: bool = True
    """Участвует ли условие в решении.

    Записи о конкретных подтверждающих метриках — **не** решающие: сколько их
    нужно, говорит `supporting_required`, и при нулевом требовании
    несработавшая подтверждающая метрика группу не отменяет. Она всё равно
    попадает в объяснение: человеку важно видеть, что ссылочное не выросло,
    даже если группу это не изменило.

    Различение поймано тестом: без него `weak_growth` уходил в `poor`, потому
    что «топ-10 вырос на 12 % при ориентире 15 %» считалось провалом условия,
    которого никто не требовал.
    """

    def as_json(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "fact": self.fact,
            "threshold": self.threshold,
            "passed": self.passed,
            "note": self.note,
            "decisive": self.decisive,
        }


@dataclass(frozen=True, slots=True)
class Decision:
    """Группа, объяснение и score для сортировки."""

    group: Group
    score: float
    reasons: list[Reason] = field(default_factory=list)
    sort_key: float = 0.0
    """Абсолютный прирост трафика: внутри группы сортируем по нему.

    Так закрыто расхождение пунктов ТЗ — вопрос 28 задаёт порог в
    процентах, вопрос 30 требует приоритета большему абсолютному числу.
    Порог комбинированный, порядок — по абсолюту.
    """

    def reasons_json(self) -> list[dict[str, Any]]:
        return [reason.as_json() for reason in self.reasons]


@dataclass(frozen=True, slots=True)
class EndFacts:
    """Где кончилось измерение и что его поставило — для справок вердикта (Z65, Z75).

    Одной даты справке мало: «после конца работ прошёл 1 мес. из 3» и «следующая
    кампания сайта началась …» — разные причины одного и того же конца, и человеку
    делать с ними разное. Все поля — без умолчаний (L107).
    """

    measured: MeasuredEnd
    period_end: date
    after_end_months: int
    next_start: date | None


@dataclass(frozen=True, slots=True)
class Evidence:
    """Чем считали вердикт: начало истории, границы периода и чего не хватило.

    Собрано в один объект не ради красоты: у `decide` стало девять аргументов, и
    гейт сложности прав — это не список параметров, а описание одного предмета.
    Все поля отвечают на один вопрос — «насколько полны данные, по которым
    посчитан вердикт», и меняются вместе.

    Пустое `Evidence()` — законный случай: правила проверяются и на голых
    дельтах, без сведений о покрытии.
    """

    point_a: Point | None = None
    history_starts_at: date | None = None
    period_start: date | None = None
    gap: CoverageGap | None = None
    """Месяцы, которых версия порогов просит, а никто не покупал (`classify/coverage.py`)."""
    end: EndFacts | None = None
    """Конец измерения — по какой день посчитано и почему не по концу работ (Z65, Z75)."""
    waiting: str = ""
    """Мерить ещё нечего — почему, словами журнала прогона (`measurement.not_started_reason`)."""
