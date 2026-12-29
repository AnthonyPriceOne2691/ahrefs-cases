"""Проверка упоминаний России и Беларуси — пометка для PR-отдела.

ТЗ запрещало в кейсах любые упоминания России и Беларуси — стран, городов,
инструментов, «любых связанных моментов», — и до декабря 2026 года эта проверка
отказывала кейсу в артефакте. Правило сменено (Z73): кейсы по
таким проектам делаются, а публиковать ли их, решает PR-отдел. Проверка
осталась, сменилась её работа: она не отказывает, а называет, что нашла, и
пометка уходит в список пачки, в журнал прогона и в вывод `render`.

**Без неё PR-отделу пришлось бы искать такие кейсы самому.** Код страны `RU`
находится структурно, но проект с гео `DE` и нишей «доставка из Москвы» по
колонке гео не найти. Поэтому проверяются и гео, и текст: ниша, тип услуг и
клиент приходят из файла заказчика, текст кейса собран из тех же полей, и
держаться на аккуратности шаблона пометка не может.

**Сбой проверки — сбой кейса, а не кейс без пометки.** Пачка считает пометку
в том же `try`, что и рисунок PDF: проверка упала — кейс «упал» с причиной и в
архив не уходит. Кейс без пометки выглядит так же, как кейс без упоминаний, —
тот же класс, что урок L1: пустой ответ и недоступный ответ — разные случаи.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ahrefs_cases.cases.model import CaseData
from ahrefs_cases.intake.normalize import normalize_domain, to_unicode
from ahrefs_cases.storage.geo import countries

MARKED_GEO = frozenset({"RU", "BY"})
"""Коды стран, которые помечаются. Сравнение регистронезависимое: во входном
файле встречается и `ru`."""

_STEMS: tuple[str, ...] = (
    "росси",
    "russia",
    "беларус",
    "белорус",
    "belarus",
    "москв",
    "moscow",
    "минск",
    "minsk",
    "петербург",
    "petersburg",
    "яндекс",
    "yandex",
    "сберб",
    "sberbank",
    "рунет",
    "runet",
)
"""Порядок прежних находок. Для городов отдельно проверяем границы и падежи."""

_WHOLE_WORDS: tuple[str, ...] = ("рф", "рб", "мск", "спб")
"""Аббревиатуры: только целым словом. Подстрокой «рф» нашлась бы в «сёрфинге»,
и кейс помечался бы за вид спорта."""

_WORD_RE = re.compile(rf"(?u)\b(?:{'|'.join(_WHOLE_WORDS)})\b")

# У прежних городов сохраняем подпись и позицию в списке находок.
_CITY_STEMS = {
    "москв": re.compile(r"\bмоскв(?:а|ы|е|у|ой|ою)\b"),
    "moscow": re.compile(r"\bmoscow\b"),
    "минск": re.compile(r"\bминск(?:а|у|ом|е)?\b"),
    "minsk": re.compile(r"\bminsk\b"),
    "петербург": re.compile(r"\bпетербург(?:а|у|ом|е)?\b"),
    "petersburg": re.compile(r"\bpetersburg\b"),
}

# Граница слова охватывает всё название вместе с падежным окончанием.
_CITY_RE = re.compile(
    r"\b(?:"
    r"воронеж(?:а|у|ем|е)?|"
    r"(?:новосибирск|екатеринбург|красноярск|челябинск|омск|краснодар|волгоград|"
    r"саратов|барнаул|ижевск|хабаровск|ульяновск|иркутск|владивосток|томск|оренбург|"
    r"новокузнецк|липецк|киров|брест|витебск|могил[её]в)(?:а|у|ом|е)?|"
    r"(?:казан|перм|тюмен|рязан|астрахан)(?:ь|и|ью)|"
    r"(?:ярославл|ставропол|гомел)(?:ь|я|ю|ем|е)|"
    r"(?:самар|уф|махачкал|пенз)(?:а|ы|е|у|ой|ою)|"
    r"балаших(?:а|и|е|у|ой|ою)|тольятти|гродно|"
    r"кемеров(?:о|а|у|ом|е)|чебоксар(?:ы|ам|ами|ах)?|"
    r"нижн(?:ий|его|ему|им|ем)[\s-]+новгород(?:а|у|ом|е)?|"
    r"ростов(?:а|у|ом|е)?(?:[\s-]+на[\s-]+дону)?|"
    r"набережн(?:ые|ых|ым|ыми)[\s-]+челн(?:ы|ов|ам|ами|ах)|"
    r"moskva|novosibirsk|y?ekaterinburg|kazan|krasnoyarsk|chelyabinsk|"
    r"nizhniy?[\s-]*novgorod|nizhny[\s-]*novgorod|samara|ufa|omsk|krasnodar|"
    r"rostov(?:[\s-]+(?:on[\s-]+don|na[\s-]+donu))?|voronezh|volgograd|perm|"
    r"saratov|tyumen|t(?:ogliatti|olyatti|oliatti)|barnaul|izhevsk|"
    r"makhachkala|khabarovsk|ulyanovsk|irkutsk|vladivostok|yaroslavl|tomsk|"
    r"orenburg|kemerovo|novokuznetsk|ryazan|stavropol|balashikha|"
    r"naberezhn(?:ye|yye|ie)[\s-]+chelny|lipetsk|penza|kirov|astrakhan|cheboksary|"
    r"brest|vitebsk|vitsyebsk|gomel|homel|grodno|hrodna|mogilev|mogilyov|mahilyow|"
    r"sankt[\s-]*peterburg|saint[\s-]*peterburg"
    r")\b"
)

_ZONES = frozenset({"ru", "by", "su", "рф", "бел", "рус"})
# Последняя метка домена задаёт позицию прежней находки «рф».
# URL с одноуровневым хостом или IPv6 тоже забираем целиком, чтобы
# после отказа нормализатора поиск не начался заново внутри пути.
_ADDRESS_RE = re.compile(
    r"(?<![\w.-])(?:"
    r"(?:(?:https?:)?//)?(?:[^\s/?#<>@,;]+@)*"
    r"[\w-]+(?:\.(?P<zone>[\w-]+))+\.?(?::\d+)?(?![\w.@-])"
    r"(?:[/?#][^\s<>]*)?"
    r"|(?:https?:)?//[^\s<>]+)"
)


def _words_and_zones(value: str) -> tuple[list[str], list[str]]:
    """В адресах РФ означает только конечную зону, в тексте — отдельное слово."""
    address_rf: set[int] = set()
    words: list[tuple[int, str]] = []
    zones: list[str] = []
    for address in _ADDRESS_RE.finditer(value):
        address_rf.update(
            match.start()
            for match in _WORD_RE.finditer(value, address.start(), address.end())
            if match.group() == "рф"
        )
        host = normalize_domain(address.group())
        if not isinstance(host, str):
            continue
        zone = to_unicode(host.rsplit(".", 1)[-1])
        if zone == "рф":
            words.append((address.start("zone"), zone))
        elif zone in _ZONES and zone not in zones:
            zones.append(zone)
    words.extend(
        (match.start(), match.group())
        for match in _WORD_RE.finditer(value)
        if match.start() not in address_rf
    )
    return [word for _, word in sorted(words)], zones


def _has_stem(stem: str, value: str) -> bool:
    pattern = _CITY_STEMS.get(stem)
    return pattern.search(value) is not None if pattern is not None else stem in value


@dataclass(frozen=True, slots=True)
class Hit:
    """Одно срабатывание: где нашли и на чём."""

    where: str
    matched: str

    def describe(self) -> str:
        return f"{self.where}: «{self.matched}»"


def check(case: CaseData) -> tuple[Hit, ...]:
    """Все упоминания по кейсу. Пустой кортеж — PR-отделу решать нечего.

    Возвращает **все** совпадения, а не первое: PR-отдел решает по полному
    списку того, что и где упомянуто, а не по первому слову.
    """
    # Поиск города и сравнение с доменом используют одно представление IDNA.
    title = to_unicode(case.title.casefold())
    fields = {
        "гео": case.geo,
        "заголовок": title,
        "ниша": case.niche,
        "услуга": case.service,
        "текст": case.narrative,
    }
    # Код страны — первым: текст кейса называет страны словами, и у проекта с
    # гео BY в пометке стоит и «беларус» из текста. Причина — гео, следствие —
    # слово в тексте, и читать пометку человек начинает с причины. Каждая страна
    # списка, а не первая: цифры считаются по первой, но кейс называет все.
    hits = [
        Hit(where="гео", matched=code.upper())
        for code in countries(case.geo)
        if code.upper() in MARKED_GEO
    ]
    hits.extend(hit for where, value in fields.items() for hit in _scan(where, value))
    # С 07.10.2026 лист — бриф: на нём клиент и пункты, которые вписал специалист.
    # Печатается — значит проверяется, иначе «Яндекс» в «Трудностях» ушёл бы
    # копирайтеру, а от него в публичный текст.
    hits.extend(_scan("клиент", case.client))
    for key, value in sorted(case.brief.items()):
        hits.extend(_scan(f"бриф: {key}", value))
    for image in case.screenshots:
        hits.extend(_scan("подпись скрина", image.caption))
    # У старых кейсов и предпросмотра заголовок может отличаться от домена.
    domain = to_unicode(case.domain.casefold())
    if domain and domain != title:
        hits.extend(_scan("домен", domain))
    hits.extend(_scan("владелец", case.owner))
    return tuple(hits)


def pr_note(case: CaseData) -> str:
    """Пометка для PR-отдела — находки одной строкой: «гео: «RU»; текст: «росси»».

    Пустая строка — упоминаний нет, решать нечего. Одна функция на все выходы —
    список пачки, журнал прогона и `render`, — чтобы пометка в них не
    разошлась (уроки L258, L260).
    """
    return "; ".join(hit.describe() for hit in check(case))


def _scan(where: str, value: str) -> list[Hit]:
    lowered = value.casefold()
    found = [Hit(where=where, matched=stem) for stem in _STEMS if _has_stem(stem, lowered)]
    words, zones = _words_and_zones(lowered)
    found.extend(Hit(where=where, matched=word) for word in words)
    cities = dict.fromkeys(match.group() for match in _CITY_RE.finditer(lowered))
    found.extend(Hit(where=where, matched=city) for city in cities)
    found.extend(Hit(where=where, matched=f".{zone}") for zone in zones)
    return found
