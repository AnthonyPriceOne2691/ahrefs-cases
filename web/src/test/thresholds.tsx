/**
 * Стенд тестов порогов: версия, маршруты сервера и рендер экрана.
 *
 * Три файла тестов (просмотр, предпросмотр, правка) держали одинаковые двести
 * строк подготовки. Копии расходятся молча: поправив `PAYLOAD` в одном месте,
 * получаешь зелёные тесты, проверяющие разные версии одного экрана.
 */
import { BrowserRouter } from 'react-router-dom';
import { vi } from 'vitest';

import { ThresholdsPage } from '../pages/ThresholdsPage';
import { AuthProvider } from '../auth/AuthProvider';

import { renderApp } from './render';

export interface Reply {
  status: number;
  body: unknown;
}

export interface Call {
  url: string;
  method: string;
  body: Record<string, unknown> | null;
}

/** Пороги «Приложения А»: те же числа, что в `config/thresholds.default.yml`. */
export const PAYLOAD = {
  windows: {
    point_a_months: 2,
    point_b_months: 2,
    baseline: 'period',
    pre_start_baseline_months: 0,
  },
  eligibility: { min_months_after_start: 3, max_series_gap_months: 2, min_traffic_point_b: 0 },
  groups: {
    good: {
      org_traffic: {
        growth_pct_min: 100,
        growth_abs_min: 2000,
        growth_pct_max: null,
        or_high_pct_low_abs: false,
      },
      supporting_required: 1,
      supporting: { refdomains_growth_pct_min: 50, kw_top10_growth_pct_min: 50 },
      min_months_after_start: 6,
    },
    medium: {
      org_traffic: {
        growth_pct_min: 20,
        growth_abs_min: null,
        growth_pct_max: 100,
        or_high_pct_low_abs: true,
      },
      supporting_required: 0,
      supporting: { refdomains_growth_pct_min: 10, kw_top10_growth_pct_min: 20 },
      min_months_after_start: 3,
    },
  },
  duration: { normalize_after_months: 0 },
  guards: { end_vs_peak_min_pct: 0 },
};

/** Та же версия с порогом роста с нуля (Z69): числа условные, как в примерах спеки. */
export const PAYLOAD_FROM_ZERO = {
  ...PAYLOAD,
  groups: {
    good: {
      ...PAYLOAD.groups.good,
      org_traffic: { ...PAYLOAD.groups.good.org_traffic, from_zero_abs_min: 500 },
    },
    medium: {
      ...PAYLOAD.groups.medium,
      org_traffic: { ...PAYLOAD.groups.medium.org_traffic, from_zero_abs_min: 100 },
    },
  },
};

/** Та же версия с порогами DR и топ-3 у «хорошего» и двумя метриками из трёх: числа условные, как в примерах спеки. */
export const PAYLOAD_DR = {
  ...PAYLOAD,
  groups: {
    ...PAYLOAD.groups,
    good: {
      ...PAYLOAD.groups.good,
      supporting_required: 2,
      supporting: {
        ...PAYLOAD.groups.good.supporting,
        kw_top3_growth_pct_min: 50,
        dr_growth_abs_min: 5,
      },
    },
  },
};

/** Та же версия с DR и топ-3 и порогами роста с нуля у ссылающихся доменов и ключей (Z72): числа условные. */
export const PAYLOAD_SUPPORTING_FROM_ZERO = {
  ...PAYLOAD_DR,
  groups: {
    ...PAYLOAD_DR.groups,
    good: {
      ...PAYLOAD_DR.groups.good,
      supporting: {
        ...PAYLOAD_DR.groups.good.supporting,
        refdomains_from_zero_abs_min: 10,
        kw_from_zero_abs_min: 20,
      },
    },
  },
};

export function ruleset(version: string, isActive: boolean, payload: object = PAYLOAD, id = 1) {
  return {
    id,
    version,
    is_active: isActive,
    note: 'Приложение А',
    created_at: '2026-09-11T10:00:00Z',
    payload: { ...payload, version },
  };
}

/** Маршруты задаются как «МЕТОД путь»: список версий и сохранение живут по
 *  одному адресу и различаются только методом. */
export function server(routes: Record<string, Reply>): { calls: Call[] } {
  const calls: Call[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const path = decodeURIComponent((url.split('?')[0] ?? url).replace('http://localhost', ''));
      const method = init?.method ?? 'GET';
      calls.push({
        url: path,
        method,
        body:
          typeof init?.body === 'string'
            ? (JSON.parse(init.body) as Record<string, unknown>)
            : null,
      });
      const reply = routes[`${method} ${path}`] ?? { status: 404, body: { detail: 'нет пути' } };
      return new Response(JSON.stringify(reply.body), { status: reply.status });
    }),
  );
  return { calls };
}

export function me(rights: string[]): Reply {
  return {
    status: 200,
    body: { email: 'boss@test.local', full_name: 'Руководитель', group: 'admin', rights },
  };
}

export function showThresholds() {
  return renderApp(
    <AuthProvider>
      <BrowserRouter>
        <ThresholdsPage />
      </BrowserRouter>
    </AuthProvider>,
  );
}
