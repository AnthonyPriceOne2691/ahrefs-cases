"""Боевой компоуз держит изоляцию на общей машине: M219, M221, M223.

Судится файл, а не поднятый стек: поведение контейнеров проверяет
`scripts/isolation_check.sh` — на стенде и после выкатки. Состав сервисов берётся
из самого компоуза: новый сервис без ограничений роняет тест и называет, чего
ему не хватает, — список в тесте разошёлся бы с настоящим ровно в этот день.
Секреты того же файла — `test_compose_secrets.py`.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_COMPOSE = yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
_SERVICES: dict[str, dict[str, Any]] = _COMPOSE["services"]


def _image_user(service: dict[str, Any]) -> str | None:
    """Последний `USER` стадии Dockerfile, из которой собран сервис."""
    stage, users = None, {}
    for line in (_ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines():
        if started := re.match(r"FROM\s+\S+\s+AS\s+(\S+)", line):
            stage = started.group(1)
        elif user := re.match(r"USER\s+(\S+)", line):
            users[stage] = user.group(1)
    return users.get(service.get("build", {}).get("target"))


def _gaps(service: dict[str, Any]) -> list[str]:
    """Каких строк изоляции сервису не хватает."""
    user = str(service.get("user") or _image_user(service) or "root")
    wanted = {
        "user": user.partition(":")[0] not in {"root", "0"},
        "read_only": service.get("read_only") is True,
        "cap_drop": service.get("cap_drop") == ["ALL"] and not service.get("cap_add"),
        "security_opt": service.get("security_opt") == ["no-new-privileges:true"],
        "mem_limit": bool(service.get("mem_limit")),
        "cpus": bool(service.get("cpus")),
        "pids_limit": int(service.get("pids_limit") or 0) > 0,
    }
    return [line for line, met in wanted.items() if not met]


def test_every_container_is_boxed_in() -> None:
    """M219: не root, без прав ядра, только чтение, с пределами — все сервисы до одного."""
    gaps = {name: missing for name, service in _SERVICES.items() if (missing := _gaps(service))}

    assert not gaps, f"сервисам не хватает строк изоляции: {gaps}"


@pytest.mark.parametrize(
    "line", ["user", "read_only", "cap_drop", "security_opt", "mem_limit", "cpus", "pids_limit"]
)
def test_a_dropped_line_is_named(line: str) -> None:
    """M219: сервис без любой из строк виден проверке, и она называет именно её."""
    stripped = {key: value for key, value in _SERVICES["redis"].items() if key != line}

    assert _gaps(stripped) == [line]


def test_one_port_is_published_and_only_on_the_loopback() -> None:
    """M219: наружу — один порт, web на 127.0.0.1; внутри его слушает nginx и пробует проверка."""
    published = {name: s["ports"] for name, s in _SERVICES.items() if s.get("ports")}
    assert published == {"web": ["${WEB_BIND:-127.0.0.1}:${WEB_PORT:-8080}:8080"]}

    conf = (_ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    assert re.findall(r"^\s*listen\s+(\S+);", conf, flags=re.MULTILINE) == ["8080"]
    probe = _SERVICES["web"]["healthcheck"]["test"][1]
    assert set(re.findall(r"127\.0\.0\.1(:\d+)?/", probe)) == {":8080"}


def test_the_web_server_cannot_see_the_database_or_the_queue() -> None:
    """M221: база и очередь — только в сети без выхода наружу, web в неё не входит."""
    assert _COMPOSE["networks"]["data"] == {"internal": True}
    seats = {name: set(service["networks"]) for name, service in _SERVICES.items()}

    assert seats == {
        "postgres": {"data"},
        "redis": {"data"},
        "migrate": {"data"},
        "api": {"data", "default"},
        "worker": {"data", "default"},
        "reaper": {"data", "default"},
        "web": {"default"},
    }


def test_the_queue_health_waits_for_the_word_not_the_exit_code() -> None:
    """M223: `redis-cli ping` с отказом в доступе выходит с нулём — ждать надо `PONG`."""
    assert _SERVICES["redis"]["healthcheck"]["test"] == [
        "CMD-SHELL",
        "redis-cli ping | grep -qx PONG",
    ]


def test_passwords_are_not_on_the_command_line() -> None:
    """M223: строку запуска видят `docker ps` и список процессов машины — паролей в ней нет."""
    for name, service in _SERVICES.items():
        line = str(service.get("command", ""))
        assert not re.search(r"(?<!\$)\$\{\w*(PASSWORD|SECRET|KEY)", line), name
