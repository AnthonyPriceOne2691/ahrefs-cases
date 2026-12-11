"""Кэш серий: что уже куплено и до какого месяца.

Главный рычаг экономии проекта. Отличие от обычного кэша «текущего состояния»,
где TTL — компромисс между свежестью и ценой: наши данные историчны.
**Закрытый месяц не меняется никогда**, поэтому TTL по времени для него
бессмыслен; неполный текущий месяц живёт TTL порядка суток.

Отдельного хранилища нет: кэш — это вопрос к `MetricPoint`. Второе хранилище
означало бы два источника правды о том, за что уже заплачено, и при их
расхождении непонятно, какой прав, — а платим мы по второму.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import and_, func, literal, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ahrefs_cases import config
from ahrefs_cases.collect.measurement import not_started
from ahrefs_cases.collect.scheme import PointWindows, history_span
from ahrefs_cases.storage._enums import CASE_OUTCOMES, Metric, MetricSource, RunItemOutcome
from ahrefs_cases.storage.geo import ahrefs_country
from ahrefs_cases.storage.models.metric_point import MetricPoint
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run, RunItem

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Coverage:
    """До какой даты серия собрана и когда её последний раз трогали.

    `last_point` — **минимум** по метрикам endpoint'а, а не максимум: если
    `org_traffic` собран по май, а `org_cost` по апрель, докупать надо с апреля.
    Максимум оставил бы `org_cost` без мая навсегда — и дыра выглядела бы как
    отсутствие данных у Ahrefs.
    """

    last_point: date | None
    fetched_at: datetime | None

    @property
    def is_empty(self) -> bool:
        return self.last_point is None


async def next_campaign_start(session: AsyncSession, project: Project) -> date | None:
    """Начало следующей кампании того же сайта: там кончается измерение этой (M211).

    Ключ — тот же, что у переноса между кампаниями: домен, режим подсчёта и
    страна (Z15, Z53). Берётся **самое раннее** начало среди кампаний, начавшихся
    позже этой: месяцы после него мерили бы уже её работу, и обе кампании
    показали бы один и тот же рост. Ответ не зависит от порядка строк (L218).

    Спрашивают все, кто считает конец измерения (`scheme.measure`): план сбора,
    перенос между кампаниями, вердикт и сверка кейса — иначе купили бы одно, а
    мерили другое.
    """
    stmt = select(Project.period_start, Project.geo).where(
        Project.domain == project.domain,
        Project.target_mode == project.target_mode,
        Project.id != project.id,
        Project.period_start > project.period_start,
    )
    country = ahrefs_country(project.geo)
    starts = [
        start
        for start, geo in (await session.execute(stmt)).all()
        if ahrefs_country(geo) == country
    ]
    return min(starts, default=None)


async def share_twin_points(
    session: AsyncSession,
    projects: Sequence[Project],
    *,
    source: MetricSource,
    windows: PointWindows,
    today: date,
) -> int:
    """Перенести проекту месяцы, уже купленные по тому же домену и режиму.

    Один сайт может вестись двумя кампаниями — агентство заводит их отдельными
    строками, и проект опознаётся тройкой `(домен, режим, начало периода)`. Это
    правильно: кампании сравнивают между собой. Но ряды лежат в `metric_points`
    с `project_id`, и кэш «закрытый месяц неизменяем» смотрел только на свой
    проект: перекрывающиеся месяцы второй кампании покупались **по второму
    разу** — по истории за каждую лишнюю покупку (Z8).

    Данные при этом одни и те же: трафик домена за январь не зависит от того,
    в рамках какой кампании его спросили. Поэтому месяц не покупается заново, а
    **переносится** — бесплатно, запросом к своей же базе.

    Переносится только то, что лежит **внутри отрезка этого проекта**
    (`scheme.history_span`). Копировать всё подряд нельзя: кампания двухлетней
    давности растянула бы серию назад, между ней и нынешней зияла бы дыра в
    полтора года, и правило достоверности серии объявило бы «данных не хватает»
    там, где всё в порядке.

    Возвращает число перенесённых точек — прогон печатает его в отчёте: молчать
    об экономии нельзя, иначе первый же вопрос «почему второй прогон дешевле»
    останется без ответа.
    """
    shared = 0
    for project in projects:
        # Мерить нечего — и переносить нечего: окно перевернулось бы (L26).
        if not_started(project.period_start, project.period_end, today):
            continue
        span = history_span(
            period_start=project.period_start,
            period_end=project.period_end,
            windows=windows,
            max_history_months=config.ahrefs.max_history_months,
            today=today,
            next_start=await next_campaign_start(session, project),
        )
        twins = (
            select(Project.id)
            .where(
                Project.domain == project.domain,
                Project.target_mode == project.target_mode,
                Project.id != project.id,
            )
            .scalar_subquery()
        )
        # `DISTINCT ON` берёт свежую копию месяца, если кампаний больше двух:
        # без него один и тот же месяц пришёл бы в INSERT дважды.
        # Только месяцы, купленные **по той же стране**: трафик сайта в США — не его
        # трафик в Германии, и кампания по DE с месяцами кампании по US показала бы
        # цифры чужой страны (Z53). Другая страна — свои покупки.
        source_rows = (
            select(
                literal(project.id).label("project_id"),
                MetricPoint.metric,
                MetricPoint.point_date,
                MetricPoint.value,
                MetricPoint.source,
                MetricPoint.country,
                MetricPoint.fetched_at,
            )
            .where(
                MetricPoint.project_id.in_(twins),
                MetricPoint.source == source,
                MetricPoint.country == ahrefs_country(project.geo),
                MetricPoint.point_date >= span.date_from,
                MetricPoint.point_date <= span.date_to,
            )
            .ext(distinct_on(MetricPoint.metric, MetricPoint.point_date))
            .order_by(
                MetricPoint.metric,
                MetricPoint.point_date,
                MetricPoint.fetched_at.desc(),
            )
        )
        stmt = pg_insert(MetricPoint).from_select(
            ["project_id", "metric", "point_date", "value", "source", "country", "fetched_at"],
            source_rows,
        )
        # Уже лежащая точка не трогается: она наша, и `fetched_at` у неё честный.
        # `returning(id)` вместо `rowcount`: у асинхронного драйвера счётчик
        # строк типизирован как отсутствующий, а нам нужно назвать число в
        # отчёте — «сколько месяцев не купили заново» это и есть сэкономленное.
        inserted = await session.execute(
            stmt.on_conflict_do_nothing(constraint="uq_metric_point_identity").returning(
                MetricPoint.id
            )
        )
        shared += len(inserted.all())
    if shared:
        logger.info("collect_points_shared", extra={"points": shared, "source": source.value})
    return shared


async def coverage(
    session: AsyncSession,
    project_id: int,
    metrics: Sequence[Metric],
    source: MetricSource,
) -> Coverage:
    """Что уже есть в базе по этим метрикам этого проекта."""
    if not metrics:
        return Coverage(last_point=None, fetched_at=None)

    stmt = (
        select(
            MetricPoint.metric,
            func.max(MetricPoint.point_date).label("last_point"),
            func.max(MetricPoint.fetched_at).label("fetched_at"),
        )
        .where(
            MetricPoint.project_id == project_id,
            MetricPoint.metric.in_(list(metrics)),
            MetricPoint.source == source,
        )
        .group_by(MetricPoint.metric)
    )
    rows = (await session.execute(stmt)).all()
    if len(rows) < len(set(metrics)):
        # Хотя бы одной метрики нет вовсе — считать серию собранной нельзя.
        return Coverage(last_point=None, fetched_at=None)

    return Coverage(
        last_point=min(row.last_point for row in rows),
        fetched_at=max(row.fetched_at for row in rows),
    )


REMEMBERED_EMPTY = "истории нет, проверено"
"""Начало причины, с которой прогон берёт пустоту из памяти (`plan._skip_reason`).

Такой исход — `ok`, но проверкой он не является: в подсчёт подтверждений он не
входит, и время последней проверки берётся мимо него. Засчитай его как «собрано» —
он рвёт цепочку «нет данных» подряд, и следующий прогон покупает пустоту заново
(Z33: память держалась один прогон из трёх). Засчитай его проверкой — каждый
прогон из памяти продлевал бы её бесконечно."""

TAIL_EMPTY = "после конца работ у Ahrefs строк нет"
"""Причина `ok`: запрос, начатый после конца работ, вернул пусто (`collect/fetch.py`, Z75).

Не «нет данных» — пусто только после кампании (L13, L130) — и не проверка домена: в подсчёте
подтверждений пропускается, как `REMEMBERED_EMPTY` (`empty_since`)."""


async def empty_since(session: AsyncSession, project: Project) -> datetime | None:
    """Когда по проекту последний раз получили пустую историю — если это
    по-прежнему его последний известный исход.

    Зачем отдельный вопрос: домен без данных не оставляет ни одной точки, и
    обычный кэш о нём не знает ничего. Без этой памяти десять молодых доменов
    в списке покупают одну и ту же пустоту каждый месяц.

    Берутся **последние** `RunItem` проекта: память включается только после
    `AHREFS_EMPTY_CONFIRMATIONS` пустых ответов подряд. Одного мало — так же
    выглядят опечатка в домене и расхождение формы ответа с нашей спекой, и
    поверить с первого раза значит замолчать проблему на месяц. Если после
    пустых ответов домен успели собрать, память не действует вовсе.

    Исходы, взятые из самой памяти (`REMEMBERED_EMPTY`), и пустой хвост после конца работ
    (`TAIL_EMPTY`) пропускаются: они не проверки домена, и срок отсчитывается от последнего
    настоящего запроса. Хвост рвал бы цепочку пустого домена, собранного двумя точками; домен с
    историей он не глушит. Исходы сборки кейсов (`CASE_OUTCOMES`) — тоже: Ahrefs она не
    спрашивает, а судьбу пишет каждому проекту, пустому домену тоже, и «вердикта нет» после двух
    «нет данных» рвало бы цепочку — следующий сбор покупал бы пустоту заново.

    Строки удалённых проектов того же домена считаются тоже: удаление обнуляет
    их `project_id`, и проект, загруженный заново, покупал бы пустоту и
    подтверждал её дважды заново (Z40). Живые кампании сайта памятью не
    делятся — у каждой она своя, как прежде.
    """
    needed = config.ahrefs.empty_confirmations
    not_checks = (RunItem.outcome == RunItemOutcome.OK) & or_(
        RunItem.reason.startswith(REMEMBERED_EMPTY, autoescape=True), RunItem.reason == TAIL_EMPTY
    )
    stmt = (
        select(RunItem.outcome, Run.finished_at)
        .join(Run, Run.id == RunItem.run_id)
        .where(
            or_(
                RunItem.project_id == project.id,
                and_(RunItem.project_id.is_(None), RunItem.raw_domain == project.domain),
            ),
            ~not_checks,
            RunItem.outcome.not_in(CASE_OUTCOMES),
        )
        .order_by(RunItem.id.desc())
        .limit(needed)
    )
    rows = (await session.execute(stmt)).all()
    if len(rows) < needed:
        return None
    if any(row.outcome is not RunItemOutcome.SKIPPED_NO_DATA for row in rows):
        return None
    finished_at: datetime | None = rows[0].finished_at
    return finished_at


def empty_is_remembered(checked_at: datetime | None, now: datetime | None = None) -> bool:
    """Ещё действует ли память о пустом ответе."""
    if checked_at is None or config.ahrefs.empty_retry_days == 0:
        return False
    moment = now or datetime.now(UTC)
    return moment - checked_at < timedelta(days=config.ahrefs.empty_retry_days)


async def window_is_covered(
    session: AsyncSession,
    project_id: int,
    metrics: Sequence[Metric],
    source: MetricSource,
    *,
    window_from: date,
    window_to: date,
    now: date,
    tail: Collection[date],
) -> bool:
    """Куплено ли окно целиком. Решение по окну **бинарное**, и это не упрощение.

    Для истории есть смысл в инкрементальном `date_from` (`next_date_from`): там
    цена растёт со строками, и докупить три месяца дешевле, чем девятнадцать. Для
    окна точки это неверно: запрос на один месяц и на четыре стоит одинаково —
    50 units, минимум за запрос. Значит частично покрытое окно надо покупать
    целиком: экономии от сужения нет, а дыра внутри окна сдвинула бы точку.

    Watermark (`coverage`) здесь не годится принципиально. Он хранит **одну**
    границу «собрано по такой-то месяц», а в схеме «две точки» собраны два
    разъединённых окна: watermark от точки Б объявил бы купленным и всё, что
    между ними, и окно точки А не купили бы никогда. Поэтому вопрос задаётся
    по конкретному окну, а не по проекту.

    Текущий (незакрытый) месяц внутри окна учитывается тем же правилом, что в
    `next_date_from`: окно считается покрытым, только если данные свежее TTL.

    Месяцы `tail` — хвост после конца работ, который запрос уже захватил
    (`collect/bought.py`, Z75): они куплены и без строки, и строк за них окно не ждёт.
    Пустого ряда память не заменяет: «уже куплено» рвало бы цепочку пустого домена (Z33).
    """
    if not metrics:
        return False

    months = _months_range(window_from, window_to)
    in_tail = [month for month in months if month in tail]
    stmt = (
        select(
            MetricPoint.metric,
            func.count(func.distinct(MetricPoint.point_date)).label("months"),
            func.max(MetricPoint.fetched_at).label("fetched_at"),
        )
        .where(*_in_window(project_id, metrics, source, window_from, window_to))
        .where(MetricPoint.point_date.not_in(in_tail))
        .group_by(MetricPoint.metric)
    )
    rows = (await session.execute(stmt)).all()
    expected = len(months) - len(in_tail)
    if expected and (len(rows) < len(set(metrics)) or any(row.months < expected for row in rows)):
        return False
    if not expected and (await coverage(session, project_id, metrics, source)).is_empty:
        return False
    if window_to <= closed_through(now):
        return True
    return bool(rows) and is_fresh(min(row.fetched_at for row in rows))


def _in_window(
    project_id: int,
    metrics: Sequence[Metric],
    source: MetricSource,
    window_from: date,
    window_to: date,
) -> list[ColumnElement[bool]]:
    """Условие «точки этого проекта по этим метрикам внутри окна».

    Вынесено, потому что два вопроса к окну — «куплено ли целиком» и «чего не
    хватает» — задаются одним и тем же фильтром. Гейт копипаста поймал их на
    второй же функции; две копии условия разошлись бы при добавлении любого
    нового измерения (скажем, страны).
    """
    return [
        MetricPoint.project_id == project_id,
        MetricPoint.metric.in_(list(metrics)),
        MetricPoint.source == source,
        MetricPoint.point_date >= window_from,
        MetricPoint.point_date <= window_to,
    ]


async def missing_span(
    session: AsyncSession,
    project_id: int,
    metrics: Sequence[Metric],
    source: MetricSource,
    *,
    window_from: date,
    window_to: date,
    tail: Collection[date],
) -> tuple[date, date] | None:
    """Какой отрезок окна не куплен. `None` — куплено всё.

    Существует из-за L27 и ступени кейса. После шага 2 у позиций есть первые и
    последние месяцы периода, а середины нет. `coverage` вернёт watermark по
    **последнему** месяцу, `next_date_from` скажет «докупать нечего», и кривая
    так и останется из двух точек — молча, потому что формально серия
    «собрана по декабрь».

    Возвращается **непрерывный** отрезок от первого недостающего месяца до
    последнего, даже если внутри что-то есть. Это сознательно дороже точного
    набора дыр: при построчном биллинге лишний месяц стоит одну строку, а
    дробление на отдельные запросы упирается в минимум 50 units за каждый — то
    есть выходит дороже на любом реалистичном числе дыр.

    Месяцы `tail` — купленный хвост после конца работ (`collect/bought.py`, Z75):
    строк за них нет, но и докупать их нечего.
    """
    if not metrics:
        return None

    stmt = (
        select(MetricPoint.point_date)
        .where(*_in_window(project_id, metrics, source, window_from, window_to))
        .group_by(MetricPoint.point_date)
        .having(func.count(func.distinct(MetricPoint.metric)) >= len(set(metrics)))
    )
    present = {row.point_date for row in (await session.execute(stmt)).all()}.union(tail)
    missing = [month for month in _months_range(window_from, window_to) if month not in present]
    if not missing:
        return None
    return missing[0], missing[-1]


def _months_range(window_from: date, window_to: date) -> list[date]:
    """Месяцы окна, по первым числам."""
    months: list[date] = []
    cursor = _month_start(window_from)
    last = _month_start(window_to)
    while cursor <= last:
        months.append(cursor)
        cursor = _next_month(cursor)
    return months


def closed_through(now: date) -> date:
    """Последний месяц, который считается окончательным.

    Все месяцы до текущего календарного. Граница считается от `now`,
    переданного параметром: `date.today()` внутри сделал бы поведение
    непроверяемым иначе как подкруткой системных часов.

    Оговорка честная: закрыт ли месяц с точки зрения самого Ahrefs — вопрос к
    живому ключу (Ф7). До тех пор правило календарное.
    """
    return date(now.year, now.month, 1) - timedelta(days=1)


def is_fresh(fetched_at: datetime | None, now: datetime | None = None) -> bool:
    """Свежа ли последняя загрузка по TTL текущего месяца."""
    if fetched_at is None:
        return False
    moment = now or datetime.now(UTC)
    return moment - fetched_at < timedelta(hours=config.ahrefs.current_month_ttl_hours)


def next_date_from(
    known: Coverage,
    *,
    window_from: date,
    window_to: date,
    now: date,
    fresh: bool,
    tail: Collection[date],
) -> date | None:
    """С какого месяца докупать историю. `None` — не докупать вовсе.

    Три случая, и они разные по деньгам:

    1. в базе пусто → берём всё окно;
    2. собрано по закрытый месяц включительно → берём со следующего месяца;
    3. собран и текущий месяц → перезапрашиваем **только его**, и только если
       истёк TTL: текущий месяц меняется, но не ежеминутно.

    Купленный хвост после конца работ (`tail`, `collect/bought.py`, Z75) — граница
    наравне с последней строкой: месяц, который запрос захватил, а Ahrefs не знает,
    второй раз не покупается. Месяцы хвоста — первыми числами: последний закрытый
    месяц днём своего конца не прошёл бы сравнение с `closed` и покупался бы снова.
    Пустой базы хвост не заменяет — домен без строк спрашивается заново (Z33).
    """
    if known.is_empty or known.last_point is None:
        return window_from

    last = max([known.last_point, *tail])
    closed = closed_through(now)
    if last < closed:
        candidate = _next_month(last)
    elif fresh:
        return None
    else:
        candidate = _month_start(last)

    if candidate > window_to:
        return None
    return max(candidate, window_from)


def _month_start(anchor: date) -> date:
    return date(anchor.year, anchor.month, 1)


def _next_month(anchor: date) -> date:
    total = anchor.year * 12 + anchor.month  # +1 месяц с нулевой базы
    return date(total // 12, total % 12 + 1, 1)
