import type { AlertItem, StatusResponse } from '../../src/types';
import type { StoreAction } from '../../src/state/store';

/** The reducer's action union, re-exported for concise test helpers. */
export type StoreActionLike = StoreAction;

/* ------------------------------------------------------------------ */
/* Contract-shaped builders (test-only; no production import)          */
/* ------------------------------------------------------------------ */

export function makeBook(overrides: Partial<StatusResponse['books'][number]> = {}) {
  return {
    book: 'PAPER' as const,
    enabled: true,
    equity: '20.4100000000',
    cash: '20.1000000000',
    unrealized: '0.3100000000',
    realized_today: '0.1000000000',
    day_pnl: '0.4100000000',
    drawdown_pct: 0.83,
    peak_equity: '20.7400000000',
    fees_paid: '0.0240000000',
    funding_paid: '0.0011000000',
    margin_used: '104.6500000000',
    open_positions: 3,
    ...overrides,
  };
}

export function makeStatus(options: { liveEnabled?: boolean; alerts?: AlertItem[] } = {}): StatusResponse {
  return {
    env: 'demo',
    instance_id: 'nd-host-test',
    code_version: 'neeldesk-1.0.0',
    execution_mode: 'MIRROR',
    server_time: '2026-12-20T15:04:05Z',
    display_tz: 'Asia/Dhaka',
    uptime_seconds: 3600,
    allow_live: false,
    live_block_reason: 'ALLOW_LIVE is false',
    preflight: { passed: true, at: '2026-12-20T12:00:00Z', config_hash: 'abc', hash_matches: true, valid_hours: 24 },
    kill_switch: { state: 'IDLE', run_id: null, since: null, detail: null },
    feeds: {
      public: { connected: true, latency_ms: 42, age_seconds: 0.3, stale: false },
      market: { connected: true, latency_ms: 55, age_seconds: 0.4, stale: false },
      private: { connected: true, latency_ms: 61, age_seconds: 0.2, stale: false },
      rest: { connected: true, latency_ms: 88, age_seconds: 1.1, stale: false },
    } as StatusResponse['feeds'],
    books: [makeBook(), makeBook({ book: 'LIVE', enabled: options.liveEnabled ?? false, equity: '0.0000000000', day_pnl: '0' })],
    alerts: options.alerts ?? [],
    ai: {
      model: 'gpt-6.3-astra',
      api_surface: 'responses',
      reasoning_effort: 'high',
      queue_depth: 0,
      circuit_breaker_open: false,
      tokens_today: 123456,
      cost_today_usd: '1.2300',
    },
  };
}
