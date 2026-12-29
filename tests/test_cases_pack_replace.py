"""Пачка дня и копия прогона доступны только после завершения записи."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import pytest

from ahrefs_cases.cases.model import CaseData, Period
from ahrefs_cases.export import archive
from ahrefs_cases.export.pdf_renderer import RenderedCase
from ahrefs_cases.storage._enums import Group

DAY = "кейсы-2026-12-29.zip"


@pytest.fixture(autouse=True)
def synthetic_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    def render(case: CaseData, *, output_dir: Path) -> RenderedCase:
        path = output_dir / archive.filename(case)
        path.write_bytes(f"%PDF-1.7 synthetic {case.version}\n%%EOF".encode())
        return RenderedCase(path=path, pages=1)

    monkeypatch.setattr(archive, "render_pdf", render)


def _build(directory: Path, version: int) -> Path:
    case = CaseData(
        title="pack.example",
        anonymized=False,
        geo="US",
        niche="travel",
        service="seo",
        period=Period(date(2025, 1, 1), date(2025, 12, 1)),
        work_volume=None,
        group=Group.GOOD,
        ruleset_version="fixture",
        changes=(),
        version=version,
    )
    wanted = archive.ToPack(1, case.title, case)
    return archive.pack([wanted], output_dir=directory, name=DAY).path


def _check_zip(path: Path, version: int) -> None:
    name = f"pack.example — Кейс v{version}.pdf"
    with ZipFile(path) as bundle:
        assert bundle.testzip() is None
        assert set(bundle.namelist()) == {name, archive.MANIFEST_NAME}
        assert bundle.read(name) == f"%PDF-1.7 synthetic {version}\n%%EOF".encode()
        assert name in bundle.read(archive.MANIFEST_NAME).decode("utf-8-sig")


def _non_pdf_files(directory: Path) -> set[Path]:
    return {path for path in directory.iterdir() if path.is_file() and path.suffix != ".pdf"}


@pytest.mark.parametrize("existing", [False, True])
def test_unfinished_pack_is_invisible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    previous = _build(tmp_path, 1) if existing else None
    original_manifest = archive.manifest
    observed = []

    def inspect_mid_write(items: list[archive.PackedCase]) -> bytes:
        # PDF уже записан, центральный каталог ZIP ещё не создан.
        assert archive.newest_pack(tmp_path) == previous
        if previous is not None:
            _check_zip(previous, 1)
        pending = _non_pdf_files(tmp_path) - {tmp_path / DAY}
        (temporary,) = pending
        assert temporary.suffix != ".zip"
        observed.append(temporary)
        return original_manifest(items)

    monkeypatch.setattr(archive, "manifest", inspect_mid_write)
    ready = _build(tmp_path, 2)
    assert len(observed) == 1
    assert not observed[0].exists()
    assert archive.newest_pack(tmp_path) == ready
    assert _non_pdf_files(tmp_path) == {ready}
    _check_zip(ready, 2)


def test_open_reader_keeps_first_build_of_same_day(tmp_path: Path) -> None:
    first = _build(tmp_path, 1)
    original = first.read_bytes()
    kept = archive.keep_run_pack(tmp_path, 7, None)
    assert kept is not None
    assert kept.cases == 1
    copy = tmp_path / kept.path
    with first.open("rb") as reader:
        second = _build(tmp_path, 2)
        assert second == first
        assert reader.read() == original
        reader.seek(0)
        with ZipFile(reader) as old:
            assert old.testzip() is None
            assert "pack.example — Кейс v1.pdf" in old.namelist()
    assert second.read_bytes() != original
    assert copy.read_bytes() == original
    _check_zip(copy, 1)
    _check_zip(second, 2)
    assert archive.newest_pack(tmp_path) == second


def test_failed_build_preserves_previous_zip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _build(tmp_path, 1)
    original = target.read_bytes()

    def fail_manifest(items: list[archive.PackedCase]) -> bytes:
        assert len(items) == 1
        raise OSError("сбой записи списка кейсов")

    monkeypatch.setattr(archive, "manifest", fail_manifest)
    with pytest.raises(OSError, match="сбой записи списка"):
        _build(tmp_path, 2)
    assert target.read_bytes() == original
    assert _non_pdf_files(tmp_path) == {target}
    _check_zip(target, 1)


def test_run_copy_replaced_after_complete_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build(tmp_path, 1)
    kept = archive.keep_run_pack(tmp_path, 7, None)
    assert kept is not None
    target = tmp_path / kept.path
    original = target.read_bytes()
    source = _build(tmp_path, 2)
    real_copy = archive.shutil.copy2
    observed = []

    def inspect_copy(src: Path, dst: Path) -> Path:
        dst.write_bytes(src.read_bytes()[:20])
        assert target.read_bytes() == original
        assert dst.parent == target.parent
        assert dst.suffix != ".zip"
        assert archive.newest_pack(target.parent) == target
        observed.append(dst)
        real_copy(src, dst)
        return dst

    monkeypatch.setattr(archive.shutil, "copy2", inspect_copy)
    with target.open("rb") as reader:
        updated = archive.keep_run_pack(tmp_path, 7, None)
        assert updated == kept
        assert reader.read() == original
    assert len(observed) == 1
    assert not observed[0].exists()
    assert target.read_bytes() == source.read_bytes()
    assert set(target.parent.iterdir()) == {target}
    _check_zip(target, 2)


@pytest.mark.parametrize("failure", ["copy", "invalid", "replace"])
def test_failed_run_copy_preserves_previous_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _build(tmp_path, 1)
    kept = archive.keep_run_pack(tmp_path, 7, None)
    assert kept is not None
    target = tmp_path / kept.path
    original = target.read_bytes()
    source = _build(tmp_path, 2)

    def fail_copy(src: Path, dst: Path) -> None:
        dst.write_bytes(src.read_bytes()[:20])
        raise OSError("сбой копирования архива")

    def fail_replace(staged: Path, destination: Path) -> None:
        assert destination == target
        _check_zip(staged, 2)
        raise OSError("сбой замены архива")

    if failure == "copy":
        monkeypatch.setattr(archive.shutil, "copy2", fail_copy)
    elif failure == "invalid":
        source.write_bytes(b"not a zip")
    else:
        monkeypatch.setattr(Path, "replace", fail_replace)
    expected = BadZipFile if failure == "invalid" else OSError
    with pytest.raises(expected):
        archive.keep_run_pack(tmp_path, 7, None)
    assert target.read_bytes() == original
    assert set(target.parent.iterdir()) == {target}
    _check_zip(target, 1)
