"""Каждый исход прогона подписан на экране (M149).

Исходы живут в перечне `RunItemOutcome`, подписи — на фронте
(`web/src/pages/status.ts`, `RUN_ITEM_LABELS`). Пропуск — штатный исход, и по
каждому виду человек делает разное: исход без подписи экран показал бы ключом,
и «skipped_not_started» в журнале прогона ничего не говорит тому, кто его читает.
Новое значение перечня появляется миграцией, подпись — правкой фронта, и связать
их больше нечем, кроме этой проверки.
"""

from __future__ import annotations

import re
from pathlib import Path

from ahrefs_cases.storage._enums import RunItemOutcome

_STATUS = Path(__file__).resolve().parents[1] / "web/src/pages/status.ts"


def _labels() -> dict[str, str]:
    text = _STATUS.read_text(encoding="utf-8")
    block = re.search(r"export const RUN_ITEM_LABELS[^{]*\{(.*?)\n\};", text, re.DOTALL)
    assert block is not None, "в status.ts нет RUN_ITEM_LABELS"
    return dict(re.findall(r"^\s*([a-z_]+):\s*'([^']*)'", block.group(1), re.MULTILINE))


def test_every_run_outcome_has_a_label() -> None:
    """M149: подписан каждый исход перечня — и новый, и те, что будут (L120)."""
    labels = _labels()

    missing = [outcome.value for outcome in RunItemOutcome if outcome.value not in labels]

    assert not missing, f"исход без подписи на экране: {missing}"


def test_not_started_is_said_in_words() -> None:
    """M149: пропуск — своим словом, а не «нет данных», и верным для обоих случаев.

    Исход один на «работы впереди» и «первый месяц ещё идёт». Подпись «работы ещё не
    начались» стенд 02.12 показал рядом с причиной «полного месяца работ ещё нет:
    начало периода 01.12.2026» — работы уже шли. Который случай, говорит причина.
    """
    assert _labels()["skipped_not_started"] == "пропущен: мерить ещё рано"
