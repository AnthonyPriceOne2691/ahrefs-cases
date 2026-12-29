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


@pytest.mark.parametrize(
    "title",
    [
        "рф.example",
        "пример.рф.example",
        "https://shop.ru@neutral.example",
        "https://shop.рф@neutral.example/catalog",
        "https://neutral.example/path.ru",
        "https://neutral.example/рф?next=shop.by",
        "https://neutral.example?target=shop.рф",
    ],
)
def test_only_the_actual_host_can_supply_a_zone(title: str) -> None:
    assert stoplist.check(_case(title)) == ()


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("https://neutral.example@shop.by:443/catalog", ".by"),
        ("https://shop.ru@shop.by/path.su", ".by"),
        ("https://neutral.example@магазин.рф", "рф"),
        ("Shop.RU", ".ru"),
        ("поддомен.пример.бел", ".бел"),
        ("shop.su.", ".su"),
        ("https://shop.by:443/catalog", ".by"),
        ("Доставка в РФ.", "рф"),
    ],
)
def test_title_address_or_standalone_abbreviation(title: str, expected: str) -> None:
    assert stoplist.check(_case(title)) == (stoplist.Hit("заголовок", expected),)


@pytest.mark.parametrize("zone", ["ru", "by", "su", "рф", "бел", "рус"])
def test_project_zone_is_checked_even_with_a_neutral_title(zone: str) -> None:
    for domain in (f"shop.{zone}", f"shop.{zone}".encode("idna").decode("ascii")):
        case = _case("Скрытый проект", domain=domain, anonymized=True)
        expected = zone if zone == "рф" else f".{zone}"
        assert stoplist.check(case) == (stoplist.Hit("домен", expected),)


@pytest.mark.parametrize(
    "city",
    [
        "Kazan",
        "Gomel",
        "Moskva",
        "из Казани",
        "в Новосибирске",
        "из Екатеринбурга",
        "Нижнего Новгорода",
        "в Ростове-на-Дону",
        "в Набережных Челнах",
        "из Уфы",
        "Пермью",
        "в Тюмени",
        "из Ярославля",
        "Бресте",
        "из Витебска",
        "в Гомеле",
        "Гродно",
        "Могилёва",
        "Mogilev",
        "Vitebsk",
        "Brest",
        "Grodno",
        "Yekaterinburg",
        "Nizhny Novgorod",
        "Naberezhnye Chelny",
        "Владивосток",
        "Хабаровск",
        "Чебоксарах",
        "Санкт-Петербурге",
        "Москвой",
        "Минском",
        "Saint Petersburg",
        "Кемерове",
        "Новокузнецке",
        "в Махачкале",
        "Балашихи",
        "Ставрополем",
        "Астраханью",
        "в Рязани",
    ],
)
def test_owner_city_is_marked_as_a_whole_word(city: str) -> None:
    hits = stoplist.check(_case("shop.example", owner=f"Отдел ({city})"))
    assert len(hits) == 1
    assert hits[0].where == "владелец"
    assert hits[0].matched in city.casefold()


@pytest.mark.parametrize(
    "value",
    [
        "ru.example",
        "by.example",
        "рф.example",
        "shop.ru.example",
        "shop.by.example",
        "shop.рф.example",
        "shop.su.example",
        "shop.бел.example",
        "shop.рус.example",
        "shop.ruby",
        "shop.baby",
        "https://shop.example/path.ru",
        "указано",
        "показан",
        "сёрфинг",
        "ruby",
        "baby",
        "казанский",
        "kazanova",
        "minskaya",
        "подмосковье",
    ],
)
def test_partial_zone_or_city_does_not_mark_the_case(value: str) -> None:
    assert stoplist.check(_case(value, domain=value, owner=value)) == ()


def test_old_hits_keep_their_order_and_new_fields_reach_the_manifest(tmp_path: Path) -> None:
    case = _case(
        "Нейтральный заголовок",
        geo="BY,RU",
        niche="доставка из Москвы",
        client="Яндекс",
        brief={"goals": "Минск"},
        domain="shop.su",
        owner="Kazan",
    )
    expected = (
        "гео: «BY»; гео: «RU»; ниша: «москв»; клиент: «яндекс»; "
        "бриф: goals: «минск»; домен: «.su»; владелец: «kazan»"
    )
    assert stoplist.pr_note(case) == expected
    bundle = pack([ToPack(1, case.domain, case)], output_dir=tmp_path)
    _, rows = _listed(bundle.path)
    assert rows[case.domain][4] == expected


def test_same_domain_and_title_do_not_duplicate_the_note() -> None:
    case = _case("магазин.рф", domain="магазин.рф".encode("idna").decode("ascii"))
    assert stoplist.pr_note(case) == "заголовок: «рф»"


def test_identical_punycode_title_and_domain_mark_the_city_once() -> None:
    encoded = "казань.example".encode("idna").decode("ascii")
    case = _case(encoded, domain=encoded)
    assert stoplist.check(case) == (stoplist.Hit("заголовок", "казань"),)


def test_unicode_and_punycode_city_names_are_equivalent() -> None:
    readable = "казань.example"
    encoded = readable.encode("idna").decode("ascii")
    for title, domain in ((readable, encoded), (encoded, readable)):
        case = _case(title, domain=domain)
        assert stoplist.check(case) == (stoplist.Hit("заголовок", "казань"),)


def test_punycode_title_marks_the_city_without_a_project_domain() -> None:
    encoded = "гомель.example".encode("idna").decode("ascii")
    assert stoplist.check(_case(encoded)) == (stoplist.Hit("заголовок", "гомель"),)


def test_new_checks_cover_owner_and_brief_without_changing_geo_priority() -> None:
    case = _case("shop.example", geo="RU", owner="Яндекс", brief={"goals": "Kazan"})
    assert stoplist.pr_note(case) == "гео: «RU»; бриф: goals: «kazan»; владелец: «яндекс»"


def test_voronezh_in_instrumental_case_is_marked() -> None:
    case = _case("shop.example", owner="Отдел под Воронежем")
    assert stoplist.check(case) == (stoplist.Hit("владелец", "воронежем"),)


@pytest.mark.parametrize("word", ["МСК", "СПБ", "РБ"])
def test_abbreviation_after_a_dot_is_preserved(word: str) -> None:
    case = _case("shop.example", niche=f"г.{word}")
    assert stoplist.check(case) == (stoplist.Hit("ниша", word.casefold()),)


def test_cyrillic_zone_keeps_its_position_among_abbreviations() -> None:
    case = _case("пример.рф СПБ")
    assert stoplist.check(case) == (
        stoplist.Hit("заголовок", "рф"),
        stoplist.Hit("заголовок", "спб"),
    )


def test_only_final_cyrillic_zones_join_abbreviations_in_text_order() -> None:
    case = _case("РБ пример.рф.example сайт.рф МСК другой.рф СПБ")
    assert [hit.matched for hit in stoplist.check(case)] == ["рб", "рф", "мск", "рф", "спб"]


def test_standalone_rf_survives_next_to_addresses() -> None:
    case = _case("РФ рф.example СПБ https://shop.ru@neutral.example РФ")
    assert [hit.matched for hit in stoplist.check(case)] == ["рф", "спб", "рф"]


@pytest.mark.parametrize(
    "title",
    [
        "https://localhost/catalog.ru",
        "http://intranet:8080/catalog.by",
        "https://[::1]/catalog.ru",
        "https://[2001:db8::1]:443/catalog.рф",
        "https://localhost?target=shop.su",
        "https://[::1]/рф?target=shop.by",
    ],
)
def test_url_without_domain_does_not_supply_a_zone_from_its_path(title: str) -> None:
    assert stoplist.check(_case(title)) == ()


@pytest.mark.parametrize("url", ["https://localhost/catalog.ru", "https://[::1]/catalog.рф"])
def test_url_without_domain_preserves_the_next_valid_host(url: str) -> None:
    case = _case(f"{url} shop.by")
    assert stoplist.check(case) == (stoplist.Hit("заголовок", ".by"),)


def test_rejected_host_does_not_mark_the_case() -> None:
    assert stoplist.check(_case("bad_name.ru")) == ()


def test_rejected_host_does_not_hide_the_next_valid_zone() -> None:
    case = _case("bad_name.ru shop.by")
    assert stoplist.check(case) == (stoplist.Hit("заголовок", ".by"),)


def test_city_and_zone_are_checked_in_each_project_field() -> None:
    case = _case("Gomel", domain="kazan.example", owner="Отдел shop.рус")
    assert stoplist.check(case) == (
        stoplist.Hit("заголовок", "gomel"),
        stoplist.Hit("домен", "kazan"),
        stoplist.Hit("владелец", ".рус"),
    )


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
