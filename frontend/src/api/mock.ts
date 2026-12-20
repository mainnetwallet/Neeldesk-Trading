/**
 * NEELDESK — mock runtime (TEST ONLY).
 *
 * Mock mode is enabled when EITHER:
 *   • the bundle was built with `VITE_MOCK_API=1` (Playwright does this), OR
 *   • the page URL carries `?mock=1`.
 *
 * In mock mode every `apiRequest` is answered from `mockFixtures.ts` and the live
 * socket is replaced by a deterministic in-process emitter. No network call is made.
 *
 * Test controls (URL query parameters — MOCK ONLY, ignored in real mode):
 *   ?mock=1                enable mock mode
 *   ?scenario=ok|empty|error|stale|loading
 *   ?live=1                start with the LIVE book enabled (for the banner test)
 *   ?auth=0                start unauthenticated (login modal)
 */

import type { ApiErrorBody, LiveGateResponse, MeetingView, StatusResponse } from '../types';
import {
  MOCK_PAPER_DAY_PNL,
  mockBacktestRun,
  mockBacktestRuns,
  mockChart,
  mockDepth,
  mockExecutionFeed,
  mockFills,
  mockLiveGate,
  mockMeeting,
  mockAgents,
  mockMeetings,
  mockOrders,
  mockAlgoOrders,
  mockJournal,
  mockPerformance,
  mockPlaybook,
  mockPlans,
  mockPositions,
  mockScanner,
  mockSession,
  mockSettings,
  mockStatus,
  mockStrategyMatrix,
  mockStrip,
  mockTape,
  mockLogs,
  mockAlerts,
  mockScenario,
  setMockScenario,
} from './mockFixtures';

declare const __NEELDESK_MOCK__: string | undefined;

/* ------------------------------------------------------------------ */
/* Mode detection                                                      */
/* ------------------------------------------------------------------ */

function readParam(name: string): string | null {
  if (typeof window === 'undefined') return null;
  try {
    return new URLSearchParams(window.location.search).get(name);
  } catch {
    return null;
  }
}

let mockModeCache: boolean | null = null;

export function mockEnabled(): boolean {
  if (mockModeCache !== null) return mockModeCache;
  let enabled = false;
  try {
    enabled = typeof __NEELDESK_MOCK__ !== 'undefined' && __NEELDESK_MOCK__ === '1';
  } catch {
    enabled = false;
  }
  if (!enabled && readParam('mock') === '1') enabled = true;
  mockModeCache = enabled;
  return enabled;
}

/** Test-only override so unit tests can force mock mode without rebuilding. */
export function __setMockEnabled(value: boolean | null): void {
  mockModeCache = value;
}

let scenarioApplied = false;

/** Apply `?scenario=`, `?live=` and `?auth=` once, before the app renders. */
export function applyMockUrlScenario(): void {
  if (!mockEnabled() || scenarioApplied) return;
  scenarioApplied = true;
  const scenario = readParam('scenario');
  const live = readParam('live');
  const auth = readParam('auth');
  const patch: Parameters<typeof setMockScenario>[0] = {};
  if (scenario === 'ok' || scenario === 'empty' || scenario === 'error' || scenario === 'stale' || scenario === 'loading') {
    patch.mode = scenario;
  }
  if (live === '1') patch.liveEnabled = true;
  if (auth === '0') patch.authenticated = false;
  if (Object.keys(patch).length > 0) setMockScenario(patch);
}

/* ------------------------------------------------------------------ */
/* Error type shared with the real client                              */
/* ------------------------------------------------------------------ */

export class MockApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly body: ApiErrorBody & { checks?: unknown };

  constructor(status: number, code: string, message: string, body?: ApiErrorBody & { checks?: unknown }) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.body = body ?? { error: code, message };
  }
}

const MOCK_LATENCY_MS = 25;
/** `?scenario=loading` holds every request open so the loading state stays observable. */
const LOADING_HOLD_MS = 60_000;

function delay(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('Aborted', 'AbortError'));
      return;
    }
    const t = setTimeout(resolve, ms);
    signal?.addEventListener(
      'abort',
      () => {
        clearTimeout(t);
        reject(new DOMException('Aborted', 'AbortError'));
      },
      { once: true },
    );
  });
}

function fail(status: number, code: string, message: string, checks?: unknown): never {
  throw new MockApiError(status, code, message, { error: code, message, ...(checks ? { checks } : {}) });
}

/* ------------------------------------------------------------------ */
/* Request router                                                      */
/* ------------------------------------------------------------------ */

export interface MockRequestInit {
  method?: string;
  body?: unknown;
  signal?: AbortSignal;
}

export async function mockRequest<T>(path: string, init: MockRequestInit = {}): Promise<T> {
  const scenario = mockScenario();
  const method = (init.method ?? 'GET').toUpperCase();

  const url = path.startsWith('http') ? new URL(path) : new URL(path, 'http://mock.local');
  const route = url.pathname;
  const q = url.searchParams;
  const isAuthRoute = route.startsWith('/api/auth/') || route === '/api/health';

  // The `loading` scenario must expose panels stuck in `loading`, so the session probe
  // (which gates the whole shell) resolves normally while the data endpoints are held open.
  const holdOpen = scenario.mode === 'loading' && !isAuthRoute;
  await delay(holdOpen ? LOADING_HOLD_MS : MOCK_LATENCY_MS, init.signal);

  // In the `error` scenario the auth routes still succeed, otherwise the failing data
  // endpoints could never be reached past the login modal. Only data endpoints fail.
  if (scenario.mode === 'error' && !isAuthRoute) {
    fail(503, 'backend_unavailable', 'MOCK: simulated backend failure for the error-state test');
  }

  // ---- §2 auth -----------------------------------------------------
  if (route === '/api/health') {
    return { ok: true, version: '1.0.0-mock', env: 'demo', uptime_seconds: 36_412 } as T;
  }
  if (route === '/api/auth/session') {
    return mockSession() as T;
  }
  if (route === '/api/auth/login') {
    const body = (init.body ?? {}) as { username?: string; password?: string };
    if (!body.password) fail(422, 'invalid_request', 'password is required');
    setMockScenario({ authenticated: true });
    return { ok: true, user: body.username ?? 'admin', expires_at: new Date(Date.now() + 12 * 3600_000).toISOString() } as T;
  }
  if (route === '/api/auth/logout') {
    setMockScenario({ authenticated: false });
    return { ok: true } as T;
  }
  if (route === '/api/auth/reauth') {
    const body = (init.body ?? {}) as { password?: string };
    if (!body.password) fail(422, 'invalid_request', 'password is required');
    return { ok: true, reauth_until: new Date(Date.now() + 5 * 60_000).toISOString() } as T;
  }

  if (!scenario.authenticated) {
    fail(401, 'unauthenticated', 'MOCK: no session');
  }

  // ---- §3 status & modes -------------------------------------------
  if (route === '/api/status') return mockStatus() as T;
  if (route === '/api/books') return { books: mockStatus().books } as T;
  if (route === '/api/live/gate') return mockLiveGate() as T;
  if (route === '/api/execution-mode') {
    return { ok: true, mode: (init.body as { mode?: string })?.mode ?? 'MIRROR' } as T;
  }
  if (route === '/api/kill-switch') {
    if (method === 'POST') {
      return { ok: true, run_id: 'ks_mock_0001', state: 'CLOSING' } as T;
    }
    return { state: 'IDLE', run_id: null, since: null, detail: null } as T;
  }
  if (route === '/api/kill-switch/reset') return { ok: true, state: 'IDLE' } as T;

  if (route.startsWith('/api/books/') && route.endsWith('/toggle')) {
    const book = route.split('/')[3];
    const enabled = Boolean((init.body as { enabled?: boolean })?.enabled);
    if (book === 'LIVE' && enabled) {
      const gate: LiveGateResponse = mockLiveGate();
      const failing = gate.checks.filter((c) => !c.ok);
      fail(
        409,
        'live_gate',
        'MOCK: LIVE enable blocked by gate checks',
        failing.length > 0 ? failing : gate.checks,
      );
    }
    if (book === 'LIVE') setMockScenario({ liveEnabled: enabled });
    return {
      ok: true,
      book,
      enabled: book === 'PAPER' ? true : enabled,
      ...(book === 'LIVE' && enabled ? { warning: 'no loss limit; whole balance at risk' } : {}),
    } as T;
  }

  // ---- §4 market ----------------------------------------------------
  if (route === '/api/market/strip') return mockStrip() as T;
  if (route.startsWith('/api/chart/')) {
    const symbol = route.split('/')[3] ?? 'BTCUSDT';
    return mockChart(symbol, q.get('timeframe') ?? '15m', Number(q.get('limit') ?? 300)) as T;
  }
  if (route.startsWith('/api/depth/')) {
    const symbol = route.split('/')[3] ?? 'BTCUSDT';
    return mockDepth(symbol, Number(q.get('limit') ?? 20)) as T;
  }
  if (route.startsWith('/api/tape/')) {
    const symbol = route.split('/')[3] ?? 'BTCUSDT';
    return mockTape(symbol, Number(q.get('limit') ?? 60)) as T;
  }
  if (route === '/api/scanner') return mockScanner() as T;
  if (route === '/api/strategy-matrix') return mockStrategyMatrix() as T;

  // ---- §5 plans/positions/orders/fills ------------------------------
  if (route === '/api/plans') return mockPlans() as T;
  if (route === '/api/positions') return mockPositions() as T;
  if (route === '/api/orders') return mockOrders() as T;
  if (route === '/api/algo-orders') return mockAlgoOrders() as T;
  if (route === '/api/fills') return mockFills(Number(q.get('limit') ?? 24)) as T;
  if (route === '/api/execution-feed') return mockExecutionFeed(Number(q.get('limit') ?? 60)) as T;

  // ---- §6 meetings & journal ---------------------------------------
  if (route === '/api/agents') return mockAgents() as T;
  if (route === '/api/meetings') return mockMeetings() as T;
  if (route.startsWith('/api/meetings/')) return mockMeeting(route.split('/')[3] ?? '') as T;
  if (route === '/api/journal') return mockJournal() as T;

  // ---- §7 performance ----------------------------------------------
  if (route === '/api/performance') {
    const w = (q.get('window') ?? '30d') as 'all' | '30d' | '7d' | 'today';
    return mockPerformance(w) as T;
  }
  if (route === '/api/playbook') return mockPlaybook() as T;
  if (route === '/api/backtest/runs' && method === 'GET') return mockBacktestRuns() as T;
  if (route === '/api/backtest/run' && method === 'POST') {
    return { run_id: 'bt_mock_queued', status: 'QUEUED' } as T;
  }
  if (route.startsWith('/api/backtest/runs/')) return mockBacktestRun(route.split('/')[4] ?? '') as T;

  // ---- §8 settings & logs -------------------------------------------
  if (route === '/api/settings' && method === 'PUT') {
    const values = ((init.body as { values?: Record<string, string> })?.values ?? {}) as Record<string, string>;
    return {
      ok: true,
      changed: Object.keys(values),
      config_hash: 'mock-hash-after-write',
      preflight_invalidated: true,
    } as T;
  }
  if (route === '/api/settings') return mockSettings() as T;
  if (route === '/api/logs') return mockLogs(Number(q.get('limit') ?? 200)) as T;
  if (route === '/api/alerts') return { alerts: mockAlerts() } as T;
  if (route.startsWith('/api/alerts/') && route.endsWith('/ack')) return { ok: true } as T;

  fail(404, 'not_found', `MOCK: no fixture for ${method} ${route}`);
}

/* ------------------------------------------------------------------ */
/* Mock live socket                                                    */
/* ------------------------------------------------------------------ */

export interface SocketLike {
  readyState: number;
  send(data: string): void;
  close(code?: number, reason?: string): void;
  addEventListener(type: string, listener: (ev: unknown) => void): void;
  removeEventListener(type: string, listener: (ev: unknown) => void): void;
}

type Listener = (ev: unknown) => void;

/**
 * A deterministic stand-in for `WS /ws/live`. On `subscribe` it immediately emits the
 * current fixture for each channel, then re-emits every `intervalMs` with a small
 * deterministic drift so the UI exercises its live-update path.
 */
export function createMockSocket(intervalMs = 2000): SocketLike {
  const listeners: Record<string, Set<Listener>> = { open: new Set(), message: new Set(), close: new Set(), error: new Set() };
  const channels = new Set<string>();
  let timer: ReturnType<typeof setInterval> | null = null;
  let closed = false;
  let tick = 0;

  const socket: SocketLike = {
    readyState: 0,
    send(data: string) {
      if (closed) return;
      let frame: { type?: string; channels?: string[] };
      try {
        frame = JSON.parse(data);
      } catch {
        return;
      }
      if (frame.type === 'subscribe' && Array.isArray(frame.channels)) {
        frame.channels.forEach((c) => channels.add(c));
        emitFor([...channels]);
        ensureTimer();
      } else if (frame.type === 'unsubscribe' && Array.isArray(frame.channels)) {
        frame.channels.forEach((c) => channels.delete(c));
      } else if (frame.type === 'ping') {
        emit({ type: 'pong', data: { server_time: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z') } });
      }
    },
    close() {
      if (closed) return;
      closed = true;
      if (timer) clearInterval(timer);
      timer = null;
      socket.readyState = 3;
      fire('close', {});
    },
    addEventListener(type: string, listener: Listener) {
      (listeners[type] ??= new Set()).add(listener);
    },
    removeEventListener(type: string, listener: Listener) {
      listeners[type]?.delete(listener);
    },
  };

  function fire(type: string, ev: unknown): void {
    listeners[type]?.forEach((l) => l(ev));
  }

  function emit(payload: unknown): void {
    fire('message', { data: JSON.stringify(payload) });
  }

  function ensureTimer(): void {
    if (timer || closed) return;
    timer = setInterval(() => {
      tick += 1;
      emitFor([...channels]);
    }, intervalMs);
  }

  function emitFor(list: string[]): void {
    const scenario = mockScenario();
    if (scenario.mode === 'loading') {
      // Stay silent while the REST endpoints are held open, so every panel is observably
      // in its `loading` state instead of being back-filled by the socket.
      return;
    }
    if (scenario.mode === 'error') {
      emit({ type: 'error', data: { code: 'mock_error', message: 'MOCK: simulated live-channel failure' } });
      return;
    }
    for (const channel of list) {
      if (channel === 'status') {
        const status: StatusResponse = mockStatus();
        if (tick > 0) status.uptime_seconds += tick;
        emit({ type: 'status', data: status });
      } else if (channel === 'market') {
        emit({ type: 'market', data: mockStrip() });
      } else if (channel === 'positions') {
        emit({ type: 'positions', data: mockPositions() });
      } else if (channel === 'orders') {
        emit({ type: 'orders', data: mockOrders() });
      } else if (channel === 'fills') {
        emit({ type: 'fills', data: mockFills(24) });
      } else if (channel === 'execution') {
        emit({ type: 'execution', data: mockExecutionFeed(60) });
      } else if (channel === 'logs') {
        emit({ type: 'logs', data: mockLogs(60) });
      } else if (channel.startsWith('depth:')) {
        const symbol = channel.slice(6);
        emit({ type: 'depth', symbol, data: mockDepth(symbol, 20) });
      } else if (channel.startsWith('tape:')) {
        const symbol = channel.slice(5);
        emit({ type: 'tape', symbol, data: mockTape(symbol, 60) });
      } else if (channel.startsWith('chart:')) {
        const [, symbol, timeframe] = channel.split(':');
        const chart = mockChart(symbol, timeframe ?? '15m', 300);
        emit({
          type: 'chart',
          symbol,
          timeframe: timeframe ?? '15m',
          data: { regime: chart.regime, plan: chart.plan, markers: chart.markers, headline: chart.headline, quality: chart.quality },
        });
      }
    }
  }

  // Open on the next macrotask so callers can attach listeners first.
  setTimeout(() => {
    if (closed) return;
    socket.readyState = 1;
    fire('open', {});
  }, 0);

  return socket;
}

/** Reference kept so the fixture module's own headline constant is exercised. */
export const MOCK_HEADLINE_VALUE = MOCK_PAPER_DAY_PNL;

export type { MeetingView };
