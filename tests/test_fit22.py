"""Синтетическая проверка CSV для сверки оценок SEO. Без рабочих данных."""

from __future__ import annotations

import csv
import io
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ahrefs_cases.classify.fit22 import (
    CSV_COLUMNS,
    FitCandidate,
    FitCoverage,
    FitCsvError,
    FitPoint,
    FitRow,
    classify_row,
    compare,
    main,
    parse_csv,
    rank_thresholds,
    read_csv,
)
from ahrefs_cases.classify.thresholds import Thresholds, load_seed
from ahrefs_cases.storage._enums import Group

HEADER = (
    "code",
    "rating",
    "months",
    "org_traffic_a",
    "org_traffic_b",
    "refdomains_a",
    "refdomains_b",
    "kw_top3_a",
    "kw_top3_b",
    "kw_top10_a",
    "kw_top10_b",
    "dr_a",
    "dr_b",
)


def _row(code: str = "П01", rating: str = "good") -> list[str]:
    return [code, rating, "12", "0", "500", "", "20", "3", "7", "10", "16", "0", "5.5"]


def _csv(*rows: list[str], delimiter: str = ",") -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=delimiter)
    writer.writerow(HEADER)
    writer.writerows(rows)
    return stream.getvalue()


def test_all_codes_and_ratings() -> None:
    ratings = ("good", "medium", "poor", "insufficient_data")
    source = [_row(f"П{i:02d}", ratings[(i - 1) % 4]) for i in range(1, 23)]
    rows = parse_csv(_csv(*source))
    assert tuple(CSV_COLUMNS) == HEADER
    assert len(rows) == 22
    assert [row.code for row in rows] == [f"П{i:02d}" for i in range(1, 23)]
    assert [row.rating for row in rows] == [Group(item[1]) for item in source]
    assert {row.rating for row in rows} == set(Group)


def test_points_keep_missing_values_separate_from_zero() -> None:
    row = parse_csv(_csv(_row()))[0]
    assert row.months == 12
    assert row.a == FitPoint(0.0, None, 3.0, 10.0, 0.0)
    assert row.b == FitPoint(500.0, 20.0, 7.0, 16.0, 5.5)
    assert row.a.refdomains is None
    assert row.a.org_traffic == 0.0


@pytest.mark.parametrize("column", range(3, 13))
def test_each_metric_preserves_blank_and_zero(column: int) -> None:
    blank = _row()
    zero = _row("П02")
    blank[column] = "  "
    zero[column] = "0"
    first, second = parse_csv(_csv(blank, zero))
    metric, side = HEADER[column].rsplit("_", 1)
    assert getattr(getattr(first, side), metric) is None
    assert getattr(getattr(second, side), metric) == 0.0


def test_missing_months_are_distinct_from_zero() -> None:
    first = _row()
    second = _row("П22")
    first[2] = ""
    second[2] = "0"
    rows = parse_csv(_csv(first, second))
    assert rows[0].months is None
    assert rows[1].months == 0


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp1251"])
def test_local_csv_with_decimal_comma(tmp_path: Path, encoding: str) -> None:
    source = _row()
    source[-1] = "5,25"
    path = tmp_path / "fit.csv"
    path.write_bytes(_csv(source, delimiter=";").encode(encoding))
    assert read_csv(path)[0].b.dr == 5.25


def test_column_order_does_not_change_points() -> None:
    header = ",".join(reversed(HEADER))
    data = ",".join(reversed(_row()))
    assert parse_csv(f"{header}\n{data}\n") == parse_csv(_csv(_row()))


@pytest.mark.parametrize(
    ("column", "value", "error"),
    [
        (0, "П01", "DUPLICATE_CODE"),
        (0, "П00", "INVALID_CODE"),
        (0, "П23", "INVALID_CODE"),
        (0, "P01", "INVALID_CODE"),
        (0, "П1", "INVALID_CODE"),
        (1, "unknown-rating", "INVALID_RATING"),
        (1, "", "INVALID_RATING"),
        (2, "not-months", "INVALID_MONTHS"),
        (2, "1.5", "INVALID_MONTHS"),
        (2, "-1", "INVALID_MONTHS"),
        pytest.param(2, "１２", "INVALID_MONTHS", id="fullwidth-months"),
        (3, "not-a-number", "INVALID_NUMBER"),
        pytest.param(4, "1_0", "INVALID_NUMBER", id="underscore-number"),
        (4, "NaN", "INVALID_NUMBER"),
        (5, "inf", "INVALID_NUMBER"),
        (6, "-1", "INVALID_NUMBER"),
        (12, "invalid-last-field", "INVALID_NUMBER"),
    ],
)
def test_bad_row_reports_only_line_and_code(column: int, value: str, error: str) -> None:
    bad = _row("П02")
    bad[column] = value
    with pytest.raises(FitCsvError) as caught:
        parse_csv(_csv(_row(), bad))
    assert caught.value.line == 3
    assert caught.value.code == error
    assert str(caught.value) == f"3 {error}"


def test_duplicate_after_blank_line_uses_physical_line_number() -> None:
    text = _csv(_row()) + "\n" + ",".join(_row())
    with pytest.raises(FitCsvError, match=r"^4 DUPLICATE_CODE$"):
        parse_csv(text)


def test_duplicate_header_is_rejected() -> None:
    text = _csv(_row()).replace("dr_b", "dr_a")
    with pytest.raises(FitCsvError, match=r"^1 INVALID_HEADER$"):
        parse_csv(text)


def test_missing_cell_is_not_an_empty_cell() -> None:
    with pytest.raises(FitCsvError, match=r"^2 INVALID_WIDTH$"):
        parse_csv(_csv(_row()[:-1]))


def test_empty_table_is_rejected() -> None:
    with pytest.raises(FitCsvError, match=r"^2 EMPTY_TABLE$"):
        parse_csv(_csv())


def test_broken_csv_hides_input() -> None:
    with pytest.raises(FitCsvError, match=r"^2 INVALID_CSV$"):
        parse_csv(_csv() + '"unclosed-field')


def test_read_error_hides_path(tmp_path: Path) -> None:
    with pytest.raises(FitCsvError, match=r"^0 READ_ERROR$"):
        read_csv(tmp_path / "missing-example.csv")


_COMPLETE = FitCoverage(max_gap_months=0, gap=None)


def test_compare_reports_all_groups_and_matches_without_changing_thresholds() -> None:
    thresholds = load_seed().model_copy(deep=True)
    thresholds.good.org_traffic.growth_pct_min = 50.0
    thresholds.good.org_traffic.growth_abs_min = 100.0
    thresholds.good.supporting_required = 1
    thresholds.good.supporting.refdomains_growth_pct_min = 20.0
    thresholds.medium.org_traffic.growth_pct_min = 10.0
    thresholds.medium.org_traffic.growth_abs_min = None
    thresholds.medium.supporting_required = 0
    before = thresholds.model_dump()
    a = FitPoint(1000, 100, None, None, None)
    rows = (
        FitRow("П01", Group.GOOD, 12, a, FitPoint(2000, 150, None, None, None)),
        FitRow("П02", Group.GOOD, 12, a, FitPoint(2000, 100, None, None, None)),
        FitRow("П03", Group.POOR, 12, a, FitPoint(900, 150, None, None, None)),
        FitRow("П04", Group.MEDIUM, 12, a, FitPoint(None, 150, None, None, None)),
    )
    results = compare(rows, thresholds, coverage={row.code: _COMPLETE for row in rows})
    assert [item.code for item in results] == [row.code for row in rows]
    assert [item.rating for item in results] == [row.rating for row in rows]
    assert [item.group for item in results] == [
        Group.GOOD,
        Group.MEDIUM,
        Group.POOR,
        Group.INSUFFICIENT_DATA,
    ]
    assert [item.matched for item in results] == [True, False, True, False]
    assert [item.reason_code for item in results] == [
        "good.org_traffic_pct",
        "good.supporting_required",
        "medium.org_traffic_pct",
        "org_traffic",
    ]
    assert thresholds.model_dump() == before


def test_csv_zero_and_missing_traffic_follow_different_service_rules() -> None:
    thresholds = load_seed().model_copy(deep=True)
    thresholds.good.org_traffic.from_zero_abs_min = 500.0
    thresholds.good.supporting_required = 1
    thresholds.good.supporting.kw_top10_growth_pct_min = 50.0
    missing = _row("П02", "insufficient_data")
    missing[3] = ""
    rows = parse_csv(_csv(_row(), missing))
    zero, absent = compare(rows, thresholds, coverage={row.code: _COMPLETE for row in rows})
    assert zero.group is Group.GOOD
    assert zero.reason_code == "good.org_traffic_from_zero"
    assert absent.group is Group.INSUFFICIENT_DATA
    assert absent.reason_code == "org_traffic"
    assert zero.matched and absent.matched


def test_gap_is_passed_to_service_rules() -> None:
    thresholds = load_seed()
    row = parse_csv(_csv(_row()))[0]
    gap = FitCoverage(thresholds.eligibility.max_series_gap_months + 1, None)
    result = classify_row(row, thresholds, gap)
    assert result.group is Group.INSUFFICIENT_DATA
    assert result.reason_code == "series_gap_months"
    assert not result.matched


def test_unknown_months_and_coverage_are_not_assumed_zero() -> None:
    thresholds = load_seed()
    source = _row()
    source[2] = ""
    row = parse_csv(_csv(source))[0]
    with pytest.raises(ValueError, match=r"^П01 MISSING_MONTHS$"):
        classify_row(row, thresholds, _COMPLETE)
    with pytest.raises(ValueError, match=r"^П01 MISSING_COVERAGE$"):
        compare((row,), thresholds, coverage={})
    with pytest.raises(ValueError, match=r"^FitCoverage\.max_gap_months: INVALID_GAP$"):
        FitCoverage(-1, None)


def test_missing_decisive_reason_reports_operation() -> None:
    from ahrefs_cases.classify.decision import Decision
    from ahrefs_cases.classify.fit22 import _reason_code

    with pytest.raises(ValueError, match=r"^fit22\._reason_code: MISSING_DECISIVE_REASON$"):
        _reason_code(Decision(group=Group.POOR, score=0.0))


def test_all_22_projects_keep_their_own_rating_and_coverage() -> None:
    thresholds = load_seed()
    rows = parse_csv(_csv(*[_row(f"П{i:02d}", "insufficient_data") for i in range(1, 23)]))
    gap = FitCoverage(thresholds.eligibility.max_series_gap_months + 1, None)
    coverage = {row.code: gap if i % 2 else _COMPLETE for i, row in enumerate(rows)}
    results = compare(rows, thresholds, coverage=coverage)
    assert len(results) == 22
    assert [item.code for item in results] == [row.code for row in rows]
    assert [item.matched for item in results] == [bool(i % 2) for i in range(22)]


def _current_thresholds() -> Thresholds:
    rules = load_seed().model_copy(deep=True)
    rules.good.org_traffic.growth_pct_min = 50.0
    rules.good.org_traffic.growth_abs_min = None
    rules.good.supporting_required = 2
    rules.good.supporting.refdomains_growth_pct_min = 20.0
    rules.medium.org_traffic.growth_pct_min = 10.0
    rules.medium.org_traffic.growth_abs_min = None
    rules.medium.supporting_required = 0
    return rules


def _calibration_row(number: int, traffic_b: float, rating: Group) -> FitRow:
    a = FitPoint(10_000, 100, None, None, None)
    b = FitPoint(traffic_b, 150, None, None, None)
    return FitRow(f"П{number:02d}", rating, 12, a, b)


def test_rank_thresholds_finds_unique_45_percent_optimum_on_22_projects() -> None:
    """Рост 41 и 46 % разделяет порог 45 %, рост 11 и 16 % разделяет 15 %.

    Подтверждение ровно одно. Остальные проекты без роста сохраняют группу.
    """
    rows = (
        _calibration_row(1, 14_100, Group.MEDIUM),
        _calibration_row(2, 14_600, Group.GOOD),
        _calibration_row(3, 11_100, Group.POOR),
        _calibration_row(4, 11_600, Group.MEDIUM),
        *(_calibration_row(i, 10_000, Group.POOR) for i in range(5, 23)),
    )
    coverage = {row.code: _COMPLETE for row in rows}
    rules = _current_thresholds()
    before = rules.model_dump()
    ranking = rank_thresholds(iter(rows), rules, coverage=coverage)
    assert ranking.best == FitCandidate(45, 15, 1, 22)
    assert len(ranking.ranked) == 90
    assert len(ranking.runners_up) == 3
    assert ranking.runners_up == ranking.ranked[1:4]
    assert all(item.matches == 21 for item in ranking.runners_up)
    assert sum(item.matches == 22 for item in ranking.ranked) == 1
    assert {(c.good_pct, c.medium_pct, c.supporting_required) for c in ranking.ranked} == {
        (good, medium, support)
        for good in range(30, 71, 5)
        for medium in range(5, 26, 5)
        for support in (1, 2)
    }
    assert ranking == rank_thresholds(reversed(rows), rules, coverage=coverage)
    winning_rules = ranking.best.thresholds_for(rules)
    assert all(item.matched for item in compare(rows, winning_rules, coverage=coverage))
    assert rules.model_dump() == before


def test_rank_thresholds_breaks_ties_by_grid_distance_then_parameter_order() -> None:
    rules = _current_thresholds()
    row = _calibration_row(1, 10_000, Group.POOR)
    ranking = rank_thresholds((row,), rules, coverage={row.code: _COMPLETE})
    assert all(item.matches == 1 for item in ranking.ranked)
    assert ranking.best == FitCandidate(50, 10, 2, 1)
    assert ranking.runners_up == (
        FitCandidate(45, 10, 2, 1),
        FitCandidate(50, 5, 2, 1),
        FitCandidate(50, 10, 1, 1),
    )


@pytest.mark.parametrize(
    ("good", "medium", "expected"),
    [
        (27.0, 3.0, FitCandidate(30, 5, 2, 1)),
        (80.0, 30.0, FitCandidate(70, 25, 2, 1)),
        (47.5, 12.5, FitCandidate(45, 10, 2, 1)),
    ],
)
def test_rank_thresholds_uses_actual_current_values_between_or_beyond_grid_points(
    good: float, medium: float, expected: FitCandidate
) -> None:
    rules = _current_thresholds()
    rules.good.org_traffic.growth_pct_min = good
    rules.medium.org_traffic.growth_pct_min = medium
    row = _calibration_row(1, 10_000, Group.POOR)
    ranking = rank_thresholds((row,), rules, coverage={row.code: _COMPLETE})
    assert ranking.best == expected


def test_rank_thresholds_rejects_empty_duplicate_and_uncovered_samples() -> None:
    rules = _current_thresholds()
    row = _calibration_row(1, 14_600, Group.GOOD)
    with pytest.raises(ValueError, match=r"^fit22\.rank_thresholds: EMPTY_TABLE$"):
        rank_thresholds((), rules, coverage={})
    with pytest.raises(ValueError, match=r"^fit22\.rank_thresholds: DUPLICATE_CODE$"):
        rank_thresholds((row, row), rules, coverage={row.code: _COMPLETE})
    with pytest.raises(ValueError, match=r"^П01 MISSING_COVERAGE$"):
        rank_thresholds((row,), rules, coverage={})


def _run_fit22(*paths: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ahrefs_cases.classify.fit22", *map(str, paths)],
        cwd=Path(__file__).resolve().parents[1] / "src",
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )


def _active_file(tmp_path: Path) -> Path:
    rules = _current_thresholds()
    rules.version = "synthetic-version-not-for-output"
    path = tmp_path / "active.yml"
    path.write_text(yaml.safe_dump(rules.model_dump()), encoding="utf-8")
    return path


def _cli_csv() -> str:
    source = []
    cases = [("medium", 14100), ("good", 14600), ("poor", 11100), ("medium", 11600)]
    cases.extend([("poor", 10000)] * 18)
    for index, (rating, traffic) in enumerate(cases, start=1):
        row = _row(f"П{index:02d}", rating)
        row[3:] = ["10000", str(traffic), "100", "150", "", "", "", "", "", ""]
        source.append(row)
    return _csv(*source)


@pytest.mark.parametrize("explicit_gap", [False, True])
def test_main_reports_calibration_in_process(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], explicit_gap: bool
) -> None:
    source = _cli_csv()
    if explicit_gap:
        header, *rows = source.splitlines()
        lines = [f"{header},max_gap_months", *(f"{row},0" for row in rows)]
        source = "\n".join(lines) + "\n"
    path = tmp_path / "input.csv"
    path.write_text(source, encoding="utf-8")
    active = _active_file(tmp_path)
    before = path.read_bytes(), active.read_bytes()

    assert main([str(path), str(active)]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    expected = [] if explicit_gap else ["ASSUMED_COMPLETE 22"]
    assert output.out.splitlines() == [
        *expected,
        "DIFF П02 good medium good.org_traffic_pct",
        "DIFF П03 poor medium good.org_traffic_pct",
        "CURRENT 50.0 10.0 2 20 22",
        "BEST 45 15 1 22 22",
        "NEXT 50 15 2 21 22",
        "NEXT 45 10 1 21 22",
        "NEXT 45 15 2 21 22",
    ]
    assert (path.read_bytes(), active.read_bytes()) == before


@pytest.mark.parametrize(
    ("content", "diagnostic"),
    [
        pytest.param(None, "0 RULESET_READ_ERROR", id="missing-file"),
        pytest.param(b"version: hidden\n\nname: \xff\n", "3 RULESET_ENCODING", id="encoding"),
        pytest.param(b"version: hidden\ngroups: ]\n", "2 INVALID_YAML", id="syntax"),
        pytest.param(b"", "1 INVALID_RULESET", id="empty"),
        pytest.param(b"- hidden\n", "1 INVALID_RULESET", id="sequence"),
        pytest.param(b"version: hidden\ngroups: bad\n", "2 INVALID_RULESET", id="schema"),
        pytest.param(
            b"items:\n  - value: hidden\n    value: other\n",
            "3 DUPLICATE_YAML_KEY",
            id="duplicate-in-sequence",
        ),
    ],
)
def test_main_reports_yaml_errors_without_partial_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: bytes | None,
    diagnostic: str,
) -> None:
    path = tmp_path / "input.csv"
    path.write_text(_cli_csv(), encoding="utf-8")
    active = tmp_path / "hidden-name.yml"
    if content is not None:
        active.write_bytes(content)

    assert main([str(path), str(active)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == f"{diagnostic}\n"


def test_cli_prints_only_codes_and_numbers_and_finds_45_percent(tmp_path: Path) -> None:
    path = tmp_path / "input.csv"
    path.write_text(_cli_csv(), encoding="utf-8")
    active = _active_file(tmp_path)
    before = path.read_bytes(), active.read_bytes()
    result = _run_fit22(path, active)
    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout.splitlines() == [
        "ASSUMED_COMPLETE 22",
        "DIFF П02 good medium good.org_traffic_pct",
        "DIFF П03 poor medium good.org_traffic_pct",
        "CURRENT 50.0 10.0 2 20 22",
        "BEST 45 15 1 22 22",
        "NEXT 50 15 2 21 22",
        "NEXT 45 10 1 21 22",
        "NEXT 45 15 2 21 22",
    ]
    assert (path.read_bytes(), active.read_bytes()) == before


def test_cli_uses_explicit_gap_and_active_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "input.csv"
    header, first = _csv(_row()).splitlines()
    path.write_text(f"{header},max_gap_months\n{first},4\n", encoding="utf-8")
    rules = _current_thresholds()
    rules.eligibility.max_series_gap_months = 3
    rules.good.org_traffic.growth_pct_min = 52.5
    active = tmp_path / "active.yml"
    active.write_text(yaml.safe_dump(rules.model_dump()), encoding="utf-8")
    result = _run_fit22(path, active)
    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout.splitlines()[:2] == [
        "DIFF П01 good insufficient_data series_gap_months",
        "CURRENT 52.5 10.0 2 0 1",
    ]


@pytest.mark.parametrize(
    ("column", "value", "error"),
    [(2, "", "MISSING_MONTHS"), (4, "hidden-input", "INVALID_NUMBER")],
)
def test_cli_bad_csv_returns_one_and_physical_line_only(
    tmp_path: Path, column: int, value: str, error: str
) -> None:
    path = tmp_path / "hidden-name.csv"
    bad = _row("П02")
    bad[column] = value
    path.write_text(_csv(_row()) + "\n" + ",".join(bad), encoding="utf-8")
    result = _run_fit22(path, _active_file(tmp_path))
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == f"4 {error}\n"


@pytest.mark.parametrize(
    ("column", "error"),
    [("months", "INVALID_MONTHS"), ("max_gap_months", "INVALID_GAP")],
)
def test_cli_rejects_month_counts_beyond_float_range(
    tmp_path: Path, column: str, error: str
) -> None:
    header = (*HEADER, "max_gap_months")
    first = [*_row(), "0"]
    bad = [*_row("П02"), "0"]
    bad[header.index(column)] = "9" * 400
    path = tmp_path / "input.csv"
    lines = [",".join(header), ",".join(first), "", ",".join(bad)]
    path.write_text("\n".join(lines), encoding="utf-8")
    result = _run_fit22(path, _active_file(tmp_path))
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == f"4 {error}\n"


def test_cli_rejects_empty_gap_after_valid_row(tmp_path: Path) -> None:
    header, first, second = _csv(_row(), _row("П02")).splitlines()
    text = f"{header},max_gap_months\n{first},0\n\n{second},\n"
    path = tmp_path / "hidden-name.csv"
    path.write_text(text, encoding="utf-8")
    result = _run_fit22(path, _active_file(tmp_path))
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "4 MISSING_COVERAGE\n"


def test_cli_bad_ruleset_hides_version_path_and_value(tmp_path: Path) -> None:
    path = tmp_path / "input.csv"
    path.write_text(_cli_csv(), encoding="utf-8")
    active = tmp_path / "hidden-name.yml"
    active.write_text("version: hidden-version\ngroups: hidden-value\n", encoding="utf-8")
    result = _run_fit22(path, active)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "2 INVALID_RULESET\n"


@pytest.mark.parametrize(
    ("key", "duplicate"),
    [
        ("growth_pct_min", "growth_pct_min: 65.0"),
        ("growth_pct_min", '"growth_pct_min": 65.0'),
        ("version", "version: another-hidden-version"),
    ],
)
def test_cli_rejects_duplicate_yaml_key_at_second_occurrence(
    tmp_path: Path, key: str, duplicate: str
) -> None:
    path = tmp_path / "input.csv"
    path.write_text(_cli_csv(), encoding="utf-8")
    active = _active_file(tmp_path)
    lines = active.read_text(encoding="utf-8").splitlines()
    index = next(i for i, line in enumerate(lines) if line.lstrip().startswith(f"{key}:"))
    indent = " " * lines[index].index(key)
    lines.insert(index + 1, "")
    lines.insert(index + 2, f"{indent}{duplicate}")
    active.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = _run_fit22(path, active)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == f"{index + 3} DUPLICATE_YAML_KEY\n"


def test_cli_malformed_yaml_returns_one_without_traceback(tmp_path: Path) -> None:
    path = tmp_path / "input.csv"
    path.write_text(_cli_csv(), encoding="utf-8")
    active = tmp_path / "active.yml"
    active.write_text("version: hidden-version\ngroups: ]\n", encoding="utf-8")
    result = _run_fit22(path, active)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "2 INVALID_YAML\n"


def test_cli_requires_both_input_files() -> None:
    result = _run_fit22()
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "0 INVALID_ARGUMENTS\n"
