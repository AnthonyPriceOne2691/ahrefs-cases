"""Секреты боевого компоуза: без пароля не стартует (M224), лишнего у приложения нет (M225).

Судится файл, а не поднятый стек: он едет в git и на сервер, и в нём — только имена.
Состав сервисов берётся из самого компоуза, а не переписывается сюда.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[1]
_TEXT = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
_SERVICES: dict[str, dict[str, Any]] = yaml.safe_load(_TEXT)["services"]
_PASSWORDS = {"POSTGRES_PASSWORD", "APP_DB_PASSWORD", "REDIS_PASSWORD", "JWT_SECRET"}


def test_a_missing_password_stops_compose_and_names_itself() -> None:
    """M224: у каждого пароля `${VAR:?…}`, и каждый назван в `.env.example` без значения."""
    soft = {
        name
        for name, rest in re.findall(r"(?<!\$)\$\{(\w+)([^}]*)\}", _TEXT)
        if name in _PASSWORDS and not rest.startswith(":?")
    }
    assert not soft, f"компоуз поднимется без пароля: {sorted(soft)}"

    example = (_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert {f"{name}=" for name in _PASSWORDS} <= set(example)


def test_the_app_does_not_hold_other_peoples_secrets() -> None:
    """M225: приложению лишние секреты погашены, свои — на месте."""
    hushed = {
        "POSTGRES_PASSWORD",
        "OFFSITE_S3_ACCESS_KEY_ID",
        "OFFSITE_S3_SECRET_ACCESS_KEY",
        "OFFSITE_PASSPHRASE",
    }
    for name in ("api", "worker", "reaper"):
        env = _SERVICES[name]["environment"]
        assert {key for key in hushed if env.get(key) != ""} == set(), name
        assert env["JWT_SECRET"] and env["AHREFS_API_KEY"], name


def test_only_migrate_comes_to_the_database_as_its_owner() -> None:
    """M225: владелец базы — у migrate, остальные ходят ролью приложения."""
    users = {
        name: re.match(r"postgresql\+asyncpg://(\w+):", service["environment"]["DATABASE_URL"])
        for name, service in _SERVICES.items()
        if "DATABASE_URL" in service.get("environment", {})
    }
    named = {name: found.group(1) for name, found in users.items() if found}

    assert named == {
        "migrate": "cases",
        "api": "cases_app",
        "worker": "cases_app",
        "reaper": "cases_app",
    }
