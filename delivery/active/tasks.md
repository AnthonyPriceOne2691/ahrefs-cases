# Tasks: «хороший» — две подтверждающие метрики из трёх, DR — третья

Спека — `spec.md` (M170–M178), план и уроки — `plan.md`.

- [ ] T1. Тесты M170–M175, M177, M179 (`tests/test_two_of_three.py`), M178 (`tests/test_units_profile.py`) и M176
      (экран) — красные на коде базы.
- [ ] T2. Модель порогов: `dr_growth_abs_min`, `kw_top3_growth_pct_min`, `supporting_required` до 3, отказ
      недостижимой версии (M175).
- [ ] T3. Правила: записи `dr_abs` и `kw_top3_pct`, число сработавших метрик из трёх, `SUPPORTING_METRICS`
      (M170–M174, M179).
- [ ] T4. DR на шаге 2: ступень спеки, докстринги ступени кейса, сверки и пересчёта; C9, E10, E7 переписаны (M177).
- [ ] T5. Профиль units и таблица `docs/UNITS_AND_SCORING.md` (M178).
- [ ] T6. Экран «Пороги»: строка условий, поля DR и топ-3, подпись «(0–3)» (M176).
- [ ] T7. Находка Z71 в `docs/FINDINGS.md`; концепты `groups-and-thresholds` и `collection-scheme`.
- [ ] T8. Проверка: сьют, vitest, статика; стенд — версия с порогом DR через экран, шаг 2 с DR, карточка и PDF.
