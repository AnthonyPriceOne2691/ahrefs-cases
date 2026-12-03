"""Проект — центр домена: домен клиента и период работ по нему."""

from __future__ import annotations

from datetime import date

from sqlalchemy import Boolean, Date, Enum, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ahrefs_cases.storage._enums import ProjectStatus, TargetMode
from ahrefs_cases.storage.geo import GEO_MAX_LEN
from ahrefs_cases.storage.models._base import Base, TimestampMixin


class Project(Base, TimestampMixin):
    """Все поля входного файла обязательны по ТЗ, кроме объёма работ и заметок.

    `period_end` заполняем всегда, даже если работы продолжаются: точку Б задаёт
    агентство, а не «сегодня» — иначе кейс меняется от даты пересборки. Одно
    исключение — конец позже последнего полного месяца (Z65): будущего Ahrefs не
    отдаёт, текущий месяц — неполным, и мерим по последнему полному
    (`scheme.measured_end`). До конца периода такой кейс от пересборки меняется.
    """

    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("domain", "target_mode", "period_start", name="uq_project_domain_period"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(253), nullable=False, index=True)
    """Канонический хост: без схемы, без www, punycode → ascii."""

    target_mode: Mapped[TargetMode] = mapped_column(
        Enum(TargetMode, name="target_mode"), nullable=False, default=TargetMode.SUBDOMAINS
    )
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)

    niche: Mapped[str] = mapped_column(String(120), nullable=False)
    geo: Mapped[str] = mapped_column(String(GEO_MAX_LEN), nullable=False)
    """Страны проекта каноном `storage.geo`: «DE», «DE,AT,CH» или «WW» (весь мир).
    Цифры Ahrefs считаются по первой стране списка; гео-разрез берём из файла."""

    service_type: Mapped[str] = mapped_column(String(120), nullable=False)
    client: Mapped[str] = mapped_column(String(255), nullable=False)
    owner: Mapped[str] = mapped_column(String(255), nullable=False)
    publishable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    """Разрешение назвать клиента. `False` — проект непубличный (NDA), и кейс
    анонимный: домен не появляется ни в тексте, ни в имени файла. Флажок
    «непубличный проект» в карточке пишет сюда же (NDA = `not publishable`)."""

    work_volume: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Например число построенных ссылок. По ТЗ необязательно: при пустом
    значении блок «что сделали» в кейсе скрывается, а не выдумывается."""

    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    brief: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    """Бриф копирайтеру: ключ поля `storage.brief` → значение (у списков — ключ
    пункта). Чего нет — не заполнено; на листе это «заполняет специалист»."""

    status: Mapped[ProjectStatus] = mapped_column(
        Enum(ProjectStatus, name="project_status"), nullable=False, default=ProjectStatus.NEW
    )
