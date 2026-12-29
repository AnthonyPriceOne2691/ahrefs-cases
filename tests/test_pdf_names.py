"""Строка 51. Версия PDF, повторная сборка и ограничения файловой системы."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.test_cases_pdf import _case

from ahrefs_cases.export import pdf_renderer


def test_v1_does_not_reuse_v10_with_identical_bytes(tmp_path: Path) -> None:
    case = _case(domain="version.example", version=1)
    control = pdf_renderer.render_pdf(case, output_dir=tmp_path / "control")
    content = control.path.read_bytes()
    assert content.startswith(b"%PDF-")
    directory = tmp_path / "output"
    directory.mkdir()
    other = directory / "version.example — Кейс v10.pdf"
    other.write_bytes(content)

    first = pdf_renderer.render_pdf(case, output_dir=directory)
    second = pdf_renderer.render_pdf(case, output_dir=directory)

    assert first.path == directory / "version.example — Кейс v1.pdf"
    assert second.path == first.path
    assert first.path.read_bytes() == content
    assert other.read_bytes() == content
    assert set(directory.iterdir()) == {first.path, other}


@pytest.mark.parametrize("extra", [" черновик", " (другой)", " (2) копия", " (0)"])
def test_unrelated_suffix_is_not_a_numbered_copy(tmp_path: Path, extra: str) -> None:
    case = _case(domain="copy.example", version=1)
    first = pdf_renderer.render_pdf(case, output_dir=tmp_path)
    content = first.path.read_bytes()
    other = tmp_path / f"copy.example — Кейс v1{extra}.pdf"
    first.path.rename(other)

    rebuilt = pdf_renderer.render_pdf(case, output_dir=tmp_path)

    assert rebuilt.path == tmp_path / "copy.example — Кейс v1.pdf"
    assert rebuilt.path.read_bytes() == other.read_bytes() == content
    assert set(tmp_path.iterdir()) == {other, rebuilt.path}


def test_long_cyrillic_domain_keeps_version_and_numbered_copy(tmp_path: Path) -> None:
    domain = "начало." + "длинный." * 25 + "конец.рф"
    assert len(domain.encode("utf-8")) > 255
    case = _case(domain=domain, version=123)
    name = pdf_renderer.filename(case)
    assert len(name.encode("utf-8")) <= 255
    assert name.startswith("начало.")
    assert name.endswith("конец.рф — Кейс v123.pdf")
    occupied = tmp_path / name
    occupied.write_bytes(b"previous-content")

    first = pdf_renderer.render_pdf(case, output_dir=tmp_path)
    content = first.path.read_bytes()
    second = pdf_renderer.render_pdf(case, output_dir=tmp_path)

    assert first.path.name == f"{occupied.stem} (2).pdf"
    assert len(first.path.name.encode("utf-8")) <= 255
    assert first.path.name.endswith("конец.рф — Кейс v123 (2).pdf")
    assert content.startswith(b"%PDF-")
    assert content.rstrip().endswith(b"%%EOF")
    assert second.path == first.path
    assert second.path.read_bytes() == content
    assert occupied.read_bytes() == b"previous-content"
    assert set(tmp_path.iterdir()) == {occupied, first.path}


def test_long_names_with_different_middle_stay_distinct() -> None:
    start = "начало." + "а" * 100
    end = "б" * 100 + ".рф"
    first = pdf_renderer.filename(_case(domain=start + "х" + end, version=7))
    second = pdf_renderer.filename(_case(domain=start + "у" + end, version=7))
    assert first != second
    for name in (first, second):
        assert name.startswith("начало.")
        assert name.endswith(".рф — Кейс v7.pdf")
        assert len(name.encode("utf-8")) <= 255
        assert "�" not in name


def test_long_name_allows_multiple_counter_digits(tmp_path: Path) -> None:
    case = _case(domain="пример." * 30 + "сайт.рф", version=42)
    name = pdf_renderer.filename(case)
    assert len(name.encode("utf-8")) <= 255
    used: set[str] = set()
    for counter in range(1, 101):
        candidate = pdf_renderer.unique_name(name, used)
        suffix = "" if counter == 1 else f" ({counter})"
        assert candidate.endswith(f"сайт.рф — Кейс v42{suffix}.pdf")
        assert len(candidate.encode("utf-8")) <= 255
        with (tmp_path / candidate).open("xb") as handle:
            handle.write(b"occupied")
    assert len(used) == 100
    assert {path.name for path in tmp_path.iterdir()} == used
