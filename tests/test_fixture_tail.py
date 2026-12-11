"""Фикстуры после конца работ (Z75): ряд продолжается, прежние месяцы — те же числа.

Поставка `point-b-fixtures` (T1). Провайдер `fixture` якорил ряд на конце работ и месяцев
после него не отдавал: на стенде каждая кампания со сдвигом точки Б получала «не куплены
месяцы». Теперь хвост есть, а месяцы до конца работ — прежние число в число (инвариант
спеки). Доказывается против замороженной копии генератора до поставки: сравнение
генератора с самим собой зеленело бы при любой правке. Тесты чистые: ни базы, ни сети.

Модуль импортируется и на коде до поставки: новый сценарий назван только внутри тестов.
Там «прежние числа» зелёные — это заодно проверка замороженной копии, — а остальное красное
по своей причине: хвоста и сценария «пропал после кампании» нет.
"""

from __future__ import annotations

import hashlib
import random
from datetime import date

import pytest

from ahrefs_cases.collect.endpoints import METRICS_HISTORY, REFDOMAINS_HISTORY, EndpointSpec
from ahrefs_cases.collect.fixtures.generator import SeriesPoint, generate_series
from ahrefs_cases.collect.fixtures.provider import AhrefsFixture
from ahrefs_cases.collect.fixtures.scenarios import SHAPES, ScenarioName
from ahrefs_cases.collect.fixtures.table import ScenarioTable, load_table
from ahrefs_cases.collect.provider import HistoryRequest, HistoryResult
from ahrefs_cases.storage._enums import Metric, TargetMode

SEED = 42
MAY = date(2026, 5, 31)
"""Конец работ M203 (период — февраль–май 2026)."""
MAR_1, MAY_1 = date(2026, 3, 1), date(2026, 5, 1)
JUN, JUL, AUG = date(2026, 6, 1), date(2026, 7, 1), date(2026, 8, 1)
AUG_END = date(2026, 8, 31)
"""Конец измерения M203: через три месяца после конца работ."""
YEAR_AFTER = date(2027, 5, 31)
HISTORY_FROM = date(2024, 1, 1)
"""Окно «вся история»: раньше любого ряда сценариев (18 месяцев до конца работ)."""

TABLE = ScenarioTable(
    assignments={
        "growth.example": ScenarioName.STEADY_GROWTH,
        "fall.example": ScenarioName.DECLINE,
        "drop.example": ScenarioName.LATE_DROP,
        "unknown.example": ScenarioName.EMPTY,
    },
    seed=SEED,
)
"""Своя таблица, а не `data/fixtures/scenarios.yml`: какой домен что рисует — видно здесь."""

_KEYWORD_SHARES_BEFORE = {
    Metric.KW_TOP3: 0.004,
    Metric.KW_TOP4_10: 0.011,
    Metric.KW_TOP11_20: 0.019,
    Metric.KW_TOP21_50: 0.041,
    Metric.KW_TOP51_PLUS: 0.092,
}


def _generated_before_z75(
    domain: str, scenario: ScenarioName, *, end: date
) -> list[tuple[date, dict[Metric, float]]]:
    """Генератор до поставки — копия алгоритма с коммита `f8a8cde`, замороженная здесь.

    Константы, ключ зерна и порядок вытягиваний — свои, а не импорт из `generator.py`:
    правка там обязана покраснеть здесь, а не поменять обе стороны сравнения разом. Формы
    — общие (`SHAPES`): их числа держит golden-таблица Ф3, и эта поставка их не трогает.
    """
    shape = SHAPES[scenario]
    digest = hashlib.sha256(f"{domain}|{scenario.value}|{SEED}".encode()).hexdigest()
    rng = random.Random(int(digest[:16], 16))
    base_traffic = rng.uniform(800, 45_000)
    cpc = rng.uniform(0.4, 2.5)
    base_refdomains = rng.uniform(40, 900)
    base_dr = rng.uniform(28, 62)
    rows: list[tuple[date, dict[Metric, float]]] = []
    for index in range(shape.months):
        if index in shape.holes:
            continue
        progress = 1.0 if shape.months <= 1 else index / (shape.months - 1)
        traffic_factor = 1.0 + (shape.traffic_growth - 1.0) * progress
        if shape.tail_months and index >= shape.months - shape.tail_months:
            traffic_factor *= shape.tail_factor
        traffic = base_traffic * traffic_factor * (1.0 + rng.uniform(-0.03, 0.03))
        if index < shape.zero_months:
            traffic = 0.0
        refdomains_factor = 1.0 + (shape.refdomains_growth - 1.0) * progress
        if shape.spike_month is not None and index >= shape.spike_month:
            refdomains_factor *= 3.0
        refdomains = base_refdomains * refdomains_factor * (1.0 + rng.uniform(-0.03, 0.03))
        at = _months_back(end, shape.months - 1 - index)
        rows.append((at, _values_before(traffic, refdomains, cpc, base_dr + 9 * progress)))
    return rows


def _values_before(traffic: float, refdomains: float, cpc: float, dr: float) -> dict[Metric, float]:
    values = {
        Metric.ORG_TRAFFIC: float(round(traffic)),
        Metric.ORG_COST: round(traffic * cpc, 2),
        Metric.REFDOMAINS: float(round(refdomains)),
        Metric.DR: float(round(dr, 1)),
        Metric.PAGES: float(round(traffic * 0.02)),
        Metric.SEARCH_VOLUME: float(round(traffic * 7.5)),
    }
    for metric, share in _KEYWORD_SHARES_BEFORE.items():
        values[metric] = float(round(traffic * share))
    return values


def _months_back(end: date, back: int) -> date:
    total = end.year * 12 + end.month - 1 - back
    return date(total // 12, total % 12 + 1, 1)


def _traffic_before(domain: str, scenario: ScenarioName, *, end: date) -> dict[date, float]:
    rows = _generated_before_z75(domain, scenario, end=end)
    return {at: values[Metric.ORG_TRAFFIC] for at, values in rows}


def _rows(points: list[SeriesPoint]) -> list[tuple[date, dict[Metric, float]]]:
    return [(point.at, point.values) for point in points]


def _tail(scenario: ScenarioName, through: date) -> list[SeriesPoint]:
    series = generate_series("x.example", scenario, seed=SEED, end=MAY, through=through)
    return [point for point in series if point.at > MAY]


async def _fetch(
    domain: str,
    *,
    date_from: date,
    date_to: date | None,
    period_end: date | None = MAY,
    spec: EndpointSpec = METRICS_HISTORY,
    table: ScenarioTable = TABLE,
) -> HistoryResult:
    request = HistoryRequest(
        target=domain,
        mode=TargetMode.SUBDOMAINS,
        country="US",
        date_from=date_from,
        date_to=date_to,
        period_end=period_end,
    )
    return await AhrefsFixture(table).fetch_history(spec, request)


def _traffic(result: HistoryResult) -> dict[date, float]:
    return {point.at: point.values[Metric.ORG_TRAFFIC] for point in result.points}


@pytest.mark.parametrize("scenario", list(ScenarioName), ids=lambda scenario: scenario.value)
def test_months_up_to_the_end_are_the_numbers_from_before(scenario: ScenarioName) -> None:
    """Инвариант спеки: месяцы до конца работ — прежние числа, у каждого сценария.

    Без `through` — так генератор зовут golden-таблица Ф3 и прежние тесты. Конец работ —
    первое, среднее и последнее число месяца: якорь — месяц.
    """
    for domain in ("d1.example.com", "Mixed.Example.com", "x.example"):
        for end in (date(2026, 6, 1), date(2026, 5, 15), MAY):
            before = _generated_before_z75(domain, scenario, end=end)
            plain = generate_series(domain, scenario, seed=SEED, end=end)

            assert _rows(plain) == before, f"{domain}, конец {end}"


@pytest.mark.parametrize("scenario", list(ScenarioName), ids=lambda scenario: scenario.value)
def test_tail_leaves_the_months_before_it_alone(scenario: ScenarioName) -> None:
    """С хвостом на год голова ряда — те же прежние числа. Хвост при этом есть — кроме
    пустого домена и сайта, пропавшего сразу после кампании, — иначе равенство доказывало
    бы только, что его нет."""
    for domain in ("d1.example.com", "Mixed.Example.com", "x.example"):
        for end in (date(2026, 6, 1), date(2026, 5, 15), MAY):
            before = _generated_before_z75(domain, scenario, end=end)
            longer = generate_series(domain, scenario, seed=SEED, end=end, through=YEAR_AFTER)
            head = [point for point in longer if point.at <= end]
            shape = SHAPES[scenario]
            expects_tail = shape.months > 0 and shape.after_end_limit != 0

            assert _rows(head) == before, f"{domain}, конец {end}"
            assert (len(longer) > len(head)) is expects_tail, f"{domain}, конец {end}: хвост"


async def test_requests_up_to_the_end_are_answered_as_before() -> None:
    """Окно по конец работ — строка в строку как до поставки; окно дальше — с той же головой.

    Без сдвига точки Б сбор дальше конца работ не спрашивает (`measurement.measured_end`):
    это и есть «стенды не меняются». Без конца работ якорь — конец окна, как было.
    """
    for domain, scenario in TABLE.assignments.items():
        until_end = await _fetch(domain, date_from=HISTORY_FROM, date_to=MAY)
        with_tail = await _fetch(domain, date_from=HISTORY_FROM, date_to=AUG_END)
        no_anchor = await _fetch(domain, date_from=HISTORY_FROM, date_to=AUG_END, period_end=None)
        head = {at: value for at, value in _traffic(with_tail).items() if at <= MAY}

        assert _traffic(until_end) == _traffic_before(domain, scenario, end=MAY), domain
        assert head == _traffic_before(domain, scenario, end=MAY), domain
        assert _traffic(no_anchor) == _traffic_before(domain, scenario, end=AUG_END), domain


async def test_months_after_the_works_continue_the_shape() -> None:
    """Ряд идёт дальше тем темпом, что был у формы к концу работ; провал в конце остаётся.

    Шум ±3 % меньше сдвига формы за три месяца (+11 % у роста, −8 % у падения), поэтому
    неравенства не зависят ни от домена, ни от зерна.
    """
    growth = _traffic(await _fetch("growth.example", date_from=HISTORY_FROM, date_to=AUG_END))
    fall = _traffic(await _fetch("fall.example", date_from=HISTORY_FROM, date_to=AUG_END))
    drop = _traffic(await _fetch("drop.example", date_from=HISTORY_FROM, date_to=AUG_END))

    assert [month for month in growth if month > MAY] == [JUN, JUL, AUG]
    assert growth[AUG] > growth[MAY_1]
    assert fall[AUG] < fall[MAY_1]
    assert max(drop[month] for month in (JUN, JUL, AUG)) < drop[MAR_1], "провал конца остаётся"


async def test_month_value_does_not_depend_on_the_window() -> None:
    """Месяц после конца работ приходит одним числом, каким окном его ни спроси: значение месяца —
    свойство месяца, а не окна запроса.

    Окна — как у сбора: вся история, хвост, окно точки Б, один месяц и окно дальше конца
    измерения, то есть и `date_to` разной дальности. Обе выдачи — трафик и ссылочное.
    """
    windows = [
        (HISTORY_FROM, AUG_END),
        (JUN, AUG_END),
        (JUL, AUG_END),
        (JUL, date(2026, 7, 31)),
        (JUN, date(2026, 12, 31)),
    ]
    for spec in (METRICS_HISTORY, REFDOMAINS_HISTORY):
        july = []
        for date_from, date_to in windows:
            result = await _fetch("growth.example", date_from=date_from, date_to=date_to, spec=spec)
            july.append({point.at: dict(point.values) for point in result.points}[JUL])

        assert all(values == july[0] for values in july), spec.name


@pytest.mark.parametrize("spec", [METRICS_HISTORY, REFDOMAINS_HISTORY], ids=lambda spec: spec.name)
async def test_tail_rows_cost_by_the_endpoint_model(spec: EndpointSpec) -> None:
    """B10: строки хвоста стоят по той же модели, что прежние. Хвост M203 — три строки, то
    есть минимум запроса (50 units, как в M209); вся история — восемнадцать строк и три."""
    tail = await _fetch("growth.example", date_from=JUN, date_to=AUG_END, spec=spec)
    whole = await _fetch("growth.example", date_from=HISTORY_FROM, date_to=AUG_END, spec=spec)

    assert (len(tail.points), tail.units_actual) == (3, 50)
    assert len(whole.points) == SHAPES[ScenarioName.STEADY_GROWTH].months + 3
    for result in (tail, whole):
        assert result.units_actual == result.units_estimated
        assert result.units_actual == spec.estimate_units(len(result.points))
        assert result.units_per_row == spec.row_units()


async def test_no_tail_without_date_to_or_history() -> None:
    """Хвоста нет без `date_to` — «по сегодня» сделало бы ответ функцией календаря — и у
    домена без истории (B11): тот пуст и бесплатен и после конца работ."""
    open_ended = await _fetch("growth.example", date_from=HISTORY_FROM, date_to=None)
    unknown = await _fetch("unknown.example", date_from=HISTORY_FROM, date_to=AUG_END)

    assert max(_traffic(open_ended)) == MAY_1
    assert (unknown.is_empty, unknown.units_actual) == (True, 0)


def test_long_tail_stays_on_the_scale() -> None:
    """Затяжной хвост — пять лет — упирается в границы, а не уходит за них: падение — в ноль
    визитов, DR короткой истории (три пункта в месяц) — в 100. Упор проверен достигнутым:
    потолок, которого никто не касается, выглядел бы проверенным даром."""
    tails = {scenario: _tail(scenario, date(2031, 5, 31)) for scenario in ScenarioName}

    assert min(point.values[Metric.ORG_TRAFFIC] for point in tails[ScenarioName.DECLINE]) == 0.0
    assert max(point.values[Metric.DR] for point in tails[ScenarioName.SHORT_HISTORY]) == 100.0
    for scenario, points in tails.items():
        assert all(min(point.values.values()) >= 0.0 for point in points), scenario.value
        assert all(point.values[Metric.DR] <= 100.0 for point in points), scenario.value


async def test_vanished_site_has_no_rows_after_the_works() -> None:
    """M216: сайт пропал после кампании — после конца работ строк нет, до него — как у всех.
    Тот же запрос хвоста по обычному домену — три строки: положительный контроль, пустоту даёт
    сценарий, а не запрос."""
    vanished = ScenarioName.VANISHED_AFTER_END
    table = ScenarioTable(assignments={"gone.example": vanished}, seed=SEED)
    tail = await _fetch("gone.example", date_from=JUN, date_to=AUG_END, table=table)
    whole = await _fetch("gone.example", date_from=HISTORY_FROM, date_to=AUG_END, table=table)
    control = await _fetch("growth.example", date_from=JUN, date_to=AUG_END)
    before = _traffic_before("gone.example", vanished, end=MAY)

    assert tail.is_empty
    assert (tail.units_actual, tail.units_per_row) == (0, None)
    assert max(_traffic(whole)) == MAY_1, "строки — по последний месяц работ"
    assert _traffic(whole) == before, "по конец работ — прежние числа"
    assert len(control.points) == 3


def test_stand_table_has_a_vanished_domain() -> None:
    """Стенду M216 нужен домен «пропал после кампании» — строкой в таблице сценариев."""
    assert load_table().scenario_for("vanished.example.com") is ScenarioName.VANISHED_AFTER_END
