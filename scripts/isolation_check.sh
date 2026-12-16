#!/usr/bin/env bash
# Изоляция поднятого стека — поведением, а не чтением компоуза (Z78).
#
#   scripts/isolation_check.sh        # из каталога сервиса, стек поднят
#
# Запускают после выкатки и после правки docker-compose.yml. Ничего не меняет:
# пробный файл в /tmp и в томе артефактов тут же удаляется, пробная таблица
# отменяется вместе с транзакцией. Наружу — одно соединение воркера с
# api.ahrefs.com:443 без запроса, units не тратятся. Значения секретов не печатаются.
#
# Выход 1 — не прошла хоть одна проверка. Отказ засчитывается только рядом с
# удачей того же рода из того же контейнера: иначе лежащий контейнер или команда,
# которой нет в образе, выглядели бы как «доступ закрыт».
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE="${COMPOSE:-docker compose}"
DOCKER="${DOCKER:-docker}"
cd "$ROOT"

total=0
failed=0
verdict() { # имя, 0 — прошла
  total=$((total + 1))
  if [ "$2" -eq 0 ]; then
    echo "ok   $1"
  else
    failed=$((failed + 1))
    echo "НЕТ  $1"
  fi
}
inside() { $COMPOSE exec -T "$@" < /dev/null 2>&1; }
can() { # имя, сервис, команда…
  local name="$1" rc=0
  shift
  inside "$@" > /dev/null || rc=1
  verdict "$name" "$rc"
}
cannot() {
  local name="$1" rc=0
  shift
  inside "$@" > /dev/null && rc=1
  verdict "$name" "$rc"
}

PY_CONNECT='import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 5).close()'
PY_REDIS='from redis import Redis; from ahrefs_cases import config; Redis.from_url(config.storage.redis_url).ping()'
# Отказ в правах — единственный верный исход; чужая ошибка — не доказательство.
PY_ROLE='
import asyncio
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from ahrefs_cases.storage import get_engine

async def main():
    async with get_engine().connect() as db:
        row = (await db.execute(text(
            "select rolsuper or rolcreatedb or rolcreaterole or rolreplication or rolbypassrls,"
            " (select count(*) from projects) from pg_roles where rolname = current_user"))).one()
        assert row[0] is False, "у роли приложения лишние права"
        try:
            await db.execute(text("create table isolation_probe (id int)"))
        except ProgrammingError as exc:
            assert "permission denied" in str(exc), exc
        else:
            raise AssertionError("роль приложения создаёт таблицы")

asyncio.run(main())
'

for service in postgres redis api worker reaper web; do
  status="$(inside "$service" cat /proc/1/status)"
  uid="$(awk '/^Uid:/ { print $2 }' <<< "$status")"
  [ "${uid:-0}" -gt 0 ]
  verdict "$service: процесс не root" $?
  grep -qE '^CapBnd:[[:space:]]+0+$' <<< "$status"
  verdict "$service: прав ядра нет" $?
  grep -qE '^NoNewPrivs:[[:space:]]+1$' <<< "$status"
  verdict "$service: повысить права нельзя" $?
  can "$service: файловая система только на чтение" "$service" \
    grep -qE '^[^ ]+ / [^ ]+ ro[, ]' /proc/mounts
  cannot "$service: не пишет в /etc" "$service" touch /etc/.isolation-probe
  limits="$($DOCKER inspect --format \
    '{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}} {{.HostConfig.PidsLimit}}' \
    "$($COMPOSE ps -q "$service")" 2>&1)"
  grep -qE '^[1-9][0-9]* [1-9][0-9]* [1-9][0-9]*$' <<< "$limits"
  verdict "$service: пределы памяти, процессора и процессов" $?
done

can "api: пользователь — 10001" api sh -c '[ "$(id -u)" = 10001 ]'
for dir in /tmp /app/data; do
  can "api: пишет в $dir" api sh -c "touch $dir/.isolation-probe && rm $dir/.isolation-probe"
done
cannot "api: не пишет в /app/src" api touch /app/src/.isolation-probe
can "том артефактов целиком принадлежит сервису" api \
  sh -c '[ -z "$(find /app/data ! -user "$(id -u)" -print -quit)" ]'

can "web → api" web nc -z -w 3 api 8000
cannot "web ↛ база" web nc -z -w 3 postgres 5432
cannot "web ↛ очередь" web nc -z -w 3 redis 6379
can "api → база" api python -c "$PY_CONNECT" postgres 5432
can "база → очередь (сеть data жива)" postgres nc -z -w 3 redis 6379
cannot "база ↛ интернет" postgres nc -z -w 3 1.1.1.1 443
can "воркер → Ahrefs (только соединение)" worker python -c "$PY_CONNECT" api.ahrefs.com 443

can "api → очередь с паролем" api python -c "$PY_REDIS"
# По слову, а не по коду выхода: каким кодом `redis-cli` отвечает на отказ, решает его версия.
said="$(inside redis sh -c 'unset REDISCLI_AUTH; redis-cli ping')"
grep -q '^NOAUTH' <<< "$said"
verdict "очередь без пароля отвечает NOAUTH" $?
cannot "здоровье очереди с чужим паролем не зелёное" redis \
  sh -c 'export REDISCLI_AUTH=not-the-password; redis-cli ping | grep -qx PONG'
can "здоровье очереди со своим паролем зелёное" redis sh -c 'redis-cli ping | grep -qx PONG'
can "api ходит в базу ролью без лишних прав" api python -c "$PY_ROLE"

for service in api worker reaper; do
  can "$service: чужих секретов в окружении нет, свои есть" "$service" sh -c \
    '[ -z "$POSTGRES_PASSWORD$OFFSITE_S3_ACCESS_KEY_ID$OFFSITE_S3_SECRET_ACCESS_KEY$OFFSITE_PASSPHRASE" ] && [ -n "$JWT_SECRET" ]'
done

echo "изоляция: проверок $total, не прошло $failed"
[ "$failed" -eq 0 ]
