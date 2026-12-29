"""Восстановление из копии любой давности — на заглушке компоуза (M227).

Настоящий дамп восстанавливает `test_backup_restores.py`, весь путь — стенд; здесь —
порядок шагов `restore.sh`: права роли возвращаются до старта сервиса, а испорченная
копия не стоит рабочей базы.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

_RESTORE = Path(__file__).resolve().parents[1] / "scripts" / "restore.sh"


def _restore(tmp_path: Path, *, readable: bool) -> tuple[int, list[str]]:
    """Код выхода и вызовы компоуза по порядку; копия читается или испорчена."""
    copy, calls, compose = tmp_path / "copy", tmp_path / "calls", tmp_path / "compose"
    copy.mkdir()
    for name in ("cases.dump", "casedata.tar"):
        (copy / name).write_bytes(b"stub")
    compose.write_text(
        f'#!/bin/sh\necho "$*" >> "{calls}"\n'
        f'case "$*" in *"pg_restore --list") exit {0 if readable else 1} ;; esac\n',
        encoding="utf-8",
    )
    compose.chmod(0o755)
    done = subprocess.run(
        ["bash", str(_RESTORE), str(copy), "--yes"],
        env={**os.environ, "COMPOSE": str(compose)},
        capture_output=True,
        check=False,
    )
    return done.returncode, calls.read_text(encoding="utf-8").splitlines()


def test_the_rights_come_back_before_the_service_starts(tmp_path: Path) -> None:
    """M227: база с нуля, затем схема и права роли, затем артефакты и старт."""
    code, calls = _restore(tmp_path, readable=True)
    steps = (
        "pg_restore --list",
        "stop api worker reaper",
        "dropdb -U cases --force cases",
        "createdb -U cases cases",
        "pg_restore -U cases -d cases --no-acl",
        "--no-deps migrate",
        "/app/data",
        "start api worker reaper",
    )
    order = [next(i for i, call in enumerate(calls) if step in call) for step in steps]

    assert code == 0 and order == sorted(order) and len(calls) == len(steps), calls


def test_an_unreadable_copy_does_not_cost_the_working_database(tmp_path: Path) -> None:
    """M227: испорченная копия — отказ до остановки сервиса и до удаления базы."""
    code, calls = _restore(tmp_path, readable=False)

    assert code != 0 and len(calls) == 1, calls
