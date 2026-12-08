"""Кейсы по России и Беларуси собираются, публикацию решает PR-отдел (Z73).

Примеры приёмки поставки `russia-belarus`: M186 (PDF рисуется тем же шаблоном),
M187 (колонка «решает PR-отдел» в списке пачки), M188 (упоминание в тексте),
M189 (NDA и Россия — две колонки), M193 (сбой проверки упоминаний — сбой кейса).
M190 — журнал прогона в `test_cases_journal.py`; M191 — команды `pack` в
`test_cases_pack.py` и `render` в `test_cli_commands.py`; M192 — экран, в
`web/src/pages/__tests__/cases.test.tsx`.
"""

from __future__ import annotations

import csv
import io
from datetime import date
from pathlib import Path
from zipfile import ZipFile

import pytest

from ahrefs_cases.cases import stoplist
from ahrefs_cases.cases.model import CaseData, Change, Period
from ahrefs_cases.classify.deltas import Delta
from ahrefs_cases.export import pdf_renderer
from ahrefs_cases.export.archive import MANIFEST_NAME, ToPack, pack
from ahrefs_cases.export.html_renderer import render_html
from ahrefs_cases.storage._enums import Group

HEADER = ["домен", "группа", "файл", "можно публиковать", "решает PR-отдел"]


def _case(title: str, **overrides: object) -> CaseData:
    change = Change(
        subject="org_traffic",
        delta=Delta(before=1000.0, after=2400.0, absolute=1400.0, pct=140.0),
    )
    fields: dict[str, object] = {
        "title": title,
        "anonymized": False,
        "geo": "DE",
        "niche": "fintech",
        "service": "seo",
        "period": Period(start=date(2025, 1, 1), end=date(2026, 1, 1)),
        "work_volume": None,
        "group": Group.MEDIUM,
        "ruleset_version": "2026-09-A",
        "changes": (change,),
    }
    fields.update(overrides)
    return CaseData(**fields)  # type: ignore[arg-type]


def _listed(archive_path: Path) -> tuple[list[str], dict[str, list[str]]]:
    """Шапка списка пачки и его строки по домену (первая строка файла — пометка)."""
    with ZipFile(archive_path) as bundle:
        text = bundle.read(MANIFEST_NAME).decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    return rows[1], {row[0]: row for row in rows[2:]}


@pytest.mark.parametrize("geo", ["RU", "BY", "by", "DE,RU"])
def test_russia_or_belarus_renders_like_any_case(geo: str, tmp_path: Path) -> None:
    """M186: гео `RU`, `BY` (и строчными), `DE,RU` — PDF тем же шаблоном, что у `DE`, без пометок в файле."""
    rendered = pdf_renderer.render_pdf(_case("ru.example", geo=geo), output_dir=tmp_path / "ru")
    plain = pdf_renderer.render_pdf(_case("ru.example"), output_dir=tmp_path / "de")

    assert rendered.path.is_file()
    assert rendered.pages == plain.pages
    assert "PR-отдел" not in render_html(_case("ru.example", geo=geo))


def test_pack_marks_what_the_pr_department_decides(tmp_path: Path) -> None:
    """M187: все четыре в архиве; пятая колонка — причина у `RU`, `BY`, `DE,RU` и пусто у `DE`."""
    bundle = pack(
        [
            ToPack(1, "ru.example", _case("ru.example", geo="RU")),
            ToPack(2, "by.example", _case("by.example", geo="BY")),
            ToPack(3, "de-ru.example", _case("de-ru.example", geo="DE,RU")),
            ToPack(4, "de.example", _case("de.example")),
        ],
        output_dir=tmp_path,
    )

    header, rows = _listed(bundle.path)
    assert [item.domain for item in bundle.packed] == [
        "ru.example",
        "by.example",
        "de-ru.example",
        "de.example",
    ]
    assert header == HEADER
    assert {domain: row[4] for domain, row in rows.items()} == {
        "ru.example": "гео: «RU»",
        "by.example": "гео: «BY»",
        "de-ru.example": "гео: «RU»",
        "de.example": "",
    }
    assert rows["de.example"][:4] == ["de.example", "medium", "de.example — Кейс.pdf", "да"]


def test_mention_in_the_text_is_marked_and_surfing_is_not(tmp_path: Path) -> None:
    """M188: ниша «доставка из Москвы» — «ниша: «москв»»; «сёрфинг и туризм» — пусто: «рф» только целым словом."""
    bundle = pack(
        [
            ToPack(1, "delivery.example", _case("delivery.example", niche="доставка из Москвы")),
            ToPack(2, "surf.example", _case("surf.example", niche="сёрфинг и туризм")),
        ],
        output_dir=tmp_path,
    )

    _, rows = _listed(bundle.path)
    assert len(bundle.packed) == 2
    assert rows["delivery.example"][4] == "ниша: «москв»"
    assert rows["surf.example"][4] == ""


def test_nda_and_russia_are_two_columns(tmp_path: Path) -> None:
    """M189: NDA с гео `RU` — «можно публиковать» «нет», «решает PR-отдел» — «гео: «RU»»."""
    nda = _case("сайт в нише fintech", anonymized=True, geo="RU")

    bundle = pack([ToPack(1, "nda.example", nda)], output_dir=tmp_path)

    _, rows = _listed(bundle.path)
    assert rows["nda.example"][3:] == ["нет", "гео: «RU»"]


def test_failed_mention_check_fails_its_own_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M193: сбой проверки упоминаний — кейс «упал» с причиной и без файла; остальные в архиве."""
    real = stoplist.check

    def broken(case: CaseData) -> tuple[stoplist.Hit, ...]:
        if case.title == "broken.example":
            message = "проверка упала на тесте"
            raise RuntimeError(message)
        return real(case)

    monkeypatch.setattr(stoplist, "check", broken)

    bundle = pack(
        [
            ToPack(1, "broken.example", _case("broken.example", geo="RU")),
            ToPack(2, "fine.example", _case("fine.example", geo="RU")),
        ],
        output_dir=tmp_path,
    )

    assert [item.domain for item in bundle.packed] == ["fine.example"]
    assert [(item.domain, item.reason) for item in bundle.failed] == [
        ("broken.example", "RuntimeError: проверка упала на тесте")
    ]
    assert not (tmp_path / "broken.example — Кейс.pdf").exists()
    _, rows = _listed(bundle.path)
    assert sorted(rows) == ["fine.example"]
