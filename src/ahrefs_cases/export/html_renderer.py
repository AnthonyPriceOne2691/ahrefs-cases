"""HTML кейса — источник истины для PDF и будущей веб-карточки.

Один шаблон на оба формата: печатный лист и карточка в интерфейсе обязаны
показывать одно и то же, иначе «по PDF у нас +139 %, а на экране +142 %» станет
вопросом к данным, а не к вёрстке.

**Форматирование меняет вид, а не значение** (урок L41). Число в HTML — то же
число, что в структуре кейса: разделитель тысяч, знак процента и округление
живут здесь, а сами величины приходят из вердикта.

Автоэкранирование включено: ниша, тип услуг и заголовок приходят из файла
заказчика, а не из нашего кода.
"""

from __future__ import annotations

import base64
from datetime import date
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from ahrefs_cases import config
from ahrefs_cases.cases.format import growth, number
from ahrefs_cases.cases.model import AfterEnd, CaseData
from ahrefs_cases.collect.measurement import EndLimit
from ahrefs_cases.export.ahrefs_links import report_links
from ahrefs_cases.export.brief_sheet import EMPTY, brief_sections
from ahrefs_cases.export.charts import SUBJECT_COLORS, curve_blocks
from ahrefs_cases.storage.models.screenshot import KIND_LABELS

TEMPLATE_NAME = "case.html.j2"

DATA_FOOTNOTE = (
    "Данные: Ahrefs. Органический трафик — оценка Ahrefs по видимости сайта, "
    "а не фактические визиты из систем аналитики."
)
"""Обязательная сноска (ответ Q4 ТЗ). Живёт в коде, а не только в шаблоне:
её наличие проверяется тестом, а шаблон может быть переверстан кем угодно."""

POINTS_NOTE = (
    "Точки А и Б — средние по окну на границах периода, а не отдельные месяцы; "
    "кривая ведёт от А к Б, а между ними ломается по измеренным месяцам."
)
"""Что показывает рисунок и откуда на нём крайние числа.

Формулировка одна на лист и на экран, и живёт здесь, а не в шаблоне: до
16.09.2026 она стояла только в PDF, и карточка молчала. Владелец сравнил
`client-05.example` — в таблице «371 292», на кривой «262 170» — и увидел расхождение
там, где его нет. Теперь кривая ведёт от точки А к точке Б, то есть числа
таблицы стоят на её концах, а сноска объясняет, что это средние по окну (Z32)."""

ATTRIBUTION = "Динамика показана за период работ: рост после старта работ."
"""Атрибуция результата. Формулировка юридическая, а не стилистическая:
«благодаря работам» утверждает причинно-следственную связь, которой у нас нет.
Стоит на листе, пока данные покрывают период; короче — `attribution` говорит почему."""

LATE_START = "с первого месяца данных Ahrefs, а не от старта работ ({start:%m.%Y})"
ONGOING = "по последний полный месяц: период работ ещё идёт"
"""Почему динамика показана не за весь период работ (Z65, Z67). Даты отрезка — в шапке листа,
здесь — причина и месяц старта, которого на рисунке нет."""

NDA_WARNING = "Непубличный проект (NDA): домен и название клиента в тексте кейса не раскрывать."
"""Предупреждение копирайтеру в шапке брифа (решение 07.10.2026): домен лист
показывает всегда, а раскрывать ли его в публичном тексте — решает этот флажок."""

LINKS_NOTE = (
    "Ссылки открывают отчёты Ahrefs с доменом, страной и периодом — от трёх месяцев "
    "до старта до конца работ. Проверьте период в отчёте, снимите экран и загрузите "
    "его в карточку проекта."
)

MAIN_SUBJECT = "org_traffic"
"""Главная метрика ТЗ. Она же определяет группу проекта, поэтому она же стоит
крупно наверху: кейс, который ведёт с Domain Rating, обсуждают не о результате."""

TILE_COUNT = 3

# Длинное слово не должно расширять шапку за счёт соседней колонки с периодом.
# Перенос выполняет движок печати, поэтому сами значения и адреса ссылок не меняются.
_LONG_WORDS = """<style>
  .brief-head > div:first-child, .masthead > div:first-child {
    flex: 1 1 0;
    min-width: 0;
    margin-right: 4mm;
    overflow-wrap: anywhere;
  }
  .brief-head__aside, .masthead__aside { flex-shrink: 0; }
  .brief-head__title, .masthead__title { line-height: 1.25; }
  .brief-table { table-layout: fixed; }
  /* При pre-wrap пробел в конце перенесённой строки входит в ширину текста. */
  .brief-table .brief-table__value { padding-right: 2mm; overflow-wrap: anywhere; }
  .narrative { overflow-wrap: anywhere; }
</style>
"""


def render_html(case: CaseData, *, templates_dir: Path | None = None) -> str:
    """Кейс → HTML: лист брифа, затем с новой страницы лист «Динамика»."""
    template = _environment(templates_dir).get_template(TEMPLATE_NAME)
    hero = case.change(MAIN_SUBJECT)
    rest = [change for change in case.changes if change is not hero]
    html = template.render(
        case=case,
        hero=hero,
        tiles=rest[:TILE_COUNT],
        rows=case.changes,
        charts=charts(case),
        colors=SUBJECT_COLORS,
        footnote=DATA_FOOTNOTE,
        points_note=POINTS_NOTE,
        attribution=attribution(case),
        shown=case.shown,
        sections=brief_sections(case),
        empty=EMPTY,
        nda_warning=NDA_WARNING,
        links=report_links(
            case.domain or case.title,
            case.target_mode,
            case.geo,
            case.period.start,
            case.period.end,
        ),
        links_note=LINKS_NOTE,
        screens=screens(case),
    )
    return html.replace("</head>", _LONG_WORDS + "</head>", 1)


def attribution(case: CaseData) -> str:
    """Подпись внизу листа: за какой отрезок показана динамика.

    Отрезок данных — период работ: прежняя `ATTRIBUTION`. Иначе — одна или две причины:
    данные Ahrefs начинаются позже старта (сайт моложе периода), период ещё идёт, точка Б
    после конца работ (Z75) — по какой месяц и почему.
    """
    shown, period = case.shown, case.period
    reasons = []
    if shown.start != period.start:
        reasons.append(LATE_START.format(start=period.start))
    if case.after_end is not None:
        reasons.append(_after_end(case.after_end, shown.end))
    elif shown.end < period.end:
        reasons.append(ONGOING)
    if not reasons:
        return ATTRIBUTION
    return f"Динамика показана {', и '.join(reasons)}."


def _after_end(end: AfterEnd, last: date) -> str:
    """Конец измерения после конца работ и что его поставило: цель версии, сегодня, кампания."""
    if end.limit is EndLimit.TARGET:
        return f"по {last:%m.%Y}: через {end.asked} мес. после конца работ"
    if end.next_start is not None:
        return f"по {last:%m.%Y}: с {end.next_start:%m.%Y} у сайта следующая кампания"
    return f"по {last:%m.%Y}: {end.passed}"


def screens(case: CaseData) -> list[dict[str, str]]:
    """Скрины брифа для листа: картинка — внутри HTML, `data:`-адресом.

    Рендер в сеть и на диск не ходит (`pdf_renderer`): байты едут вместе с
    разметкой, а загрузчик WeasyPrint пускает только проверенные картинки.
    """
    return [
        {
            "kind": KIND_LABELS.get(image.kind, image.kind),
            "caption": image.caption,
            "src": f"data:{image.mime};base64,{base64.b64encode(image.content).decode('ascii')}",
        }
        for image in case.screenshots
    ]


def charts(case: CaseData) -> list[dict[str, str]]:
    """Два графика ТЗ. Компоновка общая с веб-карточкой — `export.charts`.

    Значения точек А и Б берутся из тех же изменений, что печатает таблица
    кейса: подпись у полосы окна и строка «было → стало» обязаны быть одним
    числом, иначе рисунок начнёт спорить с таблицей на своём же листе.
    """
    return curve_blocks(
        case.series,
        period_start=case.period.start,
        period_end=case.period.end,
        window_a=case.window_a,
        window_b=case.window_b,
        point_a={change.subject: change.delta.before for change in case.changes},
        point_b={change.subject: change.delta.after for change in case.changes},
    )


def _environment(templates_dir: Path | None) -> Environment:
    """Jinja2 с автоэкранированием и строгими переменными.

    `StrictUndefined` намеренно: опечатка в имени переменной обязана падать, а
    не печатать пустое место в кейсе, который уйдёт клиенту.
    """
    root = templates_dir or config.export.templates_dir
    environment = Environment(
        loader=FileSystemLoader(root),
        autoescape=select_autoescape(default_for_string=True, default=True),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    environment.filters["num"] = number
    environment.filters["growth"] = growth
    return environment
