"""Одностраничный кейс: HTML-шаблон, PDF и проверка упоминаний.

Примеры приёмки поставки `case-pdf`: E1 (файл PDF), E2 (сноска и атрибуция),
E3 (анонимность), E5 (текст), E7 (пустой объём работ), E8 (числа те же), E9
(детерминированность), E10 (одна страница). E4 (гео) и E6 (fail-closed) сняты
изменением ТЗ (Z73): кейсы по России и Беларуси собираются, публикацию решает
PR-отдел — на их месте M186 и M193 в `test_russia_belarus.py`.

Анонимность проверяется по **HTML и имени файла**, а не по байтам PDF: текст в
PDF закодирован глифами встроенного шрифта, и поиск строки в нём всегда даёт
«не найдено» — оракул, который проходит при любой ошибке, хуже отсутствующего.
HTML при этом единственный источник, из которого PDF собран.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import BytesIO
from pathlib import Path
from threading import Barrier
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from PIL import Image
from tests.sheet_pages import sheet_pages

from ahrefs_cases.cases.format import percent
from ahrefs_cases.cases.model import CaseData, CaseSeries, Change, Period
from ahrefs_cases.cases.stoplist import check
from ahrefs_cases.classify.deltas import Delta
from ahrefs_cases.export import pdf_renderer
from ahrefs_cases.export.brief_sheet import brief_sections
from ahrefs_cases.export.html_renderer import (
    ATTRIBUTION,
    DATA_FOOTNOTE,
    NDA_WARNING,
    charts,
    number,
    render_html,
)
from ahrefs_cases.storage._enums import Group

SUBJECTS = ("org_traffic", "kw_top10", "kw_top3", "kw_total", "refdomains", "org_cost", "dr")


def _change(subject: str, before: float, after: float) -> Change:
    absolute = after - before
    pct = (absolute / before) * 100 if before > 0 else None
    return Change(
        subject=subject, delta=Delta(before=before, after=after, absolute=absolute, pct=pct)
    )


def _case(**overrides: object) -> CaseData:
    fields: dict[str, object] = {
        "title": "example.com",
        "anonymized": False,
        "geo": "US",
        "niche": "fintech",
        "service": "linkbuilding",
        "period": Period(start=date(2025, 1, 1), end=date(2026, 6, 1)),
        "work_volume": 120,
        "group": Group.GOOD,
        "ruleset_version": "2026-09-A",
        "changes": tuple(
            _change(subject, 100.0 * index + 100, 250.0 * index + 300)
            for index, subject in enumerate(SUBJECTS)
        ),
    }
    fields.update(overrides)
    return CaseData(**fields)  # type: ignore[arg-type]


def _monthly_chart_case(
    traffic: tuple[int, ...], *, top10: tuple[int, ...] = (250, 180, 150, 100)
) -> CaseData:
    """Один период и одинаковые крайние точки для рисунков и таблицы листа."""
    months = tuple(date(2026, month, 1) for month in range(6, 10))
    rows = {
        "org_traffic": traffic,
        "kw_top10": top10,
        "kw_top3": (50, 50, 50, 50),
    }
    return _case(
        period=Period(start=months[0], end=months[-1]),
        window_a=months[:1],
        window_b=months[-1:],
        changes=tuple(_change(key, row[0], row[-1]) for key, row in rows.items()),
        series=tuple(
            CaseSeries(subject=key, points=tuple(zip(months, row, strict=True)))
            for key, row in rows.items()
        ),
    )


def _check_monthly_chart(svg: str, lines: tuple[str, ...], values: tuple[str, ...]) -> None:
    """Проверить геометрию входа печати до растеризации страницы."""
    root = ElementTree.fromstring(svg)
    paths = root.findall("{*}path")
    strokes = [
        path.attrib["d"]
        for path in paths
        if path.get("fill") == "none" and path.get("stroke-opacity") is None
    ]
    assert strokes == list(lines)

    # Контур идёт по всем узлам первой линии и замыкается на нулевой оси.
    # При нулевых измерениях его площадь должна оставаться нулевой.
    fills = [path for path in paths if path.get("fill", "").startswith("url(")]
    assert len(fills) == 1
    assert fills[0].attrib["d"] == f"{lines[0]} L358.0,180.0 L62.0,180.0 Z"
    assert paths.index(fills[0]) < next(
        index for index, path in enumerate(paths) if path.get("fill") == "none"
    )
    labels = root.findall("{*}text")
    assert [item.text for item in labels if item.get("font-size") == "10"] == list(values)
    assert [item.text for item in labels if item.get("font-size") == "7.5"] == [
        "06.26",
        "07.26",
        "08.26",
        "09.26",
    ]
    assert [item.text for item in labels if item.text in {"А", "Б"}] == ["А", "Б"]


@pytest.mark.parametrize(
    ("traffic", "line"),
    [
        pytest.param(
            (100, 150, 180, 250),
            "M62.0,123.6 L160.7,95.4 L259.3,78.4 L358.0,38.9",
            id="growth",
        ),
        pytest.param(
            (250, 180, 150, 100),
            "M62.0,38.9 L160.7,78.4 L259.3,95.4 L358.0,123.6",
            id="decline",
        ),
        pytest.param(
            (150, 150, 150, 150),
            "M62.0,38.9 L160.7,38.9 L259.3,38.9 L358.0,38.9",
            id="flat",
        ),
        pytest.param(
            (0, 150, 0, 250),
            "M62.0,180.0 L160.7,95.4 L259.3,180.0 L358.0,38.9",
            id="zero-months",
        ),
        pytest.param(
            (0, 0, 0, 0),
            "M62.0,180.0 L160.7,180.0 L259.3,180.0 L358.0,180.0",
            id="all-zero",
        ),
    ],
)
def test_monthly_traffic_fill_follows_the_measured_line(
    traffic: tuple[int, ...], line: str
) -> None:
    """Строка 51. Замеры заданы независимо от функций расчёта координат."""
    blocks = charts(_monthly_chart_case(traffic))
    assert len(blocks) == 2
    assert blocks[0]["title"] == "Динамика органического трафика"
    _check_monthly_chart(blocks[0]["svg"], (line,), (str(traffic[0]), str(traffic[-1])))


def test_monthly_case_keeps_both_charts_in_the_print_sheet(tmp_path: Path) -> None:
    """Строка 51. Проверить передачу рисунков в настоящий шаблон и сборку PDF."""
    case = _monthly_chart_case((100, 150, 180, 250))
    blocks = charts(case)
    assert len(blocks) == 2
    assert blocks[1]["title"] == "Динамика позиций"
    _check_monthly_chart(
        blocks[1]["svg"],
        (
            "M62.0,38.9 L160.7,78.4 L259.3,95.4 L358.0,123.6",
            "M62.0,151.8 L160.7,151.8 L259.3,151.8 L358.0,151.8",
        ),
        ("250", "100", "50", "50"),
    )
    sheet = render_html(case).split("<!-- sheet -->", 1)[1]
    for block in blocks:
        assert block["title"] in sheet
        assert sheet.count(block["svg"]) == 1
    assert sheet.index(blocks[0]["svg"]) < sheet.index(blocks[1]["svg"])
    rendered = pdf_renderer.render_pdf(case, output_dir=tmp_path)
    assert rendered.path.read_bytes().rstrip().endswith(b"%%EOF")
    assert rendered.pages > 1


def test_pdf_keeps_independent_scales_for_zero_traffic_and_changing_positions(
    tmp_path: Path,
) -> None:
    """Строка 51. Нулевой трафик и меняющиеся позиции на одном листе PDF."""
    case = _monthly_chart_case((0, 0, 0, 0), top10=(100, 150, 200, 180))
    traffic, positions = charts(case)
    assert traffic["title"] == "Динамика органического трафика"
    assert positions["title"] == "Динамика позиций"

    # Значения и координаты заданы независимо от расчёта шкалы в продукте.
    for block, ticks, heights in (
        (traffic, ["0"], ["180.0"]),
        (positions, ["0", "100", "200"], ["180.0", "109.5", "38.9"]),
    ):
        root = ElementTree.fromstring(block["svg"])
        axis = [
            label.text
            for label in root.findall("{*}text")
            if label.get("font-size") == "8" and label.get("text-anchor") == "end"
        ]
        grid = [
            line.attrib["y1"]
            for line in root.findall("{*}line")
            if line.get("y1") == line.get("y2")
        ]
        assert axis == ticks, block["title"]
        assert grid == heights, block["title"]

    _check_monthly_chart(
        traffic["svg"],
        ("M62.0,180.0 L160.7,180.0 L259.3,180.0 L358.0,180.0",),
        ("0", "0"),
    )
    _check_monthly_chart(
        positions["svg"],
        (
            "M62.0,109.5 L160.7,74.2 L259.3,38.9 L358.0,53.0",
            "M62.0,144.7 L160.7,144.7 L259.3,144.7 L358.0,144.7",
        ),
        ("100", "180", "50", "50"),
    )
    html = render_html(case)
    sheet = html.split("<!-- sheet -->", 1)[1]
    assert sheet.count(traffic["svg"]) == 1
    assert sheet.count(positions["svg"]) == 1
    assert sheet.index(traffic["svg"]) < sheet.index(positions["svg"])
    assert sheet_pages(html) == 1

    rendered = pdf_renderer.render_pdf(case, output_dir=tmp_path)
    content = rendered.path.read_bytes()
    assert content.startswith(b"%PDF-")
    assert content.rstrip().endswith(b"%%EOF")
    assert rendered.pages > 1


def test_pdf_is_written_brief_first_and_the_sheet_is_one_page(tmp_path: Path) -> None:
    """M36 (E1, E10): файл на диске; бриф идёт первым, лист «Динамика» на семи
    метриках — ровно одна страница, как одностраничный кейс до брифа."""
    rendered = pdf_renderer.render_pdf(_case(), output_dir=tmp_path)

    assert rendered.path.exists()
    assert rendered.path.read_bytes()[:5] == b"%PDF-"
    assert rendered.pages > 1
    assert sheet_pages(render_html(_case())) == 1


def test_required_footnote_and_attribution_are_in_the_html() -> None:
    """E2: сноска про оценку Ahrefs и юридическая формулировка атрибуции.

    «Благодаря работам» — утверждение причинно-следственной связи, которой у
    нас нет: проверяется его отсутствие, а не только наличие правильного текста.
    """
    html = render_html(_case())

    assert DATA_FOOTNOTE in html
    assert ATTRIBUTION in html
    assert "благодаря работ" not in html.lower()


def test_nda_case_warns_the_copywriter_and_still_names_the_domain() -> None:
    """M34: с 07.10.2026 лист — бриф копирайтеру: домен назван всегда, а NDA —
    предупреждение в шапке, которого у публичного проекта нет."""
    closed = render_html(_case(anonymized=True))
    open_ = render_html(_case())

    assert NDA_WARNING in closed
    assert "example.com" in closed
    assert NDA_WARNING not in open_


def test_masthead_names_the_countries() -> None:
    """M7 и M36: в шапке листа страны словами с кодом, а не код в одиночку, — и
    длинный список стран не уводит лист «Динамика» на вторую страницу."""
    # Мерить, а не надеяться: лист судит растеризация, а не разметка.
    html = render_html(_case(geo="DE,AT"))
    six = render_html(_case(geo="DE,AT,CH,NL,BE,LU"))

    assert "<span>Германия (DE), Австрия (AT)</span>" in html
    assert sheet_pages(six) == 1


def test_dynamics_masthead_names_the_service_by_its_label() -> None:
    """M127: шапка листа «Динамика» — услуга подписью, как в листе брифа, а не ключом (Z62)."""
    sheet = render_html(_case(niche="финансы")).split("<!-- sheet -->", 1)[1]

    assert "<span>США (US)</span><span>финансы</span><span>Линкбилдинг</span>" in sheet
    assert "linkbuilding" not in sheet


@pytest.mark.parametrize(
    ("service", "label"),
    [("linkbuilding", "Линкбилдинг"), (" SEO ", "SEO-продвижение"), ("аудит", "аудит")],
)
def test_service_label_is_one_for_the_masthead_and_the_brief(service: str, label: str) -> None:
    """M127: подпись услуги одна на шапку «Динамики» и лист брифа; ключ не из списка — как записан."""
    case = _case(service=service)
    rows = {row.label: row.value for section in brief_sections(case) for row in section.rows}

    assert case.service_label == label
    assert rows["Услуга (по которой пишем кейс)"] == label


def test_mention_check_reads_the_text_and_surfing_is_no_mention() -> None:
    """E5: проверка упоминаний смотрит на текст кейса, а не только на код страны.

    Вторая половина примера не формальность: «сёрфинг» содержит «рф», и
    подстрочный поиск аббревиатур помечал бы кейсы за вид спорта.
    """
    blocked = check(_case(niche="доставка из Москвы"))
    assert [hit.matched for hit in blocked] == ["москв"]

    assert check(_case(niche="сёрфинг и туризм", service="серфинг")) == ()


def test_empty_work_volume_leaves_the_block_out() -> None:
    """E7: «что сделали» не выдумывается — как и в структуре кейса.

    Блок переехал в текст кейса (поставка `case-narrative`): отдельной строкой
    фактов лист повторял одно и то же дважды. Проверка поехала за ним.
    """
    assert "Объём работ" in render_html(_case(narrative="Объём работ по проекту — 120."))
    assert "Объём работ" not in render_html(_case(work_volume=None))


def test_numbers_in_html_are_the_numbers_of_the_case() -> None:
    """E8: форматирование меняет вид, а не значение (урок L41)."""
    case = _case()
    html = render_html(case)

    for change in case.changes:
        assert number(change.before) in html
        assert number(change.after) in html
    assert number(47326.0) == "47\u00a0326"  # неразрывный пробел в тысячах


def test_percent_sign_stays_with_its_number() -> None:
    """M118: перед «%» неразрывный пробел — перенос строки не отрывает знак от числа (Z56)."""
    assert percent(640.2) == "+640\u00a0%"
    assert percent(1.2) == "+1,2\u00a0%"
    assert " %" not in render_html(_case())


def test_half_rounds_away_from_zero_like_the_screen() -> None:
    """M128: половина округляется от нуля, как на экране, а не к чётному, как `round` (Z63)."""
    assert number(582.5) == "583"
    assert number(1500.5) == "1\u00a0501"
    assert number(-582.5) == "-583"
    assert number(2.5) == "2,5"
    assert percent(12.5) == "+13\u00a0%"
    assert percent(-12.5) == "-13\u00a0%"
    assert percent(2.25) == "+2,3\u00a0%"
    # точка А ссылающихся доменов: среднее 582,5 — в таблице листа «583», как в карточке
    sheet = render_html(_case(changes=(_change("refdomains", 582.5, 700.0),)))
    assert '<td class="cell-num">583</td>' in sheet


def test_half_is_read_in_the_written_number_like_the_screen() -> None:
    """M128: «2,15» — тоже половина: экран округляет запись числа, а не двоичное 2,1499…"""
    assert percent(2.15) == "+2,2\u00a0%"
    assert percent(-2.15) == "-2,2\u00a0%"


def test_render_is_deterministic() -> None:
    """E9: один кейс — один HTML."""
    case = _case()
    assert render_html(case) == render_html(case)


def test_template_may_not_reach_the_network(tmp_path: Path) -> None:
    """Рендер не ходит в сеть: сервер агентства может стоять без выхода наружу.

    Запрет — загрузчик ресурсов, а не договорённость: шаблон с внешней
    картинкой обязан обрывать сборку, а не собирать кейс без неё.
    """
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "case.html.j2").write_text(
        '<html><body><img src="https://example.com/logo.png"></body></html>', encoding="utf-8"
    )

    with pytest.raises(pdf_renderer.NetworkAccessDeniedError):
        pdf_renderer.render_pdf(_case(), output_dir=tmp_path, templates_dir=templates)


def test_pdf_rejects_extra_character_in_valid_png_base64(tmp_path: Path) -> None:
    """Лишний символ в кодировке целого PNG должен остановить сборку PDF."""
    buffer = BytesIO()
    Image.new("RGB", (32, 32), color="blue").save(buffer, format="PNG")
    png = buffer.getvalue()
    encoded = base64.b64encode(png).decode("ascii")
    damaged = encoded[:8] + "!" + encoded[8:]
    assert base64.b64decode(damaged, validate=False) == png

    def template(name: str, payload: str) -> Path:
        directory = tmp_path / name
        directory.mkdir()
        html = f'<html><body><img src="data:image/png;base64,{payload}"></body></html>'
        (directory / "case.html.j2").write_text(html, encoding="utf-8")
        return directory

    case = _case()
    control = pdf_renderer.render_pdf(
        case, output_dir=tmp_path / "control", templates_dir=template("valid", encoded)
    )
    content = control.path.read_bytes()
    assert content.startswith(b"%PDF-")
    assert content.rstrip().endswith(b"%%EOF")

    output = tmp_path / "output"
    output.mkdir()
    invalid = template("invalid", damaged)
    with pytest.raises(pdf_renderer.NetworkAccessDeniedError, match="скрин") as caught:
        pdf_renderer.render_pdf(case, output_dir=output, templates_dir=invalid)
    assert isinstance(caught.value.__cause__, binascii.Error)
    assert not list(output.iterdir())
    assert control.path.read_bytes() == content


def test_pdf_directory_at_requested_name_keeps_contents_and_uses_second_name(
    tmp_path: Path,
) -> None:
    """Каталог с именем PDF сохраняется вместе со всеми вложенными файлами."""
    case = _case(domain="directory.example", version=1)
    directory = tmp_path / "output"
    occupied = directory / "directory.example — Кейс v1.pdf"
    occupied.mkdir(parents=True)
    marker = occupied / "marker.txt"
    marker.write_bytes(b"keep-directory-contents")
    numbered = directory / "directory.example — Кейс v1 (2).pdf"
    reference = pdf_renderer.render_pdf(case, output_dir=tmp_path / "control")

    rendered = pdf_renderer.render_pdf(case, output_dir=directory)

    assert rendered.path == numbered
    assert numbered.is_file()
    content = numbered.read_bytes()
    assert content.startswith(b"%PDF-")
    assert content.rstrip().endswith(b"%%EOF")
    assert content == reference.path.read_bytes()
    assert occupied.is_dir()
    assert set(occupied.iterdir()) == {marker}
    assert marker.read_bytes() == b"keep-directory-contents"
    assert set(directory.iterdir()) == {occupied, numbered}


def test_second_case_of_the_same_niche_does_not_overwrite_the_first(tmp_path: Path) -> None:
    """Имя файла задано ТЗ и **не опознаёт кейс**.

    «Сайт в нише travel — Кейс.pdf» получают все анонимные проекты этой ниши, а
    с сентября 2026 — ещё и две кампании одного домена. Совпадение законно,
    потеря файла — нет: раньше второй кейс молча затирал первый, и на диске
    оставался файл с чужим проектом внутри.
    """
    # Заголовок анонимного кейса решает сборка (`builder._title`), и у двух
    # разных проектов одной ниши он одинаков — в этом и весь случай.
    anonymous = {"title": "сайт в нише travel", "anonymized": True, "niche": "travel"}
    first = pdf_renderer.render_pdf(_case(**anonymous), output_dir=tmp_path)
    # Числа у второго проекта свои: одинаковое имя при разном содержимом — это и
    # есть случай, в котором файл терялся.
    second = pdf_renderer.render_pdf(
        _case(**anonymous, changes=tuple(_change(subject, 7.0, 42.0) for subject in SUBJECTS)),
        output_dir=tmp_path,
    )

    assert first.path != second.path, "второй кейс лёг поверх первого"
    assert first.path.exists() and second.path.exists()
    assert first.path.name == "сайт в нише travel — Кейс.pdf"
    assert second.path.name == "сайт в нише travel — Кейс (2).pdf"
    assert len(list(tmp_path.iterdir())) == 2


@pytest.mark.parametrize("identical", [True, False], ids=["same-content", "other-content"])
def test_pdf_name_taken_during_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identical: bool
) -> None:
    """Другая сборка занимает выбранное имя перед самой публикацией PDF."""
    directory = tmp_path / "output"
    case = _case(domain="shared.example", version=1)
    previous = pdf_renderer.render_pdf(_case(work_volume=42), output_dir=tmp_path / "previous")
    previous_bytes = previous.path.read_bytes()
    wanted = directory / "shared.example — Кейс v1.pdf"
    numbered = directory / "shared.example — Кейс v1 (2).pdf"
    original_link = Path.hardlink_to
    attempts: list[Path] = []
    staged_bytes: list[bytes] = []
    occupied: list[bytes] = []

    def claim_before_link(target: Path, source: Path) -> None:
        content = source.read_bytes()
        assert source.stat().st_dev == directory.stat().st_dev
        assert content.startswith(b"%PDF-")
        assert content.rstrip().endswith(b"%%EOF")
        if not attempts:
            assert target == wanted
            assert not target.exists()
            staged_bytes.append(content)
            occupied.append(content if identical else previous_bytes)
            with target.open("xb") as handle:
                handle.write(occupied[0])
        attempts.append(target)
        original_link(target, source)

    monkeypatch.setattr(Path, "hardlink_to", claim_before_link)
    rendered = pdf_renderer.render_pdf(case, output_dir=directory)

    assert attempts == ([wanted] if identical else [wanted, numbered])
    assert rendered.path == (wanted if identical else numbered)
    assert wanted.read_bytes() == occupied[0]
    assert rendered.path.read_bytes() == staged_bytes[0]
    assert (occupied[0] == staged_bytes[0]) is identical
    assert set(directory.iterdir()) == {wanted, rendered.path}


def test_concurrent_campaigns_keep_both_pdfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Две кампании одного домена одновременно занимают следующее имя."""
    directory = tmp_path / "output"
    domain = "shared.example"
    previous = pdf_renderer.render_pdf(_case(domain=domain, version=1), output_dir=directory)
    digest = hashlib.sha256(previous.path.read_bytes()).digest()
    cases = [
        _case(
            domain=domain,
            version=1,
            changes=tuple(_change(key, 10.0, value) for key in SUBJECTS),
        )
        for value in (45.0, 87.0)
    ]
    expected = [
        pdf_renderer.render_pdf(case, output_dir=tmp_path / f"control-{index}").path.read_bytes()
        for index, case in enumerate(cases)
    ]
    assert expected[0] != expected[1]
    contested = directory / "shared.example — Кейс v1 (2).pdf"
    following = directory / "shared.example — Кейс v1 (3).pdf"
    barrier = Barrier(2, timeout=30)
    original_link = Path.hardlink_to
    arrivals: list[Path] = []

    def simultaneous_link(target: Path, source: Path) -> None:
        if target == contested:
            arrivals.append(source)
            barrier.wait()
        original_link(target, source)

    monkeypatch.setattr(Path, "hardlink_to", simultaneous_link)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(pdf_renderer.render_pdf, case, output_dir=directory) for case in cases]
        results = [job.result(timeout=60) for job in jobs]

    assert len(arrivals) == len(set(arrivals)) == 2
    assert {result.path for result in results} == {contested, following}
    for result, reference in zip(results, expected, strict=True):
        content = result.path.read_bytes()
        assert content.startswith(b"%PDF-")
        assert content.rstrip().endswith(b"%%EOF")
        assert content == reference
    assert hashlib.sha256(previous.path.read_bytes()).digest() == digest
    assert set(directory.iterdir()) == {previous.path, contested, following}


@pytest.mark.parametrize("short_write", [False, True], ids=["exception", "short-write"])
def test_interrupted_pdf_stays_out_of_archive_and_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_write: bool
) -> None:
    """Обрыв после половины записи оставляет в выдаче только готовый кейс."""
    from ahrefs_cases.export import archive

    directory = tmp_path / "output"
    good = _case(domain="ready.example", version=1)
    interrupted = _case(domain="retry.example", version=1)
    previous = pdf_renderer.render_pdf(good, output_dir=directory).path
    previous_bytes = previous.read_bytes()
    digest = hashlib.sha256(previous_bytes).digest()
    wanted = directory / "retry.example — Кейс v1.pdf"
    items = [
        archive.ToPack(1, interrupted.domain, interrupted),
        archive.ToPack(2, good.domain, good),
    ]
    original_write = Path.write_bytes
    attempted: list[bytes] = []

    def interrupt_write(path: Path, data: bytes) -> int:
        if attempted or not path.is_relative_to(directory) or not data.startswith(b"%PDF-"):
            return original_write(path, data)
        partial = data[: len(data) // 2]
        written = original_write(path, partial)
        assert 0 < written < len(data)
        assert path.read_bytes() == partial
        assert not wanted.exists()
        assert set(directory.glob("*.pdf")) == {previous}
        attempted.append(data)
        if short_write:
            return written
        raise OSError("Обрыв записи тестового PDF")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", interrupt_write)
        first = archive.pack(items, output_dir=directory, name="first.zip")

    assert len(attempted) == 1
    assert [item.project_id for item in first.failed] == [1]
    assert [item.project_id for item in first.packed] == [2]
    assert set(directory.iterdir()) == {previous, first.path}
    with ZipFile(first.path) as bundle:
        assert bundle.testzip() is None
        assert bundle.namelist() == [previous.name, archive.MANIFEST_NAME]
        assert bundle.read(previous.name) == previous_bytes
        assert interrupted.domain not in bundle.read(archive.MANIFEST_NAME).decode("utf-8-sig")

    retry = archive.pack(items, output_dir=directory, name="retry.zip")
    assert not retry.failed
    assert [item.project_id for item in retry.packed] == [1, 2]
    assert retry.packed[0].path == wanted
    assert wanted.read_bytes() == attempted[0]
    assert attempted[0].rstrip().endswith(b"%%EOF")
    assert hashlib.sha256(previous.read_bytes()).digest() == digest
    with ZipFile(retry.path) as bundle:
        assert bundle.testzip() is None
        assert bundle.namelist() == [wanted.name, previous.name, archive.MANIFEST_NAME]
        assert bundle.read(wanted.name) == attempted[0]
        assert bundle.read(previous.name) == previous_bytes
    assert set(directory.iterdir()) == {previous, wanted, first.path, retry.path}


def test_pdf_link_failure_cleans_staging_and_keeps_previous_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Отказ выдачи имени после полной записи PDF допускает повторную сборку."""
    directory = tmp_path / "output"
    domain = "collision.example"
    previous = pdf_renderer.render_pdf(_case(domain=domain, version=1), output_dir=directory).path
    previous_bytes = previous.read_bytes()
    case = _case(
        domain=domain,
        version=1,
        changes=tuple(_change(subject, 7.0, 42.0) for subject in SUBJECTS),
    )
    wanted = directory / "collision.example — Кейс v1 (2).pdf"
    staged: list[tuple[Path, bytes]] = []
    failure = PermissionError("Отказ создания ссылки для тестового PDF")

    def fail_link(target: Path, source: Path) -> None:
        assert target == wanted
        assert not target.exists()
        assert source.parent.parent == directory
        content = source.read_bytes()
        assert content.startswith(b"%PDF-")
        assert content.rstrip().endswith(b"%%EOF")
        assert content != previous_bytes
        staged.append((source, content))
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(Path, "hardlink_to", fail_link)
        with pytest.raises(PermissionError) as caught:
            pdf_renderer.render_pdf(case, output_dir=directory)

    assert caught.value is failure
    ((temporary, expected),) = staged
    assert not temporary.exists()
    assert not temporary.parent.exists()
    assert set(directory.iterdir()) == {previous}
    assert previous.read_bytes() == previous_bytes

    retry = pdf_renderer.render_pdf(case, output_dir=directory)
    assert retry.path == wanted
    assert retry.path.read_bytes() == expected
    assert previous.read_bytes() == previous_bytes
    assert set(directory.iterdir()) == {previous, wanted}


def test_single_case_keeps_the_name_from_the_spec(tmp_path: Path) -> None:
    """Пока столкновения нет, имя ровно то, что требует ТЗ — без суффиксов.

    Суффикс «(2)» — это следствие совпадения, а не украшение: появившись у
    одиночного кейса, он ушёл бы клиенту в имени файла.
    """
    rendered = pdf_renderer.render_pdf(_case(), output_dir=tmp_path)

    assert rendered.path.name == "example.com — Кейс.pdf"


def test_naming_rule_is_one_for_the_archive_and_the_disk() -> None:
    """Правило разведения имён — одно на оба пути выдачи.

    Когда оно жило только в архиве, запись на диск затирала молча. Второй
    экземпляр правила разошёлся бы с первым на первом же изменении суффикса, и
    ZIP с каталогом начали бы называть одни и те же кейсы по-разному.
    """
    from ahrefs_cases.export import archive

    used: set[str] = set()
    name = "сайт в нише travel — Кейс.pdf"

    assert pdf_renderer.unique_name(name, used) == name
    assert pdf_renderer.unique_name(name, used) == "сайт в нише travel — Кейс (2).pdf"
    assert pdf_renderer.unique_name(name, used) == "сайт в нише travel — Кейс (3).pdf"
    assert archive.unique_name is pdf_renderer.unique_name


def test_rebuilding_the_same_case_does_not_clone_the_file(tmp_path: Path) -> None:
    """Тот же кейс, собранный заново, — тот же файл, а не близнец рядом.

    Рендер детерминирован (соседний оракул это и держит), поэтому повторная
    сборка даёт байт в байт то же самое. Класть такое под именем «(2)» значит
    засыпать каталог выдачи копиями и лишить контрольную сумму артефакта её
    единственного смысла — отличать «пересобрали» от «переименовали».

    Правила два, и они смотрят в разные стороны: **чужое не затираем, своё не
    дублируем**. Держать надо оба — каждое по отдельности даёт дефект.
    """
    first = pdf_renderer.render_pdf(_case(), output_dir=tmp_path)
    second = pdf_renderer.render_pdf(_case(), output_dir=tmp_path)

    assert first.path == second.path
    assert len(list(tmp_path.iterdir())) == 1
