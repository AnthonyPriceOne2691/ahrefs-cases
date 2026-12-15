/**
 * Экран «Пороги»: действующая версия словами. Примеры приёмки E1, E2, E5–E7.
 *
 * Проверяется то, ради чего экран есть: понятны ли условия без JSON. Цифру
 * утверждает Head of Link Building, а не инженер, — и она обязана стоять в
 * предложении, а не в пути `groups.good.org_traffic.growth_pct_min`.
 */
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { forgetToken, rememberToken } from '../../api/client';
import {
  PAYLOAD,
  PAYLOAD_DR,
  PAYLOAD_SUPPORTING_FROM_ZERO,
  PAYLOAD_FROM_ZERO,
  me,
  ruleset,
  server,
  showThresholds,
} from '../../test/thresholds';

const ME = me(['read', 'edit_thresholds']);

beforeEach(() => rememberToken('токен'));

afterEach(() => {
  vi.unstubAllGlobals();
  forgetToken();
});

/** Подробности версии живут в раскрытии списка (15.09.2026): отдельная карточка
 *  «Действующая версия» дословно повторяла их и была снята. */
async function openVersion(version = '2026-09-I') {
  await userEvent.click(await screen.findByText(version));
}

describe('действующая версия', () => {
  it('E1: показывается та версия, по которой считаются вердикты', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': {
        status: 200,
        body: [ruleset('2026-09-II', false, PAYLOAD, 2), ruleset('2026-09-I', true)],
      },
    });

    showThresholds();
    await openVersion();

    // Свежая версия — не обязательно действующая: сохранение не активирует.
    expect(await screen.findByText(/Пороги версии 2026-09-I — действующей/)).toBeInTheDocument();
  });

  it('E2 и E8: условия групп словами, включая вилку «средних»', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-09-I', true)] },
    });

    showThresholds();
    await openVersion();

    expect(await screen.findByText('Рост трафика от 100 %')).toBeInTheDocument();
    expect(screen.getByText('И при этом прирост не меньше 2 000 визитов')).toBeInTheDocument();
    expect(screen.getByText(/Подтверждающих метрик нужно 1 из 2/)).toBeInTheDocument();
    expect(screen.getByText('Рост трафика от 20 % до 100 %')).toBeInTheDocument();
    expect(
      screen.getByText('Сюда же попадает сильный рост в процентах при малом приросте в визитах'),
    ).toBeInTheDocument();
  });

  it('M166: порог роста с нуля словами в условиях обеих групп', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-12-A', true, PAYLOAD_FROM_ZERO)] },
    });

    showThresholds();
    await openVersion('2026-12-A');

    expect(
      await screen.findByText('Рост с нуля (в точке А трафика не было) — прирост от 500 визитов'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('Рост с нуля (в точке А трафика не было) — прирост от 100 визитов'),
    ).toBeInTheDocument();
  });

  it('M166: у версии без порога роста с нуля экран говорит, что порога нет', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-09-I', true)] },
    });

    showThresholds();
    await openVersion();
    await screen.findByText('Рост трафика от 100 %');

    expect(
      screen.getAllByText(
        'Рост с нуля: порог не задан — проект без трафика в точке А в группу не проходит',
      ),
    ).toHaveLength(2);
  });

  it('ноль в ограничителе — «не задано», а не порог, равный нулю', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-09-I', true)] },
    });

    showThresholds();
    await openVersion();
    await screen.findByText('Рост трафика от 100 %');

    // «Конец периода не ниже пика на 0 %» читалось бы как работающее правило.
    expect(screen.getAllByText('не задано').length).toBe(2);
  });
});

describe('пороги DR и топ-3 (M176)', () => {
  it('M176: порог DR — третья подтверждающая метрика, порог топ-3 — внутри метрики ключей', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-12-B', true, PAYLOAD_DR)] },
    });

    showThresholds();
    await openVersion('2026-12-B');

    expect(
      await screen.findByText(
        'Подтверждающих метрик нужно 2 из 3: ссылающиеся домены от 50 %, ключи в топ-10 от 50 % или в топ-3 от 50 %, DR от +5 пунктов',
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'Подтверждающие метрики не требуются (ориентиры: ссылающиеся домены от 10 %, ключи в топ-10 от 20 %)',
      ),
    ).toBeInTheDocument();
  });

  it('M176: у версии без порогов DR и топ-3 — две подтверждающие метрики, как до поставки', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-09-I', true)] },
    });

    showThresholds();
    await openVersion();

    expect(
      await screen.findByText(
        'Подтверждающих метрик нужно 1 из 2: ссылающиеся домены от 50 %, ключи в топ-10 от 50 %',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/DR от/)).not.toBeInTheDocument();
    expect(screen.queryByText(/в топ-3/)).not.toBeInTheDocument();
  });
});

describe('пороги роста с нуля у подтверждающих (M185)', () => {
  it('M185: пороги с нуля — в скобках после своих метрик, у версии без них строка прежняя', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': {
        status: 200,
        body: [ruleset('2026-12-C', true, PAYLOAD_SUPPORTING_FROM_ZERO)],
      },
    });

    showThresholds();
    await openVersion('2026-12-C');

    expect(
      await screen.findByText(
        'Подтверждающих метрик нужно 2 из 3: ссылающиеся домены от 50 % (с нуля — от 10 доменов), ключи в топ-10 от 50 % или в топ-3 от 50 % (с нуля — от 20 ключей), DR от +5 пунктов',
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'Подтверждающие метрики не требуются (ориентиры: ссылающиеся домены от 10 %, ключи в топ-10 от 20 %)',
      ),
    ).toBeInTheDocument();
  });
});

describe('состояния экрана', () => {
  it('E5: версий нет — сказано, чем это грозит', async () => {
    server({ 'GET /api/auth/me': ME, 'GET /api/rulesets': { status: 200, body: [] } });

    showThresholds();

    expect(await screen.findByText(/классифицировать нечем/)).toBeInTheDocument();
  });

  it('E6: отказ сервера показан его словами', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': { status: 403, body: { detail: 'нужно право read' } },
    });

    showThresholds();

    expect(await screen.findByText('нужно право read')).toBeInTheDocument();
  });

  it('E7: нереализованная нормализация названа до того, как её попробуют', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': {
        status: 200,
        body: [
          ruleset('2026-09-I', true, { ...PAYLOAD, duration: { normalize_after_months: 12 } }),
        ],
      },
    });

    showThresholds();
    await openVersion();

    // Версия с ненулевой нормализацией не пройдёт разбор на сервере. Сказать
    // об этом на экране дешевле, чем показать отказ после сохранения.
    expect(await screen.findByText(/нормализация.*не реализована/i)).toBeInTheDocument();
  });
});

describe('точка Б после конца работ (M215)', () => {
  const shifted = (months: number) => ({
    ...PAYLOAD,
    windows: { ...PAYLOAD.windows, point_b_after_end_months: months },
  });

  it('M215: у версии со сдвигом на 3 — «через 3 мес. после конца работ»', async () => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-09-I', true, shifted(3))] },
    });

    showThresholds();
    await openVersion();

    expect(await screen.findByText('Точка Б стоит:')).toBeInTheDocument();
    expect(screen.getByText('через 3 мес. после конца работ')).toBeInTheDocument();
  });

  it.each([
    ['без поля', PAYLOAD],
    ['с 0', shifted(0)],
  ])('M215: у версии %s точка Б — «на конце работ»', async (_name, payload) => {
    server({
      'GET /api/auth/me': ME,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-09-I', true, payload)] },
    });

    showThresholds();
    await openVersion();

    expect(await screen.findByText('Точка Б стоит:')).toBeInTheDocument();
    expect(screen.getByText('на конце работ')).toBeInTheDocument();
  });
});
