# Tasks: «хороший» — две подтверждающие метрики из трёх, DR — третья

Спека — `spec.md` (M170–M179), план и уроки — `plan.md`.

- [x] T1. Тесты M170–M175, M177, M179 (`tests/test_two_of_three.py`), M178 (`tests/test_units_profile.py`) и M176
      (экран) — красные на коде базы.
- [x] T2. Модель порогов: `dr_growth_abs_min`, `kw_top3_growth_pct_min`, `supporting_required` до 3, отказ
      недостижимой версии (M175).
- [x] T3. Правила: записи `dr_abs` и `kw_top3_pct`, число сработавших метрик из трёх, `SUPPORTING_METRICS`
      (M170–M174, M179). Типы вердикта — в `classify/decision.py`: `rules.py` вышел за предел длины (532 из 500).
- [x] T4. DR на шаге 2: ступень спеки, докстринги ступени кейса, сверки, пересчёта и флагов шага 2; C9, E10, E7, E3,
      E5, E8 и Z4 переписаны (M177).
- [x] T5. Профиль units: таблица `docs/UNITS_OPTIMIZATION.md` из расчёта, числа вокруг и `docs/UNITS_AND_SCORING.md` (M178).
- [x] T6. Экран «Пороги»: строка условий, поля DR и топ-3, подпись «(0–3)» (M176).
- [x] T7. Находка Z71 в `docs/FINDINGS.md`; концепты `groups-and-thresholds`, `collection-scheme`, `data-coverage`,
      `units-cost-model`, `case-content`, `first-live-run`.
- [x] T8. Проверка: сьют, vitest, статика; стенд — версия с порогом DR через экран, шаг 2 с DR, карточка и PDF
      (`verify-report.md`). Дайджест нашёл ложную привязку утверждений M177 к номерам уроков — докстринги (L240).
