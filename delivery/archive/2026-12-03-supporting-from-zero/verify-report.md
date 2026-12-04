# Verify report: supporting-from-zero

Verifier: human:anthony

## Чем проверено

| Что | Чем | Результат |
|---|---|---|
| M180–M184 (repro) | `tests/test_supporting_from_zero.py` на коде базы `two-of-three` (`9e06d68`) | **до правки** — 8 красных из 8: версия с порогами с нуля не разбирается (`extra="forbid"`), у сида нет полей. Тест M184 падал на третьей проверке («задано 2»): первые две ловили отказ лишнего поля, в тексте которого то же имя, — они защитные, а не доказательные |
| M180–M184 | те же тесты | зелёные — 8 |
| M185 | `thresholds.test.tsx` (строка условий с «(с нуля — от N …)»), `thresholds-edit.test.tsx` (поля с нуля из основы, очищенное — `null`, число — числом) | **до правки** — 2 красных из 29; после — 29 из 29 |
| Прежний тест, державший пустую запись процента у метрики с нулём | M172 в `tests/test_two_of_three.py` | читал `good.refdomains_pct` с пустым фактом — теперь `good.refdomains_from_zero`: прирост 15, порог — прочерк, не засчитана. Текст примера M172 («ссылающиеся домены с нуля не засчитаны — процента нет») верен как был |
| Полный сьют | `pytest -rs` (база `cases_run1011`) | 1056 passed, 14 skipped (3 мин 39 с) на коде `9a3ae24`, до его коммита: после сьюта менялись только канон (`data-coverage`, журнал) и комментарий теста M172 |
| Покрытие изменённых файлов | `check_diff_coverage.sh` против `two-of-three`, `COVERAGE_CORE=ctrace` (L246), на `f70ed38` | два изменённых файла на Python: `classify/rules.py` — 99,2 %, `classify/thresholds.py` — 94,4 %; гейт зелёный (`STRICT=1`) |
| Статика | mypy (142 файла), ruff (`src`, `tests`; формат — 245 файлов), lint-imports (2 контракта), длина файлов (`classify/rules.py` — 489 из 500), сложность (Python — 0 находок), tsc, eslint (0 предупреждений — `GroupFieldset` вышла за 80 строк, поля с нуля вынесены в `FromZeroFields`), prettier | чисто |
| vitest целиком | `vitest run` | 270 из 270 |
| Дайджест утверждений | `assert_digest.sh` против `two-of-three` | 0 утверждений без примера; первый прогон привязал изменённое утверждение M172 к M184 — номер стоял в докстринге за краем контекста диффа; номер — первым словом комментария (`f70ed38`) |
| Проверка поставки | `delivery_check.py --diff-base two-of-three` | 0 ошибок; 2 предупреждения — примеры и утверждения ещё не подписаны (`human_ok_spec`, `asserts_reviewed_by`). Прогоны до этого нашли ещё три — фазу `plan` при коде в диффе, уроки L129, L142 и L138, не названные в плане, и три решения без цены: исправлено |

## Исполнение

Стенд: база `cases_stand1011`, API на коде поставки (127.0.0.1:8010), фронт Vite (127.0.0.1:5180), headless Chrome;
провайдер `fixture`, ключа нет — units условные. Проект `launch.example.com` (запуск нового сайта, travel, DE,
07.2024 – 12.2025) — с поставки роста трафика с нуля: в точке А трафика и ключей не было, ссылающихся доменов 680.
Действующая версия до прохода — `2026-12-stand-z71-b` с прошлой поставки: DR 5, топ-3 50 %, ссылающиеся домены от
100 %, две метрики из трёх, порогов с нуля нет. `runtime_paths` — none: Ahrefs правило не вызывает.

| Шаг | Чем | Что видно |
|---|---|---|
| Пересчёт по действующей версии без порогов с нуля, 15:39 | `classify`, `explain launch.example.com` | 9 проектов. У `launch`: «рост числа ключей в топ-10 с нуля: процента от нуля нет, а порога роста с нуля в версии нет — прирост, ключей» — факт 312, порог —; в топ-3 — 83, —; домены 80,5 % при 100 — нет; DR засчитан; сработала одна метрика — «средний» (M182) |
| Карточка до новой версии, 15:39 | Chrome, `/projects/8` | в колонке «Факт» у ключей с нуля — 312 и 83, в «Пороге» — прочерк, «не прошло»; «нет данных» нет |
| Версия `2026-12-stand-z72` через экран, 15:40 | «Править пороги»: основа — z71-b, поля с нуля пусты в обеих группах; «Ссылающиеся домены с нуля…» — 10, «Ключи с нуля…» — 20 → «Сохранить версию и посмотреть последствия» → «Применить версию» дважды → «Пересчитать вердикты» | «Сменят группу: 1 — launch.example.com: средний → хороший», пересчитано 9 проектов; строка условий — «Подтверждающих метрик нужно 2 из 3: ссылающиеся домены от 100 % (с нуля — от 10 доменов), ключи в топ-10 от 50 % или в топ-3 от 50 % (с нуля — от 20 ключей), DR от +5 пунктов» (M185) |
| Карточка после, 15:40 | Chrome | «ХОРОШИЙ», «ПОРОГИ 2026-12-STAND-Z72»; ключи в топ-10 с нуля 312 / 20 и в топ-3 с нуля 83 / 20 — прошло, а метрика ключей засчитана одна; DR 9 / 5 — прошло; «сколько подтверждающих метрик сработало» 2 / 2 (M180, M183) |
| Кейс и PDF, 15:40 | `case-data --only`, `cases`, `render` | кейс v2, три страницы: бриф — «Весомость результата: Высокая (группа «хороший»)», «Процент роста показателей» — у метрик с нуля «с нуля», без процента; лист «Динамика» — главная цифра «с нуля», плитки ключей «с нуля · было 0», таблица «точка А → точка Б» — «с нуля» у трафика и ключей, домены +81 %, DR +28 % |

Снимки экрана, страниц PDF и вывод команд — в scratchpad сессии, в git не уезжают.

## Что нашла проверка

- **Дайджест привязал утверждение к чужому примеру.** Изменённая строка теста M172 стоит дальше трёх строк от
  докстринга с номером, и дайджест взял последний номер из предыдущего файла диффа (M184). Номер — первым словом
  комментария над утверждением (L240).
- **Вне объёма, наблюдение: нули у начала графиков.** На листе «Динамика» нового сайта подписи точки А обоих рядов
  графика позиций — «0» и «0» — стоят над подписью оси «0». Так и до поставки (рендер роста с нуля, Z69).
- **Вне объёма, вопрос 9: DR в PDF процентом** (+28 %), а правило — пунктами (+8): ответ ещё не
  пришёл, PDF не менялся.

## Ревью рисковых мест

**Данные.** Схема базы не меняется, миграций нет. Оба поля порогов необязательные: прежние версии (на проде
`0.0.0-default`) разбираются как были. Группы прежних вердиктов меняются только пересчётом; при нём у метрик с нулём
в точке А меняется и запись объяснения: пустая запись процента становится записью «с нуля» с приростом.

**Деньги.** 0 units: правило считает по рядам, которые шаг 2 уже купил. Кандидатов шага 2 поставка не меняет:
их отбирает классификация по данным шага 1 (`classify.candidates` — «хорошие» и «средние»), а там подтверждающих
метрик ещё нет, и записи с нуля не возникают — новых покупок нет (L265).

**Безопасность.** Новых путей API и прав нет: поля едут в теле версии порогов, которое проверяет модель
(`extra="forbid"`, `gt=0`).

**Производительность.** Новых запросов нет: запись с нуля — арифметика над посчитанной дельтой.

## Чего проверка НЕ доказывает

- **Рабочие пороги с нуля и калибровка.** Числа примеров условные — 10 доменов и 20 ключей; как засчитывать с нуля,
  вопрос открыт, и рабочую версию заводят люди после оценок проектов.
- **Живые данные.** Нули в точке А на фикстурах — генератор; на проде их форма та же (ряды Ahrefs), проверит
  пересборка после калибровки (`observe_signal`).
- **Порядок «пример до теста»** (§3.1d): спека — `aede927`, тесты красными — `9e06d68`, код — `9a3ae24`.

## Пропуски сьюта (L73)

14 пропусков, у каждого причина в выводе `-rs` — те же, что у прошлых поставок:

- `tests/test_migrations.py` — 4: разрушают базу, включаются `MIGRATION_CYCLE_TEST=<имя базы>`; миграций и моделей
  поставка не трогает.
- `tests/test_offsite_backup.py` — 8: нет `gpg` на этой машине; в CI он есть, и там пропуск красный.
- `tests/test_backup_restores.py` — 1: «дев-стек не поднят — восстанавливать неоткуда»; резервную копию поставка не
  трогает.
- `tests/test_classify_golden.py` — 1: порогов заказчика нет в рабочем дереве (вариант D); пороги с нуля проверены
  своими тестами.

## Verdict
- [x] READY FOR HANDOFF — оракулы зелёные; ждёт подписи human:anthony (verifier) — примеров спеки (`human_ok_spec`)
  и утверждений (ниже)
- [ ] NEED CONVERGE (new tasks)
- [ ] BLOCKED

asserts_reviewed_by: deferred reason=примеры M180–M185 уходят владельцу на подпись до слияния; утверждения ведут к ним и к подписанному M172 (дайджест ниже)

## Assertion digest (ревью ожиданий, не кода)

База: `two-of-three` · сгенерировано `assert_digest.sh`

Новых/изменённых утверждений: **38**, из них без ссылки на пример спеки:
**0**. Вопрос к каждому непривязанному один: **откуда взято ожидаемое
значение — из спеки или придумано под реализацию?**

```
M180	assert decision.group is Group.GOOD
M180	assert (refdomains.fact, refdomains.threshold, refdomains.passed, refdomains.decisive) == (
M180	assert refdomains.note == REFDOMAINS_NOTE
M180	assert (keywords.fact, keywords.threshold, keywords.passed) == (40.0, 20.0, True)
M180	assert keywords.note == TOP10_NOTE
M180	assert not reasons["good.dr_abs"].passed
M180	assert (required.fact, required.threshold, required.passed) == (2.0, 2.0, True)
M180	assert "good.refdomains_pct" not in reasons
M180	assert "good.kw_top10_pct" not in reasons
M181	assert decision.group is Group.MEDIUM
M181	assert (
M181	assert (reasons["good.kw_top10_from_zero"].fact, reasons["good.kw_top10_from_zero"].passed) == (
M181	assert (required.fact, required.passed) == (0.0, False)
M181	assert reasons["medium.org_traffic_from_zero"].passed
M182	assert decision.group is Group.MEDIUM
M182	assert (record.fact, record.threshold, record.passed) == (fact, None, False)
M182	assert NO_THRESHOLD in record.note
M182	assert reasons["medium.refdomains_from_zero"].fact == 15.0
M182	assert shown.fact == 15.0
M182	assert shown.fact_missing is None
M183	assert decision.group is group
M183	assert (top3.fact, top3.threshold, top3.passed) == (30.0, keywords, keywords is not None)
M183	assert top3.note.startswith(TOP3_NOTE_START)
M183	assert not reasons["good.kw_top10_pct"].passed
M183	assert reasons["good.refdomains_pct"].passed
M184	assert seed.good.supporting.refdomains_from_zero_abs_min is None
M184	assert seed.good.supporting.kw_from_zero_abs_min is None
M184	assert parse(seed.model_dump(mode="json")) == seed
M172	assert (refdomains.fact, refdomains.threshold, refdomains.passed) == (15.0, None, False)
M185	expect(хорошийДомены).toHaveValue('10');
M185	expect(среднийДомены).toHaveValue('');
M185	expect(хорошийКлючи).toHaveValue('20');
M185	expect(среднийКлючи).toHaveValue('');
M185	await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
M185	expect(good.supporting).toMatchObject({
M185	expect(medium.supporting).toMatchObject({
M185	expect(
M185	expect(
```

✅ **Каждое утверждение ведёт к примеру спеки** (M172 M180 M181 M182 M183 M184 M185), а примеры человек
подписал до кода (`human_ok_spec`). Подпись под дайджестом здесь
**не требуется**: она уже стоит, заранее и на числах. Пиши в verify-report
`asserts_reviewed_by: n/a (все утверждения ведут к одобренным примерам)`.

asserts_without_example: 0

_Шаблон дайджеста говорит «подписал до кода», а примеры этой поставки ещё не подписаны: `asserts_reviewed_by` остаётся `deferred` (Verdict выше) до подписи владельца._

## Harness metrics (this shipment)

<!-- generated by scripts/delivery_metrics.py --base two-of-three -->

| Metric | Value |
|---|---|
| files_touched / loc_diff | 11 code (+17 process docs) / +396/-9 (net +387) |
| commits | 6 |
| time_to_accepted_spec | не подписана — спека `aede927` 03.12.2026 15:31; примеры M180–M185 уходят владельцу на подпись до слияния (скрипт пишет «-0.0h»: подписью он считает перенос строки `human_ok_spec` в архив) |
| rework_after_done | 0 (handoff not declared yet) |
| harness_hardened | yes — tests/test_supporting_from_zero.py (новый оракул) |
| implement_retries | 2 — тест M172 читал пустую запись процента; гейт канона на коммите кода (концепт `data-coverage` не тронут) |
| verify_fails_before_green | 0 — сьют, покрытие и стенд зелёные с первого прогона; дайджест нашёл ложную привязку утверждения, исправлено до коммита проверки; CI ещё не запускался (PR 07.12) |
| est_token_or_cost | n/a |

MANUAL-поля заполняет агент/человек на handoff. Если `verify_fails_before_green >= 2` при `harness_hardened: no` — по §9.2 добавь oracle/breaker/hook в этой же поставке.
