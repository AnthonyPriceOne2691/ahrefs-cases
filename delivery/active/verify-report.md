# Verify report: two-of-three

Verifier: human:anthony

## Чем проверено

| Что | Чем | Результат |
|---|---|---|
| M170–M175, M177–M179 (repro) | `tests/test_two_of_three.py`, `tests/test_units_profile.py` в их последнем виде на коде базы `thresholds-window` | **до правки** — 9 красных, 6 зелёных. Красные: версия с порогом DR или топ-3 не разбирается (полей нет, `extra="forbid"`) — M170–M173, M179; карточка не объясняет пустой факт DR — записи `dr_abs` в `SUPPORTING_METRICS` нет (M173); `supporting_required` 3 база отвергает потолком 2, сообщения «задано 2» нет (M175); DR в плане шага 2 нет (M177); профиль — N (M178). Зелёные — защитные: версия без порогов DR и топ-3 считает как до поставки (M174), первый прогон с резервом влезает в границу (Z4, перенесён в оракул профиля), четыре прежних теста профиля. Отказ порога топ-3 0 прошёл бы на базе по чужой причине (поля нет); что ненулевой порог разбирается, держит M179 |
| M170–M175, M177–M179 | те же тесты | зелёные — 9 в `test_two_of_three.py`, M178 и Z4 в `test_units_profile.py` |
| M176 | `thresholds.test.tsx` (строки условий «2 из 3» и «1 из 2»), `thresholds-edit.test.tsx` (поля DR и топ-3 из основы, очищенное — `null`, число — числом, подпись «(0–3)») | **до правки** — 2 красные из 27 (текст коммита `0fdb0ab`; после него тесты экрана не менялись); зелёные |
| Прежние тесты, державшие DR на ступени кейса | C9 (`test_collect_funnel.py`), E3 и E5 (`test_collect_stage2_scheme.py`), E5 и E7 (`test_cases_builder.py`), E8 (`test_collect_case_step.py`); E10 — в M177; Z4 — в `test_units_profile.py` | переписаны под M177 и M178: DR на шаге 2 без флага, историей за 50 units; шаг 2 — 7 500, кейс — 150 на проект; сверка свежести называет только стоимость трафика; бюджет первого прогона — по профилю ТЗ и границе (Z7) |
| Полный сьют | `pytest -rs` (база `cases_run1011`) | 1048 passed, 14 skipped (4 мин 24 с) на `b37fde2` — последнем коммите тестов. Замер покрытия гоняет сьют сам и исход не проверяет (L264), поэтому сьют прогнан отдельно |
| Покрытие изменённых файлов | `check_diff_coverage.sh` против `thresholds-window`, `COVERAGE_CORE=ctrace` (L246), на `b67dd88` — после него менялись только докстринги тестов и план | 8 изменённых файлов `src` — `cases/builder.py` 100 %, `classify/decision.py` 100 %, `classify/rules.py` 99,1 %, `classify/thresholds.py` 94,2 %, `collect/endpoints.py` 98,2 %, `collect/runner.py` 95,0 %, `config/ahrefs.py` 100 %, `workers/jobs.py` 91,8 %; цель 70 %, `STRICT=1` — выход 0 |
| Статика | mypy (142 файла), ruff (`src`, `tests`; формат — 244 файла), lint-imports (2 контракта), длина файлов (`classify/rules.py` — 454 из 500, `cases/builder.py` — 500 из 500), tsc, eslint, prettier, хуки коммита, `extract_payload.py --check-local` | чисто; vitest — 26 файлов, 268 тестов |
| Проверка поставки | `delivery_check.py --diff-base thresholds-window` | 0 ошибок, 0 предупреждений — после подписи примеров 03.12.2026 15:19; до неё было 2 предупреждения: примеры и утверждения не подписаны (`human_ok_spec`, `asserts_reviewed_by`). Прогоны до этого нашли ещё три — форму поля `runtime_paths` (пояснение — в комментарий), неразобранный класс риска «интеграция» (ниже) и отметку времени у исполнения задетого пути: исправлено |

## Исполнение рисковых путей

Стенд: база `cases_stand1011`, API на коде поставки (127.0.0.1:8010), фронт Vite (127.0.0.1:5180), headless Chrome;
провайдер `fixture`, ключа нет — units условные. Проект `dr-two.example.com`: работы 07.2024 – 12.2025, saas, US,
сценарий фикстур по умолчанию — ровный рост (трафик ×2,6, ссылающиеся домены ×1,9, DR +8,5 пункта за 18 месяцев).
Рядом `launch.example.com` с прошлой поставки — кандидат, прошедший шаг 2 до этой. Вход — формой входа под
пользователем стенда.

Задетый путь исполнения — `src/ahrefs_cases/collect/endpoints.py` (ступень DR): исполнен шагом 2 и ступенью кейса —
at=2026-12-03T14:21 (шаг 1 и шаг 2 `dr-two`, прогоны №7 и №8), 14:29 (ступень кейса, №9), 14:36 (шаг 2 прежнему
кандидату, №10) по журналу прогонов стенда; версии А и Б утверждены через экран в 14:23 и 14:24.

| Шаг | Чем | Что видно |
|---|---|---|
| Шаг 1 и шаг 2 по действующей версии стенда (без порога DR) | `intake`, `collect`, `classify`, `stage2 --only dr-two.example.com`, `classify`, `explain` | шаг 2 купил три endpoint'а, 250 units фикстуры: `domain-rating-history` историей целиком — 50, ключи и ссылающиеся домены двумя точками — по 100; в журнале прогонов «шаг 2 — 250 → 250». «Хороший»: домены +79,5 %, ключи в топ-10 +141 %, нужна одна; записи DR в объяснении нет — у версии нет порога (M174) |
| Версия А через экран: «нужно 2», ссылающиеся домены от 100 %, без DR и топ-3 | «Править пороги» → «Сохранить версию и посмотреть последствия» → «Применить версию» → «Пересчитать вердикты» | строка условий «Подтверждающих метрик нужно 2 из 2: ссылающиеся домены от 100 %, ключи в топ-10 от 50 %»; «Сменят группу: 2» — `dr-two` и `launch`: хороший → средний |
| Версия Б через экран: основа — А, поля «Ключи в топ-3 от, %» — 50 и «DR от, пунктов» — 5 | то же | строка условий «Подтверждающих метрик нужно 2 из 3: ссылающиеся домены от 100 %, ключи в топ-10 от 50 % или в топ-3 от 50 %, DR от +5 пунктов» (M176); «Сменят группу: 1» — `dr-two`: средний → хороший; пересчитано 9 проектов |
| Карточка `dr-two` | Chrome, `/projects/{id}` | «Почему эта группа», условия хорошего: ссылающиеся домены 80 при пороге 100 — не прошло; ключи в топ-10 141 / 50 и в топ-3 141 / 50 — прошло, а метрика ключей засчитана одна; «рост DR (Domain Rating), пунктов» 8 / 5 — прошло; «сколько подтверждающих метрик сработало» 2 / 2 — прошло (M170, M179) |
| Карточка `launch` | Chrome | «рост DR (Domain Rating), пунктов» — «не собирали»: шаг 2 у проекта был до поставки (M173); домены 81 / 100, ключи с нуля без факта; сработало 0 из 2 — «средний» |
| Шаг 2 прежнему кандидату | `stage2 --only launch.example.com`, `classify`, `explain` | куплен только DR: запрос 1, из кэша 4, 50 units фикстуры (L151); факт DR +8,5 при пороге 5 — сработала одна метрика из двух нужных, проект остаётся «средним» |
| Ступень кейса `dr-two` | `case-data --only dr-two.example.com` | 150 units фикстуры: кривая позиций историей — 50, стоимость трафика двумя точками — 100; `domain-rating-history` в плане нет (M177) |
| Кейс и PDF | `cases`, `classify`, `cases`, `render` | первая сборка — «вердикт старше купленных данных», и сверка называет только стоимость трафика: DR в ней больше нет. После `classify` — кейс v2, три страницы: бриф — «Весомость результата: Высокая (группа «хороший»)», таблица «точка А → точка Б» — «Domain Rating 40 → 48» |

Снимки экрана, страниц PDF и вывод команд — в scratchpad сессии, в git не уезжают.

## Что нашла проверка

- **Дайджест утверждений: ложная привязка (L240).** Десять утверждений M177 дайджест отнёс к L13, L33 и E10 —
  номерам урока и старого примера в докстрингах трёх тестов (в двух они стояли и до поставки). Номера уроков
  заменены словами, номер примера спеки поставлен первым (`b37fde2`); дайджест — 69 утверждений из 69 к M170–M179.
- **Деньги — DR прежним кандидатам.** У кандидатов, прошедших шаг 2 до выкатки, истории DR нет: у версии с порогом
  DR их запись — «не собирали», и «две из трёх» они набирают только ключами и доменами. Повторный шаг 2 покупает им
  только DR — 50 units за кандидата, остальное из кэша (стенд, `launch`). Калибровке по прежним проектам нужен
  шаг 2 по их кандидатам до пересчёта.
- **Вне объёма, старше поставки: отказ разбора на экране — сырым текстом pydantic.** Значение «нужно 20» сервер
  отклонил, а форма показала текст как есть: «пороги нельзя применить: 1 ошибок структуры», «1 validation error for
  Thresholds», «Input should be less than or equal to 3 [type=less_than_equal, …]» и ссылку на документацию pydantic.
  «20» вышло у сценария стенда: очищенное поле «нужно» сразу ставит 0, и ввод «2» после Backspace дописал цифру.
  Новый отказ M175 пишет по-русски и называет оба числа, но стоит в той же обёртке и называет поля версии
  (`supporting.dr_growth_abs_min`), а не подписи формы («DR от, пунктов»). Так и до поставки (`thresholds.parse`);
  отказы на языке формы — отдельной задачей.
- **Вне объёма, старше поставки: «нет данных» у роста с нуля.** У ключей с нуля (0 → 312) карточка пишет «нет
  данных», хотя точки куплены: процента от нуля нет, и пустой факт читается как отсутствие строк. Новая запись топ-3
  наследует то же. Как засчитывать подтверждающие метрики с нуля — открытый вопрос (Out of scope спеки);
  подпись — вместе с ответом.
- **Вне объёма, наблюдение: DR в PDF — процентом.** Правило считает DR пунктами (+8 при пороге 5), а таблица
  «точка А → точка Б» и строка брифа «Процент роста показателей» показывают изменение DR процентом (+21 %), как у
  всех строк. Значения 40 и 48 стоят рядом, прирост виден; показывать ли DR в кейсе пунктами — вопрос к калибровке.
- **Проверка поставки** дважды нашла уроки по затронутым путям, не названные в плане: 9, затем 34, когда в дифф
  вошли сбор, конфиг, скрипты и документы. Разобраны в `plan.md`: применённые — с тем, как, остальные — с причиной.

## Ревью рисковых мест

**Данные.** Схема базы не меняется, миграций нет. Оба поля порогов необязательные: прежние версии (на проде
`0.0.0-default`) разбираются как были, их вердикты не меняются. Новая версия меняет группы только пересчётом.

**Деньги.** Шаг 2 дорожает на DR — 50 units за кандидата (история целиком; две точки стоили бы 100), ступень кейса
дешевеет на те же 50 за кейс. Профиль ТЗ — N units, N на домен (было N и N). Прежним кандидатам DR
докупает повторный шаг 2 (выше). Правило само Ahrefs не вызывает.

**Безопасность.** Новых путей API и прав нет: поля едут в теле версии порогов, которое проверяет модель
(`extra="forbid"`, `gt=0`, проверка достижимости).

**Интеграция.** Класс подняла `httpx` в `tests/test_two_of_three.py` — заглушка `no_network`: тест плана шага 2 и
ступени кейса падает на любой попытке сети (`httpx.AsyncClient.request` и `send`). Транспорт к Ahrefs не
меняется: `collect/endpoints.py` меняет ступень DR, а не запрос — endpoint, поля и цена строки те же (замер
12.09.2026). Повторной покупки нет — её видит кэш плана (стенд: шаг 2 прежнему кандидату — запрос 1, из кэша 4).

**Производительность.** Новых запросов к базе нет: условие — арифметика над посчитанной дельтой. На шаге 2 —
одна задача DR на кандидата.

**Новый модуль.** `classify/decision.py` — типы вердикта, перенесённые из `rules.py` без изменений: `rules.py` вышел
за предел длины. Прежние импорты из `rules` работают (mypy `implicit_reexport`). `test_two_of_three` — правила без
базы, план и карточка — на базе тестов.

## Чего проверка НЕ доказывает

- **Рабочие пороги и калибровка.** Числа примеров условные — DR 5 пунктов поверх сида умолчаний; рабочую версию
  заводят люди после оценок проектов. На проде у `0.0.0-default` порогов DR и топ-3 нет — до новой
  версии считается как прежде, но DR кандидатам шаг 2 покупает сразу после выкатки.
- **Живая форма истории DR для кандидатов.** Форма ответа замерена 12.09.2026 и от ступени не зависит; проверит
  первый живой прогон после выкатки (`observe_signal`).
- **Нужен ли топ-3 и как засчитывать с нуля** — вопрос открыт: код принимает оба ответа по топ-3, а с нуля
  считает как прежде (M163).
- **Порядок «пример до теста»** (§3.1d): спека — `9bcaa4a` и `81b0418`, тесты красными — `0fdb0ab`, расширение M175
  — спекой `306b73e` перед коммитом теста и кода `b67dd88`.

## Пропуски сьюта (L73)

14 пропусков, у каждого причина в выводе `-rs` — те же, что у поставок разбора 10.11:

- `tests/test_migrations.py` — 4: разрушают базу, включаются `MIGRATION_CYCLE_TEST=<имя базы>`; миграций и моделей
  поставка не трогает.
- `tests/test_offsite_backup.py` — 8: нет `gpg` на этой машине; в CI он есть, и там пропуск красный.
- `tests/test_backup_restores.py` — 1: «дев-стек не поднят — восстанавливать неоткуда»; резервную копию поставка не
  трогает.
- `tests/test_classify_golden.py` — 1: порогов заказчика нет в рабочем дереве (вариант D); правило «две из трёх»
  проверено своими тестами.

## Verdict
- [x] READY FOR HANDOFF — оракулы зелёные; примеры спеки подписаны human:anthony 03.12.2026 15:19, текст на коммите
  `306b73e` (`human_ok_spec`); утверждения ведут к ним (ниже)
- [ ] NEED CONVERGE (new tasks)
- [ ] BLOCKED

asserts_reviewed_by: n/a reason=все утверждения ведут к примерам M170–M179, а примеры подписаны владельцем 03.12.2026 15:19 (`human_ok_spec`)

## Assertion digest (ревью ожиданий, не кода)

База: `thresholds-window` · сгенерировано `assert_digest.sh`

Новых/изменённых утверждений: **69**, из них без ссылки на пример спеки:
**0**. Вопрос к каждому непривязанному один: **откуда взято ожидаемое
значение — из спеки или придумано под реализацию?**

```
M177	assert stale_subjects(verdict, traffic | cost) == (Metric.ORG_COST.value,)
M177	assert stale_subjects(verdict, series) == (Metric.ORG_COST.value,)
M177	assert plan.estimated_units() == 1_500
M177	assert len(STAGE3_SPECS) == 2, "кривая позиций и стоимость трафика"
M177	assert per_case == 150, "50 за дыру в кривой, 100 за стоимость трафика"
M177	assert DOMAIN_RATING_HISTORY in stage2_specs(), "DR платится кандидатам: он в правилах"
M177	assert DOMAIN_RATING_HISTORY.stage == 2
M177	assert schemes["domain-rating-history"] is CollectScheme.FULL_HISTORY
M177	assert breakdown.projects(CollectScheme.FULL_HISTORY) == 1
M177	assert len(plan.tasks) == 5, "по две точки на ключи и ссылки, одна история DR"
M177	assert "domain-rating-history full_history: 1 проект(ов)" in lines
M177	assert plan.estimated_units() == 7_500
M177	assert breakdown.units_if_history == ...
M177	assert breakdown.units_if_auto == 7_500
M170	assert decision.group is Group.GOOD
M170	assert (dr.fact, dr.threshold, dr.passed, dr.decisive) == (6.0, 5.0, True, False)
M170	assert dr.note == DR_NOTE
M170	assert reasons["good.refdomains_pct"].passed
M170	assert not reasons["good.kw_top10_pct"].passed
M170	assert (required.fact, required.threshold, required.passed) == (2.0, 2.0, True)
M171	assert decision.group is Group.MEDIUM
M171	assert (reasons["good.dr_abs"].fact, reasons["good.dr_abs"].passed) == (2.0, False)
M171	assert (required.fact, required.threshold, required.passed) == (1.0, 2.0, False)
M172	assert decision.group is Group.GOOD
M172	assert (reasons["good.dr_abs"].fact, reasons["good.dr_abs"].passed) == (12.0, True)
M172	assert (reasons["good.refdomains_pct"].fact, reasons["good.refdomains_pct"].passed) == (
M172	assert reasons["good.kw_top10_pct"].passed
M172	assert reasons["good.supporting_required"].fact == 2.0
M173	assert decision.group is Group.MEDIUM
M173	assert (dr.fact, dr.threshold, dr.passed) == (None, 5.0, False)
M173	assert not_bought.fact_missing == "not_bought"
M173	assert no_data.fact_missing == "no_data"
M174	assert decision.group is Group.GOOD
M174	assert "good.dr_abs" not in reasons
M174	assert (required.fact, required.threshold, required.passed) == (1.0, 1.0, True)
M179	assert with_top3.group is Group.GOOD
M179	assert (top3.fact, top3.threshold, top3.passed, top3.decisive) == (75.0, 50.0, True, False)
M179	assert top3.note == TOP3_NOTE
M179	assert not reasons["good.kw_top10_pct"].passed
M179	assert not reasons["good.dr_abs"].passed
M179	assert (required.fact, required.threshold, required.passed) == (2.0, 2.0, True)
M179	assert "good.kw_top3_pct" not in without
M179	assert (
M179	assert both.group is Group.MEDIUM
M179	assert _reasons(both)["good.supporting_required"].fact == 1.0
M175	assert _rules(dr=5.0, required=3).good.supporting_required == 3
M175	assert "задано 2" in str(unreachable.value)
M177	assert choice.scheme is CollectScheme.FULL_HISTORY, "история дешевле двух точек"
M177	assert (choice.units_full_history, choice.units_two_points) == (50, 100)
M177	assert (in_second, in_case) == (50, 0)
M177	assert (project.id, DOMAIN_RATING_HISTORY.name) not in case.choices
M178	assert total == ...
M178	assert round(total / _TZ_PROFILE["projects"]) == 300
M178	assert total + reserve <= limit, (
M178	assert _total(**_TZ_PROFILE) != ...
M176	expect(хорошийДР).toHaveValue('5');
M176	expect(среднийДР).toHaveValue('');
M176	expect(хорошийТоп3).toHaveValue('50');
M176	expect(среднийТоп3).toHaveValue('');
M176	expect(screen.getAllByLabelText('Подтверждающих метрик нужно (0–3)')).toHaveLength(2);
M176	await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
M176	expect(good.supporting).toMatchObject({
M176	expect(medium.supporting).toMatchObject({ dr_growth_abs_min: 3, kw_top3_growth_pct_min: 40 });
M176	expect(good.supporting_required).toBe(2);
M176	expect(
M176	expect(
M176	expect(
M176	expect(screen.queryByText(/DR от/)).not.toBeInTheDocument();
M176	expect(screen.queryByText(/в топ-3/)).not.toBeInTheDocument();
```

✅ **Каждое утверждение ведёт к примеру спеки** (M170 M171 M172 M173 M174 M175 M176 M177 M178 M179), а примеры человек
подписал до кода (`human_ok_spec`). Подпись под дайджестом здесь
**не требуется**: она уже стоит, заранее и на числах. Пиши в verify-report
`asserts_reviewed_by: n/a (все утверждения ведут к одобренным примерам)`.

asserts_without_example: 0

_Шаблон дайджеста говорит «подписал до кода», а примеры этой поставки подписаны после кода — 03.12.2026 15:19, до слияния._

## Harness metrics (this shipment)

<!-- generated by scripts/delivery_metrics.py --base thresholds-window -->

| Metric | Value |
|---|---|
| files_touched / loc_diff | 25 code (+17 process docs) / +818/-252 (net +566) |
| commits | 7 |
| time_to_accepted_spec | 2.0h — спека `9bcaa4a` 03.12.2026 13:20, подпись 03.12.2026 15:19 (после кода, до слияния); вручную: скрипт ищет подпись в истории `STATUS.md` |
| rework_after_done | 0 (handoff not declared yet) |
| harness_hardened | yes — tests/test_two_of_three.py (новый оракул) |
| implement_retries | 3 — хуки коммита тестов (формат, сложность и длина функций в тестах экрана); полный сьют — шесть прежних тестов держали DR на ступени кейса и состав шага 2; предел длины на коммите кода (`rules.py` 532 из 500 — типы вердикта в `decision.py`, `builder.py` 502 из 500) |
| verify_fails_before_green | 0 — сьют, покрытие и стенд зелёные с первого прогона; дайджест нашёл ложную привязку утверждений, проверка поставки — форму поля и класс риска, исправлено до коммита проверки; CI ещё не запускался (PR 07.12) |
| est_token_or_cost | n/a |

MANUAL-поля заполняет агент/человек на handoff. Если `verify_fails_before_green >= 2` при `harness_hardened: no` — по §9.2 добавь oracle/breaker/hook в этой же поставке.
