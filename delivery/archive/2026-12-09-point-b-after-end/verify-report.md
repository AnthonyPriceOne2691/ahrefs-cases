# Verify report: point-b-after-end

Verifier: human:anthony

## Чем проверено

| Что | Чем | Результат |
|---|---|---|
| M203–M211 (repro) | первый вариант `tests/test_point_b_after_end.py` на коде базы (до T2) | **до правки** — красные: сбор падал, в окнах сбора не было сдвига |
| M203–M211 (repro, итоговый файл) | нынешний `tests/test_point_b_after_end.py` на коде базы `c3e3411` (копия `git archive`, пакет взят из неё) | **до правки** — файл не собирается: `ImportError: cannot import name 'EndFacts' from 'ahrefs_cases.classify.decision'` |
| Тесты поставки | `test_point_b_after_end`, `test_period_edges`, `test_period_points`, `test_cases_builder`, `test_classify_recalc`, `test_collect_scheme`, `test_collect_stage2_scheme`, `test_units_profile`; база `cases_pb_ci` | 160 из 160, пропусков 0 (5,5 с) на `24ad24e` |
| Полный сьют | `pytest -q --cov=src/ahrefs_cases`, база `cases_pb_ci` — пустая, как в CI | 1100 прошли, 14 пропущены, 0 упали (4 мин 0 с) на `24ad24e` |
| Покрытие изменённого кода | `check_diff_coverage.sh`, порог 70 %, отчёт привязан к `24ad24e` | 94,5–100 % по 14 изменённым файлам `src/`: `thresholds.py` 94,5, `collect/cache.py` и `scheme.py` 96,2, `coverage.py` 96,4, `measurement.py` 97,4, `rules.py` 99,2, прочие 100 |
| Мутационный гейт | `check_mutation_gate.sh` | не запускался: объявлен неприменимым (`scripts/lint/not-applicable.json`, решение 07.10.2026 — сбор статистики mutmut дольше бюджета 300 с) |
| Статика | pre-commit на `24ad24e`: ruff, формат, mypy strict, длина файлов, сложность, слои (import-linter и dependency-cruiser), jscpd, OKF (формат и синхронизация), секреты | чисто. Сложность поймала `end_notes` (7 return при пределе 6) — вынесен `_after_end` до коммита |
| Смета | `scripts/units_profile.py --after-end-months 3` | смета профиля со сдвигом и без посчитана скриптом; докупка у собранных — по минимуму запроса на шаг (тест `test_point_b_after_the_works_costs_a_tail`) |
| Проверка поставки | `delivery_check.py --diff-base origin/main` | 0 ошибок, 0 предупреждений — после подписи 10.12.2026 11:28; до неё было 2 предупреждения: примеры и утверждения не подписаны (`human_ok_spec`, `asserts_reviewed_by`); объём — 767 строк нетто из 800, 24 файла из 25 |

## Исполнение

Стенд 09.12.2026: дев-Postgres и Redis только на 127.0.0.1, база `cases_pb_ci` (та же, после сьюта), провайдер
`fixture`, ключа нет — units в выводе условные, к Ahrefs обращений нет. API — `uvicorn` на 127.0.0.1:8010, фронт —
Vite на 127.0.0.1:5180, карточки — headless Chrome по CDP. Пять синтетических кампаний `*.example.com`, «сегодня» —
09.12.2026.

| Шаг | Чем | Что видно |
|---|---|---|
| Версия со сдвигом | `POST /api/rulesets` — копия `0.0.0-default` с `windows.point_b_after_end_months: 3`, затем `POST …/activate` | 201 и 200; `0.0.0-default` читается с полем 0 — вердикты прежних версий не меняются |
| Смета | `GET /api/runs/estimate` при каждой версии | со сдвигом — 638, без — 589 (5 кампаний, 5 запросов): хвост после конца работ в смете есть |
| Сбор | `intake`, `collect`, `stage2`, `classify`, `case-data`, `classify` | смета шага 1 — 638, как у API: план просит месяцы после конца работ; «хороший» 1, «средний» 1, «данных не хватает» 3 |
| Справки | `explain` и карточки `/projects/<id>`, блок «Почему эта группа» | все пять случаев — ниже |

| Кампания | Период работ | Вердикт | Справка о конце измерения |
|---|---|---|---|
| `pb1` | 02.2026–05.2026 | данных не хватает: «не куплены месяцы … точка Б: 2026-07, 2026-08» | «точка Б — через 3 мес. после конца работ: посчитано по 31.08.2026» — факт 3, порог 3, прошло (M203) |
| `pb2` | 06.2025–10.2026 | данных не хватает: «… точка Б: 2026-11» | «после конца работ прошёл 1 мес. из 3: посчитано по 30.11.2026» (M205) |
| `twin`, первая | 09.2025–02.2026, следующая — с 01.04.2026 | данных не хватает: «… точка Б: 2026-03» | «следующая кампания сайта началась 01.04.2026: посчитано по 31.03.2026» (M211) |
| `twin`, вторая | 04.2026–11.2026 | «средний» | «после конца работ прошло 0 мес. из 3: посчитано по 30.11.2026» |
| `ongoing` | 06.2025–03.2027 | «хороший» | «период работ ещё идёт: посчитано по 30.11.2026» (как до поставки) |

Справки — не решающие: группу не меняют. На карточке второй кампании `twin` строка DR — «+3 пункта» (база ветки —
`dr-points`). Снимки карточек, вывод команд и журналы API — в scratchpad сессии, в git не уезжают.

## Что нашла проверка

- **Фикстуры не умеют месяцев после конца работ.** Провайдер `fixture` якорит ряд на конце периода работ
  (`collect/fixtures/provider.py`, «якорь серии — конец периода работ») и отдаёт месяцы только до него. План просит
  хвост (смета 638 против 589), фикстура его не возвращает — и на стенде каждая кампания со сдвигом получает «данных
  не хватает: не куплены месяцы». Это объявленная граница Z75 («купленный, но пустой месяц тоже читается „не
  куплено“»), а не ошибка вердикта; посчитанный со сдвигом вердикт доказан тестами M203–M211 на своих рядах. Для
  `point-b-case` это вход: график до конца измерения на стенде не проверить, пока фикстура не продолжит ряд после
  конца работ, не меняя месяцев до него.
- **Гейт слоёв в рабочем дереве агента.** `lint-imports` импортирует пакет. В pre-commit у дерева свой `.venv` без
  пакета — гейт падал «Could not find package» (ложный красный); прямой запуск без окружения брал пакет основной копии
  и судил её код (ложный зелёный, 141 файл вместо 145). Коммит — с `PYTHONPATH=src`: гейт судит код ветки, 145
  файлов, чисто. Кандидат в урок при архиве.
- **Окружение.** Создание временной базы `cases_pb_ci` отклонил классификатор — не обходил; база создана по слову
  владельца в чате 09.12.2026, удаляется после проверки.
- **Ложная привязка в дайджесте (L240).** Докстрока теста окон сбора называла урок L63, и дайджест засчитал её
  утверждение «ведущим к примеру». Докстрока теперь называет пример M208 — проверка того, что сдвиг действующей
  версии доходит до сбора. Непривязанных утверждений по-прежнему 7, все перечислены в дайджесте ниже.

## Ревью рисковых мест

**Данные.** Схема базы не меняется, миграций нет. Поле версии — `windows.point_b_after_end_months`, умолчание 0:
версии без поля считают по-прежнему (M204), сохранённые вердикты не переписываются. Месяцы вне купленного отрезка
больше не называются «нет в данных Ahrefs»: внутри периода работ отсутствующий месяц — дыра Ahrefs, как было, вне
его — «не куплено».

**Деньги.** Поставка сама units не тратит. Версия со сдвигом добавит к шагу 1 хвост: смета — `scripts/units_profile.py`,
докупка у собранных проектов — по смете до траты. Версию со сдвигом ставят на калибровке, и не
раньше поставки показа в кейсе (`point-b-case`).

**Безопасность.** Новых путей API и прав нет. Поле приходит той же записью версии (`POST /api/rulesets`), разбор —
моделью порогов, 0–12.

**Производительность.** Вердикт и сверка кейса спрашивают начало следующей кампании — один запрос на проект при
классификации и сборке кейса.

**Новый модуль.** `collect/measurement.py` (конец измерения и календарь месяцев), `classify/end_notes.py` (справки),
`cases/numbers_check.py` (сверка чисел кейса) — вынесены под предел длины файла, поведение вынесенного не менялось.

## Чего проверка НЕ доказывает

- **Посчитанный вердикт со сдвигом на стенде.** Фикстуры месяцев после конца работ не отдают (см. выше); вердикт
  доказан тестами M203–M211.
- **Прод.** Версии со сдвигом там нет и до `point-b-case` не будет: кейс пока не говорит, что рост посчитан после
  конца работ.
- **Купленный, но пустой у Ahrefs месяц после конца работ** читается «не куплено» — объявленная граница Z75.
- **Мутационное тестирование** — гейт объявлен неприменимым.
- **Порядок «пример до теста»** (§3.1d): спека — `8123737`, план — `c3e3411`, тесты красными на коде базы — до T2
  (в git отдельным коммитом не легли), код — `24ad24e`.

## Пропуски сьюта (L73)

14 пропусков, у каждого причина в выводе `-rs` (четыре файла перепрогнаны с ним отдельно — те же 14):

- `tests/test_offsite_backup.py` — 8: нет `gpg` на этой машине; в CI он есть, и там пропуск красный.
- `tests/test_migrations.py` — 4: цикл миграций разрушает базу и включается `MIGRATION_CYCLE_TEST`; миграций в
  поставке нет.
- `tests/test_backup_restores.py` — 1: «дев-стек не поднят» — нужен контейнер `api`; резервную копию поставка не
  трогает.
- `tests/test_classify_golden.py` — 1: порогов заказчика нет в рабочем дереве (вариант D).

## Verdict
- [x] READY FOR HANDOFF — оракулы зелёные; примеры M203–M211 и 11 утверждений без подписанного примера подписаны human:anthony 10.12.2026 11:28, текст примеров на коммите `c3e3411`
- [ ] NEED CONVERGE (new tasks)
- [ ] BLOCKED

## Assertion digest (ревью ожиданий, не кода)

База: `origin/main` · сгенерировано `assert_digest.sh`

Новых/изменённых утверждений: **49**, из них без ссылки на пример спеки:
**7**. Вопрос к каждому непривязанному один: **откуда взято ожидаемое
значение — из спеки или придумано под реализацию?**

```
-	assert numbers_mismatch(_project(), verdict, series, Windows(), next_start=None) is None
-	assert measured_end(period_end, today, after_end_months=0, next_start=None) == expected
-	assert numbers_mismatch(project, view, series, WINDOWS, next_start=None) is None
-	assert numbers_mismatch(project, view, series, WINDOWS, next_start=None) is None
-	assert numbers_mismatch(project, undated, series, WINDOWS, next_start=None) is not None
M203	assert (
M208	assert shifted.scheme is CollectScheme.FULL_HISTORY
M208	assert (window.date_from, window.date_to, window.rows) == (FEB, date(2026, 8, 31), 7)
M208	assert shifted.units == 77
M208	assert (plain.windows[0].rows, plain.units) == (4, 50)
M209	assert (task.request.date_from, task.request.date_to) == (date(2026, 6, 1), date(2026, 8, 31))
M209	assert (task.expected_rows(), task.estimated_units()) == (3, 50)
M211	assert ends == {first.id: date(2026, 6, 30), second.id: LAST_FULL}
M208	assert windows.after_end_months == 3
M203	assert computed.point_b.at == date(2026, 8, 31)
M203	assert computed.point_b.get(Metric.ORG_TRAFFIC) == 1550.0, "июль 1500 и август 1600"
M203	assert computed.point_a.get(Metric.ORG_TRAFFIC) == 1050.0, "февраль 1000 и март 1100"
M203	assert _notes(computed, "point_b_after_end") == [
M203	assert (note.fact, note.threshold, note.passed, note.decisive) == (3.0, 3.0, True, False)
M204	assert computed.point_b.at == MAY
M204	assert computed.point_b.get(Metric.ORG_TRAFFIC) == 1250.0, "апрель 1200 и май 1300"
M204	assert _notes(computed, "point_b_after_end") == []
M205	assert computed.point_b.at == LAST_FULL
M205	assert computed.point_b.get(Metric.ORG_TRAFFIC) == 1250.0, "октябрь 1200 и ноябрь 1300"
M205	assert _notes(computed, "point_b_after_end") == [
M206	assert _notes(computed, "period_ongoing") == ["период работ ещё идёт: посчитано по 30.11.2026"]
M206	assert _notes(computed, "point_b_after_end") == []
M207	assert computed.point_b.at == (date(2026, 7, 31) if after_end else date(2026, 4, 30))
M207	assert bool(_notes(computed, "months_after_start")) is blocked
M210	assert computed.decision.group is Group.INSUFFICIENT_DATA
M210	assert _notes(computed, "unbought_months") == [
M210	assert computed.point_b.get(Metric.ORG_TRAFFIC) is None
M210	assert _notes(computed, "history_truncated") == []
M210	assert computed.decision.group is Group.INSUFFICIENT_DATA
M210	assert _notes(computed, "unbought_months") == [
M210	assert _notes(computed, "point_b_months_used") == []
M211	assert computed.point_b.at == date(2026, 6, 30)
M211	assert computed.point_b.get(Metric.ORG_TRAFFIC) == 1350.0, "май 1300 и июнь 1400"
M211	assert _notes(computed, "next_campaign") == [
M211	assert _notes(later, "next_campaign") == []
M211	assert _notes(later, "period_ongoing") == ["период работ ещё идёт: посчитано по 30.11.2026"]
-	assert (reason.subject, reason.note) == (subject, f"{note}: посчитано по {end.at:%d.%m.%Y}")
-	assert (reason.fact, reason.threshold, reason.passed) == (went, 3.0, False)
M211	assert numbers_mismatch(project, view, series, windows, next_start=date(2026, 7, 1)) is None
M211	assert moved is not None and "2026-08" in moved, "без соседа точка Б уехала бы на август"
Z75	assert (shifted, round(shifted / _TZ_PROFILE["projects"])) == (…, …)  # числа профиля в отчёте опущены
Z75	assert sum(line.units for line in lines) == …  # числа профиля в отчёте опущены
Z75	assert list(per_stage.values()) == [50, 150, 100]
Z75	assert _total(**_TZ_PROFILE, after_end_months=0) == …, "без сдвига — как было"  # числа профиля в отчёте опущены
```

Привязаны к примерам: **M203 M204 M205 M206 M207 M208 M209 M210 M211 Z75**. Остальные 7 — нет.

Читать нужно **только строки с `-` в первой колонке**: их ожидание
ничем не подписано. Подпись: `asserts_reviewed_by: human:… at=…`.

asserts_without_example: 7

asserts_reviewed_by: human:anthony at=2026-12-10T11:28 reason=владелец подписал все 11 вместе с примерами M203–M211: 7 непривязанных (5 прежних тестов, где добавлен только аргумент `next_start=None`, и 2 из параметризованной проверки справок) и 4 сметных у строки реестра Z75 (числа посчитаны `units_profile.py`, L118); слово — в чате сессии агента
