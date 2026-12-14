/**
 * Правка порогов. Примеры приёмки E1–E9.
 *
 * Главное, что здесь проверяется, — **разнесённость шагов**: сохранение не
 * применяет, применение спрашивает подтверждение, пересчёт отдельно. Слитые в
 * один шаг, они переложили бы всю базу по группам до того, как кто-то посмотрел
 * последствия.
 */
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { forgetToken, rememberToken } from '../../api/client';
import type { Call, Reply } from '../../test/thresholds';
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

const PREVIEW = {
  version: '2026-09-II',
  total: 10,
  changes: [{ domain: 'alpha.example', was: 'medium', becomes: 'good' }],
  first_time: [],
  unchanged: 9,
  missing_data: [],
};

const LIST: Reply = { status: 200, body: [ruleset('2026-09-I', true)] };

/** Открыть форму и назвать версию — общее начало для всех шагов после первого.
 *
 *  Поле ждётся, а не берётся сразу: окно правки открывается не в тот же такт.
 *  Синхронный поиск проходил только потому, что предыдущий тест файла оставлял
 *  окно открытым в памяти браузера, — в одиночку и с чистой памятью эти тесты
 *  падали (найдено 24.09.2026, когда память стала чиститься перед каждым тестом). */
async function openForm(name = '2026-09-II') {
  await userEvent.click(await screen.findByRole('button', { name: 'Править пороги' }));
  await userEvent.type(await screen.findByLabelText('Имя версии'), name);
}

beforeEach(() => rememberToken('токен'));

afterEach(() => {
  vi.unstubAllGlobals();
  forgetToken();
});

const ME_EDIT = me(['read', 'edit_thresholds']);
const SAVED: Reply = { status: 201, body: ruleset('2026-09-II', false) };
const APPLIED: Reply = { status: 200, body: ruleset('2026-09-II', true) };

describe('доступ к форме', () => {
  it('E1: без права `edit_thresholds` формы нет вовсе', async () => {
    server({ 'GET /api/auth/me': me(['read']), 'GET /api/rulesets': LIST });

    showThresholds();
    // Карточки «Действующая версия» на экране больше нет: ждём список версий,
    // он появляется у всех, у кого есть право на раздел.
    await screen.findByText('Версии');

    expect(screen.queryByRole('button', { name: 'Править пороги' })).not.toBeInTheDocument();
  });

  it('E2: поля заполнены значениями версии-основы', async () => {
    server({ 'GET /api/auth/me': ME_EDIT, 'GET /api/rulesets': LIST });

    showThresholds();
    await userEvent.click(await screen.findByRole('button', { name: 'Править пороги' }));

    // Поля живут в окне (15.09.2026), и оно появляется не в том же кадре:
    // `getAllBy…` спрашивал разметку раньше, чем окно успевало открыться.
    await screen.findByRole('dialog');

    // Правка начинается с утверждённых значений: пустая форма означала бы
    // пороги, взятые из воздуха.
    const проценты = screen.getAllByLabelText('Рост трафика от, %');
    expect(проценты[0]).toHaveValue('100');
    expect(проценты[1]).toHaveValue('20');
  });
});

describe('сохранение', () => {
  it('E3 и E4: версия создаётся неактивной, предпросмотр считается сам', async () => {
    const { calls } = server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': LIST,
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
    });

    showThresholds();
    await openForm();
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    expect(await screen.findByText(/не действует/)).toBeInTheDocument();
    // Предпросмотр — тот самый цикл ТЗ: правишь цифру, видишь последствия.
    expect(await screen.findByText(/alpha.example: средний → хороший/)).toBeInTheDocument();
    expect(calls.some((call) => call.url.endsWith('/preview') && call.method === 'POST')).toBe(
      true,
    );
  });

  it('правка уходит в payload, а пустое поле — как «не задано»', async () => {
    const { calls } = server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': LIST,
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
    });

    showThresholds();
    await openForm();
    const [ростХорошего] = screen.getAllByLabelText('Рост трафика от, %');
    const [приростХорошего] = screen.getAllByLabelText('Прирост не меньше, визитов');
    if (!ростХорошего || !приростХорошего) throw new Error('полей формы нет');
    await userEvent.clear(ростХорошего);
    await userEvent.type(ростХорошего, '60');
    await userEvent.clear(приростХорошего);
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    const saved = calls.find((call) => call.url === '/api/rulesets' && call.method === 'POST');
    const payload = saved?.body?.payload as {
      groups: { good: { org_traffic: Record<string, unknown> } };
      windows: Record<string, unknown>;
    };
    expect(payload.groups.good.org_traffic).toMatchObject({
      growth_pct_min: 60,
      // Пустое поле — «не задано», а не ноль: ноль означал бы «прирост от нуля
      // визитов», то есть условие, пропускающее всех (урок L95).
      growth_abs_min: null,
    });
    // Непоказанное в форме переносится как есть, а не теряется.
    expect(payload.windows).toMatchObject({ point_a_months: 2, baseline: 'period' });
  });
});

describe('рост с нуля', () => {
  it('M166: поле заполнено значением основы, очищенное уходит null, число — числом', async () => {
    const { calls } = server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-12-A', true, PAYLOAD_FROM_ZERO)] },
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
    });

    showThresholds();
    await openForm();
    const [хороший, средний] = screen.getAllByLabelText(
      'Рост с нуля: прирост от, визитов (пусто — порога нет)',
    );
    if (!хороший || !средний) throw new Error('полей роста с нуля нет');
    expect(хороший).toHaveValue('500');
    expect(средний).toHaveValue('100');
    await userEvent.clear(средний);
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    const saved = calls.find((call) => call.url === '/api/rulesets' && call.method === 'POST');
    const payload = saved?.body?.payload as {
      groups: Record<string, { org_traffic: Record<string, unknown> }>;
    };
    expect(payload.groups.good?.org_traffic.from_zero_abs_min).toBe(500);
    expect(payload.groups.medium?.org_traffic.from_zero_abs_min).toBeNull();
  });
});

interface SavedGroup {
  supporting: Record<string, unknown>;
  supporting_required: number;
}

/** Поля одной подписи: в форме сначала «хороший», потом «средний». */
function pairOf(label: string): [HTMLElement, HTMLElement] {
  const [good, medium] = screen.getAllByLabelText(label);
  if (!good || !medium) throw new Error(`полей «${label}» нет`);
  return [good, medium];
}

/** Группы версии, ушедшей на сервер при сохранении. */
function savedGroups(calls: Call[]): { good: SavedGroup; medium: SavedGroup } {
  const saved = calls.find((call) => call.url === '/api/rulesets' && call.method === 'POST');
  const payload = saved?.body?.payload as { groups: { good: SavedGroup; medium: SavedGroup } };
  return payload.groups;
}

describe('пороги DR и топ-3 (M176)', () => {
  it('M176: поля DR и топ-3 заполнены значениями основы, очищенное уходит null, число — числом', async () => {
    const { calls } = server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-12-B', true, PAYLOAD_DR)] },
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
    });

    showThresholds();
    await openForm();
    const [хорошийДР, среднийДР] = pairOf('DR от, пунктов (пусто — DR не считается)');
    const [хорошийТоп3, среднийТоп3] = pairOf('Ключи в топ-3 от, % (пусто — только топ-10)');
    expect(хорошийДР).toHaveValue('5');
    expect(среднийДР).toHaveValue('');
    expect(хорошийТоп3).toHaveValue('50');
    expect(среднийТоп3).toHaveValue('');
    expect(screen.getAllByLabelText('Подтверждающих метрик нужно (0–3)')).toHaveLength(2);
    await userEvent.clear(хорошийДР);
    await userEvent.type(среднийДР, '3');
    await userEvent.clear(хорошийТоп3);
    await userEvent.type(среднийТоп3, '40');
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    const { good, medium } = savedGroups(calls);
    expect(good.supporting).toMatchObject({
      dr_growth_abs_min: null,
      kw_top3_growth_pct_min: null,
    });
    expect(medium.supporting).toMatchObject({ dr_growth_abs_min: 3, kw_top3_growth_pct_min: 40 });
    expect(good.supporting_required).toBe(2);
  });
});

describe('пороги роста с нуля у подтверждающих (M185)', () => {
  it('M185: поля с нуля заполнены значениями основы, очищенное уходит null, число — числом', async () => {
    const { calls } = server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': {
        status: 200,
        body: [ruleset('2026-12-C', true, PAYLOAD_SUPPORTING_FROM_ZERO)],
      },
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
    });

    showThresholds();
    await openForm();
    const [хорошийДомены, среднийДомены] = pairOf(
      'Ссылающиеся домены с нуля: прирост от, доменов (пусто — не засчитываются)',
    );
    const [хорошийКлючи, среднийКлючи] = pairOf(
      'Ключи с нуля: прирост от, ключей (пусто — не засчитываются)',
    );
    expect(хорошийДомены).toHaveValue('10');
    expect(среднийДомены).toHaveValue('');
    expect(хорошийКлючи).toHaveValue('20');
    expect(среднийКлючи).toHaveValue('');
    await userEvent.clear(хорошийДомены);
    await userEvent.type(среднийКлючи, '7');
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    const { good, medium } = savedGroups(calls);
    expect(good.supporting).toMatchObject({
      refdomains_from_zero_abs_min: null,
      kw_from_zero_abs_min: 20,
    });
    expect(medium.supporting).toMatchObject({
      refdomains_from_zero_abs_min: null,
      kw_from_zero_abs_min: 7,
    });
  });
});

describe('пустые поля', () => {
  it('пустое обязательное поле не уезжает на сервер, а выключаемое уходит нулём', async () => {
    const { calls } = server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': LIST,
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
    });

    showThresholds();
    await openForm();
    const [рост] = screen.getAllByLabelText('Рост трафика от, %');
    const пик = screen.getByLabelText('Конец периода не ниже пика на, %');
    if (!рост) throw new Error('поля формы нет');
    await userEvent.clear(рост);

    // Найдено прогоном живого экрана: у этих полей в модели порогов нет
    // `None` — пустое значение вернулось бы `422` уже после сохранения.
    expect(screen.getByText(/Эти поля обязательны/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Сохранить версию/ })).toBeDisabled();

    await userEvent.type(рост, '60');
    await userEvent.clear(пик);
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    const saved = calls.find((call) => call.url === '/api/rulesets' && call.method === 'POST');
    const payload = saved?.body?.payload as { guards: Record<string, unknown> };
    // Ноль, а не `null`: здесь ноль и означает «условие выключено».
    expect(payload.guards.end_vs_peak_min_pct).toBe(0);
  });

  it('E5: занятое имя версии — отказ сервера его словами', async () => {
    server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': LIST,
      'POST /api/rulesets': {
        status: 409,
        body: { detail: 'версия 2026-09-II уже есть: правка порогов — это новая версия' },
      },
    });

    showThresholds();
    await openForm();
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    expect(await screen.findByText(/уже есть: правка порогов/)).toBeInTheDocument();
  });

  it('E6: кривая структура — `422` с именем поля', async () => {
    server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': LIST,
      'POST /api/rulesets': {
        status: 422,
        body: { detail: 'groups.good.org_traffic.growth_pct_min: значение должно быть числом' },
      },
    });

    showThresholds();
    await openForm();
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    // Структуру проверяет сервер (`thresholds.parse`), и его текст называет
    // поле: вторая проверка на фронте разошлась бы с первой.
    expect(await screen.findByText(/growth_pct_min/)).toBeInTheDocument();
  });
});

describe('применение и пересчёт', () => {
  async function saveAndGetApplyButton(calls: Call[]) {
    await openForm();
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));
    const apply = await screen.findByRole('button', { name: 'Применить версию' });
    expect(calls.some((call) => call.url.endsWith('/activate'))).toBe(false);
    return apply;
  }

  it('E7: первое нажатие ничего не применяет, а спрашивает', async () => {
    const { calls } = server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': LIST,
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
      'POST /api/rulesets/2026-09-II/activate': APPLIED,
    });

    showThresholds();
    const apply = await saveAndGetApplyButton(calls);
    await userEvent.click(apply);

    // Активация меняет группы для всех, кто откроет сервис после неё.
    expect(await screen.findByRole('button', { name: /Точно применить/ })).toBeInTheDocument();
    expect(calls.some((call) => call.url.endsWith('/activate'))).toBe(false);
  });

  it('E8 и E9: подтверждение применяет, пересчёт отчитывается строками', async () => {
    const { calls } = server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': LIST,
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
      'POST /api/rulesets/2026-09-II/activate': APPLIED,
      'POST /api/rulesets/2026-09-II/recalc': {
        status: 200,
        body: { version: '2026-09-II', lines: ['пересчитано проектов: 10', 'сменили группу: 1'] },
      },
    });

    showThresholds();
    const apply = await saveAndGetApplyButton(calls);
    await userEvent.click(apply);
    await userEvent.click(screen.getByRole('button', { name: /Точно применить/ }));

    await waitFor(() => expect(calls.some((call) => call.url.endsWith('/activate'))).toBe(true));

    // Плашка знает, что версию применили: «пока не действует» после активации
    // — то, что показал прогон живого стенда.
    expect(await screen.findByText(/следующая классификация пойдёт по ней/)).toBeInTheDocument();

    // Применение не переписывает вердикты: пересчёт — отдельный шаг.
    await userEvent.click(await screen.findByRole('button', { name: 'Пересчитать вердикты' }));

    expect(await screen.findByText(/пересчитано проектов: 10/)).toBeInTheDocument();
  });
});

describe('результат сохранения не под окном', () => {
  /** jsdom не знает, что под затемнением окна ничего не видно: прежние проверки
   *  находили и предпросмотр, и отказ где угодно в документе — и были зелёными,
   *  пока человек на стенде не видел ни того ни другого (Z70). Поэтому здесь
   *  спрашивается слой: окна нет — или текст внутри окна. */
  it('M168: сохранение прошло — окна нет, на экране плашка, предпросмотр и «Применить версию»', async () => {
    server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': LIST,
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
    });

    showThresholds();
    await openForm();
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(await screen.findByText(/сохранена и пока/)).toBeInTheDocument();
    expect(await screen.findByText(/alpha.example: средний → хороший/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Применить версию' })).toBeInTheDocument();
  });

  it.each([
    [
      409,
      'версия 2026-09-II уже есть: правка порогов — это новая версия',
      /уже есть: правка порогов/,
    ],
    [422, 'groups.good.org_traffic.growth_pct_min: значение должно быть числом', /growth_pct_min/],
  ])(
    'M169: отказ %i — окно открыто, введённое на месте, причина отказа в окне',
    async (status, detail, text) => {
      server({
        'GET /api/auth/me': ME_EDIT,
        'GET /api/rulesets': LIST,
        'POST /api/rulesets': { status, body: { detail } },
      });

      showThresholds();
      await openForm();
      await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

      const dialog = await screen.findByRole('dialog');
      expect(await within(dialog).findByText(text)).toBeInTheDocument();
      expect(within(dialog).getByLabelText('Имя версии')).toHaveValue('2026-09-II');
    },
  );
});

describe('окно правки не закрывается само', () => {
  /** Уборка обязательна: признак живёт в памяти браузера, и оставленный после
   *  теста, он открывал бы окно в соседних — «зелёный по причине окружения». */
  afterEach(() => {
    try {
      localStorage.clear();
    } catch {
      // приватное окно — чистить нечего
    }
    window.history.pushState({}, '', '/thresholds');
  });

  it('обновление страницы застаёт окно открытым', async () => {
    server({ 'GET /api/auth/me': ME_EDIT, 'GET /api/rulesets': LIST });
    // Так выглядит адрес после F5: признак в нём уже стоит.
    window.history.pushState(
      {},
      '',
      '/thresholds?%D0%BF%D1%80%D0%B0%D0%B2%D0%BA%D0%B0=%D0%B4%D0%B0',
    );

    showThresholds();

    expect(await screen.findByRole('dialog')).toBeInTheDocument();
  });

  it('уход на соседний экран и возврат — окно на месте', async () => {
    server({ 'GET /api/auth/me': ME_EDIT, 'GET /api/rulesets': LIST });
    const first = showThresholds();

    await userEvent.click(await screen.findByRole('button', { name: 'Править пороги' }));
    await screen.findByRole('dialog');

    // Уход в соседний раздел и возврат по меню: адрес чистый, дерево собрано
    // заново. Адрес этого не переживает — переживает память экрана.
    first.unmount();
    window.history.pushState({}, '', '/thresholds');
    showThresholds();

    expect(await screen.findByRole('dialog')).toBeInTheDocument();
  });

  it('закрытое окно не открывается само при возврате', async () => {
    server({ 'GET /api/auth/me': ME_EDIT, 'GET /api/rulesets': LIST });
    const first = showThresholds();

    await userEvent.click(await screen.findByRole('button', { name: 'Править пороги' }));
    await screen.findByRole('dialog');
    // Закрываем клавишей: у кнопки закрытия Mantine своё имя, и тест,
    // приколоченный к нему, ломался бы от смены версии библиотеки.
    await userEvent.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());

    first.unmount();
    window.history.pushState({}, '', '/thresholds');
    showThresholds();

    await screen.findByRole('button', { name: 'Править пороги' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});

describe('точка Б после конца работ (M215)', () => {
  it('M215: новая версия на базе версии со сдвигом на 3 — тоже 3, и поле не правится', async () => {
    const base = { ...PAYLOAD, windows: { ...PAYLOAD.windows, point_b_after_end_months: 3 } };
    const { calls } = server({
      'GET /api/auth/me': ME_EDIT,
      'GET /api/rulesets': { status: 200, body: [ruleset('2026-09-I', true, base)] },
      'POST /api/rulesets': SAVED,
      'POST /api/rulesets/2026-09-II/preview': { status: 200, body: PREVIEW },
    });

    showThresholds();
    await openForm();
    const form = await screen.findByRole('dialog');
    expect(within(form).queryByLabelText(/после конца работ/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /Сохранить версию/ }));

    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    const saved = calls.find((call) => call.url === '/api/rulesets' && call.method === 'POST');
    const payload = saved?.body?.payload as { windows: Record<string, unknown> };
    expect(payload.windows.point_b_after_end_months).toBe(3);
  });
});
