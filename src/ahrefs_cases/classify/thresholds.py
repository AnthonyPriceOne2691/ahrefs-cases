"""Пороги классификации: типизированная модель поверх `Ruleset.payload`.

Рабочие пороги живут **в базе**, версиями, и правятся людьми без деплоя — это
требование ТЗ, а не удобство: пороги калибруются итерациями по 10 доменов с
экспертной оценкой, и каждая правка должна оставлять прошлые вердикты
объяснимыми. `config/thresholds.example.yml` — сид первого запуска и справочник
по структуре; правка файла на живом сервисе ничего не меняет.

Разбор строгий и с внятной ошибкой. Пороги приходят из базы, куда их пишет
человек через интерфейс (Ф6): опечатка в структуре обязана падать при чтении с
указанием места, а не превращаться в `None` внутри сравнения, где она станет
тихо неверной группой.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ahrefs_cases import config


class ThresholdsError(ValueError):
    """Пороги нельзя применить: структура не та.

    Отдельный тип, потому что реакция на него особая — не «проект не
    классифицирован», а «классифицировать нельзя ничем»: считать по дефолтам
    значило бы вынести вердикты по порогам, которых никто не утверждал.
    """


class _Model(BaseModel):
    """База: лишние ключи запрещены.

    `extra="forbid"` осознанно, в отличие от конфига приложения. В `.env` живут
    переменные всех доменов, а здесь — один документ, который человек правит
    руками: опечатка `growth_pct_mim` при `extra="ignore"` дала бы порог по
    умолчанию и молча сдвинула границу группы.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Windows(_Model):
    """Окна усреднения точек А и Б."""

    point_a_months: int = Field(2, ge=1, le=12)
    point_b_months: int = Field(2, ge=1, le=12)
    baseline: str = "period"
    pre_start_baseline_months: int = Field(0, ge=0, le=12)
    """Опция ТЗ «показать, что рост начался после старта работ». По умолчанию 0
    (выключено); сам расчёт baseline — Ф3б."""
    point_b_after_end_months: int = Field(0, ge=0, le=12)
    """Через сколько месяцев после конца работ мерить точку Б (Z75): эффект SEO
    приходит с опозданием, и решено мерить его, а не день сдачи.
    Ноль — на конце работ. Умолчание именно 0: сохранённые версии поля не знают,
    и пересчёт по той же версии после выкатки обязан дать тот же вердикт."""


class Eligibility(_Model):
    """Когда классифицировать нельзя вовсе."""

    min_months_after_start: int = Field(3, ge=1, le=36)
    max_series_gap_months: int = Field(2, ge=0, le=24)
    min_traffic_point_b: float = Field(0, ge=0)
    """Страховка от «+400 % на сайте с 40 визитами». Не из ТЗ, по умолчанию 0."""


class TrafficRule(_Model):
    """Условие по главной метрике — органическому трафику."""

    growth_pct_min: float
    growth_abs_min: float | None = None
    growth_pct_max: float | None = None
    or_high_pct_low_abs: bool = False
    """Вилка «средних» из Приложения А: сюда же попадает проект с ростом
    ≥ 50 %, но абсолютным приростом меньше порога «хороших»."""
    from_zero_abs_min: float | None = Field(None, gt=0)
    """Рост с нуля: в точке А трафика не было, процента нет — решает прирост визитов (Z69).

    `None` — порога в версии нет, и такой проект в группу не проходит, как до
    поля. Ноль запрещён: «прирост от 0» пропускал бы и 0 → 0, то есть читался бы
    рабочим правилом, которое пропускает всех.
    """


class Supporting(_Model):
    """Подтверждающие метрики: ссылочное, позиции и — если порог задан — DR."""

    refdomains_growth_pct_min: float
    kw_top10_growth_pct_min: float
    kw_top3_growth_pct_min: float | None = Field(None, gt=0)
    """Рост числа ключей в топ-3, %: метрика ключей засчитана, если вырос топ-10 **или** топ-3 (Z71).

    Метрика остаётся одной из трёх, а не становится четвёртой: ключ, перешедший с
    4–10 мест в 1–3, топ-10 не двигает, а засчитанный дважды сделал бы «две из
    трёх» из одной. `None` — только топ-10, как до поля. Ноль запрещён по той же
    причине, что у DR: «рост от 0 %» засчитывал бы сайт без роста (L95).
    """
    dr_growth_abs_min: float | None = Field(None, gt=0)
    """Прирост DR в пунктах — третья подтверждающая метрика (Z71).

    Пункты, а не проценты: DR — логарифмическая шкала 0–100, и +5 у DR 10 и у DR 60
    в процентах — разные вещи, а от DR 0 процента нет вовсе. `None` — DR не
    считается, подтверждающих метрик две, как до поля. Ноль запрещён: «прирост от
    нуля» засчитывал бы сайт без роста и читался бы рабочим правилом (L95).
    """
    refdomains_from_zero_abs_min: float | None = Field(None, gt=0)
    """Рост ссылающихся доменов с нуля, штук (Z72): в точке А их не было, процента нет — решает прирост.

    `None` — с нуля не засчитывается, как до поля: как засчитывать — вопрос
    открыт, и пустое поле — один из ответов. Ноль запрещён: «прирост от 0»
    засчитывал бы и 0 → 0 (L95). Метрики порог не добавляет — он второй путь той же.
    """
    kw_from_zero_abs_min: float | None = Field(None, gt=0)
    """Рост ключей с нуля, штук (Z72): у топ-10 — когда в точке А их не было, у топ-3 — так же.

    Один порог на метрику ключей, а не по порогу на топ-10 и топ-3: метрика одна
    (Z71), а при нуле в топ-10 топ-3 тоже с нуля и его прирост не больше. `None` и
    ноль — как у ссылающихся доменов.
    """

    def metrics_given(self) -> int:
        """Сколько подтверждающих метрик задаёт версия: две или три (топ-3 — внутри ключей)."""
        return 2 if self.dr_growth_abs_min is None else 3


class GroupRule(_Model):
    """Правило одной группы целиком."""

    org_traffic: TrafficRule
    supporting_required: int = Field(1, ge=0, le=3)
    supporting: Supporting
    min_months_after_start: int = Field(3, ge=1, le=36)

    @model_validator(mode="after")
    def supporting_is_reachable(self) -> GroupRule:
        """«Нужно N подтверждающих» не больше, чем задано: иначе группа недостижима молча (Z71)."""
        given = self.supporting.metrics_given()
        if self.supporting_required > given:
            message = (
                f"supporting_required = {self.supporting_required}, а подтверждающих "
                f"метрик задано {given}: группа недостижима — ни один проект в неё не "
                "попадёт. Третья метрика — порог DR (supporting.dr_growth_abs_min): "
                "задайте его или уменьшите supporting_required."
            )
            raise ValueError(message)
        return self


class Duration(_Model):
    normalize_after_months: int = Field(0, ge=0, le=60)
    """Нормализация на длительность работ: «чем дольше срок, тем слабее результат».

    Требование ТЗ есть, **формулы от заказчика нет**, поэтому блок не
    реализован. До 11.09.2026 поле просто разбиралось и молчало — и это был
    худший из вариантов: в документе порогов оно выглядит рабочим, а в
    интерфейсе Ф6 будет полем ввода. Поставив здесь 12 на калибровке, заказчик
    увидел бы прежние группы и сделал вывод о порогах, а не о нереализованном
    блоке.

    Поэтому ненулевое значение теперь **отказывает**, а не игнорируется. Когда
    формула придёт, отказ снимается вместе с реализацией — одним изменением,
    в одном месте.
    """

    @model_validator(mode="after")
    def normalization_is_not_implemented(self) -> Duration:
        if self.normalize_after_months:
            message = (
                "duration.normalize_after_months = "
                f"{self.normalize_after_months}, но нормализация на длительность "
                "работ не реализована: формулы от заказчика нет (ТЗ требует "
                "«чем дольше срок работ, тем слабее результат», формула не "
                "прислана). Считать по этой версии порогов нельзя — вердикты "
                "выглядели бы нормализованными, не будучи ими. Поставьте 0, "
                "пока формула не придёт."
            )
            raise ValueError(message)
        return self


class Guards(_Model):
    end_vs_peak_min_pct: float = Field(0, ge=0, le=100)


class ScoreWeights(_Model):
    org_traffic_growth_pct: float = 0.4
    org_traffic_growth_abs: float = 0.3
    kw_top3_growth_abs: float = 0.2
    refdomains_growth_pct: float = 0.1


class Score(_Model):
    weights: ScoreWeights = Field(default_factory=ScoreWeights)


class Thresholds(_Model):
    """Полный набор порогов одной версии."""

    version: str
    windows: Windows = Field(default_factory=Windows)
    eligibility: Eligibility = Field(default_factory=Eligibility)
    groups: dict[str, GroupRule]
    duration: Duration = Field(default_factory=Duration)
    guards: Guards = Field(default_factory=Guards)
    score: Score = Field(default_factory=Score)

    @property
    def good(self) -> GroupRule:
        return self._group("good")

    @property
    def medium(self) -> GroupRule:
        return self._group("medium")

    def _group(self, name: str) -> GroupRule:
        rule = self.groups.get(name)
        if rule is None:
            message = f"в порогах версии {self.version} нет группы {name!r}"
            raise ThresholdsError(message)
        return rule


def parse(payload: dict[str, Any]) -> Thresholds:
    """`Ruleset.payload` → пороги. Ошибка структуры называет поле."""
    try:
        return Thresholds.model_validate(payload)
    except ValidationError as exc:
        message = f"пороги нельзя применить: {exc.error_count()} ошибок структуры\n{exc}"
        raise ThresholdsError(message) from exc


def load_seed(path: Path | None = None) -> Thresholds:
    """Прочитать сид из файла. Используется **только** при первом наполнении базы."""
    source = path or config.classify.thresholds_seed_path
    if not source.exists():
        message = f"сид порогов не найден: {source}"
        raise ThresholdsError(message)
    raw = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        message = f"{source}: ожидался словарь порогов"
        raise ThresholdsError(message)
    return parse(raw)
