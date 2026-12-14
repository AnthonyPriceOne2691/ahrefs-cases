"""Генератор синтетических серий: домен + сценарий + seed → история метрик.

Детерминирован полностью. Два вызова с одинаковыми аргументами дают одинаковые
числа (пример B7) — иначе golden-таблица Ф3 «серия → группа» перезаписывалась бы
при каждом прогоне и перестала бы что-либо удерживать.

Случайность здесь только для правдоподобия формы (шум ±3 %), и её зерно —
`sha256(домен, сценарий, seed)`, а не `hash()`: встроенный хеш строки
рандомизируется между процессами, и «детерминированный» генератор давал бы
разные серии в CI и локально.

Месяцы после конца работ (Z75) — продолжение той же формы (`_after_end`). Месяцы
до конца работ от них не зависят ни на одно число: golden-таблица Ф3 и окна не
дальше конца работ видят тот же ряд, что до Z75.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import date

from ahrefs_cases.collect.fixtures.scenarios import SHAPES, ScenarioName, ScenarioShape
from ahrefs_cases.collect.measurement import shift_months
from ahrefs_cases.storage._enums import Metric

_NOISE = 0.03
_SPIKE_FACTOR = 3.0
_TRAFFIC_RANGE = (800, 45_000)
_CPC_RANGE = (0.4, 2.5)
_KEYWORD_SHARES = {
    Metric.KW_TOP3: 0.004,
    Metric.KW_TOP4_10: 0.011,
    Metric.KW_TOP11_20: 0.019,
    Metric.KW_TOP21_50: 0.041,
    Metric.KW_TOP51_PLUS: 0.092,
}
_PAGES_PER_TRAFFIC = 0.02
_SEARCH_VOLUME_FACTOR = 7.5
_DR_RANGE = (28, 62)
_DR_GAIN = 9
_DR_MAX = 100.0
"""Потолок шкалы Domain Rating. До конца работ его не достаёт ни одна форма (самое
большее 62 + 9), после конца работ рост продолжается, и короткая история — три
пункта в месяц — за год ушла бы за шкалу."""


@dataclass(frozen=True, slots=True)
class SeriesPoint:
    """Месяц и все метрики в нём. Провайдер отдаёт из него только запрошенные."""

    at: date
    values: dict[Metric, float]


@dataclass(frozen=True, slots=True)
class _Levels:
    """Уровни домена, от которых считается каждый месяц — до конца работ и после.

    Одни на весь ряд: месяцы после конца работ стоят на тех же уровнях, что месяцы
    до него, иначе хвост начинался бы со ступеньки.
    """

    traffic: float
    cpc: float
    refdomains: float
    dr: float


def generate_series(
    domain: str,
    scenario: ScenarioName,
    *,
    seed: int,
    end: date,
    through: date | None = None,
) -> list[SeriesPoint]:
    """История по домену: помесячно, назад от `end` — и вперёд от него по `through`.

    `end` — конец периода работ проекта, а не «сегодня»: кейс не должен меняться
    от даты пересборки (см. докстринг `Project.period_end`).

    `through` — по какой день спрашивают (`HistoryRequest.date_to`). Месяцы после
    месяца `end` по него — продолжение формы (`_after_end`, Z75). Без него или не
    позже `end` ряд тот же, что до Z75, число в число.
    """
    shape = SHAPES[scenario]
    rng = _rng(domain, scenario, seed)
    # Порядок вытягиваний — часть данных: переставь две строки, и другими станут все
    # серии, а с ними golden-таблица Ф3.
    base_traffic = rng.uniform(*_TRAFFIC_RANGE)
    cpc = rng.uniform(*_CPC_RANGE)
    base_refdomains = rng.uniform(40, 900)
    base_dr = rng.uniform(*_DR_RANGE)
    levels = _Levels(traffic=base_traffic, cpc=cpc, refdomains=base_refdomains, dr=base_dr)

    points: list[SeriesPoint] = []
    for index, at in enumerate(_months(end, shape.months)):
        if index in shape.holes:
            continue
        points.append(_point(shape, levels, index, at, _noise_pair(rng)))
    # Ряда нет — продолжать нечего: домен, которого Ahrefs не знает (B11), не
    # появляется и после конца работ.
    if through is not None and shape.months > 0:
        points.extend(
            _after_end(domain, scenario, seed=seed, end=end, through=through, levels=levels)
        )
    return points


def _after_end(
    domain: str,
    scenario: ScenarioName,
    *,
    seed: int,
    end: date,
    through: date,
    levels: _Levels,
) -> list[SeriesPoint]:
    """Месяцы после конца работ по `through`: та же форма, продолженная от якоря (Z75).

    **Правило продолжения.** Формула месяца та же, что до конца работ, а номер месяца
    идёт дальше последнего (`_progress` больше единицы). Рост и падение идут тем
    темпом, что был у формы к концу работ; провал в конце (`late_drop`) и скачок
    ссылочного остаются; нули запуска не возвращаются; дыры — по номеру месяца, как
    в истории (у нынешних форм все внутри неё). Потолки только физические: трафик и
    ссылочное не ниже нуля, DR не выше 100.

    Почему темп, а не плато на уровне конца работ: точку Б и ставят через N месяцев
    после конца работ потому, что эффект SEO запаздывает (Z75). Плато нарисовало бы
    на стенде излом ровно на конце работ — показ хвоста проверялся бы на форме,
    которой у живых сайтов не бывает.

    Шум — из своего зерна у каждого месяца (`_rng` с номером месяца после конца
    работ), а не продолжением общего потока. Значение месяца — свойство месяца
    (L106): его не сдвигают ни `date_from`, ни `through`, а месяцы до конца работ не
    отдают хвосту ни одного числа из потока и остаются прежними.
    """
    shape = SHAPES[scenario]
    last = (through.year - end.year) * 12 + through.month - end.month
    if shape.after_end_limit is not None:
        last = min(last, shape.after_end_limit)
    points: list[SeriesPoint] = []
    for offset in range(1, last + 1):
        index = shape.months - 1 + offset
        if index in shape.holes:
            continue
        rng = _rng(domain, scenario, seed, after_end=offset)
        points.append(_point(shape, levels, index, shift_months(end, offset), _noise_pair(rng)))
    return points


def _point(
    shape: ScenarioShape,
    levels: _Levels,
    index: int,
    at: date,
    noise: tuple[float, float],
) -> SeriesPoint:
    """Месяц номер `index` от начала истории — одна формула до конца работ и после.

    `noise` — множители шума трафика и ссылочного. Тянет их вызывающий: до конца
    работ — из общего потока домена, после — из зерна месяца (`_after_end`).
    """
    traffic_noise, refdomains_noise = noise
    traffic = levels.traffic * _traffic_factor(shape, index) * traffic_noise
    if index < shape.zero_months:
        traffic = 0.0
    refdomains = levels.refdomains * _refdomains_factor(shape, index) * refdomains_noise
    dr = min(_DR_MAX, levels.dr + _DR_GAIN * _progress(shape, index))
    return SeriesPoint(at=at, values=_values(traffic, refdomains, levels.cpc, dr))


def _values(traffic: float, refdomains: float, cpc: float, dr: float) -> dict[Metric, float]:
    """Все метрики одной точки. Считаются от трафика, потому что в реальности
    они и связаны: рост позиций без роста трафика — не кейс, а аномалия."""
    values: dict[Metric, float] = {
        Metric.ORG_TRAFFIC: float(round(traffic)),
        Metric.ORG_COST: round(traffic * cpc, 2),
        Metric.REFDOMAINS: float(round(refdomains)),
        Metric.DR: float(round(dr, 1)),
        Metric.PAGES: float(round(traffic * _PAGES_PER_TRAFFIC)),
        Metric.SEARCH_VOLUME: float(round(traffic * _SEARCH_VOLUME_FACTOR)),
    }
    values.update(
        {metric: float(round(traffic * share)) for metric, share in _KEYWORD_SHARES.items()}
    )
    return values


def _rng(
    domain: str, scenario: ScenarioName, seed: int, *, after_end: int | None = None
) -> random.Random:
    """Поток случайности по `sha256` ключа (L9).

    `after_end` — номер месяца после конца работ: у каждого такого месяца своё зерно
    (`_after_end`). Без него ключ тот же, что до Z75, — и те же числа.
    """
    key = f"{domain}|{scenario.value}|{seed}"
    if after_end is not None:
        key = f"{key}|after_end:{after_end}"
    digest = hashlib.sha256(key.encode()).hexdigest()
    return random.Random(int(digest[:16], 16))  # noqa: S311 — не криптография, а форма данных


def _months(end: date, count: int) -> list[date]:
    """`count` первых чисел месяцев, заканчивая месяцем `end`."""
    months: list[date] = []
    year, month = end.year, end.month
    for _ in range(count):
        months.append(date(year, month, 1))
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(months))


def _progress(shape: ScenarioShape, index: int) -> float:
    """Доля пройденного пути: 0 → 1 к концу работ, после него — больше единицы.
    Один месяц истории — сразу конец пути, и дальше путь не идёт."""
    if shape.months <= 1:
        return 1.0
    return index / (shape.months - 1)


def _traffic_factor(shape: ScenarioShape, index: int) -> float:
    factor = 1.0 + (shape.traffic_growth - 1.0) * _progress(shape, index)
    if shape.tail_months and index >= shape.months - shape.tail_months:
        factor *= shape.tail_factor
    # Ниже нуля уходит только затяжное падение после конца работ: визитов меньше нуля не бывает.
    return max(0.0, factor)


def _refdomains_factor(shape: ScenarioShape, index: int) -> float:
    factor = 1.0 + (shape.refdomains_growth - 1.0) * _progress(shape, index)
    if shape.spike_month is not None and index >= shape.spike_month:
        factor *= _SPIKE_FACTOR
    return max(0.0, factor)


def _noise(rng: random.Random) -> float:
    return 1.0 + rng.uniform(-_NOISE, _NOISE)


def _noise_pair(rng: random.Random) -> tuple[float, float]:
    """Шум трафика, затем шум ссылочного — в том порядке, в каком генератор тянул их
    до Z75: переставь — и другими станут все месяцы до конца работ."""
    traffic_noise = _noise(rng)
    refdomains_noise = _noise(rng)
    return traffic_noise, refdomains_noise
