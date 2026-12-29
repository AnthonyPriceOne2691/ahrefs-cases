"""Библиотека кейсов, скачивание файла и выдача пачки.

Файл лежит на диске, в базе — путь и контрольная сумма. Поэтому «кейс есть» и
«файл есть» это два разных вопроса, и ответ на второй бывает отрицательным:
каталог выгрузки переносят и чистят. Пустой ответ с кодом 200 в этом случае
неотличим от «кейса нет» — отдаём `404` (тот же класс, что урок L1).

Пачка ZIP — выход сервиса по ТЗ, и до этой поставки забрать её можно было
только с диска сервера. У пачки нет своей строки в базе: она собирается
прогоном и переписывается следующей сборкой того же дня. Поэтому свежая
пачка ищется по каталогу выгрузки — это единственное место, где она есть.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from zipfile import ZIP_DEFLATED, ZipFile

import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask
from starlette.types import Receive, Scope, Send

from ahrefs_cases import config
from ahrefs_cases.api.deps import SessionDep, require_right
from ahrefs_cases.api.schemas import MAX_PAGE, CaseRow, PackView
from ahrefs_cases.cases import store
from ahrefs_cases.cases.freshness import case_mismatch, missing_publication_warning
from ahrefs_cases.classify.rulesets import active_ruleset
from ahrefs_cases.export.archive import newest_pack
from ahrefs_cases.export.pdf_renderer import unique_name
from ahrefs_cases.export.removal import PackCheck, check_pack
from ahrefs_cases.storage.models.case import Case, CaseArtifact
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.verdict import Verdict

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/cases",
    tags=["cases"],
    dependencies=[Depends(require_right("read"))],
)


@router.get("", response_model=list[CaseRow])
async def list_cases(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    all_versions: bool = False,
    project_id: Annotated[int | None, Query(ge=1)] = None,
) -> list[CaseRow]:
    """Библиотека: по одному свежему кейсу на проект, если не просили иначе.

    Пересборка не затирает прежний кейс, а добавляет следующую версию, и за
    несколько сборок их накапливаются десятки. Отдавая всё подряд, библиотека
    отвечала на вопрос «что когда собиралось», тогда как спрашивают у неё
    другое — **какой файл отправить клиенту**; на сотне доменов первая страница
    вдобавок оказывалась занята версиями двух-трёх проектов.

    История никуда не делась: `all_versions=true` отдаёт её целиком.

    `project_id` сужает библиотеку до одного проекта. Заведён ради карточки
    проекта: без него она спрашивала бы всю библиотеку и искала свой кейс
    перебором — на сотне доменов это страница чужих строк ради одной своей.
    Фильтр стоит рядом с `all_versions`, а не отдельным путём
    `/api/projects/{id}/case`: вопрос тот же самый («какой файл отправить
    клиенту»), и второй ответ на него разошёлся бы с первым.
    """
    # Выбираем файл до пагинации в том же порядке, что и при скачивании.
    # История артефактов не должна занимать несколько строк библиотеки.
    latest_artifact_id = (
        select(CaseArtifact.id)
        .where(CaseArtifact.case_id == Case.id)
        .order_by(CaseArtifact.built_at.desc(), CaseArtifact.id.desc())
        .limit(1)
        .correlate(Case)
        .scalar_subquery()
    )
    stmt = (
        select(Case, Project, CaseArtifact)
        .select_from(Case)
        .join(Project, Project.id == Case.project_id)
        .outerjoin(CaseArtifact, CaseArtifact.id == latest_artifact_id)
        .order_by(Case.created_at.desc(), Case.id.desc())
        .limit(limit)
        .offset(offset)
    )
    if project_id is not None:
        stmt = stmt.where(Case.project_id == project_id)
    if not all_versions:
        # Свежий кейс проекта — с наибольшим номером строки: версии пишутся
        # по возрастанию, и брать максимум времени было бы хуже — две сборки
        # одной секунды дали бы два «свежих» кейса одного проекта.
        newest = select(func.max(Case.id)).group_by(Case.project_id).scalar_subquery()
        stmt = stmt.where(Case.id.in_(newest))
    found = (await session.execute(stmt)).all()
    judged = await _verdicts_behind(session, [case for case, _, _ in found])
    return [
        CaseRow(
            id=case.id,
            project_id=case.project_id,
            domain=project.domain,
            version=case.version,
            anonymized=not project.publishable,
            status=case.status.value,
            created_at=case.created_at,
            filename=artifact.filename if artifact is not None else None,
            checksum=artifact.checksum if artifact is not None else None,
            **judged(case),
        )
        for case, project, artifact in found
    ]


async def _verdicts_behind(
    session: AsyncSession, cases: Sequence[Case]
) -> Callable[[Case], dict[str, object]]:
    """Чем судили кейс и чем судят проект сегодня.

    Кейс принадлежит вердикту, а экран показывает действующий; между ними
    помещается целый пересчёт. У `client-01.example` карточка говорила
    «плохой, −99,9 %», а кнопка отдавала файл «+69 %», собранный по фикстурным
    рядам ещё до живого прогона — числа чужие, имя проекта своё (Z30).

    Оба вердикта берутся двумя запросами на страницу, а не по одному на кейс:
    библиотека отдаёт до ста строк, и запрос в цикле превратил бы её в сто
    первых.
    """
    if not cases:
        return lambda _: {}
    ruleset = await active_ruleset(session)
    mine = {case.verdict_id for case in cases}
    projects = {case.project_id for case in cases}
    by_id = {
        verdict.id: verdict
        for verdict in (
            await session.execute(select(Verdict).where(Verdict.id.in_(mine)))
        ).scalars()
    }
    # Действующий вердикт проекта — последний по этой версии порогов: пересчёт
    # пишет новую строку, а не правит прежнюю.
    current: dict[int, Verdict] = {}
    for verdict in (
        await session.execute(
            select(Verdict)
            .where(Verdict.project_id.in_(projects), Verdict.ruleset_id == ruleset.id)
            .order_by(Verdict.id)
        )
    ).scalars():
        current[verdict.project_id] = verdict

    def judge(case: Case) -> dict[str, object]:
        mine_verdict = by_id.get(case.verdict_id)
        now = current.get(case.project_id)
        return {
            "case_group": mine_verdict.group.value if mine_verdict else None,
            "current_group": now.group.value if now else None,
            "outdated": case_mismatch(case, now),
        }

    return judge


PACK_OF_DELETED = "в пачке кейс удалённого проекта — пересоберите кейсы, и архив соберётся без него"
"""Почему пачку не отдают. Одни слова на состояние и на отказ скачивания."""


def pack_warning(check: PackCheck, deleted_note: str = PACK_OF_DELETED) -> str | None:
    """Одна причина отказа для карточки, скачивания и уведомлений."""
    if check.unusable:
        reason = "архив не читается" if check.count is None else "в архиве нет PDF"
        return f"{reason} — соберите пачку кейсов заново"
    if check.publication_revoked:
        return "в пачке кейс, который стал непубличным — пересоберите кейсы"
    return deleted_note if check.deleted else None


@router.get("/pack", response_model=PackView)
async def pack_state(session: SessionDep) -> PackView:
    """Что за пачка лежит, когда собрана и можно ли её отдавать.

    Объявлен **выше** `/{case_id}/download`: ниже слово `pack` уехало бы в
    целочисленный параметр и превратило выдачу в `422` — та же ловушка, что
    поймала смету прогона.
    """
    path = await anyio.to_thread.run_sync(newest_pack, config.export.output_dir)
    if path is None:
        return PackView(
            exists=False,
            note="пачка ещё не собиралась: соберите кейсы, и архив появится здесь",
        )
    check = await check_pack(session, path)
    warning = pack_warning(check)
    if check.unusable:
        return PackView(exists=False, note=warning or "соберите пачку кейсов заново")
    stat = await anyio.to_thread.run_sync(path.stat)
    outdated: Literal["publication_revoked", "project_deleted"] | None = None
    if check.publication_revoked:
        outdated = "publication_revoked"
    elif check.deleted:
        outdated = "project_deleted"
    return PackView(
        exists=True,
        filename=path.name,
        size_bytes=stat.st_size,
        built_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
        note=warning or "архив собран последней сборкой кейсов",
        outdated=outdated,
    )


class _PackResponse(FileResponse):
    """Копия принадлежит запросу до конца отправки, включая обрыв соединения."""

    def __init__(self, path: Path, temporary: tempfile.TemporaryDirectory[str]) -> None:
        super().__init__(path, filename=path.name, media_type="application/zip")
        self._temporary = temporary

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self._temporary.cleanup)


def _copy_pack(source: Path) -> tempfile.TemporaryDirectory[str]:
    """Снять копию до проверки, пока новое имя сборки не подменило файл ответа."""
    temporary = tempfile.TemporaryDirectory(prefix="pack-download-")
    try:
        shutil.copyfile(source, Path(temporary.name) / source.name)
    except BaseException:
        temporary.cleanup()
        raise
    return temporary


@router.get("/pack/download")
async def download_pack(session: SessionDep) -> FileResponse:
    """Отдать проверенную копию пачки под исходным именем.

    Пачку с кейсом удалённого проекта не отдаём, пока её не пересобрали
    (решение владельца 24.09.2026): удаление унесло кейс, а копия PDF в архиве
    осталась. Автоматической пересборки нет — она тратит решение человека.
    """
    path = await anyio.to_thread.run_sync(newest_pack, config.export.output_dir)
    if path is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="пачки кейсов нет: она собирается прогоном сборки кейсов",
        )
    try:
        temporary = await anyio.to_thread.run_sync(_copy_pack, path)
    except OSError as exc:
        logger.exception("pack_download_copy_failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Не удалось подготовить архив. Повторите скачивание позже.",
        ) from exc
    try:
        target = Path(temporary.name) / path.name
        warning = pack_warning(await check_pack(session, target))
        if warning is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=warning)
        return _PackResponse(target, temporary)
    except BaseException:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(temporary.cleanup)
        raise


def _verified_copy(artifact: CaseArtifact, target: Path) -> None:
    """Проверить именно те байты, которые уйдут в ответ или архив.

    Исходный файл могут заменить после проверки. Копия принадлежит одному
    запросу и остаётся неизменной до окончания выдачи. Вызывается в потоке.
    """
    source = Path(artifact.path)
    try:
        if not source.is_file():
            raise FileNotFoundError(artifact.filename)
        shutil.copyfile(source, target)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"файл кейса не найден на диске: {artifact.filename}",
        ) from exc
    if store.checksum(target) != artifact.checksum:
        logger.warning("case_checksum_mismatch", extra={"case_id": artifact.case_id})
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Контрольная сумма PDF не совпадает. Кейс нужно пересобрать.",
        )


def _verified_response(artifact: CaseArtifact) -> FileResponse:
    """Копия живёт до завершения отправки, при отказе удаляется сразу."""
    temporary = tempfile.TemporaryDirectory(prefix="case-download-")
    try:
        target = Path(temporary.name) / "case.pdf"
        _verified_copy(artifact, target)
        return FileResponse(
            target,
            filename=artifact.filename,
            media_type="application/pdf",
            background=BackgroundTask(temporary.cleanup),
        )
    except BaseException:
        temporary.cleanup()
        raise


PUBLICATION_WARNING = "Проект стал непубличным. Пересоберите кейс: в файле нет предупреждения"


async def _download_artifacts(
    session: AsyncSession, wanted: Sequence[int], *, selection: bool
) -> dict[int, CaseArtifact]:
    """Одна сверка всех запрошенных версий до чтения файлов и создания ZIP."""
    stmt = (
        select(CaseArtifact, Case, Project.publishable, Project.domain)
        .select_from(CaseArtifact)
        .join(Case, Case.id == CaseArtifact.case_id)
        .join(Project, Project.id == Case.project_id)
        .where(CaseArtifact.case_id.in_(wanted))
        .order_by(CaseArtifact.built_at.desc(), CaseArtifact.id.desc())
    )
    newest: dict[int, CaseArtifact] = {}
    for artifact, case, publishable, domain in (await session.execute(stmt)).all():
        if missing_publication_warning(anonymized=case.anonymized, publishable=publishable):
            detail = PUBLICATION_WARNING
            if selection:
                detail = f"{domain} (проект №{case.project_id}). {detail}"
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)
        newest.setdefault(case.id, artifact)
    return newest


MAX_SELECTION = 100
SELECTION_NAME = "выборка-кейсов.zip"
"""Имя выборки у человека. На диске у каждой выборки своё имя — см. `_build`."""


@router.get("/selection/download")
async def download_selection(
    session: SessionDep,
    ids: Annotated[list[int], Query(min_length=1, max_length=MAX_SELECTION)],
) -> FileResponse:
    """Отдать выбранные кейсы одним архивом.

    Почему архивом, а не пачкой отдельных файлов: браузер разрешает вкладке
    одну загрузку за жест человека, и десять подряд он оборвёт молча — человек
    получит два PDF из десяти и не узнает, каких восьми не хватает.

    Почему собирается на лету, а не берётся из `/pack/download`: пачка — это
    результат ПРОГОНА по текущим вердиктам, у неё свой состав и своё время
    сборки. Выборка — ответ на «отправь клиенту вот эти три»; подменить одно
    другим значило бы отдать не то, что выбрали.

    Маршрут объявлен ДО `/{case_id}/download` намеренно: иначе слово
    `selection` уходит в номер кейса — тем же путём, каким туда уходило `pack`
    (см. `test_pack_word_does_not_become_a_case_id`).
    """
    wanted = list(dict.fromkeys(ids))
    newest = await _download_artifacts(session, wanted, selection=True)

    missing = [case_id for case_id in wanted if case_id not in newest]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"у кейсов нет артефактов: {', '.join(str(i) for i in missing)}",
        )

    def _build() -> Path:
        """Своя временная копия на каждый запрос — и не в каталоге выгрузки.

        Не в каталоге выгрузки: пачку там ищут как самый свежий `*.zip`, и
        выборка, положенная рядом, становилась «пачкой» для всех (сквозной
        прогон 24.09.2026). Не под общим именем: две выборки, собранные
        одновременно, писали бы в один файл, и каждый получил бы чужую.
        Удаляет файл фоновая задача ответа: `FileResponse` читает его ПОСЛЕ
        возврата обработчика, поэтому файл, живущий до конца блока, не годится.
        """
        handle, name = tempfile.mkstemp(prefix="selection-", suffix=".zip")
        os.close(handle)
        out = Path(name)
        try:
            with (
                tempfile.TemporaryDirectory(prefix="case-selection-") as temporary,
                ZipFile(out, "w", ZIP_DEFLATED) as archive,
            ):
                target = Path(temporary) / "case.pdf"
                used: set[str] = set()
                for case_id in wanted:
                    artifact = newest[case_id]
                    _verified_copy(artifact, target)
                    # После удаления разделителей имена разных кампаний могут совпасть.
                    flat_name = artifact.filename.replace("/", " ").replace("\\", " ")
                    archive.write(target, arcname=unique_name(flat_name, used))
        except BaseException:
            out.unlink(missing_ok=True)
            raise
        return out

    archive_path = await anyio.to_thread.run_sync(_build)

    return FileResponse(
        archive_path,
        filename=SELECTION_NAME,
        media_type="application/zip",
        background=BackgroundTask(archive_path.unlink, missing_ok=True),
    )


@router.get("/{case_id}/download")
async def download_case(case_id: int, session: SessionDep) -> FileResponse:
    """Отдать файл кейса под тем именем, под которым он уйдёт клиенту."""
    artifacts = await _download_artifacts(session, [case_id], selection=False)
    artifact = artifacts.get(case_id)
    if artifact is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"у кейса {case_id} нет артефакта"
        )

    return await anyio.to_thread.run_sync(_verified_response, artifact)
