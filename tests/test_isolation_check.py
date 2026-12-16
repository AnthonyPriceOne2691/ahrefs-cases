"""Проверка изоляции умеет быть красной — на заглушке компоуза (M220, M221, M223).

Настоящие контейнеры проверяет сам `scripts/isolation_check.sh` — на стенде и после
выкатки. Здесь — то, чего стенд не покажет: зелёная проверка, которую ничем не
сломать, после выкатки ничего бы не значила.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_CHECK = Path(__file__).resolve().parents[1] / "scripts" / "isolation_check.sh"

_HEALTHY_STACK = r"""#!/bin/sh
# `docker compose` и `docker` изолированного стека; $BROKEN ломает одно свойство.
is() { [ "$BROKEN" = "$1" ]; }
case "$*" in
  *"cat /proc/1/status")
    is uid && printf 'Uid:\t0\t0\t0\t0\n' || printf 'Uid:\t70\t70\t70\t70\n'
    is caps && printf 'CapBnd:\t00000000a80425fb\n' || printf 'CapBnd:\t0000000000000000\n'
    is privileges && printf 'NoNewPrivs:\t0\n' || printf 'NoNewPrivs:\t1\n' ;;
  inspect*) is limits && echo '0 0 0' || echo '268435456 500000000 100' ;;
  *"/proc/mounts") is rootfs && exit 1 || exit 0 ;;
  *"web nc -z -w 3 postgres 5432") is web-sees-db && exit 0 || exit 1 ;;
  *"nc -z -w 3 1.1.1.1 443") is db-goes-out && exit 0 || exit 1 ;;
  *"touch /app/src/"* | *"touch /etc/"* | *"not-the-password"*) exit 1 ;;
  *"web nc -z -w 3 redis 6379") exit 1 ;;
  *"unset REDISCLI_AUTH"*)
    is open-queue && echo PONG || { echo 'NOAUTH Authentication required.'; exit 1; } ;;
  *'$POSTGRES_PASSWORD'*) is secrets && exit 1 || exit 0 ;;
esac
"""


def _check(tmp_path: Path, stub: str, broken: str = "") -> tuple[int, str]:
    compose = tmp_path / "compose"
    compose.write_text(stub, encoding="utf-8")
    compose.chmod(0o755)
    done = subprocess.run(
        ["bash", str(_CHECK)],
        env={**os.environ, "COMPOSE": str(compose), "DOCKER": str(compose), "BROKEN": broken},
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


def test_the_check_is_green_on_an_isolated_stack(tmp_path: Path) -> None:
    """M220: на стеке, где всё как задумано, проверка зелёная — иначе её красному нет веры."""
    code, said = _check(tmp_path, _HEALTHY_STACK)

    assert code == 0 and "не прошло 0" in said and "НЕТ" not in said, said


@pytest.mark.parametrize(
    ("broken", "line"),
    [
        pytest.param("uid", "api: процесс не root", id="M220-root"),
        pytest.param("caps", "api: прав ядра нет", id="M220-capabilities"),
        pytest.param("privileges", "api: повысить права нельзя", id="M220-privileges"),
        pytest.param("rootfs", "api: файловая система только на чтение", id="M220-writable"),
        pytest.param("limits", "api: пределы памяти, процессора и процессов", id="M220-limits"),
        pytest.param("web-sees-db", "web ↛ база", id="M221-web-sees-db"),
        pytest.param("db-goes-out", "база ↛ интернет", id="M221-db-goes-out"),
        pytest.param("open-queue", "очередь без пароля отвечает NOAUTH", id="M223-open-queue"),
        pytest.param("secrets", "api: чужих секретов в окружении нет", id="M225-secrets"),
    ],
)
def test_one_broken_property_turns_the_check_red(tmp_path: Path, broken: str, line: str) -> None:
    """M220, M221, M223, M225: одно сломанное свойство — выход 1, и оно названо."""
    code, said = _check(tmp_path, _HEALTHY_STACK, broken)

    assert code == 1 and f"НЕТ  {line}" in said, said


def test_a_dead_stack_is_not_an_isolated_one(tmp_path: Path) -> None:
    """M221: контейнеры не отвечают — отказ в доступе ничего не доказывает, проверка красная."""
    code, said = _check(tmp_path, "#!/bin/sh\nexit 1\n")

    assert code == 1 and "НЕТ  web → api" in said, said
