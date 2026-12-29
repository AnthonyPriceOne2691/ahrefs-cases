#!/usr/bin/env bash
# Восстановление из бэкапа. Операция необратимая: затирает базу и артефакты.
#
#   scripts/restore.sh backups/2026-09-13-0300          # покажет, что сделает
#   scripts/restore.sh backups/2026-09-13-0300 --yes    # выполнит
#
# Подтверждение обязательно и вторым аргументом, а не вопросом в терминале:
# восстановление запускают в плохой день и часто по ssh из скрипта, где
# интерактивного ответа никто не даст, а «Enter на всякий случай» нажимают.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE="${COMPOSE:-docker compose}"
SOURCE="${1:-}"
CONFIRM="${2:-}"

if [ -z "$SOURCE" ]; then
  echo "укажи каталог бэкапа: scripts/restore.sh backups/<дата> [--yes]" >&2
  exit 2
fi
if [ ! -f "$SOURCE/cases.dump" ]; then
  echo "в $SOURCE нет cases.dump — это не каталог бэкапа" >&2
  exit 2
fi

cd "$ROOT"

if [ "$CONFIRM" != "--yes" ]; then
  echo "Будет выполнено (сейчас — ничего):"
  echo "  1. остановлены api, worker и reaper"
  echo "  2. база cases ПЕРЕСОЗДАНА и восстановлена из $SOURCE/cases.dump"
  echo "  3. схема доведена до текущего кода, роль приложения получила права (migrate)"
  echo "  4. артефакты кейсов заменены на $SOURCE/casedata.tar"
  echo "  5. api, worker и reaper запущены"
  echo "Повтори с --yes, если это то, что нужно."
  exit 0
fi

# Архив читается до того, как что-то стёрто: испорченная копия не должна стоить
# рабочей базы.
$COMPOSE exec -T postgres pg_restore --list < "$SOURCE/cases.dump" > /dev/null

# Сначала остановить тех, кто пишет: восстановление под работающим воркером
# даёт базу, в которой половина строк из бэкапа, половина из прогона. Реапер —
# тоже: раз в минуту он правит прогоны.
$COMPOSE stop api worker reaper

# База пересоздаётся целиком — владельцем, других сервисов в этом postgres нет.
# `pg_restore --clean` удаляет только то, что есть в копии: таблица, появившаяся
# после неё, осталась бы, и migrate ниже споткнулся бы о «уже существует».
$COMPOSE exec -T postgres dropdb -U cases --force cases
$COMPOSE exec -T postgres createdb -U cases cases
$COMPOSE exec -T postgres pg_restore -U cases -d cases --no-acl < "$SOURCE/cases.dump"

# Копия бывает старше последней миграции и старше роли приложения: migrate
# доводит схему до кода и заново выдаёт роли права — без них api не прочтёт строк.
$COMPOSE run --rm -T --no-deps migrate

if [ -f "$SOURCE/casedata.tar" ]; then
  $COMPOSE run --rm -T --no-deps --entrypoint sh api -c 'rm -rf /app/data/* && tar -xf - -C /app/data' \
    < "$SOURCE/casedata.tar"
fi

$COMPOSE start api worker reaper
echo "восстановлено из $SOURCE"
echo "проверь: экран прогонов показывает прежние прогоны, экран кейсов — прежние PDF"
