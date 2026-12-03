# Verify report: run-1011-fixes

Verifier: human:anthony

## Чем проверено

| Что | Чем | Результат |
|---|---|---|
| M147–M150, M153 (repro) | те же сценарии на коде `main` — скрипт в транзакции, которую откатывают (база тестов `cases_run1011`) | **до правки** — все пять красные: окно точки А кончается `2025-04-01` (M150); самый поздний `date_to` у периода по 20.12.2026 — `2026-12-20` (M147); проекту с началом 15.12.2026 заказана задача `2026-12-01 → 2027-05-31` (M149); сид по умолчанию подписан «сид из config/thresholds.example.yml (Приложение А)» и с явным путём к `thresholds.default.yml` (M153). Тесты поставки на `main` не запускаются: сигнатуры получили `today` без умолчания (L107) |
| M147–M150 | `tests/test_period_edges.py` — конец измерения, «мерить нечего», окна до последнего числа по таблице периодов; на базе — план прогона 02.12.2026, пропуск с причиной и 0 units, куски близнецов | зелёные |
| M149 | `tests/test_run_item_labels.py` — подписан каждый исход перечня; подпись `skipped_not_started` | зелёные |
| M153 | `tests/test_ruleset_seed_note.py`; `tests/test_migrations.py` — подпись `0.0.0-default` меняется только со старой, откат на ступень возвращает прежнюю, подпись человека не тронута, `SKIPPED_NOT_STARTED` по `enum_range` | зелёные; цикл миграций — на временной базе `cases_migtest_run1011` с её `DATABASE_URL` (L253): 4 passed |
| Полный сьют | `pytest -rs` (база `cases_run1011`) | 1004 passed, 14 skipped (6 мин 10 с, машина под нагрузкой соседних сьютов); код возврата 0 |
| Пороги заказчика | `tests/test_classify_golden.py` с локальным `config/thresholds.example.yml` (вариант D: в рабочем дереве файла нет, копия на время прогона, удалена) | 11 passed |
| Units | `scripts/units_profile.py` на `main` и на поставке | вывод совпадает построчно |
| Статика | mypy (142 файла), ruff, lint-imports, длина файлов (`collect/plan.py` — 496), ESLint и Prettier хуками, `extract_payload.py --check-local` | чисто; 0 и 0 |
| Фронт | `vitest`, `tsc --noEmit` | `tsc` чисто; vitest — 26 файлов, 259 passed |

## Исполнение рисковых путей

- **Миграция на стенде** (база `cases_stand1011`, свежая): `alembic upgrade f3a4b5c6d7e8` → пороги засеяны кодом
  `main` (подпись «сид из config/thresholds.example.yml (Приложение А)», как её записал прод) → `upgrade head`:
  подпись — «сид из config/thresholds.default.yml, версия 0.0.0-default — нейтральные умолчания, не пороги
  заказчика». Экран «Пороги» показывает её у действующей версии. at=2026-12-02
- **Прогон на стенде** (фикстуры, CLI `intake` + `collect --only`, сегодня 02.12.2026), четыре проекта `.example`:
  - период с 15.12.2026 — «работы ещё не начались: начало периода 15.12.2026», 0 units;
  - период с 01.12.2026 — «полного месяца работ ещё нет: начало периода 01.12.2026, мерить можно после 31.12.2026»,
    0 units;
  - период 01.06.2026 – 20.12.2026 — куплены июнь–ноябрь, 6 строк, декабря нет;
  - период 01.01.2025 – 30.06.2026 — 18 строк, как до правки.
  Журнал: «2 из 4, пропущено 2»; знак «?» раскрывает обе причины. Список проектов — все четыре «не
  классифицирован», судьба сбора статус проекта не меняет. Chrome 1440 px. at=2026-12-02

## Что нашла проверка

- **Подпись исхода противоречила причине рядом** — найдено на стенде. Исход один на «работы впереди» и «первый
  месяц ещё идёт», а подпись «пропущен: работы ещё не начались» стояла и у проекта, чьи работы шли с 01.12.2026,
  рядом с причиной «полного месяца работ ещё нет». Подпись — «пропущен: мерить ещё рано»; который случай, говорит
  причина. Тест подписи переписан, второй случай причины получил свой тест, M149 в спеке — строкой про период с
  01.12.2026 (идёт на подпись вместе с остальными).
- **Предохранитель объёма** намерил 43 файла и 1108 строк при порогах 25 и 800 — поставка разрезана перед
  коммитом: сбор и подпись порогов — здесь, классификация — `run-1011-classify` поверх (урок в индекс архива
  уходит вместе с переносом этой поставки).
- **Три утверждения без примера в дайджесте** — у двух тестов не было id в докстроке; привязаны к M153 и M149.
- **Тест порогов заказчика пропускается в рабочем дереве** — файла по варианту D там нет; прогнан отдельно (выше).

## Ревью рисковых мест

**Данные.** Миграция `5a0e96d68001`: `ADD VALUE 'SKIPPED_NOT_STARTED'` (имя члена, L12) и подпись только у строки
`0.0.0-default` и только со старым текстом; откат возвращает прежнюю подпись, значение перечня остаётся (`DROP
VALUE` в Postgres нет; откаченный код его не пишет — как у `7b21c4e9d0a3`). Новых колонок нет.

**Деньги.** Проект, которому мерить нечего, — 0 units и в смете, и в прогоне: в `plan.cached` его нет, это не
экономия (L151). Конец окна — последнее число вместо 1-го — строк не добавляет: `Window.rows` считает месяцы; профиль
units совпал с `main`. Месяцев после конца измерения не покупается — их и не было бы полными.

**Читатели нового исхода** (L220). `cache.empty_since` не считает его пустым доменом — проект спросят, как только
появится полный месяц, а не через `empty_retry_days`; статус проекта не меняется; журнал считает его пропущенным
(«пропущено 2»), отчёт CLI — тоже.

**Безопасность.** Новых путей API и прав нет. `secret` в диффе — пометка `pragma: allowlist secret` у номера
ревизии в `tests/test_migrations.py`: номер похож на ключ, а ключом не является.

**Производительность.** Риска нет, потому что `.all()` и `re.search` в диффе — в тестах: `test_period_edges.py`
читает строки одного прогона, `test_run_item_labels.py` разбирает `status.ts`. В коде продукта новых выборок нет:
`not_started` — арифметика дат без базы, а проекту, которому мерить рано, Ahrefs не спрашивается вовсе.

## Чего проверка НЕ доказывает

- **Живой Ahrefs** принимает `date_to` последним числом месяца и отдаёт за такое окно то же, что за окно до 1-го
  (замер 26.10 — на 1-е число), — первый прогон отдела после выкатки.
- **Вердикт** по-прежнему ставит точку Б на конец периода из файла: у периода, который ещё идёт, она стоит на части
  окна. Это вторая поставка `run-1011-classify`; выкатка у них одна, по отдельности эта не выкатывается.
- **Подпись на проде** — миграция меняет её, только если там стоит прежний текст. Поправленную человеком подпись она
  оставит как есть (так задумано); какая стоит на проде, покажет экран «Пороги» после выкатки.
- **Порядок «пример до теста»** (§3.1d) не виден: спека и тесты приехали одним коммитом — поставка разрезана из
  одной, где тесты писались после правки сигнатур. Ожидания тестов сверяются со спекой при подписи примеров.

## Пропуски сьюта (L73)

14 пропусков, у каждого причина в выводе `-rs`:

- `tests/test_migrations.py` — 4: разрушают базу, включаются `MIGRATION_CYCLE_TEST=<имя базы>`. Прогнаны отдельно
  на `cases_migtest_run1011` с её `DATABASE_URL`: 4 passed (L253).
- `tests/test_offsite_backup.py` — 8: нет `gpg` на этой машине; в CI он есть, и там пропуск красный.
- `tests/test_backup_restores.py` — 1: «дев-стек не поднят — восстанавливать неоткуда»; поставка резервную
  копию не трогает.
- `tests/test_classify_golden.py` — 1: порогов заказчика нет в рабочем дереве (вариант D). Прогнан отдельно с
  временной копией файла: 11 passed (выше).

## Verdict
- [x] READY FOR HANDOFF — оракулы зелёные; примеры спеки подписаны human:anthony 03.12.2026 13:02, текст на коммите
  `7aaaea9` (`human_ok_spec`); утверждения ведут к ним (ниже)
- [ ] NEED CONVERGE (new tasks)
- [ ] BLOCKED

asserts_reviewed_by: n/a reason=все утверждения ведут к примерам M147–M150, M153, а примеры подписаны владельцем 03.12.2026 13:02 (`human_ok_spec`)

## Assertion digest (ревью ожиданий, не кода)

База: `main` · сгенерировано `assert_digest.sh`

Новых/изменённых утверждений: **39**, из них без ссылки на пример спеки:
**0**. Вопрос к каждому непривязанному один: **откуда взято ожидаемое
значение — из спеки или придумано под реализацию?**

```
M153	assert renamed == [(migration.NEW_NOTE,)]
M153	assert ("SKIPPED_NOT_STARTED",) in outcomes
M153	assert restored == [(migration.OLD_NOTE,)]
M153	assert ("SKIPPED_NOT_STARTED",) in kept_value
M153	assert edited == [("пороги поправил человек",)]
M147	assert measured_end(period_end, today) == expected
M149	assert not_started(period_start, date(2027, 5, 31), TODAY) is expected
M149	assert not_started_reason(period_start, TODAY) == reason
M147	assert max(window.date_to for window in choice.windows) == LAST_FULL
M147	assert span.date_to == LAST_FULL
M150	assert choice.scheme is CollectScheme.TWO_POINTS
M150	assert window_a.date_to == month_end(_months(date(2025, 1, 1), bought)[-1])
M150	assert window_a.rows == bought, "конец месяца не добавляет строк"
M150	assert window.date_to in (period_end, month_end(window.date_to)), window
M147	assert plan.tasks, "проекты, которые уже можно мерить, собираются"
M147	assert max(task.request.date_to or TODAY for task in plan.tasks) == LAST_FULL
M149	assert [item.project_id for item in plan.not_started] == [waiting.id]
M149	assert plan.not_started[0].reason == "работы ещё не начались: начало периода 15.12.2026"
M149	assert all(task.project_id != waiting.id for task in plan.tasks)
M149	assert all(item.project_id != waiting.id for item in plan.cached), "это не экономия"
M149	assert fates[waiting.id].outcome is RunItemOutcome.SKIPPED_NOT_STARTED
M149	assert fates[waiting.id].units_actual == 0
M149	assert fates[ready.id].outcome is RunItemOutcome.OK
M149	assert report.status == "done"
M149	assert report.projects_skipped == 1
M150	assert (outer.id, date(2024, 12, 31)) in asked, asked
M150	assert date_to is not None
M150	assert date_to in (ends[project_id], month_end(date_to)), asked
M153	assert spec is not None
M153	assert spec.loader is not None
M153	assert seed_note(Path("config/thresholds.default.yml"), "0.0.0-default") == DEFAULT_NOTE
M153	assert (
M153	assert migration.NEW_NOTE == DEFAULT_NOTE
M153	assert migration.OLD_NOTE == "сид из config/thresholds.example.yml (Приложение А)"
M153	assert config.classify.thresholds_seed_path.name == "thresholds.default.yml"
M153	assert ruleset.note == DEFAULT_NOTE
M149	assert block is not None, "в status.ts нет RUN_ITEM_LABELS"
M149	assert not missing, f"исход без подписи на экране: {missing}"
M149	assert _labels()["skipped_not_started"] == "пропущен: мерить ещё рано"
```

✅ **Каждое утверждение ведёт к примеру спеки** (M147 M149 M150 M153), а примеры человек
подписал до кода (`human_ok_spec`). Подпись под дайджестом здесь
**не требуется**: она уже стоит, заранее и на числах. Пиши в verify-report
`asserts_reviewed_by: n/a (все утверждения ведут к одобренным примерам)`.

asserts_without_example: 0

_Шаблон дайджеста говорит «подписал до кода», а примеры этой поставки подписаны после кода — 03.12.2026 13:02, до слияния._

## Harness metrics (this shipment)

<!-- generated by scripts/delivery_metrics.py --base main -->

| Metric | Value |
|---|---|
| files_touched / loc_diff | 20 code (+139 process docs) / +733/-61 (net +672) |
| commits | 3 |
| time_to_accepted_spec | 20.2h — спека `1e8bdd7` 02.12.2026 16:49, подпись 03.12.2026 13:02 (после кода, до слияния); вручную: скрипт ищет подпись в истории `STATUS.md` |
| rework_after_done | 0 (handoff not declared yet) |
| harness_hardened | yes — tests/settled.py (новый оракул), tests/test_period_edges.py (новый оракул), tests/test_ruleset_seed_note.py (новый оракул), tests/test_run_item_labels.py (новый оракул) |
| implement_retries | MANUAL — fills from session log |
| verify_fails_before_green | MANUAL — count red verify runs (CI run list) |
| est_token_or_cost | MANUAL / n/a |

MANUAL-поля заполняет агент/человек на handoff. Если `verify_fails_before_green >= 2` при `harness_hardened: no` — по §9.2 добавь oracle/breaker/hook в этой же поставке.
