"""Как число выглядит в кейсе. Один формат на текст, таблицу и график.

Живёт в `cases`, а не в рендере, потому что текст кейса ниже рендера по слоям и
импортировать его не может. Два форматтера разошлись бы в первый же день: в
таблице «47 326», в предложении «47326» — и читатель решил бы, что это разные
числа.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING

from ahrefs_cases.storage._enums import Metric

if TYPE_CHECKING:
    from ahrefs_cases.cases.model import Change

THOUSANDS = " "
"""Неразрывный пробел: «47 326» не должно разрываться переносом строки."""

PERCENT = "\u00a0%"
"""Знак процента — через неразрывный пробел, по той же причине: перенос оставлял
«+640» в конце строки листа, а «%» уносил на следующую (Z56)."""

RATING_POINT_WORDS = ("пункт", "пункта", "пунктов")
"""Слово при пунктах DR: «1 пункт», «3 пункта», «7 пунктов»; у дроби — «8,5 пункта»."""


def number(value: float) -> str:
    """Число как в отчёте.

    Дробная часть показывается только у маленьких величин: «58,4» у Domain
    Rating осмысленно, «113 312,0» визитов — шум. Половина — от нуля, как на
    экране (`_rounded`, Z63).
    """
    if _with_tenth(value):
        return f"{_rounded(value, 1):.1f}".replace(".", ",")
    return f"{int(_rounded(value, 0)):,}".replace(",", THOUSANDS)


def _with_tenth(value: float) -> bool:
    """Печатает ли `number` у числа десятую: только у малых дробных."""
    return abs(value) < 10 and value != int(value)


def _printed(value: float) -> Decimal:
    """Число ровно таким, каким его печатает `number`, — для арифметики над напечатанным."""
    return _rounded(value, 1 if _with_tenth(value) else 0)


def percent(value: float | None) -> str:
    """Рост процентом — или «с нуля», если базы не было.

    `None` приходит из `classify/deltas`, когда точка А была нулевой: «+∞ %» и
    «+1200 %» от единицы одинаково бессмысленны, а «было 0, стало 12» — нет.
    Половина — от нуля, как у `number`.
    """
    if value is None:
        return "с нуля"
    rounded = _printed_percent(value)
    if rounded == 0:
        return f"0{PERCENT}"
    shown = f"{rounded:+,f}".replace(",", THOUSANDS).replace(".", ",")
    return f"{shown}{PERCENT}"


def _printed_percent(value: float) -> Decimal:
    """Округление процента для печати и отбора показателей роста в брифе."""
    return _rounded(value, 0 if abs(value) >= 10 else 1)


def shows_growth(change: Change) -> bool:
    """В перечень роста попадает только прирост, видимый после округления."""
    if not change.grew:
        return False
    if in_rating_points(change.subject):
        return _printed(change.after) > _printed(change.before)
    return change.pct is None or _printed_percent(change.pct) > 0


def in_rating_points(subject: str) -> bool:
    """DR растёт пунктами, остальные метрики — процентом (Z74).

    DR — логарифмическая шкала 0–100: «+5» у DR 10 и у DR 60 в процентах — разные
    вещи, а от DR 0 процента нет вовсе. Правило классификации считает DR пунктами
    (`Supporting.dr_growth_abs_min`), и кейс показывает то же, что посчитано.
    """
    return subject == Metric.DR.value


def growth(change: Change) -> str:
    """Рост метрики так, как его печатает кейс: DR — пунктами, остальные — процентом.

    Одна функция на таблицу и плитки PDF, текст кейса, лист брифа, подсветку в
    базе (из неё строка списка пачки) и таблицу карточки: выбор в двух местах
    разошёлся бы, и DR в тексте остался бы процентом, а в таблице стал пунктами.
    Базы не было и роста нет (0 → 0) — «—»: «с нуля» сказало бы о росте, которого
    нет (так писала карточка, пока считала рост сама).
    """
    if in_rating_points(change.subject):
        return rating_points(change.before, change.after)
    if change.pct is None and change.absolute <= 0:
        return "—"
    return percent(change.pct)


def rating_points(before: float, after: float) -> str:
    """Рост DR пунктами — разность точек Б и А в том виде, в каком их печатает `number`.

    Читатель вычитает напечатанное. Точки 52,4 и 58,6 таблица печатает «52» и «59»,
    и «+6 пунктов» рядом — ошибка в его глазах, хотя разность 6,2 округлена верно;
    поэтому вычитаются напечатанные числа, а не округляется разность. От DR 0
    пункты есть, как и в правиле (M172): «с нуля» у DR не пишется.
    """
    gained = _printed(after) - _printed(before)
    sign = "+" if gained > 0 else ""
    if gained == gained.to_integral_value():
        whole = int(gained)
        return f"{sign}{whole}\u00a0{_rating_point_word(whole)}"
    tenths = f"{gained:.1f}".replace(".", ",")
    return f"{sign}{tenths}\u00a0{RATING_POINT_WORDS[1]}"


def _rating_point_word(count: int) -> str:
    """«1 пункт», «3 пункта», «11 пунктов», «21 пункт», «22 пункта»."""
    tens, ones = abs(count) % 100, abs(count) % 10
    if ones == 1 and tens != 11:
        return RATING_POINT_WORDS[0]
    if 2 <= ones <= 4 and not 12 <= tens <= 14:
        return RATING_POINT_WORDS[1]
    return RATING_POINT_WORDS[2]


def _rounded(value: float, digits: int) -> Decimal:
    """Величина, округлённая до `digits` знаков: половина — от нуля, как на экране.

    Встроенный `round` и формат `:.1f` округляют половину к чётному, а карточка
    печатает числа `toLocaleString` браузера — от нуля: точка А ссылающихся
    доменов проекта прода, среднее с половиной, расходилась в PDF и в карточке (Z63).
    Половину браузер ищет в записи числа — кратчайшей, той же, что даёт `repr`, —
    а не в двоичном значении: 2,15 у него «2,2», хотя двоичная дробь — 2,1499…
    Поэтому `Decimal(repr(value))`, а не `Decimal(value)`. Целое — через
    `to_integral_value`: у `quantize` потолок в 28 знаков.
    """
    written = Decimal(repr(value))
    if digits == 0:
        return written.to_integral_value(rounding=ROUND_HALF_UP)
    return written.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
