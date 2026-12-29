#!/usr/bin/env bash
# Бэкап состояния сервиса: база и артефакты кейсов.
#
# Состояние, которое нельзя пересобрать бесплатно, живёт в двух томах:
#   pgdata   — серии метрик, за которые заплачены units Ahrefs, вердикты,
#              версии порогов, журнал расхода и учётные записи;
#   casedata — собранные PDF и ZIP, часть которых уже ушла клиентам агентства.
# Третий том, redisdata, — очередь: она пересобирается запуском прогона и
# намеренно не бэкапится (это проверяет tests/test_backup_covers_state.py).
#
# Ничего, кроме docker compose, не требуется: на сервере агентства не будет ни
# локального pg_dump, ни python-окружения.
#
#   scripts/backup.sh                  # в ./backups, хранить 14 копий
#   BACKUP_DIR=/srv/backups KEEP=30 scripts/backup.sh
#
# Восстановление — scripts/restore.sh. Бэкап, который ни разу не восстанавливали,
# бэкапом не является: проверьте на стенде до того, как он понадобится.
#
# После локальной копии — внешняя: scripts/offsite_push.sh шифрует её и кладёт в
# S3-совместимое хранилище, если оно настроено (OFFSITE_*). Любой выход не нулём —
# алерт в Telegram (scripts/notify.sh) с названием шага, на котором сломалось.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${BACKUP_DIR:-$ROOT/backups}"
KEEP="${KEEP:-14}"
COMPOSE="${COMPOSE:-docker compose}"
STAMP="$(date +%Y-%m-%d-%H%M)"
TARGET="$BACKUP_DIR/$STAMP"
# Пишем в отдельный каталог и переименовываем в конце: `>` обрезает файл до
# того, как pg_dump скажет хоть слово, и упавший дамп затёр бы предыдущий
# хороший бэкап, снятый в ту же минуту. Ротация тоже видит только готовые копии.
PARTIAL="$TARGET.partial"

cd "$ROOT"

# Бэкап, упавший ночью молча, обнаруживают в день, когда из него
# восстанавливают. Поэтому любой выход не нулём — алерт, и в нём шаг: «не снята
# локальная копия» и «снята, но не ушла наружу» — разные беды с разной срочностью.
NOTIFY="${NOTIFY:-$ROOT/scripts/notify.sh}"
STEP="проверка стека"
finish() {
  local code=$?
  rm -rf "$PARTIAL"
  [ "$code" -eq 0 ] && return 0
  if [ "$STEP" = "внешняя копия" ]; then
    "$NOTIFY" "Ahrefs Cases: локальная копия $STAMP снята, внешняя НЕ отправлена (код $code). Подробности — в журнале бэкапа на сервере." || true
  else
    "$NOTIFY" "Ahrefs Cases: бэкап $STAMP НЕ снят — сломался шаг «$STEP» (код $code). Подробности — в журнале бэкапа на сервере." || true
  fi
}
trap finish EXIT

if ! $COMPOSE ps --status running --services 2>/dev/null | grep -qx postgres; then
  # Молчаливый пустой архив хуже отсутствия архива: он выглядит как бэкап и
  # обнаруживается в тот день, когда из него восстанавливают.
  echo "postgres не запущен: бэкап не снят. Подними компоуз или укажи COMPOSE" >&2
  exit 1
fi

rm -rf "$PARTIAL"
mkdir -p "$PARTIAL"

# Архивный формат (-Fc), а не текстовый: восстанавливается выборочно и сжат.
STEP="дамп базы"
# --no-acl: права — не данные, их выдаёт migrate (src/ahrefs_cases/storage/app_role.py).
# С ними копию не приняла бы машина, где роли приложения ещё нет.
$COMPOSE exec -T postgres pg_dump -U cases -d cases -Fc --no-acl > "$PARTIAL/cases.dump"

# Артефакты берутся из тома, а не из каталога разработчика: на сервере рядом со
# скриптом лежит только репозиторий, а PDF живут внутри контейнера.
STEP="артефакты кейсов"
$COMPOSE exec -T api tar -cf - -C /app/data . > "$PARTIAL/casedata.tar"

# Что и чем восстанавливать — рядом с самим бэкапом: через полгода это
# единственное, что будет под рукой.
cat > "$PARTIAL/README.txt" <<INFO
Бэкап Ahrefs Cases от $STAMP
  cases.dump    — pg_dump -Fc базы cases
  casedata.tar  — содержимое /app/data (PDF и ZIP кейсов)
Восстановление: scripts/restore.sh $TARGET --yes
INFO

STEP="сохранение копии"
rm -rf "$TARGET"
mv "$PARTIAL" "$TARGET"
echo "снято: $TARGET ($(du -sh "$TARGET" | cut -f1))"

# Ротация по числу копий, а не по возрасту: «хранить 30 дней» на сервере, где
# бэкап месяц не снимался, означает «не хранить ничего».
#
# Цикл через `while read`, а не `mapfile`: последнего нет в bash 3.2, который
# лежит в /bin на macOS. Первый же живой запуск упал на нём — после того, как
# архив был снят: скрипт печатал «снято», возвращал 127 и оставлял ротацию
# несделанной. В cron это выглядело бы как работающий бэкап.
STEP="ротация"
ls -1d "$BACKUP_DIR"/*/ 2>/dev/null | sort -r | tail -n +"$((KEEP + 1))" | while IFS= read -r old; do
  [ -n "$old" ] || continue
  rm -rf "$old"
  echo "удалён старый бэкап: $old"
done

# Внешняя копия — последней: локальная к этому моменту готова, и сбой наружу
# её не отменяет, а называется отдельно. Не настроена — offsite_push.sh скажет
# об этом строкой в журнале и выйдет нулём.
STEP="внешняя копия"
"$ROOT/scripts/offsite_push.sh" "$TARGET"
