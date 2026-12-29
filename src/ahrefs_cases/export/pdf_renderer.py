"""HTML кейса → PDF на диске.

Печать — последний шаг, и единственный, после которого ошибка становится
видимой клиенту. Упоминания России и Беларуси печать не останавливают (Z73):
кейс рисуется тем же шаблоном, а что публиковать, решает PR-отдел по пометке в
списке пачки (`export.archive`) — в самом файле пометки нет.

Сеть при рендере запрещена не обещанием, а загрузчиком ресурсов: любой внешний
адрес в шаблоне обрывает сборку. Сервер агентства может стоять без выхода
наружу, и «кейс собрался, только без картинок» — худший из исходов.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import ImageFile
from weasyprint import HTML
from weasyprint.urls import FatalURLFetchingError, URLFetcherResponse

from ahrefs_cases import config
from ahrefs_cases.cases.model import CaseData
from ahrefs_cases.export.html_renderer import render_html
from ahrefs_cases.storage.screenshots import STORED, ScreenshotRejectedError, ensure_intact

# WeasyPrint при импорте велит Pillow дочитывать обрезанные картинки — на весь
# процесс (`weasyprint/images.py`), а импортируют его и API, и воркер. Обрезанный
# скрин тогда распаковывается с серой полосой и проходит и загрузку
# (`storage.screenshots.prepare`), и проверку перед листом. Наш процесс битую
# картинку отвергает, а не дорисовывает: возвращаем умолчание Pillow.
ImageFile.LOAD_TRUNCATED_IMAGES = False

_MAX_NAME_BYTES = 255
_COUNTER_BYTES = len(f" ({sys.maxsize})")
_UNSAFE_IN_NAME = re.compile(r"[^\w.\- ]+", re.UNICODE)
"""Пробел разрешён: «сайт в нише travel — Кейс.pdf» — имя из ТЗ, а не slug."""


@dataclass(frozen=True, slots=True)
class RenderedCase:
    """Готовый артефакт: где лежит и на скольких страницах поместился.

    Число страниц — не справка. С 07.10.2026 PDF — бриф копирайтеру: пункты
    шаблона занимают сколько займут, а лист «Динамика» за ними — ровно одну
    страницу, как одностраничный кейс до брифа (`tests/sheet_pages.py`).
    """

    path: Path
    pages: int


class NetworkAccessDeniedError(RuntimeError):
    """Шаблон попросил внешний ресурс. Рендер кейса в сеть не ходит."""


class _DenyNetwork:
    """Загрузчик ресурсов WeasyPrint: в сеть не ходит, пускает только скрины брифа.

    Класс, а не функция, из-за протокола WeasyPrint: без атрибута
    `_fail_on_errors` исключение загрузчика превращается в **предупреждение**, и
    рендер продолжается без ресурса. То есть запрет, написанный самым очевидным
    способом, дал бы «кейс собрался, только без картинки» — ровно тот исход,
    ради запрета которого он писался.

    Единственное, что пропускается, — `data:`-картинка PNG или JPEG (скрин брифа
    едет внутри HTML). Байты проверяются Pillow здесь же: битую картинку WeasyPrint
    при разборе молча выбросил бы, и лист вышел бы без скрина без единого слова.
    """

    _fail_on_errors = True

    def __call__(self, url: str) -> URLFetcherResponse:
        for mime in STORED:
            prefix = f"data:{mime};base64,"
            if url.startswith(prefix):
                body = _checked(url[len(prefix) :], mime)
                return URLFetcherResponse(url, body=body, headers={"Content-Type": mime})
        message = f"рендер кейса не ходит в сеть, а шаблон запросил {url[:80]!r}"
        raise NetworkAccessDeniedError(message)


def _checked(encoded: str, mime: str) -> bytes:
    """Байты скрина, если это целая картинка; иначе отказ сборки, а не пустое место."""
    try:
        content = base64.b64decode(encoded, validate=True)
        ensure_intact(content, mime)
    except (binascii.Error, ScreenshotRejectedError) as exc:
        message = f"скрин в брифе не собрать: {exc}"
        raise NetworkAccessDeniedError(message) from exc
    return content


def render_pdf(
    case: CaseData,
    *,
    output_dir: Path | None = None,
    templates_dir: Path | None = None,
) -> RenderedCase:
    """Собрать PDF кейса тем же шаблоном у всех: пометка PR-отдела живёт вне файла."""
    html = render_html(case, templates_dir=templates_dir)
    try:
        document = HTML(string=html, url_fetcher=_DenyNetwork()).render()
    except FatalURLFetchingError as exc:
        # Наружу уходит наша ошибка, а не библиотечная: запрет сети — условие
        # этого модуля, и вызывающий ловит его по нашему имени. Текст — причины:
        # библиотечный повторяет адрес целиком, а адрес скрина — это мегабайты
        # base64, которые ушли бы в журнал и в строку прогона.
        reason = exc.__cause__
        if isinstance(reason, NetworkAccessDeniedError):
            raise reason from reason.__cause__
        message = f"рендер кейса не ходит в сеть: {type(reason).__name__}"
        raise NetworkAccessDeniedError(message) from reason

    directory = output_dir or config.export.output_dir
    directory.mkdir(parents=True, exist_ok=True)
    # Сначала байты, потом имя: без готового файла нельзя отличить «тот же
    # кейс собрали заново» от «другой кейс с тем же именем».
    content = document.write_pdf()
    wanted = filename(case)
    target = _publish_pdf(directory, wanted, content)
    return RenderedCase(path=target, pages=len(document.pages))


def _publish_pdf(directory: Path, wanted: str, content: bytes) -> Path:
    """Опубликовать целый PDF, сохранив все ранее выданные файлы."""
    used = _taken_in(directory)
    same = _same_content(directory, wanted, content)
    if same is not None:
        return same

    # Временный каталог на том же томе. До закрытия файла его нет среди PDF выдачи.
    with TemporaryDirectory(dir=directory, prefix=".render-") as temporary:
        staged = Path(temporary) / "content.tmp"
        if staged.write_bytes(content) != len(content):
            raise OSError("Не удалось записать PDF целиком")
        while True:
            target = directory / unique_name(wanted, used)
            try:
                # Файловая система занимает имя одной операцией без замены.
                target.hardlink_to(staged)
            except FileExistsError:
                # Другая сборка успела первой. unique_name уже учла занятое имя.
                if target.is_file() and target.read_bytes() == content:
                    return target
            else:
                return target


def _taken_in(directory: Path) -> set[str]:
    """Имена, уже занятые в каталоге выдачи.

    Спрашивается диск, а не память процесса: кейсы собирают и по одному
    (`render`), и пачкой, и в разные дни — единственное место, где видно все
    прошлые имена сразу, это сам каталог.
    """
    return {item.name for item in directory.iterdir() if item.is_file()}


def _same_content(directory: Path, wanted: str, content: bytes) -> Path | None:
    """Файл с тем же именем и **тем же содержимым**, если он уже лежит.

    Два правила смотрят в разные стороны, и оба нужны. Никогда не затирать
    чужое: имя по ТЗ не опознаёт кейс, и анонимные проекты одной ниши получают
    одинаковое. Но и не плодить одинаковое: рендер детерминирован, и повторный
    `render` того же кейса иначе оставлял бы на диске близнеца за близнецом —
    у контрольной суммы артефакта пропал бы смысл отличать «пересобрали» от
    «переименовали».

    Сравниваются только кандидаты этого имени — «X — Кейс.pdf» и «X — Кейс
    (N).pdf»: чужое имя с тем же содержимым это другой кейс, и трогать его
    нельзя.
    """
    stem, _, suffix = wanted.rpartition(".")
    pattern = re.compile(rf"{re.escape(stem)}(?: \([1-9][0-9]*\))?\.{re.escape(suffix)}")
    for candidate in sorted(directory.iterdir()):
        if not pattern.fullmatch(candidate.name):
            continue
        if candidate.is_file() and candidate.read_bytes() == content:
            return candidate
    return None


def unique_name(name: str, used: set[str]) -> str:
    """Имя, которое не затирает чужой файл. Свободно — возвращается как есть.

    Имя кейса задано ТЗ («название сайта + Кейс»), и **оно не опознаёт кейс**:
    два анонимных проекта одной ниши дают одинаковое «сайт в нише travel —
    Кейс.pdf», а с сентября 2026 — ещё и две кампании одного домена. Совпадение
    законно, потеря файла — нет.

    Правило одно на оба пути выдачи: архив зовёт его для имён внутри ZIP, запись
    на диск — для файлов в каталоге. Когда оно жило только в архиве, `render`
    молча затирал прошлый кейс, и на диске оставался файл с чужим проектом
    внутри — ровно тот класс, что урок L142.
    """
    candidate, counter = name, 2
    stem, _, suffix = name.rpartition(".")
    while candidate in used:
        candidate = f"{stem} ({counter}).{suffix}"
        counter += 1
    used.add(candidate)
    return candidate


def _bounded_name(domain: str, suffix: str) -> str:
    """Оставить место для версии, расширения и счётчика при совпадении имён.

    Начало и конец длинного домена остаются читаемыми. Отпечаток различает
    домены, у которых отличается только сокращённая середина.
    """
    encoded = domain.encode("utf-8")
    budget = _MAX_NAME_BYTES - _COUNTER_BYTES - len(suffix.encode("utf-8"))
    if len(encoded) <= budget:
        return domain + suffix
    mark = f"~{hashlib.sha256(encoded).hexdigest()[:12]}~"
    available = budget - len(mark)
    left = available // 2
    right = available - left
    # На границе среза отбрасываем только неполный символ UTF-8.
    head = encoded[:left].decode("utf-8", errors="ignore")
    tail = encoded[-right:].decode("utf-8", errors="ignore")
    return f"{head}{mark}{tail}{suffix}"


def filename(case: CaseData) -> str:
    """Имя файла: «домен — Кейс vN.pdf».

    **Отступление от ТЗ, названное владельцем 15.09.2026.** ТЗ велит звать файл
    «название сайта + Кейс», а название у скрытого проекта — «сайт в нише X».
    На живом стенде это дало десяток файлов с одинаковым именем, разведённых
    счётчиком: «сайт в нише travel — Кейс (2).pdf», «(4)». Счётчик говорит о
    порядке совпадений и ничего — о самом файле; найти среди них нужный
    невозможно. Владелец решил называть файл доменом у всех проектов,
    **включая скрытые**: анонимность остаётся внутри листа — заголовок, текст и
    графики скрытого проекта его по-прежнему не называют.

    Номер сборки в имени разводит пересборки одного проекта без счётчика.
    Версия `0` (предпросмотр) его не печатает, домен пустой (кейсы, собранные
    до этой правки) — имя падает обратно на заголовок, как было.

    Кириллица не транслитерируется — `zipfile` пишет имена в UTF-8.
    """
    named = case.domain.strip() or case.title.strip()
    stem = _UNSAFE_IN_NAME.sub(" ", named).strip()
    suffix = f" v{case.version}" if case.version else ""
    return _bounded_name(stem or "Сайт", f" — Кейс{suffix}.pdf")
