/**
 * Таблица «точка А → точка Б» и главный результат на карточке печатают строки
 * сервера — те же, что лист PDF. Примеры приёмки M200 и M201 поставки `dr-points`.
 *
 * Отдельный файл: тесты карточки упираются в предел длины файла. Здесь же тест
 * «рост от нулевой базы не превращается в проценты», перенесённый из
 * `card.test.tsx` с тем же утверждением.
 */
import { screen } from '@testing-library/react';
import { BrowserRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { forgetToken, rememberToken } from '../../api/client';
import { AuthProvider } from '../../auth/AuthProvider';
import { renderApp } from '../../test/render';
import { ProjectCardPage } from '../ProjectCardPage';

const PROJECT = {
  id: 7,
  domain: 'rating.example',
  niche: 'финансы',
  geo: 'DE',
  geo_label: 'Германия (DE)',
  service_type: 'seo',
  period_start: '2024-03-01',
  period_end: '2025-09-01',
  publishable: true,
  status: 'classified',
  group: 'good',
  score: 1600,
  source: 'fixture',
};

const TRAFFIC = {
  subject: 'org_traffic',
  label: 'органический трафик',
  before: 1000,
  after: 2600,
  absolute: 1600,
  pct: 160,
  shown_before: '1\u00a0000',
  shown_after: '2\u00a0600',
  shown_growth: '+160\u00a0%',
};

interface Row {
  subject: string;
  label: string;
  before: number;
  after: number;
  absolute: number;
  pct: number | null;
  shown_before: string;
  shown_after: string;
  shown_growth: string;
}

function verdict(rows: Row[]) {
  return {
    group: 'good',
    score: 1600,
    ruleset_version: '0.0.0-default',
    decided_at: '2026-12-08T10:00:00Z',
    points_note: '',
    reasons: [],
    source: 'fixture',
    point_a: { org_traffic: 1000 },
    point_b: { org_traffic: 2600 },
    comparison: [TRAFFIC, ...rows],
  };
}

function server(rows: Row[]) {
  const card = { project: PROJECT, verdict: verdict(rows), series: [], series_source: 'fixture' };
  const routes: Record<string, unknown> = {
    '/api/projects/7': { ...card, source_mismatch: null },
    '/api/projects/7/charts': [],
  };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      const path = url.split('?')[0] ?? url;
      const found = Object.entries(routes).find(([route]) => path.endsWith(route));
      if (!found) return new Response(JSON.stringify({ detail: 'нет' }), { status: 404 });
      return new Response(JSON.stringify(found[1]), { status: 200 });
    }),
  );
}

function renderCard() {
  const inner = globalThis.fetch;
  const me = { email: 'eng@test.local', full_name: 'Инженер', group: 'engineer', rights: ['read'] };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith('/api/auth/me')
        ? new Response(JSON.stringify(me), { status: 200 })
        : inner(input, init),
    ),
  );
  return renderApp(
    <AuthProvider>
      <BrowserRouter>
        <Routes>
          <Route path="/projects/:projectId" element={<ProjectCardPage />} />
        </Routes>
      </BrowserRouter>
    </AuthProvider>,
  );
}

/** Ячейки строки таблицы; неразрывные пробелы — обычными, как видит глаз. */
async function cells(label: string): Promise<(string | undefined)[]> {
  const row = await screen.findByText(label);
  return [...(row.closest('tr')?.querySelectorAll('td') ?? [])].map((cell) =>
    cell.textContent?.replace(/\u00A0/g, ' '),
  );
}

beforeEach(() => {
  rememberToken('токен');
  window.history.pushState({}, '', '/projects/7');
});

afterEach(() => {
  vi.unstubAllGlobals();
  forgetToken();
  window.history.pushState({}, '', '/');
});

describe('карточка: «точка А → точка Б» — строками сервера, DR пунктами', () => {
  it('M200: DR растёт пунктами; числа и проценты — как на листе PDF, а не пересчётом', async () => {
    server([
      {
        subject: 'dr',
        label: 'Domain Rating',
        before: 52.4,
        after: 58.6,
        absolute: 6.2,
        pct: 11.8,
        shown_before: '52',
        shown_after: '59',
        shown_growth: '+7\u00a0пунктов',
      },
      {
        subject: 'kw_top3',
        label: 'ключи в топ-3',
        before: 4.5,
        after: 12,
        absolute: 7.5,
        pct: 166.7,
        shown_before: '4,5',
        shown_after: '12',
        shown_growth: '+167\u00a0%',
      },
    ]);

    renderCard();

    expect(await cells('Domain Rating')).toEqual(['Domain Rating', '52', '59', '+7 пунктов']);
    // Пересчёт на экране дал бы «5» и «+166,7 %»: экран печатает то же, что лист.
    expect(await cells('ключи в топ-3')).toEqual(['ключи в топ-3', '4,5', '12', '+167 %']);
    const hero = document.querySelector('[data-hero="org_traffic"]');
    expect(hero?.textContent).toContain('+160\u00a0%');
    expect(hero?.textContent).toContain('1\u00a0000 → 2\u00a0600');
  });

  it('M200: DR с нуля — пунктами, а не «с нуля»', async () => {
    server([
      {
        subject: 'dr',
        label: 'Domain Rating',
        before: 0,
        after: 8.5,
        absolute: 8.5,
        pct: null,
        shown_before: '0',
        shown_after: '8,5',
        shown_growth: '+8,5\u00a0пункта',
      },
    ]);

    renderCard();

    expect(await cells('Domain Rating')).toEqual(['Domain Rating', '0', '8,5', '+8,5 пункта']);
  });
});

describe('карточка: рост без базы — словами сервера', () => {
  it('M201: без базы и без роста — «—», а не «с нуля»', async () => {
    server([
      {
        subject: 'kw_top3',
        label: 'ключи в топ-3',
        before: 0,
        after: 0,
        absolute: 0,
        pct: null,
        shown_before: '0',
        shown_after: '0',
        shown_growth: '—',
      },
    ]);

    renderCard();

    expect(await cells('ключи в топ-3')).toEqual(['ключи в топ-3', '0', '0', '—']);
  });

  it('рост от нулевой базы не превращается в проценты', async () => {
    server([
      {
        subject: 'kw_top10',
        label: 'ключи в топ-10',
        before: 0,
        after: 25,
        absolute: 25,
        pct: null,
        shown_before: '0',
        shown_after: '25',
        shown_growth: 'с нуля',
      },
    ]);

    renderCard();
    await screen.findByText('ключи в топ-10');

    // Рост с нуля формально бесконечен и по сути ничего не значит: сервер пишет
    // «с нуля» словами, и подменить его «100 %» значило бы соврать.
    expect(screen.getByText('с нуля')).toBeInTheDocument();
  });
});
