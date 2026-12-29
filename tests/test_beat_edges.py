"""Отметка сторожа при отказе диска и изменении системного времени."""

from __future__ import annotations

import asyncio
import errno
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from ahrefs_cases.workers import reaper

NOW = 1_800_000_000.0


@pytest.fixture
def beat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "reaper.beat"
    monkeypatch.setattr(reaper, "BEAT", path)
    monkeypatch.setattr(reaper, "time", SimpleNamespace(time=lambda: NOW))
    return path


async def test_beat_disk_full(
    beat: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """После ENOSPC сторож ждёт следующий тик и снова записывает отметку."""
    disk_error = OSError(errno.ENOSPC, "диск полон")
    writes: list[str] = []

    def write(value: str) -> int:
        writes.append(value)
        if len(writes) == 1:
            raise disk_error
        return beat.write_text(value)

    connection = Mock()
    redis = Mock()
    redis.from_url.return_value = connection
    sweep = AsyncMock(return_value=[])
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    clock = SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread)
    storage = SimpleNamespace(redis_url="redis://fixture.invalid")
    monkeypatch.setattr(reaper, "config", SimpleNamespace(storage=storage))
    monkeypatch.setattr(reaper, "Redis", redis)
    monkeypatch.setattr(reaper, "sweep", sweep)
    monkeypatch.setattr(reaper, "asyncio", clock)
    monkeypatch.setattr(reaper, "BEAT", SimpleNamespace(write_text=write))

    with caplog.at_level(logging.ERROR, logger=reaper.__name__):
        with pytest.raises(asyncio.CancelledError):
            await reaper._forever()

    assert sweep.await_args_list == [call(connection), call(connection)]
    assert sleep.await_args_list == [call(reaper.TICK_SEC), call(reaper.TICK_SEC)]
    assert writes == [str(NOW), str(NOW)]
    assert await asyncio.to_thread(beat.read_text) == str(NOW)
    errors = [record for record in caplog.records if record.name == reaper.__name__]
    assert len(errors) == 1
    assert errors[0].getMessage() == "reaper_beat_write_failed"
    assert errors[0].exc_info is not None
    assert errors[0].exc_info[1] is disk_error


def test_beat_future(
    beat: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """После перевода часов на час назад прежняя отметка не подтверждает здоровье."""
    reaper._beat()
    assert beat.read_text() == str(NOW)
    assert reaper.check() == 0
    monkeypatch.setattr(reaper, "time", SimpleNamespace(time=lambda: NOW - 3600))
    assert reaper.check() == 1
    assert "3600" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (-6, 1),
        (-5.25, 1),
        (-5, 0),
        (-1, 0),
        (0, 0),
        (179, 0),
        (180, 0),
        (180.25, 1),
        (181, 1),
    ],
)
def test_beat_age_limits(beat: Path, age: float, expected: int) -> None:
    beat.write_text(str(NOW - age))
    assert reaper.main(["--check"]) == expected


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "", "не число"])
def test_invalid_beat_is_unhealthy(beat: Path, value: str) -> None:
    beat.write_text(value)
    assert reaper.check() == 1


def test_missing_beat_is_unhealthy(beat: Path) -> None:
    assert not beat.exists()
    assert reaper.check() == 1
