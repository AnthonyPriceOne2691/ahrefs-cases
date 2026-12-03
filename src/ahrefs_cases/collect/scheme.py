"""Схема сбора: покупать историю целиком или две точки на границах периода.

Чистая арифметика по замеренной цене Ahrefs. Ни базы, ни провайдера, ни
`date.today()`: решение зависит только от периода работ, окон точек и модели
стоимости, поэтому его можно проверить таблицей примеров, а не прогоном.

Почему выбор, а не одна схема на всех. Цена запроса — `max(50, строки × цена
строки)`, и минимум делает короткие проекты дешевле собрать целиком: семь строк
стоят 77 против 100 за две точки, и график достаётся даром. Длинные — наоборот:
девятнадцать строк стоят 209 против тех же 100. Разница на сотне доменов
достигает десяти тысяч units **в обе стороны**, поэтому схема считается на
каждый проект.

Окна точек приходят **параметром**, а не чтением активной версии порогов:
контракт `layers` в `.importlinter` запрещает `collect` знать про `classify`
(классификация обязана быть бесплатной и переигрываемой на уже собранных
данных). Кто просит окно, тот его и передаёт — `scripts/run_collect.py`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from ahrefs_cases.collect.endpoints import EndpointSpec
from ahrefs_cases.config.ahrefs import CollectSchemeMode


class CollectScheme(StrEnum):
    """Способ покупки истории одного проекта."""

    FULL_HISTORY = "full_history"
    TWO_POINTS = "two_points"


@dataclass(frozen=True, slots=True)
class PointWindows:
    """Сколько месяцев просят пороги. Ноль означает «не задано» — берём минимум.

    `point_months` — окно усреднения точки из версии порогов
    (`windows.point_a_months` / `point_b_months`, максимум из двух). Мы всё
    равно покупаем не меньше, чем влезает под минимальную стоимость запроса,
    поэтому «не задано» — не дыра в данных, а честное «купим бесплатный
    максимум». Если калибровка поднимет окно выше этого максимума, число
    обязано приехать сюда, иначе точка будет считаться по месяцам, которых мы
    не купили — это видно в `Point.months_used`, но лучше не создавать случай.

    `baseline_months` — сколько месяцев брать ДО старта работ: сумма
    `windows.pre_start_baseline_months` (опция ТЗ «рост начался после старта»,
    по умолчанию выключена) и `AHREFS_HISTORY_LEAD_MONTHS`.
    """

    point_months: int = 0
    baseline_months: int = 0


@dataclass(frozen=True, slots=True)
class Window:
    """Окно запроса: обе границы включительно, по одной строке на месяц."""

    date_from: date
    date_to: date

    def __post_init__(self) -> None:
        """Перевёрнутое окно — ошибка, а не запрос «на одну строку».

        Поймано тестом E13: упор в `max_history_months` сдвигал начало окна
        точки А вперёд, а конец оставлял на месте, и получалось окно с
        `date_to` раньше `date_from`. `rows` возвращал единицу, планировщик
        ставил задачу, Ahrefs получил бы бессмысленный интервал — 50 units за
        пустой ответ, который выглядит как «у домена нет истории». Инвариант
        стоит здесь, потому что построить такое окно нельзя вообще, а не только
        в схеме точек.
        """
        if self.date_to < self.date_from:
            message = (
                f"окно запроса перевёрнуто: date_from={self.date_from}, "
                f"date_to={self.date_to} — так бывает при упоре в глубину истории, "
                "и это ошибка расчёта границ, а не свойство проекта"
            )
            raise ValueError(message)

    @property
    def rows(self) -> int:
        """Строк в ответе. **На одну больше, чем месяцев между границами.**

        Обе границы входят в ответ, поэтому период 18 месяцев — это 19 строк.
        Из-за этой единицы точка безразличия между схемами стоит на восьми
        месяцах, а не на девяти: 99 units против 100.
        """
        months = (self.date_to.year - self.date_from.year) * 12 + (
            self.date_to.month - self.date_from.month
        )
        return max(1, months + 1)


@dataclass(frozen=True, slots=True)
class SchemeChoice:
    """Что решено по одному проекту — и во что обошлись бы оба варианта.

    Цены обоих вариантов возвращаются **всегда**, а не только выбранного: смета
    без отвергнутой цены выглядит произвольной («почему два похожих проекта
    стоят по-разному?»), а экран загрузки Ф6 обязан объяснять выбор оператору
    до запуска. Заказчик подтвердил это требование 10.09.2026.
    """

    scheme: CollectScheme
    windows: tuple[Window, ...]
    units_full_history: int
    units_two_points: int
    reason: str

    @property
    def units(self) -> int:
        """Цена выбранной схемы."""
        if self.scheme is CollectScheme.FULL_HISTORY:
            return self.units_full_history
        return self.units_two_points

    @property
    def units_cheapest(self) -> int:
        """Цена дешёвой схемы — она же цена при `AHREFS_COLLECT_SCHEME=auto`."""
        return min(self.units_full_history, self.units_two_points)


def measured_end(period_end: date, today: date) -> date:
    """Последний день, по который период можно мерить сегодня (Z65).

    Конец периода из файла бывает позже дня прогона — кампания ещё идёт.
    `date_to` в будущем Ahrefs не принимает (`400 bad 'date_to'`, прогон 10.11),
    а текущий месяц отдаёт **неполным**: значение месяца при `date_to` внутри
    него — на этот день, тот же обрез, что у окна на 1-е число (Z66). Поэтому
    мерим по последнему полному месяцу до сегодняшнего дня, а не по сегодня.

    Одна функция на смету, сбор и классификацию: разойдись они, смета купила бы
    одно, а вердикт спросил бы другое.
    """
    return min(period_end, date(today.year, today.month, 1) - timedelta(days=1))


def not_started(period_start: date, period_end: date, today: date) -> bool:
    """Мерить нечего: ни одного полного месяца работ до сегодняшнего дня (M149).

    Окно такого проекта перевернулось бы (`Window.__post_init__`, урок L26),
    поэтому вопрос задаётся **до** выбора схемы, а не ловится исключением.
    """
    return period_start > measured_end(period_end, today)


def not_started_reason(period_start: date, today: date) -> str:
    """Почему мерить нечего — словами: работы впереди или идёт первый, ещё не полный месяц."""
    start = f"{period_start:%d.%m.%Y}"
    if period_start > today:
        return f"работы ещё не начались: начало периода {start}"
    return (
        f"полного месяца работ ещё нет: начало периода {start}, мерить можно после "
        f"{month_end(period_start):%d.%m.%Y}"
    )


def history_span(
    *,
    period_start: date,
    period_end: date,
    windows: PointWindows,
    max_history_months: int,
    today: date,
) -> Window:
    """Весь отрезок, который проект вообще может купить по этому периоду.

    Схема истории берёт его целиком, схема точек — два окна **внутри** него.
    Живёт отдельной функцией, потому что спрашивают его двое: выбор схемы и
    перенос уже купленных месяцев между кампаниями одного домена
    (`cache.share_twin_points`). Второй экземпляр этой арифметики разошёлся бы
    с первым на первой же правке глубины истории — и перенос начал бы отдавать
    месяцы за пределами периода, растягивая серию и создавая в ней дыры.
    """
    end = measured_end(period_end, today)
    floor = _shift_months(end, -max_history_months)
    return Window(
        date_from=max(_shift_months(period_start, -windows.baseline_months), floor),
        date_to=end,
    )


def choose_scheme(
    *,
    period_start: date,
    period_end: date,
    spec: EndpointSpec,
    windows: PointWindows,
    max_history_months: int,
    mode: CollectSchemeMode,
    today: date,
) -> SchemeChoice:
    """Как собирать один проект. Решение возвращается с обеими ценами и причиной.

    Правила, в порядке применения:

    1. `mode="history"` — схема выключена флагом. Цена точек всё равно
       считается: отчёт показывает, сколько прогон стоил бы при `auto` (Z6 в
       `docs/FINDINGS.md` — почему флаг вообще существует);
    2. история не дороже точек — история целиком: при равной цене она даёт ещё
       и график, а проект, собранный точками, придётся докупать в Ф4;
    3. иначе — две точки.

    **Перекрытия окон отдельным правилом нет, и это доказано, а не забыто.**
    Окна перекрываются, когда строк в периоде меньше `2 × purchased`, то есть
    не больше `2p−1`. Тогда история стоит не больше `(2p−1) × цена_строки`, а
    точки — ровно `2p × цена_строки` (минимум за запрос только увеличивает
    цену точек). Разница в цену одной строки в пользу истории, значит правило
    цены **само** выбирает историю всюду, где окна перекрылись бы. Отдельная
    ветка была бы недостижимой, а недостижимая ветка расходится с реальностью
    молча. Факт перекрытия остаётся в объяснении: оператору он полезен, потому
    что показывает, почему точки для такого периода бессмысленны.
    """
    full = history_span(
        period_start=period_start,
        period_end=period_end,
        windows=windows,
        max_history_months=max_history_months,
        today=today,
    )
    end = full.date_to
    floor = _shift_months(end, -max_history_months)
    lead_from = full.date_from
    purchased = max(windows.point_months, spec.rows_under_minimum())
    # Конец окна точки А считается от **двух** якорей: от старта работ (там его
    # ждёт `classify/points.py`) и от начала самого окна, если глубина истории
    # сдвинула его вперёд. Без второго якоря окно переворачивалось на проектах
    # длиннее доступной истории — см. `Window.__post_init__`.
    # Конец окна точки А — **последнее число** месяца (Z66): на 1-е Ahrefs отдаёт
    # последний месяц окна за один день, а цена та же — строк столько же.
    point_a = Window(
        date_from=lead_from,
        date_to=min(
            month_end(
                max(
                    _shift_months(period_start, purchased - 1),
                    _shift_months(lead_from, purchased - 1),
                )
            ),
            end,
        ),
    )
    point_b = Window(
        date_from=max(_shift_months(end, -(purchased - 1)), floor),
        date_to=end,
    )

    units_full = spec.estimate_units(full.rows)
    units_points = spec.estimate_units(point_a.rows) + spec.estimate_units(point_b.rows)
    prices = f"история {units_full}, точки {units_points}"

    # Решение собирается в переменные и возвращается одним выражением: четыре
    # почти одинаковых `return` с пятью полями каждый — готовая находка гейта
    # копипаста, а расходятся такие ветки молча.
    overlap = point_a.date_to >= point_b.date_from
    if mode == "history":
        scheme = CollectScheme.FULL_HISTORY
        reason = f"схема выключена флагом AHREFS_COLLECT_SCHEME=history ({prices})"
    elif units_full <= units_points:
        scheme = CollectScheme.FULL_HISTORY
        crowded = "; окна точек при таком периоде перекрылись бы" if overlap else ""
        reason = (
            f"период {full.rows} стр. — история не дороже точек и даёт график "
            f"даром{crowded} ({prices})"
        )
    else:
        scheme = CollectScheme.TWO_POINTS
        reason = (
            f"период {full.rows} стр. — две точки по {purchased} мес. дешевле истории "
            f"на {units_full - units_points} units ({prices})"
        )

    windows_of = {
        CollectScheme.FULL_HISTORY: (full,),
        CollectScheme.TWO_POINTS: (point_a, point_b),
    }
    return SchemeChoice(
        scheme=scheme,
        windows=windows_of[scheme],
        units_full_history=units_full,
        units_two_points=units_points,
        reason=reason,
    )


@dataclass(frozen=True, slots=True)
class EndpointShare:
    """Сколько проектов собирается этим способом по этому endpoint'у и почём."""

    endpoint: str
    scheme: CollectScheme
    projects: int
    units: int


@dataclass(frozen=True, slots=True)
class SchemeBreakdown:
    """Смета в разрезе способа сбора — требование заказчика к экрану Ф6.

    Разрез идёт по **endpoint'у**, а не по проекту, потому что схема выбирается
    на endpoint: у одного и того же проекта `keywords-history` выгодно брать
    точками (204 против 918), а `refdomains-history` — историей (90 против 100).
    Один ярлык на проект был бы неправдой в половине случаев.

    Внутри каждого endpoint'а считаются **проекты**, а не задачи: у проекта в
    схеме «две точки» два запроса, и счёт по задачам дал бы «проектов 30,
    собрано 90» — число, которое человеку показать нельзя (урок L13).
    """

    shares: tuple[EndpointShare, ...]
    units_if_auto: int
    """Сколько стоил бы прогон, если бы схему всюду выбирали по цене."""

    units_if_history: int
    """Сколько стоил бы прогон одной историей — число, с которым сравнивают."""

    def projects(self, scheme: CollectScheme) -> int:
        """Сколько пар «проект + endpoint» собирается этим способом."""
        return sum(share.projects for share in self.shares if share.scheme is scheme)

    def units(self) -> int:
        return sum(share.units for share in self.shares)

    def as_lines(self) -> list[str]:
        """Строки отчёта: способ, endpoint, число проектов и цена группы.

        **Сравнение способов подписано гипотезой.** Оно считается по всему
        списку, как если бы данных не было вовсе, и на собранном списке стоит
        рядом со сметой «0 units»: владелец прочитал «прогон стоил бы 7401
        против 11468» рядом с нулём и справедливо спросил, какое из чисел
        настоящее (15.09.2026). Настоящее — смета; эта строка про то, чего не
        будет, и теперь так и написано.

        Когда покупать нечего, об этом говорится словами, а не нулём: «0 units»
        читается как «цена неизвестна», а не как «платить не за что».
        """
        parts = [
            f"{share.endpoint} {share.scheme.value}: {share.projects} проект(ов), "
            f"{share.units} units"
            for share in self.shares
            if share.projects
        ]
        if not parts:
            lines = ["нечего собирать: данные по этому списку уже куплены, прогон бесплатен"]
        elif self.units() == 0:
            lines = [
                f"схема сбора — {'; '.join(parts)}",
                "новых запросов нет: всё это уже куплено, прогон бесплатен",
            ]
        else:
            lines = [f"схема сбора — {'; '.join(parts)}"]
        if self.units_if_auto != self.units_if_history:
            lines.append(
                f"если бы собирали заново: по цене вышло бы {self.units_if_auto} units "
                f"против {self.units_if_history} историей, экономия "
                f"{self.units_if_history - self.units_if_auto}"
            )
        return lines

    def per_100_urls(self, projects: int) -> int:
        """«Стоимость запуска на 100 URL» — метрика приёмки, названная заказчиком.

        Считается от числа **проектов** в прогоне, а не от числа задач: иначе
        прогон шага 2, где у проекта два endpoint'а, выглядел бы вдвое дороже
        прогона шага 1 при той же цене за домен.
        """
        if projects <= 0:
            return 0
        return round(self.units() / projects * 100)


def breakdown(
    choices: Mapping[tuple[int, str], SchemeChoice],
    units_by_choice: Mapping[tuple[int, str], int],
) -> SchemeBreakdown:
    """Свернуть решения в смету по парам «endpoint + способ».

    Units берутся из реальных задач плана, а не из цены решения: между решением
    и задачей стоит кэш, и проект с уже купленным окном обязан входить в смету
    нулём. Считать цену второй раз по решению значило бы показать оператору
    смету, которой прогон не соответствует.
    """
    grouped: dict[tuple[str, CollectScheme], EndpointShare] = {}
    for key, choice in choices.items():
        _, endpoint = key
        bucket = (endpoint, choice.scheme)
        current = grouped.get(bucket)
        grouped[bucket] = EndpointShare(
            endpoint=endpoint,
            scheme=choice.scheme,
            projects=(current.projects if current else 0) + 1,
            units=(current.units if current else 0) + units_by_choice.get(key, 0),
        )
    return SchemeBreakdown(
        shares=tuple(grouped[key] for key in sorted(grouped, key=lambda k: (k[0], k[1].value))),
        units_if_auto=sum(choice.units_cheapest for choice in choices.values()),
        units_if_history=sum(choice.units_full_history for choice in choices.values()),
    )


def month_end(day: date) -> date:
    """Последнее число месяца, в котором лежит `day`.

    Конец любого окна, кроме конца периода из файла, ставится сюда (Z66):
    `date_to` на 1-е число Ahrefs читает как «месяц по его первый день» —
    замер 26.10.2026, ключей на десятую часть меньше при той же цене.
    """
    return _shift_months(day, 1) - timedelta(days=1)


def span_end(last_month: date, window_to: date | None) -> date:
    """Конец отрезка, вырезанного из окна: последнее число его месяца (Z66).

    Отрезки (`month_spans`, `cache.missing_span`) считаются первыми числами
    месяцев, и на 1-е Ahrefs отдаёт последний месяц за один день. Дальше конца
    исходного окна отрезок не тянется: тот кончается концом измерения
    (`measured_end`).
    """
    end = month_end(last_month)
    return end if window_to is None else min(end, window_to)


def months_of(window_from: date, window_to: date) -> list[date]:
    """Месяцы окна включительно — та же арифметика, что у цены запроса."""
    months: list[date] = []
    cursor = window_from.replace(day=1)
    last = window_to.replace(day=1)
    while cursor <= last:
        months.append(cursor)
        cursor = _shift_months(cursor, 1)
    return months


def month_spans(months: Sequence[date]) -> list[tuple[date, date]]:
    """Подряд идущие месяцы — отрезками. Дыра внутри режет отрезок надвое.

    Просить один отрезок от первого месяца до последнего было бы проще и
    дороже: середина, купленная соседней кампанией, покупалась бы заново — то
    есть ровно то, ради чего план и ведёт реестр заказанных месяцев.
    """
    if not months:
        return []
    spans: list[tuple[date, date]] = []
    start = previous = months[0]
    for month in months[1:]:
        if month != _shift_months(previous, 1):
            spans.append((start, previous))
            start = month
        previous = month
    spans.append((start, previous))
    return spans


def _shift_months(anchor: date, months: int) -> date:
    """Первое число месяца, сдвинутого на `months` от `anchor`.

    Живёт здесь, а не в `plan.py`, потому что вся арифметика границ периода —
    это правило предметной области («сколько истории нужно кейсу»), и второй её
    экземпляр разошёлся бы с первым при правке окон.
    """
    total = anchor.year * 12 + (anchor.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)
