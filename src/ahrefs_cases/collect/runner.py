"""Прогон сбора: какие проекты, по какому плану, с каким журналом.

Открывает прогон или продолжает открытый кнопкой, строит план ступени (шаг 1,
шаг 2, данные под кейс), сверяет смету с квотой и отдаёт задачи
`collect/execute.py`. Купленное не покупается второй раз: закрытые месяцы и
общие месяцы кампаний — `collect/cache.py`, один запрос на два прогона по одному
домену — `collect/single_flight.py`.

Ошибка одного домена не останавливает прогон. Останавливать сотню доменов из-за
одного — то же самое, что не собрать ничего, а причина остаётся в `RunItem`.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from typing import TypedDict, Unpack

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ahrefs_cases.collect.budget import (
    record_cached,
    reserve,
    reserved_units,
    run_saved,
    run_spend,
    uncounted_spend,
)
from ahrefs_cases.collect.cache import share_twin_points
from ahrefs_cases.collect.execute import execute_tasks
from ahrefs_cases.collect.factory import build_provider, build_quota
from ahrefs_cases.collect.plan import (
    build_case_plan,
    build_stage1_plan,
    build_stage2_plan,
)
from ahrefs_cases.collect.provider import AhrefsProvider
from ahrefs_cases.collect.quota import QuotaSource, preflight
from ahrefs_cases.collect.run_journal import (
    ACTIVE_STATUSES,
    CASE_DATA,
    STAGE1,
    STAGE2,
    add_item,
    count_outcome,
    failure_reason,
    finish_run,
    open_run,
    reject_run,
    start_run,
    system_user,
)
from ahrefs_cases.collect.run_reaper import reap_stale_runs
from ahrefs_cases.collect.run_report import RunReport
from ahrefs_cases.collect.scheme import PointWindows
from ahrefs_cases.storage._enums import RunItemOutcome, RunStatus
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.run import Run, RunItem

logger = logging.getLogger(__name__)

claimed_runs: ContextVar[set[int] | None] = ContextVar("claimed_runs", default=None)
"""Прогоны, старт которых зафиксировала текущая доставка задания."""


@dataclass(frozen=True, slots=True)
class RunOptions:
    """Параметры прогона: что уточняет вызывающий, а не конфиг.

    Одним объектом, а не пятью аргументами: у `_execute_run` их стало девять, и
    гейт сложности остановил поставку — справедливо. Девять позиций в сигнатуре
    читаются только по имени, и первая же перепутанная пара (`refresh`/`stage`)
    была бы тихой: типы у них разные, а вот `now`/`windows` уже нет.

    `now` параметром, потому что от него зависит граница закрытого месяца, и
    тест не должен подкручивать системные часы. `windows` — окна точек из
    активной версии порогов: контракт `layers` запрещает `collect` знать про
    `classify`, поэтому их передаёт тот, кто читает пороги.
    """

    now: date | None = None
    refresh: bool = False
    quota: QuotaSource | None = None
    windows: PointWindows | None = None
    stage: int = 1


_PLAN_BUILDERS = {1: build_stage1_plan, 2: build_stage2_plan, 3: build_case_plan}
"""Ступень прогона → построитель плана.

Таблицей, а не лестницей `if`: ступеней стало три, и четвёртая (если появится)
не должна требовать правки тела прогона."""


async def collect_projects(
    session: AsyncSession,
    projects: Sequence[Project],
    provider: AhrefsProvider | None = None,
    *,
    now: date | None = None,
    refresh: bool = False,
    quota: QuotaSource | None = None,
    windows: PointWindows | None = None,
    run: Run | None = None,
) -> RunReport:
    """Собрать шаг 1 по списку проектов. Провайдер — из конфига, если не задан.

    `run` передаётся, когда прогон уже открыт снаружи — так делает API: строку
    создаёт обработчик запроса, потому что только он знает, **кто** нажал
    кнопку. Без этого все прогоны записывались бы на системного пользователя.

    `now` параметром: от него зависит граница закрытого месяца, и тест не должен
    подкручивать системные часы, чтобы её проверить.

    `windows` — окна точек из активной версии порогов. Приходят сверху, потому
    что контракт `layers` запрещает `collect` знать про `classify`; кто читает
    пороги, тот и передаёт (`scripts/run_collect.py`). Без них покупается
    бесплатный максимум под минимальную стоимость запроса.
    """
    engine = provider or build_provider()
    # До открытия своего прогона подметаем чужие зависшие: их резервы units
    # иначе занимают квоту вечно (паттерн CRM, см. `run_reaper`). Место
    # временное — с появлением сметы в этой же поставке вызов переедет в
    # preflight, туда, где результат нужен.
    await reap_stale_runs(session)
    if run is None:
        user = await system_user(session)
        run = await open_run(
            session, started_by=user.id, projects_total=len(projects), stage=STAGE1
        )
    # Коммит сразу: до него строки прогона не существует ни для другого
    # процесса (а его резерв обязан быть виден чужой смете), ни для реапера.
    await session.commit()

    claims = claimed_runs.get()
    if claims is None:
        claims = set()
    try:
        return await _execute_run(
            session,
            engine,
            run,
            projects,
            RunOptions(now=now, refresh=refresh, quota=quota, windows=windows),
            claims,
        )
    except Exception as exc:
        # Широко и с логом: любая ошибка вне задач (база, запись, финализация)
        # обязана закрыть прогон статусом, иначе строка навсегда останется в
        # `running` и её резерв — в чужой смете. Исключение после этого летит
        # дальше: проглотить его значило бы соврать вызывающему успехом.
        logger.exception("collect_run_crashed", extra={"run_id": run.id})
        await _fail_run(session, run, exc, owned=run.id in claims)
        raise


class DuplicateRunReport(RunReport):
    """Повторная доставка. Исполнитель не получил права завершать прогон."""


def _duplicate_report(run: Run) -> DuplicateRunReport:
    logger.warning(
        "collect_run_duplicate",
        extra={"run_id": run.id, "status": run.status.value},
    )
    return DuplicateRunReport(
        run_id=run.id,
        status=run.status.value,
        projects_total=run.projects_total,
        projects_ok=run.projects_ok,
        projects_skipped=0,
        projects_failed=run.projects_failed,
        projects_aborted=0,
        units_estimated=run.units_estimated,
        error=run.error,
    )


async def _still_active(session: AsyncSession, run: Run) -> bool:
    """Перечитать строку под блокировкой до ближайшей записи статуса."""
    current = await session.get(Run, run.id, populate_existing=True, with_for_update=True)
    return current is not None and current.status in ACTIVE_STATUSES


async def _execute_run(
    session: AsyncSession,
    engine: AhrefsProvider,
    run: Run,
    projects: Sequence[Project],
    options: RunOptions,
    claims: set[int],
) -> RunReport:
    """Тело прогона. Вынесено, чтобы перехват выше читался одной страницей."""
    # Быстрый отказ до переноса точек и проверки квоты. Окончательное решение
    # принимается под блокировкой после расчёта сметы.
    current = await session.get(Run, run.id, populate_existing=True)
    if current is None or current.status is not RunStatus.QUEUED:
        await session.commit()
        return _duplicate_report(run)
    build = _PLAN_BUILDERS[options.stage]
    today = options.now or date.today()  # noqa: DTZ011 — календарная граница месяца
    # До плана, а не после: перенос отдаёт проекту месяцы, уже купленные другой
    # кампанией того же домена, и планировщик после этого их не заказывает.
    # Порядок здесь и есть вся экономия (Z8).
    shared = await share_twin_points(
        session,
        projects,
        source=engine.source,
        windows=options.windows or PointWindows(),
        today=today,
    )
    plan = await build(
        session,
        projects,
        source=engine.source,
        now=today,
        refresh=options.refresh,
        windows=options.windows,
    )
    estimate = plan.estimated_units()
    scheme = plan.scheme_breakdown()

    state = await preflight(
        options.quota or build_quota(),
        needed=estimate,
        reserved=await reserved_units(session),
        uncounted=await uncounted_spend(session),
    )
    # Две доставки могут одновременно пройти preflight. Блокировка строки
    # сохраняется до фиксации старта вместе с единственным резервом.
    current = await session.get(Run, run.id, populate_existing=True, with_for_update=True)
    if current is None or current.status is not RunStatus.QUEUED:
        await session.commit()
        return _duplicate_report(run)
    if options.stage == 2:
        run.projects_total = len(projects)
    if not state.may_start:
        await reject_run(session, run, state.reason)
        logger.warning("collect_run_rejected", extra={"run_id": run.id, "reason": state.reason})
        await session.commit()
        return RunReport(
            run_id=run.id,
            status=run.status.value,
            projects_total=run.projects_total,
            projects_ok=0,
            projects_skipped=0,
            projects_failed=0,
            projects_aborted=0,
            points_written=0,
            units_spent=0,
            units_estimated=estimate,
            error=run.error,
        )

    # Смета пишется в саму строку прогона, а не только в резерв: журнал
    # показывает «смета → факт», и без этого поля он печатал бы ноль у каждого
    # прогона — то есть колонку, которая всегда врёт. Резерв живёт в журнале
    # units и тает вместе с прогоном, а это число остаётся его характеристикой.
    run.units_estimated = estimate
    await reserve(session, run.id, estimate)
    await start_run(session, run)
    await session.commit()
    claims.add(run.id)

    for skipped in plan.cached:
        await record_cached(session, run.id, skipped.spec.name, skipped.domain)
        await add_item(
            session,
            run,
            project_id=skipped.project_id,
            raw_domain=skipped.domain,
            outcome=RunItemOutcome.OK,
            reason=skipped.reason,
        )
    for waiting in plan.not_started:
        await add_item(
            session,
            run,
            project_id=waiting.project_id,
            raw_domain=waiting.domain,
            outcome=RunItemOutcome.SKIPPED_NOT_STARTED,
            reason=waiting.reason,
        )
    await session.commit()

    points = await execute_tasks(session, engine, run, plan.tasks)

    # После сбора — второй перенос: кампания, чьи месяцы купила соседняя, свои
    # ряды получает только теперь. Без него экономия превращалась бы в дыру:
    # запрос не сделан, данных нет, и вердикт объявил бы «не хватает данных».
    spread = await share_twin_points(
        session,
        projects,
        source=engine.source,
        windows=options.windows or PointWindows(),
        today=today,
    )
    # Купленные точки уже сохранены в execute_tasks. Перенос и итог видны
    # одновременно. При обрыве до коммита прогон остаётся доступен реаперу.
    requests = len(plan.tasks)
    if await _still_active(session, run):
        await finish_run(session, run)
    else:
        # Ответы уже отправленных запросов сохраняются и после остановки.
        # Причина, время завершения и статус остаются у закрывшего прогон.
        run.units_actual = await run_spend(session, run.id)
        completed = select(func.count()).where(RunItem.run_id == run.id)
        requests = int((await session.execute(completed)).scalar_one())
        requests -= len(plan.cached) + len(plan.not_started)
        requests -= await count_outcome(session, run.id, RunItemOutcome.SKIPPED_ABORTED)
    await session.commit()

    return RunReport(
        run_id=run.id,
        status=run.status.value,
        projects_total=run.projects_total,
        projects_ok=run.projects_ok,
        projects_skipped=await count_outcome(session, run.id, RunItemOutcome.SKIPPED_NO_DATA)
        + await count_outcome(session, run.id, RunItemOutcome.SKIPPED_NOT_STARTED),
        projects_aborted=await count_outcome(session, run.id, RunItemOutcome.SKIPPED_ABORTED),
        tasks_total=len(plan.tasks) + len(plan.cached),
        scheme_lines=tuple(scheme.as_lines()),
        cost_per_100=scheme.per_100_urls(run.projects_total),
        projects_failed=run.projects_failed,
        points_written=points,
        units_spent=await run_spend(session, run.id),
        units_estimated=estimate,
        requests_made=requests,
        error=run.error,
        requests_saved=await run_saved(session, run.id),
        points_shared=shared + spread,
    )


class StageArgs(TypedDict, total=False):
    """Что уточняет вызывающий у шага 2 и ступени кейса — одно на обе.

    Отдельным словарём, а не повтором в двух сигнатурах: две копии одних и тех
    же четырёх параметров разошлись бы при первой правке, и гейт копипаста это
    справедливо ловит (24.09.2026).
    """

    now: date | None
    refresh: bool
    quota: QuotaSource | None
    windows: PointWindows | None


async def collect_stage2(
    session: AsyncSession,
    project_ids: Sequence[int],
    provider: AhrefsProvider | None = None,
    *,
    run: Run | None = None,
    **args: Unpack[StageArgs],
) -> RunReport:
    """Шаг 2 воронки: дорогие метрики только по переданным проектам.

    Список кандидатов приходит **снаружи** — от `classify.candidates.stage2_candidates`,
    а с Ф3 от классификации. Здесь механизм, а не критерий: правило отбора,
    оказавшись и тут, и там, разошлось бы при первой же правке порогов.

    `run` — прогон, уже открытый API: как у шага 1, только обработчик запроса
    знает, кто нажал кнопку.
    """
    return await _run_by_ids(session, project_ids, provider, RunOptions(stage=2, **args), run=run)


async def collect_case_data(
    session: AsyncSession,
    project_ids: Sequence[int],
    provider: AhrefsProvider | None = None,
    *,
    started_by: int | None = None,
    job_key: str = "",
    **args: Unpack[StageArgs],
) -> RunReport:
    """Ступень кейса: докупить кривую позиций и стоимость трафика.

    Только тем, у кого кейс будет: список приходит снаружи — проекты с вердиктом
    `good` или `medium`. Сбор не читает вердикты сам, потому что контракт слоёв
    запрещает `collect` знать про `classify`.

    `started_by` — автор нажатия, когда ступень идёт следом за шагом 2 из
    интерфейса: своя строка журнала, но записана на того же человека.
    """
    options = RunOptions(stage=3, **args)
    return await _run_by_ids(
        session, project_ids, provider, options, started_by=started_by, job_key=job_key
    )


async def _run_by_ids(
    session: AsyncSession,
    project_ids: Sequence[int],
    provider: AhrefsProvider | None,
    options: RunOptions,
    *,
    run: Run | None = None,
    started_by: int | None = None,
    job_key: str = "",
) -> RunReport:
    """Прогон по списку id: открыть, выполнить, не потерять статус при ошибке.

    Общее тело шага 2 и ступени кейса. Порознь они отличались только номером
    ступени, и гейт копипаста поймал это на второй же ступени — справедливо:
    две копии открытия прогона разошлись бы при первой правке реапера.

    Открытый снаружи `run` продолжается, а не дублируется: иначе нажатие
    кнопки оставляло бы в журнале две строки — пустую от человека и полную от
    системного пользователя.
    """
    engine = provider or build_provider()
    await reap_stale_runs(session)
    projects = list(
        (await session.execute(select(Project).where(Project.id.in_(list(project_ids)))))
        .scalars()
        .all()
    )
    if run is None:
        author = started_by if started_by is not None else (await system_user(session)).id
        stage = STAGE2 if options.stage == 2 else CASE_DATA
        run = await open_run(
            session, started_by=author, projects_total=len(projects), stage=stage, job_key=job_key
        )
    await session.commit()

    claims = claimed_runs.get()
    if claims is None:
        claims = set()
    try:
        return await _execute_run(session, engine, run, projects, options, claims)
    except Exception as exc:
        logger.exception("collect_run_crashed", extra={"run_id": run.id, "stage": options.stage})
        await _fail_run(session, run, exc, owned=run.id in claims)
        raise


async def collect_all(
    session: AsyncSession,
    provider: AhrefsProvider | None = None,
    *,
    now: date | None = None,
    refresh: bool = False,
    quota: QuotaSource | None = None,
    windows: PointWindows | None = None,
    only: Collection[str] | None = None,
) -> RunReport:
    """Прогон по проектам базы — то, что делает CLI.

    `only` сужает список до названных доменов. Без него берутся **все** проекты,
    и в живом режиме это ловушка: на стенде рядом с боевым списком лежат
    отладочные проекты, и прогон уходит за ними в Ahrefs. Найдено исполнением
    12.09.2026 — прогон на пять доменов собрал шестнадцать, и часть «выдуманных»
    доменов оказалась настоящими сайтами.

    Фоновая задача сюда не ходит: ей нужно продолжить **уже открытый** прогон,
    и она зовёт `collect_projects` напрямую. Повторять здесь весь список
    параметров ради одного `run` значило бы развести две одинаковые сигнатуры —
    гейт копипаста поймал это в первой же попытке (урок L29).
    """
    statement = select(Project)
    if only is not None:
        statement = statement.where(Project.domain.in_(list(only)))
    projects = (await session.execute(statement)).scalars().all()
    if only is not None:
        # Сверяются **домены**, а не количества: у одного сайта может быть
        # несколько кампаний, и «просили 3, нашли 4» — это норма, а не пропажа.
        # Счёт по длине списков падал ровно на таком случае, и падал молча: в
        # сообщении не оказывалось ни одного имени (Z15).
        missing = sorted(set(only) - {project.domain for project in projects})
        if missing:
            # Молча собрать меньше названного — худший исход: человек решит, что
            # прогон сделан, а половина списка осталась без данных.
            message = f"в базе нет проектов: {', '.join(missing)}"
            raise ValueError(message)
    return await collect_projects(
        session, list(projects), provider, now=now, refresh=refresh, quota=quota, windows=windows
    )


async def _fail_run(session: AsyncSession, run: Run, exc: Exception, *, owned: bool) -> None:
    """Закрыть прогон как упавший, не потеряв причину.

    Откат обязателен: сессия после ошибки в транзакции не примет ни одной
    записи, и попытка сохранить статус упала бы второй ошибкой, затерев первую.
    Уже собранное при этом не теряется — оно зафиксировано чекпойнтами.
    """
    run_id = run.id
    try:
        await session.rollback()
        # Откат сбрасывает загруженные атрибуты даже при expire_on_commit=False.
        await session.refresh(run)
        if await _still_active(session, run) and (owned or run.status is RunStatus.QUEUED):
            await finish_run(session, run, error=failure_reason(exc))
        await session.commit()
    except SQLAlchemyError:
        # База недоступна совсем: статус сохранить нечем. Прогон останется в
        # `running` и его подметёт реапер — ради этого случая он и написан.
        logger.exception("collect_run_status_not_saved", extra={"run_id": run_id})
