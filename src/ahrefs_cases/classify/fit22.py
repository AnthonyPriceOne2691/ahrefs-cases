"""Чтение обезличенных оценок SEO и готовых точек А/Б для калибровки.

CSV_COLUMNS задаёт имена столбцов. Порядок столбцов свободный.
Пустая числовая ячейка сохраняется как None. Топ-10 приходит готовым.
Ошибки содержат только номер физической строки и постоянный код.

Запуск: python -m ahrefs_cases.classify.fit22 input.csv active.yml
Снимок YAML содержит payload версии rulesets. Входные точки должны быть
рассчитаны по купленным окнам этой версии. Дополнительный столбец
max_gap_months задаёт максимальный разрыв каждого ряда. Без него вывод
помечен ASSUMED_COMPLETE — расчёт при условии непрерывности рядов.
DIFF содержит код проекта, оценку, группу и код решающего условия.
CURRENT, BEST и NEXT содержат пороги good и medium, число подтверждений
для good, количество совпадений и размер выборки.
"""

from __future__ import annotations

import csv
import io
import math
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import product
from pathlib import Path

import yaml
from pydantic import ValidationError
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from ahrefs_cases.classify.coverage import CoverageGap
from ahrefs_cases.classify.decision import Decision, Evidence
from ahrefs_cases.classify.deltas import between
from ahrefs_cases.classify.points import KW_TOP10, Point
from ahrefs_cases.classify.rules import decide
from ahrefs_cases.classify.thresholds import Thresholds, ThresholdsError, parse
from ahrefs_cases.storage._enums import Group, Metric

PROJECT_CODES = frozenset(f"П{number:02d}" for number in range(1, 23))
METRICS = ("org_traffic", "refdomains", "kw_top3", "kw_top10", "dr")
CSV_COLUMNS = (
    "code",
    "rating",
    "months",
    *(f"{metric}_{side}" for metric in METRICS for side in ("a", "b")),
)


class FitCsvError(ValueError):
    """Ошибка входной таблицы без исходных значений и пути к файлу."""

    def __init__(self, line: int, code: str) -> None:
        self.line = line
        self.code = code
        super().__init__(f"{line} {code}")


@dataclass(frozen=True, slots=True)
class FitPoint:
    org_traffic: float | None
    refdomains: float | None
    kw_top3: float | None
    kw_top10: float | None
    dr: float | None


@dataclass(frozen=True, slots=True)
class FitRow:
    code: str
    rating: Group
    months: int | None
    a: FitPoint
    b: FitPoint
    line: int = 0
    max_gap_months: int | None = None


def _number(value: str, line: int) -> float | None:
    if not value:
        return None
    try:
        result = float(value.replace(",", "."))
    except ValueError:
        raise FitCsvError(line, "INVALID_NUMBER") from None
    if not math.isfinite(result) or result < 0 or "_" in value:
        raise FitCsvError(line, "INVALID_NUMBER")
    return result


def _months(value: str, line: int) -> int | None:
    if not value:
        return None
    if not value.isascii() or not value.isdecimal():
        raise FitCsvError(line, "INVALID_MONTHS")
    try:
        months = int(value)
    except ValueError:
        raise FitCsvError(line, "INVALID_MONTHS") from None
    # Ядро записывает длительность и разрывы в объяснение как float.
    if months > sys.float_info.max:
        raise FitCsvError(line, "INVALID_MONTHS")
    return months


def _point(fields: dict[str, str], side: str, line: int) -> FitPoint:
    values = {metric: _number(fields[f"{metric}_{side}"], line) for metric in METRICS}
    return FitPoint(**values)


def _row(fields: dict[str, str], line: int, seen: set[str]) -> FitRow:
    code = fields["code"]
    if code not in PROJECT_CODES:
        raise FitCsvError(line, "INVALID_CODE")
    if code in seen:
        raise FitCsvError(line, "DUPLICATE_CODE")
    try:
        rating = Group(fields["rating"])
    except ValueError:
        raise FitCsvError(line, "INVALID_RATING") from None
    gap = None
    if "max_gap_months" in fields:
        try:
            gap = _months(fields["max_gap_months"], line)
        except FitCsvError:
            raise FitCsvError(line, "INVALID_GAP") from None
        if gap is None:
            raise FitCsvError(line, "MISSING_COVERAGE")
    return FitRow(
        code=code,
        rating=rating,
        months=_months(fields["months"], line),
        a=_point(fields, "a", line),
        b=_point(fields, "b", line),
        line=line,
        max_gap_months=gap,
    )


def parse_csv(text: str) -> tuple[FitRow, ...]:
    """Разобрать таблицу целиком. При ошибке частичный результат не выдаётся."""
    source = io.StringIO(text.removeprefix("\ufeff"), newline="")
    first = source.readline()
    source.seek(0)
    delimiter = max(",;\t", key=first.count)
    reader = csv.reader(source, delimiter=delimiter, strict=True)
    rows: list[FitRow] = []
    seen: set[str] = set()
    line = 1
    try:
        header = [cell.strip() for cell in next(reader, [])]
        expected = set(CSV_COLUMNS)
        if "max_gap_months" in header:
            expected.add("max_gap_months")
        if len(header) != len(expected) or set(header) != expected:
            raise FitCsvError(line, "INVALID_HEADER")
        while True:
            line = reader.line_num + 1
            cells = next(reader, None)
            if cells is None:
                break
            if not cells:
                continue
            if len(cells) != len(header):
                raise FitCsvError(line, "INVALID_WIDTH")
            fields = dict(zip(header, (cell.strip() for cell in cells), strict=True))
            row = _row(fields, line, seen)
            rows.append(row)
            seen.add(row.code)
    except csv.Error:
        raise FitCsvError(line, "INVALID_CSV") from None
    if not rows:
        raise FitCsvError(line, "EMPTY_TABLE")
    return tuple(rows)


def read_csv(path: Path) -> tuple[FitRow, ...]:
    """Прочитать локальную таблицу UTF-8 или Windows-1251 без обращения к сервису."""
    try:
        data = path.read_bytes()
    except OSError:
        raise FitCsvError(0, "READ_ERROR") from None
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("cp1251")
        except UnicodeDecodeError:
            raise FitCsvError(0, "INVALID_ENCODING") from None
    return parse_csv(text)


@dataclass(frozen=True, slots=True)
class FitCoverage:
    """Подтверждённое покрытие ряда для уже рассчитанных точек."""

    max_gap_months: int
    gap: CoverageGap | None

    def __post_init__(self) -> None:
        if self.max_gap_months < 0:
            raise ValueError("FitCoverage.max_gap_months: INVALID_GAP")


@dataclass(frozen=True, slots=True)
class FitResult:
    code: str
    rating: Group
    group: Group
    matched: bool
    reason_code: str


def _service_point(point: FitPoint) -> Point:
    """Перенести готовые значения. Даты и размеры окон в CSV отсутствуют.

    date.min обозначает неизвестную дату. Она не участвует в between и decide
    без дат периода. При months_used=0 ядро не выдаёт справку о длине окна.
    """
    metrics = {
        Metric.ORG_TRAFFIC: point.org_traffic,
        Metric.REFDOMAINS: point.refdomains,
        Metric.KW_TOP3: point.kw_top3,
        Metric.DR: point.dr,
    }
    values = {key: value for key, value in metrics.items() if value is not None}
    derived = {} if point.kw_top10 is None else {KW_TOP10: point.kw_top10}
    return Point(at=date.min, values=values, derived=derived, months_used=0)


def _reason_code(decision: Decision) -> str:
    """Первое решающее препятствие ближайшей недостигнутой группы.

    Для good все решающие условия выполнены. Показываем первое в порядке
    ядра. Для insufficient_data показываем первый блокирующий факт.
    """
    decisive = [reason for reason in decision.reasons if reason.decisive]
    failed = [reason for reason in decisive if not reason.passed]
    if decision.group is Group.POOR:
        for reason in failed:
            if reason.subject.startswith("medium."):
                return reason.subject
    if failed:
        return failed[0].subject
    if decisive:
        return decisive[0].subject
    raise ValueError("fit22._reason_code: MISSING_DECISIVE_REASON")


def classify_row(row: FitRow, thresholds: Thresholds, coverage: FitCoverage) -> FitResult:
    """Сопоставить оценку с решением ядра по переданной версии порогов."""
    if row.months is None:
        raise ValueError(f"{row.code} MISSING_MONTHS")
    a = _service_point(row.a)
    b = _service_point(row.b)
    decision = decide(
        between(a, b),
        b,
        months_after_start=row.months,
        max_gap_months=coverage.max_gap_months,
        thresholds=thresholds,
        evidence=Evidence(point_a=a, gap=coverage.gap),
    )
    return FitResult(
        code=row.code,
        rating=row.rating,
        group=decision.group,
        matched=decision.group is row.rating,
        reason_code=_reason_code(decision),
    )


def compare(
    rows: Iterable[FitRow], thresholds: Thresholds, *, coverage: Mapping[str, FitCoverage]
) -> tuple[FitResult, ...]:
    """Сохранить порядок CSV. Не предполагать непрерывность неизвестного ряда."""
    results: list[FitResult] = []
    for row in rows:
        facts = coverage.get(row.code)
        if facts is None:
            raise ValueError(f"{row.code} MISSING_COVERAGE")
        results.append(classify_row(row, thresholds, facts))
    return tuple(results)


@dataclass(frozen=True, slots=True)
class FitCandidate:
    """Три перебираемых параметра и число совпадений с оценками SEO."""

    good_pct: int
    medium_pct: int
    supporting_required: int
    matches: int

    def thresholds_for(self, current: Thresholds) -> Thresholds:
        """Сохранить остальные условия переданной версии без изменений."""
        rules = current.model_copy(deep=True)
        rules.good.org_traffic.growth_pct_min = float(self.good_pct)
        rules.medium.org_traffic.growth_pct_min = float(self.medium_pct)
        rules.good.supporting_required = self.supporting_required
        return rules


@dataclass(frozen=True, slots=True)
class FitRanking:
    """Полный рейтинг сетки отчёта №1634 в порядке предпочтения."""

    ranked: tuple[FitCandidate, ...]

    @property
    def best(self) -> FitCandidate:
        return self.ranked[0]

    @property
    def runners_up(self) -> tuple[FitCandidate, ...]:
        return self.ranked[1:4]


def rank_thresholds(
    rows: Iterable[FitRow], thresholds: Thresholds, *, coverage: Mapping[str, FitCoverage]
) -> FitRanking:
    """Перебрать 9 × 5 × 2 набора на одной и той же выборке.

    Сначала больше совпадений, затем меньше суммарное расстояние от текущих
    порогов в шагах сетки. Один шаг равен пяти процентным пунктам или одному
    подтверждению. При равенстве сравниваем good, medium и число подтверждений.
    """
    sample = tuple(rows)
    if not sample:
        raise ValueError("fit22.rank_thresholds: EMPTY_TABLE")
    if len({row.code for row in sample}) != len(sample):
        raise ValueError("fit22.rank_thresholds: DUPLICATE_CODE")
    current_good = Decimal(str(thresholds.good.org_traffic.growth_pct_min))
    current_medium = Decimal(str(thresholds.medium.org_traffic.growth_pct_min))
    current_support = thresholds.good.supporting_required

    def sort_key(item: FitCandidate) -> tuple[int, Decimal, int, int, int]:
        distance = (
            abs(item.good_pct - current_good) / 5
            + abs(item.medium_pct - current_medium) / 5
            + abs(item.supporting_required - current_support)
        )
        return -item.matches, distance, item.good_pct, item.medium_pct, item.supporting_required

    candidates: list[FitCandidate] = []
    for good, medium, support in product(range(30, 71, 5), range(5, 26, 5), (1, 2)):
        rules = FitCandidate(good, medium, support, 0).thresholds_for(thresholds)
        results = compare(sample, rules, coverage=coverage)
        matches = sum(result.matched for result in results)
        candidates.append(FitCandidate(good, medium, support, matches))
    return FitRanking(tuple(sorted(candidates, key=sort_key)))


def _yaml_line(root: Node | None, location: Sequence[str | int]) -> int:
    """Найти строку поля или ближайшего существующего родителя."""
    node = root
    for part in location:
        if not isinstance(node, MappingNode):
            break
        child = next((value for key, value in node.value if key.value == part), None)
        if child is None:
            break
        node = child
    return node.start_mark.line + 1 if node is not None else 1


def _check_yaml_keys(root: Node | None) -> None:
    """Проверить ключи каждого словаря до потери повторов при загрузке YAML."""
    if root is None:
        return
    pending: list[Node] = [root]
    visited: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        if isinstance(node, SequenceNode):
            pending.extend(reversed(node.value))
        elif isinstance(node, MappingNode):
            keys: set[str] = set()
            for key, _ in node.value:
                if isinstance(key, ScalarNode):
                    if key.value in keys:
                        raise FitCsvError(key.start_mark.line + 1, "DUPLICATE_YAML_KEY")
                    keys.add(key.value)
            pending.extend(value for _, value in reversed(node.value))


def _read_active(path: Path) -> Thresholds:
    """Прочитать только явно переданную версию. Диагностика не раскрывает YAML."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        raise FitCsvError(0, "RULESET_READ_ERROR") from None
    except UnicodeDecodeError as exc:
        line = exc.object[: exc.start].count(b"\n") + 1
        raise FitCsvError(line, "RULESET_ENCODING") from None
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        _check_yaml_keys(root)
        payload = yaml.safe_load(text)
    except FitCsvError:
        raise
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        raise FitCsvError(mark.line + 1 if mark else 1, "INVALID_YAML") from None
    except (ValueError, OverflowError, RecursionError):
        raise FitCsvError(1, "INVALID_YAML") from None
    if not isinstance(payload, dict):
        raise FitCsvError(1, "INVALID_RULESET")
    try:
        rules = parse(payload)
    except ThresholdsError as exc:
        cause = exc.__cause__
        location = cause.errors()[0]["loc"] if isinstance(cause, ValidationError) else ()
        raise FitCsvError(_yaml_line(root, location), "INVALID_RULESET") from None
    _check_active_groups(rules, root)
    return rules


def _check_active_groups(rules: Thresholds, root: Node | None) -> None:
    """Проверить наличие групп и конечность порогов с привязкой к строкам YAML."""
    for name in ("good", "medium"):
        if name not in rules.groups:
            raise FitCsvError(_yaml_line(root, ("groups",)), "MISSING_GROUP")
        if not math.isfinite(rules.groups[name].org_traffic.growth_pct_min):
            location = ("groups", name, "org_traffic", "growth_pct_min")
            raise FitCsvError(_yaml_line(root, location), "INVALID_RULESET")


def _report(rows: tuple[FitRow, ...], rules: Thresholds) -> str:
    """Сформировать отчёт целиком до первой записи в stdout."""
    coverage: dict[str, FitCoverage] = {}
    assumed = 0
    for row in rows:
        if row.months is None:
            raise FitCsvError(row.line, "MISSING_MONTHS")
        gap = row.max_gap_months
        if gap is None:
            assumed += 1
            gap = 0
        coverage[row.code] = FitCoverage(gap, None)
    current = compare(rows, rules, coverage=coverage)
    ranking = rank_thresholds(rows, rules, coverage=coverage)
    lines = [f"ASSUMED_COMPLETE {assumed}"] if assumed else []
    lines.extend(
        f"DIFF {item.code} {item.rating.value} {item.group.value} {item.reason_code}"
        for item in current
        if not item.matched
    )
    matches = sum(item.matched for item in current)
    good = rules.good.org_traffic.growth_pct_min
    medium = rules.medium.org_traffic.growth_pct_min
    support = rules.good.supporting_required
    lines.append(f"CURRENT {good} {medium} {support} {matches} {len(rows)}")
    for index, variant in enumerate((ranking.best, *ranking.runners_up)):
        label = "BEST" if index == 0 else "NEXT"
        lines.append(
            f"{label} {variant.good_pct} {variant.medium_pct} {variant.supporting_required} "
            f"{variant.matches} {len(rows)}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Два локальных входных файла. Строка 0 означает ошибку до чтения строк."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("0 INVALID_ARGUMENTS", file=sys.stderr)
        return 1
    try:
        rows = read_csv(Path(args[0]))
        rules = _read_active(Path(args[1]))
        report = _report(rows, rules)
    except FitCsvError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
