/**
 * NEELDESK — typed API client.
 *
 * One function per endpoint in `docs/API_CONTRACT.md` §2–§8. The contract is the
 * authority for every request/response shape; nothing here invents fields.
 *
 * Rules implemented here:
 *  • Every money/decimal field is typed `Decimal = string` on the wire and is never
 *    coerced to a JS number by this layer.
 *  • Non-2xx → `ApiError` carrying `{error, message}`.
 *  • `401` → the registered auth-expiry handler runs (the app redirects to login);
 *    the error is still thrown so callers can render their own error state.
 *  • Auth is the HttpOnly session cookie. Nothing is persisted in localStorage;
 *    `credentials: 'same-origin'` sends the cookie; nothing is written to localStorage.
 *  • `VITE_MOCK_API=1` or `?mock=1` routes everything to `mockFixtures.ts`.
 */

import type {
  AlertsResponse,
  ApiErrorBody,
  AlgoOrdersResponse,
  BacktestRun,
  BacktestRunPostResponse,
  BacktestRunRequest,
  BacktestRunsResponse,
  Book,
  BookToggleResponse,
  BooksResponse,
  ChartResponse,
  Decimal,
  DepthResponse,
  ExecutionFeedResponse,
  ExecutionMode,
  ExecutionModeResponse,
  FillsResponse,
  HealthResponse,
  JournalResponse,
  KillSwitchGetResponse,
  KillSwitchPostResponse,
  LiveGateResponse,
  LoginResponse,
  LogsResponse,
  MarketStripResponse,
  MeetingView,
  AgentsResponse,
  MeetingsResponse,
  OkResponse,
  OrdersResponse,
  PerformanceResponse,
  PerfWindow,
  PlaybookResponse,
  PositionsResponse,
  ReauthResponse,
  ScannerResponse,
  SessionResponse,
  SettingsPutResponse,
  SettingsResponse,
  StatusResponse,
  StrategyMatrixResponse,
  TapeResponse,
} from '../types';
import { ApiError } from './errors';
import { mockEnabled, mockRequest } from './mock';

export { ApiError } from './errors';
export { isApiError, isAbortError, errorMessage } from './errors';
export type { Decimal };

/** Base URL. Empty string keeps same-origin (FastAPI serves the built SPA in production). */
const BASE_URL: string = (import.meta.env?.VITE_API_BASE as string | undefined) ?? '';

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'DELETE';
  body?: unknown;
  signal?: AbortSignal;
  /** Set for endpoints that must never trigger the global 401 redirect (e.g. session probe). */
  skipAuthRedirect?: boolean;
}

type AuthExpiredHandler = () => void;

let onAuthExpired: AuthExpiredHandler | null = null;

export function setAuthExpiredHandler(handler: AuthExpiredHandler | null): void {
  onAuthExpired = handler;
}

function buildQuery(params: Record<string, string | number | boolean | undefined | null>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue;
    search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : '';
}

/** Single low-level entry point; every typed helper below funnels through this. */
export async function apiRequest<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = 'GET', body, signal, skipAuthRedirect = false } = options;

  if (mockEnabled()) {
    try {
      return await mockRequest<T>(path, { method, body, signal });
    } catch (e) {
      if (e instanceof Error && e.name === 'ApiError') {
        const err = e as unknown as { status: number; body: AuthErrorShape };
        const apiError = new ApiError(err.status, err.body);
        if (apiError.isUnauthenticated && !skipAuthRedirect) onAuthExpired?.();
        throw apiError;
      }
      throw e;
    }
  }

  let response: Response;
  try {
    response = await fetch(`${BASE_URL}${path}`, {
      method,
      headers: {
        Accept: 'application/json',
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: 'same-origin',
      signal,
    });
  } catch (e) {
    if (e instanceof DOMException && e.name === 'AbortError') throw e;
    throw new ApiError(0, {
      error: 'network_error',
      message: e instanceof Error ? e.message : 'Network request failed',
    });
  }

  if (response.status === 204) return undefined as T;

  const text = await response.text();

  if (!response.ok) {
    let parsed: (ApiErrorBody & { checks?: never }) | null = null;
    try {
      parsed = text ? (JSON.parse(text) as ApiErrorBody) : null;
    } catch {
      parsed = null;
    }
    const payload = parsed ?? {
      error: `http_${response.status}`,
      message: text?.slice(0, 500) || response.statusText || 'Request failed',
    };
    const error = new ApiError(response.status, payload);
    if (error.isUnauthenticated && !skipAuthRedirect) onAuthExpired?.();
    throw error;
  }

  if (!text) return undefined as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new ApiError(response.status, {
      error: 'invalid_json',
      message: 'Response body was not valid JSON',
    });
  }
}

type AuthErrorShape = ApiErrorBody & { checks?: never };

/* ------------------------------------------------------------------ */
/* §2 Authentication                                                   */
/* ------------------------------------------------------------------ */

export const api = {
  health: (signal?: AbortSignal) => apiRequest<HealthResponse>('/api/health', { signal }),

  login: (username: string, password: string) =>
    apiRequest<LoginResponse>('/api/auth/login', { method: 'POST', body: { username, password } }),

  logout: () => apiRequest<OkResponse>('/api/auth/logout', { method: 'POST' }),

  session: (signal?: AbortSignal) =>
    apiRequest<SessionResponse>('/api/auth/session', { signal, skipAuthRedirect: true }),

  reauth: (password: string) =>
    apiRequest<ReauthResponse>('/api/auth/reauth', { method: 'POST', body: { password } }),

  /* ---- §3 System status & mode switches -------------------------- */

  status: (signal?: AbortSignal) => apiRequest<StatusResponse>('/api/status', { signal }),

  books: (signal?: AbortSignal) => apiRequest<BooksResponse>('/api/books', { signal }),

  /**
   * Enabling LIVE requires `ALLOW_LIVE`, a matching preflight <24h old, a fresh re-auth
   * and `confirm: true`. Failures surface as `409 live_gate` with per-check detail.
   */
  toggleBook: (book: Book, enabled: boolean, confirm?: boolean) =>
    apiRequest<BookToggleResponse>(`/api/books/${book}/toggle`, {
      method: 'POST',
      body: { enabled, ...(confirm === undefined ? {} : { confirm }) },
    }),

  liveGate: (signal?: AbortSignal) => apiRequest<LiveGateResponse>('/api/live/gate', { signal }),

  setExecutionMode: (mode: ExecutionMode) =>
    apiRequest<ExecutionModeResponse>('/api/execution-mode', { method: 'POST', body: { mode } }),

  killSwitch: (scope: 'ALL' | 'LIVE' = 'ALL') =>
    apiRequest<KillSwitchPostResponse>('/api/kill-switch', { method: 'POST', body: { confirm: true, scope } }),

  killSwitchState: (signal?: AbortSignal) =>
    apiRequest<KillSwitchGetResponse>('/api/kill-switch', { signal }),

  killSwitchReset: () =>
    apiRequest<OkResponse>('/api/kill-switch/reset', { method: 'POST' }),

  /* ---- §4 Market data -------------------------------------------- */

  marketStrip: (signal?: AbortSignal) =>
    apiRequest<MarketStripResponse>('/api/market/strip', { signal }),

  chart: (symbol: string, timeframe = '15m', limit = 300, signal?: AbortSignal, before?: string) =>
    apiRequest<ChartResponse>(`/api/chart/${encodeURIComponent(symbol)}${buildQuery({ timeframe, limit, before })}`, {
      signal,
    }),

  depth: (symbol: string, limit = 20, signal?: AbortSignal) =>
    apiRequest<DepthResponse>(`/api/depth/${encodeURIComponent(symbol)}${buildQuery({ limit })}`, { signal }),

  tape: (symbol: string, limit = 60, signal?: AbortSignal) =>
    apiRequest<TapeResponse>(`/api/tape/${encodeURIComponent(symbol)}${buildQuery({ limit })}`, { signal }),

  scanner: (signal?: AbortSignal) => apiRequest<ScannerResponse>('/api/scanner', { signal }),

  strategyMatrix: (signal?: AbortSignal) =>
    apiRequest<StrategyMatrixResponse>('/api/strategy-matrix', { signal }),

  /* ---- §5 Plans, positions, orders, fills ------------------------ */

  plans: (status: 'active' | 'all' = 'active', book?: Book, signal?: AbortSignal) =>
    apiRequest<{ plans: import('../types').PlanView[] }>(`/api/plans${buildQuery({ status, book })}`, { signal }),

  positions: (book: Book | 'ALL' = 'ALL', open = true, signal?: AbortSignal) =>
    apiRequest<PositionsResponse>(`/api/positions${buildQuery({ book, open })}`, { signal }),

  orders: (status: 'open' | 'all' = 'open', book?: Book, signal?: AbortSignal) =>
    apiRequest<OrdersResponse>(`/api/orders${buildQuery({ status, book })}`, { signal }),

  algoOrders: (book?: Book, signal?: AbortSignal) =>
    apiRequest<AlgoOrdersResponse>(`/api/algo-orders${buildQuery({ book })}`, { signal }),

  fills: (book?: Book, limit = 100, signal?: AbortSignal) =>
    apiRequest<FillsResponse>(`/api/fills${buildQuery({ book, limit })}`, { signal }),

  executionFeed: (limit = 60, signal?: AbortSignal) =>
    apiRequest<ExecutionFeedResponse>(`/api/execution-feed${buildQuery({ limit })}`, { signal }),

  /* ---- Agents (live activity) ------------------------------------ */

  agents: (limit = 100, signal?: AbortSignal) =>
    apiRequest<AgentsResponse>(`/api/agents${buildQuery({ limit })}`, { signal }),

  /* ---- §6 Meetings & journal ------------------------------------- */

  meetings: (limit = 50, status?: string, signal?: AbortSignal) =>
    apiRequest<MeetingsResponse>(`/api/meetings${buildQuery({ limit, status })}`, { signal }),

  meeting: (meetingId: string, signal?: AbortSignal) =>
    apiRequest<MeetingView>(`/api/meetings/${encodeURIComponent(meetingId)}`, { signal }),

  journal: (limit = 100, signal?: AbortSignal) =>
    apiRequest<JournalResponse>(`/api/journal${buildQuery({ limit })}`, { signal }),

  /* ---- §7 Performance & measurement ------------------------------ */

  performance: async (window: PerfWindow = 'all', signal?: AbortSignal) =>
    normalizePerformance(
      await apiRequest<PerformanceResponse>(`/api/performance${buildQuery({ window })}`, { signal }),
    ),

  playbook: (signal?: AbortSignal) => apiRequest<PlaybookResponse>('/api/playbook', { signal }),

  backtestRuns: (signal?: AbortSignal) =>
    apiRequest<BacktestRunsResponse>('/api/backtest/runs', { signal }),

  runBacktest: (request: BacktestRunRequest) =>
    apiRequest<BacktestRunPostResponse>('/api/backtest/run', { method: 'POST', body: request }),

  backtestRun: (runId: string, signal?: AbortSignal) =>
    apiRequest<BacktestRun>(`/api/backtest/runs/${encodeURIComponent(runId)}`, { signal }),

  /* ---- §8 Settings & logs ---------------------------------------- */

  settings: (signal?: AbortSignal) => apiRequest<SettingsResponse>('/api/settings', { signal }),

  putSettings: (values: Record<string, string>) =>
    apiRequest<SettingsPutResponse>('/api/settings', { method: 'PUT', body: { values } }),

  logs: (limit = 200, level?: string, signal?: AbortSignal) =>
    apiRequest<LogsResponse>(`/api/logs${buildQuery({ limit, level })}`, { signal }),

  alerts: (limit = 100, signal?: AbortSignal) =>
    apiRequest<AlertsResponse>(`/api/alerts${buildQuery({ limit })}`, { signal }),

  ackAlert: (id: number) => apiRequest<OkResponse>(`/api/alerts/${id}/ack`, { method: 'POST' }),
};

export type Api = typeof api;

/** Money helpers re-exported here so callers can `import { formatMoney } from '../api/client'`. */
export { formatMoney, formatDecimal, formatPrice, formatQty, formatPct, formatRatio } from '../lib/decimal';

/**
 * Defensive normalisation of `GET /api/performance`.
 *
 * Contract §7 says `series.equity` / `series.drawdown` are flat arrays tagged with `book`.
 * A server that sends `{ PAPER: [...], LIVE: [...] }` (or omits a field) must never be able
 * to crash the render, so both shapes are accepted and every field gets a safe default.
 */
export function normalizePerformance(raw: Partial<PerformanceResponse> | null | undefined): PerformanceResponse {
  const flatten = <T extends { ts: string; book: string }>(input: unknown): T[] => {
    if (Array.isArray(input)) return input as T[];
    if (input && typeof input === 'object') {
      return Object.entries(input as Record<string, unknown>).flatMap(([book, points]) =>
        Array.isArray(points) ? points.map((p) => ({ book, ...(p as object) }) as T) : [],
      );
    }
    return [];
  };
  const r = (raw ?? {}) as Partial<PerformanceResponse>;
  return {
    window: r.window ?? 'all',
    series: {
      equity: flatten(r.series?.equity),
      drawdown: flatten(r.series?.drawdown),
    },
    books: Array.isArray(r.books) ? r.books : [],
    by_setup: Array.isArray(r.by_setup) ? r.by_setup : [],
    by_symbol: Array.isArray(r.by_symbol) ? r.by_symbol : [],
    by_regime: Array.isArray(r.by_regime) ? r.by_regime : [],
    versus_shadow: {
      ai_net_pct: 0,
      shadow_net_pct: 0,
      verdict: 'insufficient data',
      sample_size_ok: false,
      ...(r.versus_shadow ?? {}),
    },
    versus_buy_hold: {
      symbol: 'BTCUSDT',
      buy_hold_pct: 0,
      ai_pct: 0,
      vol_matched: false,
      ...(r.versus_buy_hold ?? {}),
    },
  };
}
