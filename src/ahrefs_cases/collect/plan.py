"""План сбора: какие запросы к каким доменам — и каких запросов не будет.

Планировщик отвечает на три вопроса сразу: **как** покупать историю проекта
(`collect/scheme.py`), что спросить у Ahrefs и что уже куплено. Третье — не
оптимизация внутри исполнителя, а часть плана: смета считается до старта, и она
обязана видеть кэш (пример C5).

Границы периода и выбор схемы живут в `scheme.py` — это правило предметной
области («сколько истории нужно кейсу» и «во что она обойдётся»), чистое и
проверяемое таблицей. Чтение того, что уже собрано, живёт здесь, и это
единственное место плана, которому нужна сессия.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases import config
from ahrefs_cases.collect import bought, cache
from ahrefs_cases.collect.endpoints import (
    PAGES_HISTORY,
    STAGE1_SPECS,
    STAGE2_SPECS,
    STAGE3_SPECS,
    TOTAL_SEARCH_VOLUME_HISTORY,
    EndpointSpec,
)
from ahrefs_cases.collect.measurement import not_started, not_started_reason
from ahrefs_cases.collect.provider import HistoryRequest
from ahrefs_cases.collect.scheme import (
    CollectScheme,
    PointWindows,
    SchemeBreakdown,
    SchemeChoice,
    Window,
    breakdown,
    choose_scheme,
    month_spans,
    months_of,
    span_end,
)
from ahrefs_cases.config.ahrefs import CollectSchemeMode
from ahrefs_cases.storage._enums import MetricSource
from ahrefs_cases.storage.geo import ahrefs_country
from ahrefs_cases.storage.models.project import Project


@dataclass(frozen=True, slots=True)
class CollectTask:
    """Один запрос: проект, endpoint, параметры."""

    project_id: int
    domain: str
    spec: EndpointSpec
    request: HistoryRequest

    def expected_rows(self) -> int:
        """Сколько строк вернёт запрос: по одной на месяц окна.

        От этого зависит цена — биллинг построчный (замерено в Ф7). Смета,
        считающая «50 за запрос», занижала расход в девять раз.
        """
        end = self.request.date_to or self.request.date_from
        return Window(date_from=self.request.date_from, date_to=end).rows

    def estimated_units(self) -> int:
        """Цена этой задачи по модели стоимости."""
        return self.spec.estimate_units(self.expected_rows())


@dataclass(frozen=True, slots=True)
class CachedTask:
    """Запрос, которого не будет: всё нужное уже в базе.

    Хранится наравне с задачами, потому что это предъявляемая экономия: строка
    `kind=cached` в журнале и число «запросов сэкономлено» в отчёте берутся
    отсюда. Молчаливый пропуск выглядел бы как «прогон ничего не делал».
    """

    project_id: int
    domain: str
    spec: EndpointSpec
    reason: str = "вся история уже собрана"


@dataclass(frozen=True, slots=True)
class NotStarted:
    """Проект, который мерить ещё нечего (M149): ни схемы, ни запроса, 0 units.

    Отдельно от `CachedTask`, потому что это не экономия: «из кэша» в смете —
    предъявляемое «уже куплено», а здесь не куплено ничего и покупать нечего.
    """

    project_id: int
    domain: str
    reason: str


@dataclass(frozen=True, slots=True)
class CollectPlan:
    """Что будет запрошено, что сэкономлено и какой схемой.

    `choices` — по одному решению на пару **«проект + endpoint»**: схема
    выбирается на endpoint, потому что у одного проекта `keywords-history`
    выгодно брать точками, а `refdomains-history` историей. Задача при этом не
    единица счёта: в схеме «две точки» их две на пару, и разбивка по задачам
    дала бы «проектов 30, собрано 90» (урок L13).
    """

    tasks: list[CollectTask]
    cached: list[CachedTask]
    choices: Mapping[tuple[int, str], SchemeChoice]
    not_started: list[NotStarted] = field(default_factory=list)

    def estimated_units(self) -> int:
        """Смета: только по задачам, которые действительно уйдут в Ahrefs.

        Цена каждой задачи зависит от глубины окна, а не одинакова: запрос за
        три месяца стоит 63 units, за двадцать один — 441, а окно точки — 50.
        """
        return sum(task.estimated_units() for task in self.tasks)

    def scheme_breakdown(self) -> SchemeBreakdown:
        """Смета в разрезе «endpoint + способ» — для отчёта и экрана Ф6."""
        units: dict[tuple[int, str], int] = {}
        for task in self.tasks:
            key = (task.project_id, task.spec.name)
            units[key] = units.get(key, 0) + task.estimated_units()
        return breakdown(self.choices, units)


async def build_stage1_plan(
    session: AsyncSession,
    projects: Sequence[Project],
    *,
    source: MetricSource,
    now: date,
    refresh: bool = False,
    windows: PointWindows | None = None,
) -> CollectPlan:
    """План шага 1: `metrics-history` всем проектам списка, схемой из конфига."""
    return await build_plan(
        session,
        projects,
        STAGE1_SPECS,
        source=source,
        now=now,
        refresh=refresh,
        windows=windows,
        mode=config.ahrefs.collect_scheme,
    )


def stage2_specs() -> tuple[EndpointSpec, ...]:
    """Endpoint'ы шага 2: обязательные плюс включённые флагами.

    Под флагами — те, которых нет ни в правилах Ф3, ни в блоках кейса по ТЗ.
    Каждый стоит как полноценный запрос (50 units за домен), то есть чистая
    надбавка к цене прогона: на тридцати кандидатах это 3000 units, треть
    бюджета первичного прогона за данные без читателя (Z4 в docs/FINDINGS.md).

    Соответствие «endpoint → флаг» написано явно, а не через `getattr` по
    имени поля: доступ к конфигу отражением запрещён правилом проекта и ловится
    гейтом `config-access` — он и поймал первую версию этой функции. Опечатка
    в имени поля при отражении не видна ни mypy, ни на ревью, а стоит она
    здесь заметной доли бюджета.
    """
    enabled: dict[str, bool] = {
        PAGES_HISTORY.name: config.ahrefs.collect_pages_history,
        TOTAL_SEARCH_VOLUME_HISTORY.name: config.ahrefs.collect_search_volume,
    }
    return tuple(spec for spec in STAGE2_SPECS if enabled.get(spec.name, True))


async def build_stage2_plan(
    session: AsyncSession,
    projects: Sequence[Project],
    *,
    source: MetricSource,
    now: date,
    refresh: bool = False,
    windows: PointWindows | None = None,
) -> CollectPlan:
    """План шага 2: дорогие метрики только по переданным проектам.

    Кто попал в список, решает вызывающий (`classify.candidates.stage2_candidates`, а
    с Ф3 — классификация). Планировщик не выбирает кандидатов сам: иначе
    правило отбора оказалось бы в двух местах и разошлось бы.

    Схема выбирается по цене **на каждый endpoint**, и флага здесь нет:
    флаг шага 1 существует из-за Z6 — дыры в серии трафика, — а правило
    достоверности серии считает `max_gap_months` только по `org_traffic`.
    Разреженность подтверждающих метрик вердикту не мешает, запрещать нечего.

    Решения получаются противоположными на одном и том же периоде, и это
    следствие цены строки, а не свойство endpoint'ов: у `keywords-history`
    пять биллингуемых полей (строка 51) — 204 точками против 918 историей; у
    `refdomains-history` строка стоит 5, и минимум за запрос делает историю
    дешевле — 90 против 100.
    """
    return await build_plan(
        session,
        projects,
        stage2_specs(),
        source=source,
        now=now,
        refresh=refresh,
        windows=windows,
        mode="auto",
    )


async def build_case_plan(
    session: AsyncSession,
    projects: Sequence[Project],
    *,
    source: MetricSource,
    now: date,
    refresh: bool = False,
    windows: PointWindows | None = None,
) -> CollectPlan:
    """Ступень кейса: докупить то, что показывают, и только тем, у кого кейс будет.

    Отличие от шагов 1 и 2 — в том, кто решает схему. Там решала цена; здесь
    назначение данных: кривая позиций покупается серией, потому что кейс
    показывает кривую, хотя две точки дешевле (100 units против 399). Цена
    выбирает только там, где назначение допускает оба варианта — например у
    `traffic value`, который в кейсе живёт числом.

    Кто попал в список, решает вызывающий: проекты с вердиктом `good` или
    `medium` по действующей версии порогов. Планировщик не читает вердикты сам —
    контракт `layers` запрещает `collect` знать про `classify`.
    """
    return await build_plan(
        session,
        projects,
        STAGE3_SPECS,
        source=source,
        now=now,
        refresh=refresh,
        windows=windows,
        mode="auto",
    )


async def build_plan(
    session: AsyncSession,
    projects: Sequence[Project],
    specs: Sequence[EndpointSpec],
    *,
    source: MetricSource,
    now: date,
    refresh: bool = False,
    windows: PointWindows | None = None,
    mode: CollectSchemeMode = "history",
) -> CollectPlan:
    """План по набору endpoint'ов с учётом того, что уже куплено.

    `refresh=True` игнорирует кэш целиком — на случай, когда Ahrefs пересчитал
    историю задним числом. По умолчанию выключен: иначе экономия исчезает от
    одного забытого флага.
    """
    asked = windows or PointWindows()
    tasks: list[CollectTask] = []
    cached: list[CachedTask] = []
    choices: dict[tuple[int, str], SchemeChoice] = {}
    # Что уже заказано **в этом же плане** — по паре «домен + режим» и
    # endpoint'у. Кэш отвечает на вопрос «что куплено раньше», а этот реестр —
    # «что купит соседняя кампания того же сайта через три задачи отсюда».
    # Без него две кампании одного домена платят за общие месяцы дважды в
    # одном прогоне, и смета показывает эту двойную цену как норму (Z8). Страна в ключе (Z53).
    claimed: dict[tuple[str, str, str, str], set[date]] = {}
    waiting: list[NotStarted] = []
    for project in projects:
        # До выбора схемы: у такого проекта окно перевернулось бы (урок L26).
        if not_started(project.period_start, project.period_end, now):
            reason = not_started_reason(project.period_start, now)
            waiting.append(NotStarted(project_id=project.id, domain=project.domain, reason=reason))
            continue
        skip_reason = await _skip_reason(session, project, refresh=refresh)
        next_start = await cache.next_campaign_start(session, project)
        for spec in specs:
            choice = _choice_for(project, spec, asked, mode=mode, today=now, next_start=next_start)
            choices[(project.id, spec.name)] = choice
            if skip_reason is not None:
                cached.append(_cached(project, spec, skip_reason))
                continue
            planned, saved = await _tasks_for_spec(
                session, project, spec, choice, source=source, now=now, refresh=refresh
            )
            key = (project.domain, project.target_mode, ahrefs_country(project.geo), spec.name)
            planned, twin_saved = _drop_twin_months(
                project, spec, planned, claimed.setdefault(key, set())
            )
            tasks.extend(planned)
            cached.extend(saved)
            cached.extend(twin_saved)
    return CollectPlan(tasks=tasks, cached=cached, choices=choices, not_started=waiting)


def _drop_twin_months(
    project: Project,
    spec: EndpointSpec,
    planned: Sequence[CollectTask],
    claimed: set[date],
) -> tuple[list[CollectTask], list[CachedTask]]:
    """Выкинуть из задач месяцы, которые уже заказаны по тому же домену.

    Данные одни и те же: трафик домена за январь не зависит от того, в рамках
    какой кампании его спросили. Купленное раздаётся кампаниям после прогона
    (`cache.share_twin_points`), поэтому здесь месяц можно просто не заказывать.
    """
    kept: list[CollectTask] = []
    saved: list[CachedTask] = []
    for task in planned:
        window = task.request
        asked_months = months_of(window.date_from, window.date_to or window.date_from)
        left = [month for month in asked_months if month not in claimed]
        claimed.update(asked_months)
        if not left:
            saved.append(_cached(project, spec, "месяцы покупает другая кампания того же домена"))
            continue
        if len(left) == len(asked_months):
            kept.append(task)
            continue
        for span_from, span_to in month_spans(left):
            kept.append(
                CollectTask(
                    project_id=task.project_id,
                    domain=task.domain,
                    spec=task.spec,
                    request=replace(
                        window, date_from=span_from, date_to=span_end(span_to, window.date_to)
                    ),
                )
            )
    return kept, saved


def _choice_for(
    project: Project,
    spec: EndpointSpec,
    asked: PointWindows,
    *,
    mode: CollectSchemeMode,
    today: date,
    next_start: date | None,
) -> SchemeChoice:
    """Решение по паре «проект + endpoint».

    Схема применяется к каждому запросу отдельно, поэтому и считается отдельно:
    одно решение по сумме цен разных endpoint'ов было бы неправдой для каждого
    из них. На шаге 1 набор из одного endpoint'а, и разницы не видно; на шаге 2
    решения противоположны.

    Запас до старта работ складывается из двух слагаемых: сколько просят пороги
    (`pre_start_baseline_months` — расчёт baseline'а Ф3б) и сколько добавлено
    конфигом. Раньше три месяца брались безусловно и стоили 33 units на домен,
    а читателя у них не было ни одного.

    Окна копируются целиком (`replace`), меняется только запас: собранное поле за
    полем, окно молча теряло бы новые поля версии — сдвиг точки Б не дошёл бы до покупки (L33, L63).
    """
    lead = asked.baseline_months + config.ahrefs.history_lead_months
    return choose_scheme(
        period_start=project.period_start,
        period_end=project.period_end,
        spec=spec,
        windows=replace(asked, baseline_months=lead),
        max_history_months=config.ahrefs.max_history_months,
        # `needs_series` бьёт цену: данные, которые существуют ради кривой,
        # нельзя купить двумя точками, как бы дёшево это ни было.
        mode="history" if spec.needs_series else mode,
        today=today,
        next_start=next_start,
    )


async def _tasks_for_spec(
    session: AsyncSession,
    project: Project,
    spec: EndpointSpec,
    choice: SchemeChoice,
    *,
    source: MetricSource,
    now: date,
    refresh: bool,
) -> tuple[list[CollectTask], list[CachedTask]]:
    """Задачи одного endpoint'а по выбранной схеме, с учётом кэша.

    Кэш спрашивается по-разному, и это не непоследовательность, а следствие
    цены. У истории есть смысл сузить окно: цена растёт со строками. У окна
    точки — нет: запрос на один месяц и на четыре стоят одинаково (минимум 50),
    поэтому окно либо куплено целиком, либо покупается целиком заново.

    Купленным считается и хвост после конца работ, который Ahrefs вернул пустым
    (`collect/bought.py`, Z75): память читается раз на проект и endpoint и идёт во
    все три вопроса к кэшу. `refresh` обходит их все — купить заново.
    """
    tasks: list[CollectTask] = []
    cached: list[CachedTask] = []
    metrics = tuple(spec.metrics.values())
    tail = await bought.tail_of(session, project, metrics, source=source, refresh=refresh)
    for window in choice.windows:
        asked_window = window
        if spec.needs_series and not refresh:
            # Серия с дырой в середине «собрана» с точки зрения watermark: у
            # позиций после шага 2 есть первый и последний месяцы. Спрашиваем
            # по окну, иначе кривая молча останется из двух точек (урок L27).
            span = await cache.missing_span(
                session,
                project.id,
                metrics,
                source,
                window_from=window.date_from,
                window_to=window.date_to,
                tail=tail,
            )
            if span is None:
                cached.append(_cached(project, spec, "серия уже куплена целиком"))
                continue
            asked_window = Window(date_from=span[0], date_to=span_end(span[1], window.date_to))
        elif choice.scheme is CollectScheme.FULL_HISTORY and not refresh:
            known = await cache.coverage(session, project.id, metrics, source)
            date_from = cache.next_date_from(
                known,
                window_from=window.date_from,
                window_to=window.date_to,
                now=now,
                fresh=cache.is_fresh(known.fetched_at),
                tail=tail,
            )
            if date_from is None:
                cached.append(_cached(project, spec))
                continue
            asked_window = Window(date_from=date_from, date_to=window.date_to)
        elif not refresh and await cache.window_is_covered(
            session,
            project.id,
            metrics,
            source,
            window_from=window.date_from,
            window_to=window.date_to,
            now=now,
            tail=tail,
        ):
            cached.append(_cached(project, spec, f"окно {window.date_from:%Y-%m} уже куплено"))
            continue
        tasks.append(
            CollectTask(
                project_id=project.id,
                domain=project.domain,
                spec=spec,
                request=HistoryRequest(
                    target=project.domain,
                    mode=project.target_mode,
                    country=ahrefs_country(project.geo),
                    date_from=asked_window.date_from,
                    date_to=asked_window.date_to,
                    period_end=project.period_end,
                ),
            )
        )
    return tasks, cached


def _cached(project: Project, spec: EndpointSpec, reason: str | None = None) -> CachedTask:
    if reason is None:
        return CachedTask(project_id=project.id, domain=project.domain, spec=spec)
    return CachedTask(project_id=project.id, domain=project.domain, spec=spec, reason=reason)


async def _skip_reason(session: AsyncSession, project: Project, *, refresh: bool) -> str | None:
    """Причина не спрашивать домен вовсе, помимо «всё уже собрано».

    Пока такая причина одна: по домену уже получали пустую историю недавно.
    Без этой проверки молодой домен покупается заново каждым прогоном — данных
    он не даёт, а стоит столько же, сколько домен с данными.
    """
    if refresh:
        return None
    checked_at = await cache.empty_since(session, project)
    if not cache.empty_is_remembered(checked_at):
        return None
    when = checked_at.date().isoformat() if checked_at else "?"
    return f"{cache.REMEMBERED_EMPTY} {when} — повтор через {config.ahrefs.empty_retry_days} дн."
