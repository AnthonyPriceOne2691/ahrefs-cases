"""Структура кейса: числа и подписи, готовые к рендеру.

Ни вёрстки, ни текста — только то, что кейс показывает, в виде, одинаковом для
всех форматов: PDF, веб-карточка, будущий PPTX. Числа считаются один раз, иначе
три формата покажут три разных результата по одному проекту.

Два свойства структуры, которые легко потерять: **непубличность (NDA) — часть
кейса, а не решение рендера** — с 07.10.2026 лист — бриф копирайтеру, домен на
нём назван всегда, а NDA предупреждает в шапке; и **метрика, которой не
покупали, выпадает из кейса целиком** — не ноль и не пустой график (урок L30).
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from types import MappingProxyType

from ahrefs_cases.classify.deltas import Delta
from ahrefs_cases.classify.points import KW_TOP10
from ahrefs_cases.collect.measurement import EndLimit, measure
from ahrefs_cases.storage import geo as geo_module
from ahrefs_cases.storage._enums import Group, Metric
from ahrefs_cases.storage.brief import service_label

KW_TOTAL = "kw_total"
"""«Число ключей» из must-have списка ТЗ — сумма пяти корзин распределения.

Живёт здесь, а не рядом с `KW_TOP10` в `classify/points.py`, потому что
классификация им не пользуется: в правилах участвует только топ-10. Показывает
его один кейс, и правило показа — его дело.

Гипотеза H7 реестра находок: сумма корзин равна `organic_keywords` Ahrefs.
Замером не подтверждена, проверяется в Ф7 глазами — поэтому подпись честно
говорит «сумма корзин», а не «видимость».
"""

SUBJECT_LABELS: Mapping[str, str] = MappingProxyType(
    {
        Metric.ORG_TRAFFIC.value: "органический трафик",
        KW_TOP10: "ключи в топ-10",
        Metric.KW_TOP3.value: "ключи в топ-3",
        KW_TOTAL: "число ключей (сумма корзин)",
        Metric.REFDOMAINS.value: "ссылающиеся домены",
        # Перед «$» неразрывный пробел: перенос оставлял «стоимость трафика,» в конце
        # строки листа, а «$» уносил на следующую (Z59).
        Metric.ORG_COST.value: "стоимость трафика,\u00a0$",
        Metric.DR.value: "Domain Rating",
    }
)
"""Подписи метрик в кейсе, один словарь на все форматы. Подписи нет — метрики
нет: берётся по ключу, а не `.get` с подстановкой имени поля (урок L23)."""

CASE_SUBJECTS: tuple[str, ...] = (
    Metric.ORG_TRAFFIC.value,
    KW_TOP10,
    Metric.KW_TOP3.value,
    KW_TOTAL,
    Metric.REFDOMAINS.value,
    Metric.ORG_COST.value,
    Metric.DR.value,
)
"""Что кейс показывает в блоке «А → Б» и в каком порядке: первой главная
метрика ТЗ, за ней видимость, дальше ссылочное и деньги. Корзины глубже топ-10
поштучно не показываются — они нужны суммой, и сумма это `kw_total`."""


CHART_SUBJECTS: tuple[str, ...] = (Metric.ORG_TRAFFIC.value, KW_TOP10, Metric.KW_TOP3.value)
"""Что показывается кривой. ТЗ называет две динамики — трафика и позиций;
позиции рисуются двумя рядами на одном графике: топ-10 и вложенный в него
топ-3. Ссылающиеся домены остаются числом в таблице: третья кривая съела бы
место, а ТЗ её не просит."""


@dataclass(frozen=True, slots=True)
class CaseSeries:
    """Месячный ряд под кривую — по измеренным точкам, без интерполяции.

    Пропущенный месяц отсутствует и здесь: дорисовать его линией значило бы
    показать клиенту месяц, которого мы не мерили.
    """

    subject: str
    points: tuple[tuple[date, float], ...]

    @property
    def label(self) -> str:
        return SUBJECT_LABELS[self.subject]


class CaseOutcome(StrEnum):
    """Чем закончилась попытка собрать кейс. Исходов шесть, а не два.

    «Не положен по группе», «данных не хватило», «вердикта нет» и «вердикт не
    про эти данные» ведут к разным действиям — ничего не делать, докупить
    историю, классифицировать, переклассифицировать по рядам вердикта, — и
    слияние их в «кейса нет» оставляет человека без следующего шага (L32, L34).
    Каждый исход ступень кейсов пишет в журнал прогона своим значением
    (`RunItemOutcome.CASE_…`, собранный — `ok`, упавший — `failed`).
    """

    BUILT = "built"
    NOT_ELIGIBLE = "not_eligible"
    """Группа `poor`: по ТЗ кейс не формируется, формируется диагностика."""

    INSUFFICIENT_DATA = "insufficient_data"
    """Группа `insufficient_data`: вопрос не к результату, а к данным."""

    NO_VERDICT = "no_verdict"
    """Проект не классифицирован этой версией порогов: кейс собирать не из чего."""

    VERDICT_MISMATCH = "verdict_mismatch"
    """Вердикт посчитан не по тем рядам, которые к нему показывают.

    Три случая, одно действие: источник вердикта другой, источник не записан
    вовсе (вердикт старше поставки) или числа точек не воспроизводятся по
    серии — ряды докупили после решения. Кейс в таком состоянии собрался бы из
    двух разных миров: таблица из одного, кривая из другого (Z10). Лечится
    бесплатным `classify` по рядам, по которым вынесен вердикт, — не по
    текущему режиму; чем именно не сошлось, говорит `CaseAttempt.detail`."""

    FAILED = "failed"
    """Сборка проекта упала: исключение, его текст и первопричина — в
    `CaseAttempt.detail` (`collect.run_journal.failure_reason`, как у упавшего прогона).

    Исход проекта, а не конец сборки: пока ловился только контент-запрет, ниша
    «B2B» уронила пачку целиком — ни одного PDF и ни одной судьбы в журнале
    (Z54). Ошибка базы сюда не попадает: она рвёт транзакцию всем следующим, и
    сборка падает, как прежде."""


@dataclass(frozen=True, slots=True)
class CaseImage:
    """Скрин брифа: отчёт Ahrefs (`ahrefs`) или экран видимости в ИИ (`ai`)."""

    kind: str
    caption: str
    mime: str
    content: bytes


@dataclass(frozen=True, slots=True)
class Change:
    """Изменение метрики от А к Б — обёртка вокруг `Delta` классификации, а не
    вторая копия арифметики: кейс показывает ровно её результат."""

    subject: str
    delta: Delta

    @property
    def label(self) -> str:
        return SUBJECT_LABELS[self.subject]

    @property
    def before(self) -> float:
        return self.delta.before

    @property
    def after(self) -> float:
        return self.delta.after

    @property
    def absolute(self) -> float:
        return self.delta.absolute

    @property
    def pct(self) -> float | None:
        """`None` — рост от нулевой базы: процента у него нет."""
        return self.delta.pct

    @property
    def grew(self) -> bool:
        return self.delta.grew


@dataclass(frozen=True, slots=True)
class Period:
    """Период работ. Конец задаёт агентство, даже если работы продолжаются."""

    start: date
    end: date

    @property
    def months(self) -> int:
        """Длительность в месяцах, включая месяцы старта и конца."""
        return (self.end.year - self.start.year) * 12 + self.end.month - self.start.month + 1


def data_span(period: Period, window_a: Sequence[date], window_b: Sequence[date]) -> Period:
    """Отрезок, который покрывают точки кейса: от окна точки А до окна точки Б (Z65, Z67, Z75).

    Пока точки стоят на границах периода, отрезок — сам период работ. У сайта моложе
    периода он начинается первым месяцем окна точки А; кончается последним месяцем окна
    точки Б, если тот не месяц конца работ: раньше — период ещё идёт, позже — точка Б через
    N мес. после конца работ. Окон нет (кейс собран до них) — период как есть: о сдвиге мы
    не знаем. Окна — вердикта, а не рядов: ряды докупают и после него, а числа листа —
    точки вердикта (урок L41). Правило одно на лист, текст кейса и бриф листа и карточки.
    """
    start, end = period.start, period.end
    if window_a and window_a[0] > date(start.year, start.month, 1):
        start = window_a[0]
    if window_b and window_b[-1] != date(end.year, end.month, 1):
        last = window_b[-1]
        end = date(last.year, last.month, monthrange(last.year, last.month)[1])
    return Period(start=start, end=end)


@dataclass(frozen=True, slots=True)
class AfterEnd:
    """Точка Б после конца работ (Z75): сколько месяцев просит версия, сколько прошло, что срезало."""

    asked: int
    """N из версии порогов (`windows.point_b_after_end_months`)."""
    went: int
    """Месяцев от конца работ до конца измерения: N, меньше — не прошли или срезала кампания."""
    limit: EndLimit
    next_start: date | None = None
    """Старт следующей кампании сайта — только когда конец измерения поставила она."""

    @classmethod
    def measured(
        cls, period_end: date, day: date, *, after_end_months: int, next_start: date | None
    ) -> AfterEnd | None:
        """Конец измерения на день вердикта — той же `measure`, что вердикт, смета и сверка.

        `None` — показ как до сдвига: версия без него (N = 0, M204) и период, который ещё
        идёт (M206), о месяцах после конца работ молчат.
        """
        if after_end_months == 0:
            return None
        end = measure(period_end, day, after_end_months=after_end_months, next_start=next_start)
        if end.at < period_end:
            return None
        went = (end.at.year - period_end.year) * 12 + end.at.month - period_end.month
        cut = next_start if end.limit is EndLimit.NEXT_CAMPAIGN else None
        return cls(asked=after_end_months, went=went, limit=end.limit, next_start=cut)

    @property
    def passed(self) -> str:
        """«после конца работ прошёл 1 мес. из 3» — глагол как в справке вердикта."""
        verb = "прошёл" if self.went == 1 else "прошло"
        return f"после конца работ {verb} {self.went} мес. из {self.asked}"


def late_point_a(period: Period, window_a: Sequence[date]) -> date | None:
    """Месяц, с которого посчитана точка А, если он позже месяца старта (Z67); иначе `None`."""
    start = data_span(period, window_a, ()).start
    return start if start != period.start else None


@dataclass(frozen=True, slots=True)
class CaseData:
    """Кейс как данные: блоки ТЗ, изменения А → Б, подсветка и кривые."""

    title: str
    """Домен в человеческом виде. С 07.10.2026 — у всех проектов: лист стал брифом
    для копирайтера, и домен ему нужен всегда."""

    anonymized: bool
    """Проект под NDA (`not publishable`). Домен лист всё равно называет, а в шапке
    предупреждает копирайтера: в тексте кейса домен и клиента не раскрывать."""

    geo: str
    """Канон `storage.geo`: «DE», «DE,AT,CH» или «WW». Словами — `geo_label`."""

    niche: str
    service: str
    """Услуга из файла: `linkbuilding`, `seo` или своё слово. Словами — `service_label`."""

    period: Period
    work_volume: int | None
    """Объём работ из входного файла. `None` — блока «что сделали» в кейсе нет:
    поле по ТЗ необязательное, и «0 ссылок» было бы выдумкой."""

    group: Group
    ruleset_version: str
    """Версия порогов **того вердикта**, который породил кейс, а не действующей
    сейчас: иначе кейс объяснялся бы порогами, по которым его не выносили."""

    changes: tuple[Change, ...]
    highlights: tuple[Change, ...] = ()
    """Что подсвечено: правило выбора — `cases.highlights`. Подсветка попадает и
    в плитки листа, и в текст, поэтому решается один раз здесь."""

    narrative: str = ""
    """Текст кейса по числам. Пусто — законное состояние: кейс собран, но текст
    не просили (например, при предпросмотре списка командой `cases`)."""

    series: tuple[CaseSeries, ...] = ()
    """Ряды под кривые. Пусто — законное состояние: метрик под кривые не
    покупали, и кейс выходит без графиков, а не с пустыми осями."""

    window_a: tuple[date, ...] = ()
    window_b: tuple[date, ...] = ()
    """Месяцы, по которым усреднены точки А и Б.

    Лежат в кейсе, потому что их показывают: последний измеренный месяц кривой
    и точка Б различаются по построению, и рядом на листе это читается как
    ошибка, пока не видно окна.
    """

    domain: str = ""
    """Домен проекта **всегда**, даже когда он скрыт в заголовке.

    Нужен одному — имени файла. Решение владельца 15.09.2026: файл называется
    доменом и у скрытых проектов тоже, потому что найти нужный PDF среди
    десятка «сайт в нише travel — Кейс (2).pdf» невозможно. Анонимность при
    этом **остаётся внутри листа**: заголовок, текст и графики скрытого проекта
    его по-прежнему не называют. Это отступление от ТЗ, названное вслух.

    Пусто — законное состояние: кейсы, собранные до этой правки, и предпросмотр;
    имя тогда падает обратно на заголовок, как было.
    """

    version: int = 0
    """Номер сборки. В имени файла он разводит пересборки одного проекта; до
    15.09.2026 их разводил счётчик `(2)`, `(4)`, который говорил о порядке
    совпадений и ничего — о самом файле. `0` — версия неизвестна (предпросмотр),
    тогда в имени её нет."""

    owner: str = ""
    client: str = ""
    target_mode: str = "subdomains"
    """Как считали домен в Ahrefs — тем же режимом открываются ссылки на отчёты."""

    brief: dict[str, str] = field(default_factory=dict)
    """Бриф копирайтеру из карточки и файла (`storage.brief`): ключ поля → значение."""

    screenshots: tuple[CaseImage, ...] = ()
    """Скрины, которые специалист загрузил в карточку, — в порядке загрузки."""

    geo_note: str | None = None
    """Оговорка, когда ряды куплены не по первой стране проекта (`storage.geo.rows_note`, Z53)."""

    after_end: AfterEnd | None = None
    """Точка Б после конца работ — что поставило конец измерения (Z75). `None` — версия без
    сдвига или период ещё идёт: лист, текст и бриф — как до сдвига."""

    @property
    def geo_label(self) -> str:
        """Страны словами — «Германия (DE)»: на листе и в тексте код один не читается."""
        return geo_module.label(self.geo)

    @property
    def service_label(self) -> str:
        """Услуга словами — «Линкбилдинг», а не ключ файла `linkbuilding`.

        Подпись одна на шапку листа «Динамика» и пункт «Услуга» листа брифа (урок
        L142): бриф переводил ключ в подпись, а шапка печатала ключ как есть, и на
        одном PDF услуга называлась двумя словами (Z62). Правило одно —
        `storage.brief.service_label`, его же берёт подстановка брифа; ключ не из
        списка — как записан в файле: чужое слово лучше выдуманной подписи.
        """
        return service_label(self.service)

    @property
    def shown(self) -> Period:
        """Отрезок данных листа «Динамика» — `data_span` по окнам точек этого кейса."""
        return data_span(self.period, self.window_a, self.window_b)

    def change(self, subject: str) -> Change | None:
        """Изменение по метрике — или `None`, если её в кейсе нет."""
        for change in self.changes:
            if change.subject == subject:
                return change
        return None


@dataclass(frozen=True, slots=True)
class CaseAttempt:
    """Попытка собрать кейс по одному проекту: исход и, если получилось, кейс."""

    domain: str
    outcome: CaseOutcome
    case: CaseData | None = None
    project_id: int | None = None
    """Чья попытка — у каждого исхода: журнал прогона пишет судьбу по номеру
    проекта, домен у двух кампаний одного сайта один (Z39). `None` — только у
    попыток, собранных руками в тестах."""

    verdict_id: int | None = None
    """Откуда кейс: нужно записи. `None` у исходов, где кейса нет."""

    stale_subjects: tuple[str, ...] = ()
    """Метрики, которые куплены, но которых нет в вердикте: он старше данных.
    Почему так выходит на ровном месте — `builder.stale_subjects`."""

    detail: str = ""
    """Почему исход такой — словами, для человека. Пусто у исходов, которые
    объясняются своим именем. У `verdict_mismatch` заполнено всегда: «кейса
    нет» без причины отправляет человека искать поломку там, где сработало
    правило (класс уроков L32, L34)."""


@dataclass(frozen=True, slots=True)
class CaseReport:
    """Итог сборки в числах для человека.

    Считает **проекты**, а не строки и не метрики (урок L13), и печатает все
    исходы, включая нулевые: строка «данных не хватило: 0» — это ответ,
    а её отсутствие человек прочитает как «таких не было», не различив с
    «не проверяли».
    """

    ruleset_version: str
    attempts: tuple[CaseAttempt, ...]

    def by_outcome(self, outcome: CaseOutcome) -> list[CaseAttempt]:
        return [attempt for attempt in self.attempts if attempt.outcome is outcome]

    def as_lines(self) -> list[str]:
        counts = {
            "кейс собран": CaseOutcome.BUILT,
            "кейс не положен по группе": CaseOutcome.NOT_ELIGIBLE,
            "данных не хватило": CaseOutcome.INSUFFICIENT_DATA,
            "вердикта этой версии нет": CaseOutcome.NO_VERDICT,
            "вердикт не про эти данные": CaseOutcome.VERDICT_MISMATCH,
            "сборка упала": CaseOutcome.FAILED,
        }
        lines = [
            f"пороги версии {self.ruleset_version}",
            f"проектов рассмотрено: {len(self.attempts)}",
        ]
        lines.extend(f"{name}: {len(self.by_outcome(outcome))}" for name, outcome in counts.items())
        stale = [attempt for attempt in self.attempts if attempt.stale_subjects]
        if stale:
            # Не исход, а расхождение: печатается, только когда оно есть —
            # иначе строка «0» приучает её не читать.
            lines.append(
                f"вердикт старше купленных данных: {len(stale)} — перезапустите `classify`"
            )
        return lines
