# Tasks: точка Б — через N месяцев после конца работ (Z75)

Спека — `spec.md` (M203–M211), план и уроки — `plan.md`.

- [x] T1. Тесты M203–M211 (`tests/test_point_b_after_end.py`) — красные на коде базы.
- [x] T2. Версия порогов: поле `windows.point_b_after_end_months`; окна сбора — `PointWindows.after_end_months`
      (`classify/windows.point_windows`).
- [x] T3. `scheme.measure` и `measured_end` — сдвиг, последний полный месяц, следующая кампания;
      `history_span`, `choose_scheme`; `cache.next_campaign_start`; план и перенос между кампаниями (M208, M209, M211).
- [x] T4. Вердикт: точки, граница «не куплено» после конца работ (`coverage.gap`), справки замера (`rules`), сверка
      кейса (M203–M207, M210, M211).
- [x] T5. Смета: `scripts/units_profile.py --after-end-months` — профиль домена и прогон профиля списка;
      докупка у собранных проектов по шагам.
- [x] T6. Канон (`points-a-b.md`, `collection-scheme.md`, `data-coverage.md`), находка Z75 в `docs/FINDINGS.md`.
- [ ] T7. Проверка: сьют с базой (временная база `cases_pb_ci`), статика, покрытие, `delivery_check`; стенд — версия
      порогов со сдвигом на фикстурах: смета, сбор, вердикт и справки на карточке (`verify-report.md`).
