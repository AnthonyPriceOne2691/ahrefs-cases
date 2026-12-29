"""Бриф копирайтеру: каталог полей шаблона и правка брифа проекта.

Каталог отдаёт сервер, а не держит экран: поля и списки описаны один раз
(`storage.brief`), и форма карточки, приём файла и лист PDF читают одно и то
же. Правка — под своим правом `edit_briefs` (у всех трёх групп, отбирается
лично): бриф заполняет специалист, который вёл проект, а не только инженер.

Флажок «непубличный проект / NDA» правится здесь же и пишет `publishable`
наоборот — второго поля под тот же смысл нет. «Кто подготовил информацию по
кейсу» сервис пишет сам — именем сохранившего бриф (решение владельца 13.10.2026).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Text, literal, update
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from ahrefs_cases.api.deps import SessionDep, UserDep, require_right
from ahrefs_cases.export.brief_known import AUTOFILL
from ahrefs_cases.storage.brief import (
    FIELDS,
    FIELDS_BY_KEY,
    SECTIONS,
    BriefRejected,
    normalize,
)
from ahrefs_cases.storage.models.project import Project
from ahrefs_cases.storage.models.user import User

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["briefs"])

EditDep = Annotated[object, Depends(require_right("edit_briefs"))]
PREPARED_BY = "prepared_by"


class ChoiceView(BaseModel):
    key: str
    label: str


class BriefFieldView(BaseModel):
    key: str
    label: str
    section: str
    kind: str
    choices: list[ChoiceView]
    column: str
    """Колонка входного файла; пусто — поле правится только в карточке."""

    max_len: int
    autofill: str
    """Откуда сервис заполняет пункт сам, пока он пуст (`export.brief_known.AUTOFILL`);
    пусто — пункт знает только специалист."""


class BriefCatalog(BaseModel):
    sections: list[str]
    fields: list[BriefFieldView]


class BriefPatch(BaseModel):
    """Что поменять. Поле, которого нет в запросе, не трогается; пустая строка — очистить."""

    model_config = ConfigDict(extra="forbid")

    fields: dict[str, str] = Field(default_factory=dict)
    nda: bool | None = None


class BriefView(BaseModel):
    project_id: int
    nda: bool
    fields: dict[str, str]


@router.get(
    "/brief-fields",
    response_model=BriefCatalog,
    dependencies=[Depends(require_right("read"))],
)
async def brief_fields() -> BriefCatalog:
    """Пункты шаблона по разделам — в порядке шаблона, со списками значений и тем, откуда
    сервис заполняет пункт сам."""
    return BriefCatalog(
        sections=list(SECTIONS),
        fields=[
            BriefFieldView(
                key=field.key,
                label=field.label,
                section=field.section,
                kind=field.kind.value,
                choices=[ChoiceView(key=c.key, label=c.label) for c in field.choices],
                column=field.column,
                max_len=field.max_len,
                autofill=AUTOFILL.get(field.key, ""),
            )
            for field in FIELDS
        ],
    )


@router.patch("/projects/{project_id}/brief", response_model=BriefView)
async def edit_brief(
    project_id: int, patch: BriefPatch, session: SessionDep, user: UserDep, _: EditDep = None
) -> BriefView:
    """Записать поля брифа и флажок NDA. Не годится хоть одно — не пишется ничего.

    Отказ называет каждое негодное поле его подписью: человек правит форму по
    тексту, а не по коду ответа (уроки L32, L34). Право проверяет `EditDep`;
    `user` — тот же пользователь запроса (FastAPI кэширует зависимость), нужен
    подписи «Кто подготовил».
    """
    # Подпись зависит от уже записанного автора. Перечитываем строку под
    # замком даже при наличии проекта в кэше сессии.
    project = await session.get(Project, project_id, with_for_update=True, populate_existing=True)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"проекта {project_id} нет"
        )
    brief, problems = _merged(dict(project.brief or {}), patch.fields)
    if problems:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="; ".join(problems)
        )
    signed = _sign(brief, patch.fields, user)
    changed = {key: brief[key] for key in (*patch.fields, *signed) if key in brief}
    cleared = [key for key in patch.fields if key not in brief]
    if patch.fields or patch.nda is not None:
        stmt = update(Project).where(Project.id == project_id)
        if patch.fields:
            remaining = Project.brief.op("-")(literal(cleared, type_=ARRAY(Text)))
            stmt = stmt.values(brief=remaining.op("||")(literal(changed, type_=JSONB)))
        if patch.nda is not None:
            stmt = stmt.values(publishable=not patch.nda)
        result = await session.scalars(
            stmt.returning(Project).execution_options(populate_existing=True)
        )
        project = result.one()
    logger.info(
        "brief_updated",
        extra={
            "project_id": project_id,
            "fields": sorted(patch.fields),
            "signed": signed,
            "nda": patch.nda,
        },
    )
    return BriefView(project_id=project_id, nda=not project.publishable, fields=project.brief)


def _merged(brief: dict[str, str], changes: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Бриф с правками и список отказов. Значения в журнал не уходят — в них клиент."""
    problems: list[str] = []
    for key, raw in changes.items():
        field = FIELDS_BY_KEY.get(key)
        if field is None:
            problems.append(f"поля «{key}» в брифе нет")
            continue
        value = normalize(field, raw)
        if isinstance(value, BriefRejected):
            problems.append(f"{field.label}: {value.detail}")
        elif value:
            brief[key] = value
        else:
            brief.pop(key, None)
    return brief, problems


def _sign(brief: dict[str, str], changes: Mapping[str, str], user: User) -> list[str]:
    """«Кто подготовил» — именем сохранившего, если пункт пуст, правка его не называла
    и записала хоть один пункт.

    Названный в правке пункт — решение человека, даже пустой строкой: она очищает,
    и подпись поверх очистки её отменила бы. Имя — полное, у учётки без имени —
    почта. Возвращает ключи записанного: журнал называет их, а не имя (инвариант 8).
    """
    if PREPARED_BY in changes or brief.get(PREPARED_BY):
        return []
    # Подпись ставит тот, кто записал пункт брифа. Правка одного флажка NDA или одних
    # очисток информацию по кейсу не готовит: подпись сделала бы пустой бриф
    # непустым, и карточка развернула бы его на все пункты.
    if not any(value.strip() for value in changes.values()):
        return []
    brief[PREPARED_BY] = user.full_name.strip() or user.email
    return [PREPARED_BY]
