# Units и вердикты: как экономим при сборе и как оцениваем проекты

## Коротко

Ahrefs продаёт данные порциями: каждый запрос к нему стоит денег. Сервис
устроен так, чтобы платить только за то, что действительно понадобится.

**Как экономим.** Сбор идёт тремя заходами, и дорогое покупается последним.
Первым заходом по всем проектам берётся только динамика трафика — этого
достаточно, чтобы понять, есть ли вообще о чём говорить. Вторым заходом
позиции и ссылки покупаются **лишь тем**, кто претендует на кейс: платить за
них по всему списку — значит купить данные для проектов, которые в кейсы не
попадут. Третьим заходом докупается то, что нужно только для красивого листа —
и только тем, у кого лист будет. Всё уже купленное запоминается и повторно не
покупается; два проекта одного сайта платят один раз; перед запуском человек
видит смету и остаток, а прогон сверяет её с фактическим счётом.

**Как оцениваем проект.** Сервис сравнивает две точки: как было в начале работ
и как стало в конце. Каждая точка — среднее за несколько месяцев, а не один
случайный месяц: так результат не зависит от удачной или провальной недели.
Дальше проект попадает в одну из четырёх групп — **хороший**, **средний**,
**плохой** или **данных не хватает**. Первые две идут в кейсы клиенту.

Решает не мнение, а правила с числами: насколько вырос трафик, подтверждают ли
рост ссылки и позиции, достаточно ли длинный период работ. Правила хранятся
версиями и утверждаются людьми — их можно поменять и пересчитать весь список,
не трогая код. Каждый вердикт объясняет себя построчно: какое условие с каким
порогом сравнили, что прошло, что нет и что оказалось решающим.

Отдельная группа «данных не хватает» — не разновидность плохого результата:
она означает, что судить не по чему (у Ahrefs нет истории за нужные месяцы), и
ведёт к другому действию — докупить данные, а не закрывать проект.

---

Цена и схема — `src/ahrefs_cases/collect/`, вердикт — `src/ahrefs_cases/classify/`.
Числа из `endpoints.py` (замер живым ключом 12.09.2026) и из таблицы
`docs/UNITS_OPTIMIZATION.md`, которую пишет `scripts/units_profile.py --write`.

## 1. Откуда берётся цена запроса

Модель стоимости — одна, в `src/ahrefs_cases/collect/endpoints.py`:

```
цена запроса = max(MIN_REQUEST_UNITS, цена_строки × строки)   # минимум 50
цена_строки  = ROW_UNITS + Σ FIELD_PRICES[поле]               # 1 + поля, `date` бесплатен
```

`FIELD_PRICES`: `org_traffic` / `org_cost` / `total_search_volume` — 10;
`refdomains` — 5; `domain_rating`, `pages`, `top3`, `top4_10`, `top11_20`,
`top21_50`, `top51_plus` — 1. Незнакомое поле — `FIELD_UNITS = 10` (завышение
намеренное). Строк в ответе на одну больше, чем месяцев: обе границы
включительно (`scheme.Window.rows`).

| Endpoint | Ступень | `select` (кроме `date`) | Строка | Строк под минимум |
|---|---|---|---|---|
| `metrics-history` | 1 | `org_traffic` | 11 | 4 |
| `keywords-history` | 2 | 5 корзин топов | 6 | 8 |
| `refdomains-history` | 2 | `refdomains` | 6 | 8 |
| `pages-history` | 2, флаг выкл. | `pages` | 2 | 25 |
| `total-search-volume-history` | 2, флаг выкл. | `total_search_volume` | 11 | 4 |
| `domain-rating-history` | 3 | `domain_rating` | 2 | 25 |
| `keywords-graph` | 3 | `top3`, `top4_10` | 3 | 16 |
| `metrics-value` | 3 | `org_cost` | 11 | 4 |

`rows_under_minimum()` — «неиспользованная ёмкость» минимума: окно точки
покупается не меньше этого числа месяцев, дешевле не станет. `flat_cost` в спеке
есть, но не используется ни одним endpoint'ом. Факт расхода — заголовок
`x-api-units-cost-total` (`collect/ahrefs_transport.py`): `-total-actual`
приходил нулём, поэтому `units_actual = actual or estimated`; расхождение со
сметой выше `AHREFS_ESTIMATE_TOLERANCE_PCT` (20 %) уходит в лог
(`budget.estimate_drift_pct`). В fixture-режиме units условные, но по той же
формуле.

## 2. Три шага сбора

| Шаг | Кому | Что покупает | Кто даёт список |
|---|---|---|---|
| 1 `build_stage1_plan` | всем проектам списка | `metrics-history` | вся база / `--only` |
| 2 `build_stage2_plan` | только кандидатам | подтверждающие метрики | `classify/candidates.stage2_candidates` |
| кейс `build_case_plan` | только `good`/`medium` | DR, кривая позиций, `org_cost` | вердикты активной версии (`cli/collect_commands._case_data`) |

Шаг 2 платится только кандидатам (`classify/candidates.py`): кандидат — тот, кого
действующие пороги **уже не считают `poor`** по данным шага 1
(`_WORTH_PAYING = (GOOD, MEDIUM)`). Отбор идёт тем же `evaluate`, что и вердикт:
прежний дешёвый префильтр мерил рост крайними точками ряда и на сезонных сайтах
расходился с вердиктом вдвое (14.09.2026: 0.93× против 1.86×). Список приходит
снаружи — `collect` не имеет права знать про `classify` (контракт `layers`).

Из шага 1 убран `org_cost`: второе дорогое поле удваивает строку (21 против 11)
на всех 100 доменах, а читателя там нет — он докупается ступенью кейса десяти
проектам. `pages` и `total_search_volume` выключены флагами
`AHREFS_COLLECT_PAGES_HISTORY` / `AHREFS_COLLECT_SEARCH_VOLUME` — потребителя нет
ни в правилах, ни в блоках кейса.

## 3. Чем экономим

**Схема на каждый endpoint** (`collect/scheme.choose_scheme`) — «вся история»
против «две точки на границах», по порядку: `mode="history"` (флаг
`AHREFS_COLLECT_SCHEME`) → история; `units_full <= units_points` → история (при
равной цене она даёт ещё и график); иначе точки. Обе цены и `reason`
возвращаются всегда; отдельного правила «окна перекрылись» нет — доказано
недостижимым. Точка безразличия при строке 11 — 8 месяцев (9 строк: 99 против
100). `needs_series=True` (`keywords-graph`) бьёт цену: кривая покупается серией,
хотя точки дешевле (57 против 100).

**Кэш** (`collect/cache.py`) — отдельного хранилища нет, вопрос задаётся к
`MetricPoint`:

| Приём | Функция | Правило |
|---|---|---|
| догруз истории | `next_date_from` | закрытый месяц не перезапрашивается никогда; текущий — по TTL `AHREFS_CURRENT_MONTH_TTL_HOURS` (24 ч) |
| окно точки | `window_is_covered` | решение **бинарное**: 1 и 4 месяца стоят одинаково 50, сужать нечего |
| дыра в серии | `missing_span` | один непрерывный отрезок от первой дыры до последней — дробление упёрлось бы в минимум 50 |
| кампании-близнецы | `share_twin_points` | месяцы копируются из проекта с тем же `домен`+`режим` внутри `history_span`, бесплатно; зовётся до и после сбора |
| пустая история | `empty_since` / `empty_is_remembered` | `AHREFS_EMPTY_CONFIRMATIONS` (2) пустых подряд → молчим `AHREFS_EMPTY_RETRY_DAYS` (30) дней |
| дубли внутри плана | `plan._drop_twin_months` | месяц, уже заказанный соседней кампанией, вырезается, остаток режется на отрезки |

**Single-flight** (`collect/single_flight.py`): одновременные одинаковые запросы
склеиваются, ключ — полный набор параметров вместе с `date_from`/`date_to`;
обёртка ставится в `collect/factory.build_provider`, блокировка
внутрипроцессная.

**Резервы и квота** (`collect/budget.py`, `collect/quota.py`): `reserve` пишет
смету строкой `RESERVE`, `reserved_units` суммирует резервы только активных
прогонов (`queued`/`running`) — снятие идёт сменой статуса; `record_cached`
пишет `CACHED` ценой 0, чтобы экономия была предъявляема (`run_saved`);
`uncounted_spend` вычитает свой журнал живых прогонов за
`AHREFS_UNITS_COUNTER_LAG_HOURS` (24 ч), потому что счётчик Ahrefs отстаёт.
`preflight` fail-closed: остаток из бесплатного
`/v3/subscription-info/limits-and-usage`, потолок = **минимум** остатков ключа и
воркспейса, отказ при `left − reserved − uncounted − needed <
AHREFS_UNITS_MIN_LEFT` (1000). Исходы `ok` / `not_enough` / `unknown` не
сливаются; умолчаний у вычетов нет.

## 4. Как считается смета прогона

`runner._execute_run` зовёт `share_twin_points` **до** плана — порядок и есть
экономия. Задача = запрос: `CollectTask.expected_rows()` → `estimated_units()`;
`CollectPlan.estimated_units()` — сумма только по задачам, которые уйдут в
Ahrefs, закэшированное входит нулём. `scheme.breakdown` сворачивает решения по
парам «endpoint + способ», считая **проекты**, а не задачи, берёт units из
реальных задач плана и добавляет `units_if_auto` / `units_if_history` — гипотезу
«если бы собирали заново». Дальше `preflight` (при отказе прогон не стартует,
смета остаётся в отчёте), `run.units_estimated` + `reserve`, факт — `run_spend`
по журналу, `per_100_urls` — «стоимость запуска на 100 URL», метрика приёмки.

Профиль ТЗ (`scripts/units_profile.py`):

| Ступень | Endpoint | Схема | На проект | Проектов | Units |
|---|---|---|---|---|---|
| шаг 1 | `metrics-history` | `full_history` | 209 | 100 | 20 900 |
| шаг 2 | `keywords-history` | `two_points` | 100 | 30 | 3 000 |
| шаг 2 | `refdomains-history` | `two_points` | 100 | 30 | 3 000 |
| кейс | `domain-rating-history` | `full_history` | 50 | 10 | 500 |
| кейс | `keywords-graph` | серия по назначению | 57 | 10 | 570 |
| кейс | `metrics-value` | `two_points` | 100 | 10 | 1 000 |
| **Итого** | | | | | **N** (N на домен) |

Маршрут «точки везде» (`--stage1 auto`) — N, но даёт дыру во всю середину
периода (Z6) и делает диагностику «плохих» платной.

## 5. Как выносится вердикт

**Точки А и Б** (`classify/points.py`) — среднее по окну у границ периода, а не
крайние значения ряда: А считается вперёд от `period_start`, Б назад от
`period_end`, размеры из порогов. Отсутствующий месяц **не** ноль — он не
участвует в среднем, число использованных видно в `Point.months_used`; здесь же
собирается производная `kw_top10 = top3 + top4_10`. **Дельты**
(`classify/deltas.py`) — абсолютная и относительная сразу, `pct is None` при
росте от нуля, только по метрикам, которые есть в **обеих** точках.

**Порядок решения** (`classify/rules.py::decide`): блокеры → `insufficient_data`;
иначе все решающие условия `good` → `good`; иначе `medium` → `medium`; иначе
`poor`.

| Блокер | Условие |
|---|---|
| `months_after_start` | месяцев после старта < `eligibility.min_months_after_start` |
| `series_gap_months` | `max_gap_months` > `eligibility.max_series_gap_months`; дыра считается только по `org_traffic` (`classify/series.max_gap_months`) |
| `org_traffic` | нет дельты трафика — сравнивать не с чем |
| `traffic_point_b` | трафик в Б < `eligibility.min_traffic_point_b` (при > 0) |
| `unbought_months` | версия порогов просит месяцы, которых никто не покупал (`classify/coverage.gap`) |

`coverage.gap` различает два отсутствия: месяц **внутри** периода — дыра в данных
Ahrefs (о ней судит правило достоверности серии), месяц **вне** периода —
непокупленный, и вердикт по нему выдавать нельзя; достижимый случай ровно один —
`pre_start_baseline_months`.

Условия группы (`_check_group`): `{group}.org_traffic_pct` ≥
`org_traffic.growth_pct_min` — решающее; `{group}.org_traffic_abs` ≥
`growth_abs_min`, если задан, — решающее; `{group}.months_after_start` ≥
`min_months_after_start` группы — решающее. Подтверждающие
(`{group}.refdomains_pct`, `{group}.kw_top10_pct`) — **не решающие**, они только в
объяснении; решает их число — `{group}.supporting_required` сравнивает, сколько
сработало, с `supporting_required` (у `good` 1, у `medium` 0). Справочные записи,
группу не меняющие: `history_truncated` (история начинается позже старта больше
чем на месяц) и `point_a_months_used` / `point_b_months_used`.

`score` (`_score`) — взвешенная сумма для «топ-N» внутри группы, в правилах не
участвует; порядок внутри группы — `sort_key` = абсолютный прирост трафика.
Запись (`classify/verdicts.store`) идёт по ключу `(project_id, ruleset_id)`:
пересчёт по новой версии создаёт новый вердикт, не затирая старый; в вердикте
едет `source`, несовпадение ловит `source_mismatch`.

## 6. Какие пороги настраиваются и где живут

Рабочие пороги — **в базе**, версиями (`Ruleset`), правятся без деплоя.
`config/thresholds.default.yml` — только структура и нейтральные умолчания
(`version: "0.0.0-default"`); клиентские приходят отдельным файлом по
`THRESHOLDS_SEED_PATH` (`config/thresholds.example.yml`, Приложение А). Модель —
`classify/thresholds.py`, `extra="forbid"`: опечатка в ключе падает, а не даёт
молча умолчание. Сид идемпотентен **по `version`** (`classify/rulesets.py`),
активная версия одна, её отсутствие — ошибка, а не повод взять умолчания.

| Блок | Поля | Умолчание |
|---|---|---|
| `windows` | `point_a_months`, `point_b_months`, `baseline`, `pre_start_baseline_months` | 2, 2, `period`, 0 |
| `eligibility` | `min_months_after_start`, `max_series_gap_months`, `min_traffic_point_b` | 3, 2, 0 |
| `groups.good` | `org_traffic.growth_pct_min` / `growth_abs_min`, `supporting_required`, `supporting.*`, `min_months_after_start` | 100 / 2000, 1, 50 / 50, 6 |
| `groups.medium` | то же | 20, 0, 10 / 20, 3 |
| `duration` / `guards` / `score.weights` | `normalize_after_months`, `end_vs_peak_min_pct`, 4 веса | 0, 0, 0.4 / 0.3 / 0.2 / 0.1 |

Окна порогов влияют и на сбор: `classify/windows.point_windows` отдаёт
`PointWindows(point_months=max(A, B), baseline_months=pre_start_baseline_months)`,
и передают их все входы прогона (CLI, API, воркер) — `collect` читать пороги не
имеет права.

- `duration.normalize_after_months` ≠ 0 **отказывает** при разборе: формулы
  нормализации от заказчика нет, а молчащее поле выглядело бы рабочим;
- `org_traffic.growth_pct_max`, `or_high_pct_low_abs` и
  `guards.end_vs_peak_min_pct` разбираются моделью и редактируются на экране
  порогов (`web/src/pages/thresholds/`), но в `classify/rules.py` не читаются —
  на вердикт сегодня не влияют;
- `AHREFS_STAGE2_MIN_GROWTH` и `AHREFS_STAGE2_ONLY_FOR_CASES` объявлены в
  `src/ahrefs_cases/config/ahrefs.py`, но нигде не читаются: отбор кандидатов
  шага 2 делает классификация.
