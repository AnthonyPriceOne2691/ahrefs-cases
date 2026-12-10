"""Цена прогона: документ обязан совпадать с моделью.

Число «сколько стоит прогон по ТЗ» — метрика приёмки, названная заказчиком, и
от неё зависит боевой лимит, который он закупает. Оно уже дважды расходилось с
кодом: «50 units за запрос» занизила смету в девять раз, «10 units за любое
поле» завысила цену позиций в семь. Оба раза документ правили пером, и оба раза
он отставал в тот же день, когда менялась цена.

Оракул закрывает именно это: таблица в `docs/UNITS_OPTIMIZATION.md` собирается
генератором, и тест сверяет её с тем, что модель считает **сейчас**. Ahrefs
здесь не участвует — расчёт чистый, из цен полей и арифметики окон.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import MappingProxyType, ModuleType

import pytest

from ahrefs_cases.collect import endpoints
from ahrefs_cases.collect.endpoints import KEYWORDS_HISTORY
from ahrefs_cases.config.ahrefs import AhrefsSettings

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "units_profile.py"
_DOC = Path(__file__).resolve().parents[1] / "docs" / "UNITS_OPTIMIZATION.md"

_LOCAL = Path(__file__).resolve().parents[1] / "config" / "tz_profile.local.json"
"""Профиль ТЗ, смета по нему и таблица документа — числа заказчика: только на этой машине, вне git
(вариант D, как пороги заказчика у golden). Нет файла — модуль пропускается с причиной."""
_LOCAL_DATA = json.loads(_LOCAL.read_text(encoding="utf-8")) if _LOCAL.exists() else {}
_TZ_PROFILE: dict[str, int] = _LOCAL_DATA.get("profile", {})
_EXPECTED: dict[str, int] = _LOCAL_DATA.get("expected", {})

pytestmark = pytest.mark.skipif(
    not _LOCAL.exists(),
    reason="профиля ТЗ нет на этой машине (вариант D) — числа заказчика вне git",
)


def _module() -> ModuleType:
    """Скрипт не пакет: импортируется по пути, как его запускает человек.

    `sys.modules` заполняется до `exec_module` не для красоты: `@dataclass`
    ищет собственный модуль по имени и падает `AttributeError` на пустой
    записи — поймано этим же тестом при первом запуске.
    """
    spec = importlib.util.spec_from_file_location("units_profile", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


units_profile = _module()


def _total(**profile: int) -> int:
    return sum(line.units for line in units_profile.profile(**profile))


def test_the_run_by_the_sheet_costs_what_we_tell_the_customer() -> None:
    """M178: профиль ТЗ — N units, N на домен (было N и N).

    Число зафиксировано здесь, потому что под него просят боевой лимит:
    сдвинулось — значит поменялась цена или схема, и
    разговор с заказчиком надо повторить, а не молча переписать документ.
    Сдвинул его DR: он стал третьей подтверждающей метрикой и покупается на
    шаге 2 тридцати кандидатам (+1 500), а не на ступени кейса десяти (−500).
    """
    total = _total(**_TZ_PROFILE)

    assert total == _EXPECTED["total"]
    assert round(total / _TZ_PROFILE["projects"]) == _EXPECTED["per_domain"]


def test_first_run_with_the_reserve_fits_the_limit_we_ask_for() -> None:
    """Z4 и Z7: прогон по ТЗ вместе с неснижаемым запасом помещается в лимит, который просим.

    Z4 (10.09.2026): запас 5 000 при бюджете ТЗ делал первый прогон
    невозможным — preflight отказал бы на первом же запуске, и выглядело бы это
    нехваткой квоты у заказчика. Тест тогда считал по модели «минимум за запрос».
    С замера 12.09.2026 модель построчная, и прогон по ТЗ в бюджет не влезает уже
    по ней (Z7): названа граница выше сметы. Мысль Z4 та же, счёт —
    действующий. Прежний грубый счёт довёл до красного DR на шаге 2 (M178):
    смета с запасом 1 000 выше бюджета.
    """
    limit = _EXPECTED["limit"]
    reserve = AhrefsSettings(_env_file=None).units_min_left
    total = _total(**_TZ_PROFILE)

    assert total + reserve <= limit, (
        f"прогон по ТЗ {total} units + запас {reserve} не влезает в лимит {limit}: "
        "preflight откажет на первом же запуске"
    )


def test_documents_carry_the_number_the_model_computes() -> None:
    """E2: таблица в документе совпадает с расчётом посимвольно.

    Таблица с числами профиля живёт в локальном файле профиля (`doc_table`), а не в
    публичном документе. Если не совпало — не правь тест: пересчитай таблицу
    `scripts/units_profile.py` с параметрами профиля и перечитай текст вокруг неё.
    """
    lines = units_profile.profile(**_TZ_PROFILE)
    expected = units_profile.render(
        lines, projects=_TZ_PROFILE["projects"], months=_TZ_PROFILE["months"]
    )

    assert _LOCAL_DATA["doc_table"] == expected


def test_a_pricier_endpoint_turns_the_oracle_red(monkeypatch: pytest.MonkeyPatch) -> None:
    """E3: подорожание endpoint'а обязано ломать сверку.

    Оракул, который не краснеет на изменении, охраняет только собственное
    существование. Дорожает здесь `org_traffic` — поле шага 1, то есть цена
    всех ста доменов. Правится таблица цен, а не спека: спека заморожена
    (`frozen=True`), и это правильно — цена endpoint'а не должна меняться в
    рантайме.
    """
    monkeypatch.setattr(
        endpoints, "FIELD_PRICES", MappingProxyType({**endpoints.FIELD_PRICES, "org_traffic": 20})
    )

    assert _total(**_TZ_PROFILE) != _EXPECTED["pricier_not"]


def test_short_period_is_bought_whole_and_long_one_by_points() -> None:
    """E4: схему выбирает цена, а не константа в профиле.

    Шесть месяцев историей — 77 units против 100 точками, и график достаётся
    даром; восемнадцать — наоборот. Профиль обязан звать то же правило, что
    прогон, иначе он считает другой прогон.
    """
    short = {name: value for name, value in _TZ_PROFILE.items() if name != "months"} | {"months": 6}

    keywords_short = next(
        line
        for line in units_profile.profile(**short, stage1_mode="auto")
        if line.endpoint == KEYWORDS_HISTORY.name
    )
    keywords_long = next(
        line
        for line in units_profile.profile(**_TZ_PROFILE, stage1_mode="auto")
        if line.endpoint == KEYWORDS_HISTORY.name
    )

    assert keywords_short.scheme == "full_history"
    assert keywords_long.scheme == "two_points"


def test_points_everywhere_is_the_cheaper_route_and_we_know_its_price() -> None:
    """Второй маршрут посчитан той же моделью: разница и есть цена решения.

    «Точки везде» дешевле на N units — ровно на шаге 1.
    Это не аргумент против принятого маршрута, а его цена, названная числом:
    за неё куплены график, диагностика Ф3в и пересчёт окон при калибровке.
    """
    accepted = _total(**_TZ_PROFILE)
    points_everywhere = _total(**_TZ_PROFILE, stage1_mode="auto")

    assert accepted - points_everywhere == _EXPECTED["points_saving"]


def test_point_b_after_the_works_costs_a_tail() -> None:
    """Z75: точка Б через 3 мес. после конца работ — N units с нуля, N на домен.

    Докупка у собранных без сдвига — хвост по минимуму запроса: 50 units на
    проект, 150 на кандидата (три endpoint'а шага 2), 100 на кейс — N на
    профиль ТЗ. Это числа сметы (09.12.2026); перед тратой — точная
    смета по настоящим периодам и кэшу на экране загрузки.
    """
    shifted = _total(**_TZ_PROFILE, after_end_months=3)
    lines = units_profile.profile(**_TZ_PROFILE, after_end_months=3, top_up=True)
    per_stage = {line.stage: 0 for line in lines}
    for line in lines:
        per_stage[line.stage] += line.per_project

    assert (shifted, round(shifted / _TZ_PROFILE["projects"])) == (
        _EXPECTED["shifted"],
        _EXPECTED["shifted_per_domain"],
    )
    assert sum(line.units for line in lines) == _EXPECTED["top_up"]
    assert list(per_stage.values()) == [50, 150, 100]
    assert _total(**_TZ_PROFILE, after_end_months=0) == _EXPECTED["no_shift"], (
        "без сдвига — как было"
    )
