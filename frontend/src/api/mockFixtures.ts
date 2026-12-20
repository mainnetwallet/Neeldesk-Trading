/**
 * NEELDESK — MOCK FIXTURES (test-only).
 *
 * ============================================================================
 *  EVERY VALUE IN THIS FILE IS SYNTHETIC MOCK DATA. It is NOT market data, NOT
 *  account data and NOT produced by the NEELDESK backend. It exists solely so
 *  the Vitest/Playwright suites can run deterministically with no Python
 *  process running (`VITE_MOCK_API=1` or `?mock=1`).
 *
 *  The real dashboard never imports this module: `src/api/client.ts` and
 *  `src/api/live.ts` only reach it when mock mode is explicitly enabled.
 * ============================================================================
 *
 * Shapes follow `docs/API_CONTRACT.md` v1 exactly.
 */

import type {
  AgentEvent,
  AgentRow,
  AgentsResponse,
  AgentScore,
  AlertItem,
  BacktestRun,
  BookState,
  ChartResponse,
  Candle,
  DepthResponse,
  ExecutionEvent,
  FillRow,
  JournalTrade,
  LiveGateResponse,
  LogEntry,
  MarketStripResponse,
  MeetingView,
  OrderRow,
  OverlayPoint,
  PerformanceResponse,
  PlaybookResponse,
  PositionRow,
  PositionsResponse,
  ScannerResponse,
  SessionResponse,
  SettingsResponse,
  StatusResponse,
  StrategyMatrixResponse,
  TapeResponse,
  TranscriptEntry,
} from '../types';
import type { SetupId, Direction, Regime, Decimal } from '../types';

/* ------------------------------------------------------------------ */
/* Deterministic PRNG so every run is byte-identical                   */
/* ------------------------------------------------------------------ */

function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const rnd = mulberry32(0x5eed_1234);

/** Decimal string with fixed precision, built from integer math (no float drift). */
function dec(value: number, dp: number): Decimal {
  const sign = value < 0 ? '-' : '';
  const abs = Math.abs(value);
  const int = Math.floor(abs);
  const frac = Math.round((abs - int) * 10 ** dp);
  const fracText = String(frac).padStart(dp, '0');
  return `${sign}${int}.${fracText}`;
}

const NOW = (): number => Date.now();

function iso(msFromNow: number): string {
  return new Date(NOW() + msFromNow).toISOString().replace(/\.\d{3}Z$/, 'Z');
}

export function quality(ageSeconds = 0.4, stale = false) {
  return { as_of: iso(-Math.round(ageSeconds * 1000)), age_seconds: ageSeconds, stale };
}

/* ------------------------------------------------------------------ */
/* Equity history (deterministic synthetic curve, hidden in local var) */
/* ------------------------------------------------------------------ */

const EQUITY_START = 20.0;
const equityCurve: number[] = (() => {
  const pts: number[] = [];
  let v = EQUITY_START;
  for (let i = 0; i < 240; i++) {
    v += (rnd() - 0.47) * 0.06;
    v = Math.max(15, v);
    pts.push(v);
  }
  return pts;
})();

export const MOCK_PAPER_EQUITY: Decimal = dec(equityCurve[equityCurve.length - 1], 10);
export const MOCK_PAPER_DAY_PNL: Decimal = dec(0.412, 10);
export const MOCK_PAPER_DRAWDOWN_PCT = 0.83;

/* ------------------------------------------------------------------ */
/* Symbols                                                             */
/* ------------------------------------------------------------------ */

interface SymbolSeed {
  symbol: string;
  base: number;
  change24h: number;
  funding: number;
  spreadBps: number;
  regime: Regime;
  quoteVol: number;
}

const SYMBOLS: SymbolSeed[] = [
  { symbol: 'BTCUSDT', base: 104625.2, change24h: 1.23, funding: 0.0001, spreadBps: 0.4, regime: 'TREND_UP', quoteVol: 1_234_567_890 },
  { symbol: 'ETHUSDT', base: 3884.55, change24h: 0.62, funding: 0.00008, spreadBps: 0.6, regime: 'TREND_UP', quoteVol: 654_321_000 },
  { symbol: 'SOLUSDT', base: 214.87, change24h: -1.41, funding: -0.00012, spreadBps: 1.1, regime: 'RANGE', quoteVol: 321_987_000 },
  { symbol: 'BNBUSDT', base: 712.4, change24h: 0.18, funding: 0.00005, spreadBps: 1.4, regime: 'SQUEEZE', quoteVol: 98_765_000 },
  { symbol: 'XRPUSDT', base: 2.4315, change24h: -2.05, funding: -0.00021, spreadBps: 1.9, regime: 'TREND_DOWN', quoteVol: 187_654_000 },
  { symbol: 'DOGEUSDT', base: 0.38412, change24h: 3.77, funding: 0.00031, spreadBps: 2.4, regime: 'SHOCK', quoteVol: 143_210_000 },
  { symbol: 'LINKUSDT', base: 26.118, change24h: 0.94, funding: 0.00007, spreadBps: 1.6, regime: 'TREND_UP', quoteVol: 76_543_000 },
  { symbol: 'AVAXUSDT', base: 41.902, change24h: -0.55, funding: -0.00004, spreadBps: 2.1, regime: 'RANGE', quoteVol: 54_321_000 },
];

function lastPrice(seed: SymbolSeed, drift = 0): Decimal {
  return dec(seed.base * (1 + drift), seed.base < 1 ? 5 : 2);
}

/* ------------------------------------------------------------------ */
/* §3 System status                                                    */
/* ------------------------------------------------------------------ */

export interface MockScenarioConfig {
  /** `ok` | `empty` | `error` | `stale` | `loading` */
  mode: 'ok' | 'empty' | 'error' | 'stale' | 'loading';
  liveEnabled: boolean;
  authenticated: boolean;
}

let scenario: MockScenarioConfig = {
  mode: 'ok',
  liveEnabled: false,
  authenticated: true,
};

export function mockScenario(): MockScenarioConfig {
  return scenario;
}

export function setMockScenario(patch: Partial<MockScenarioConfig>): void {
  scenario = { ...scenario, ...patch };
}

export function mockPaperBook(): BookState {
  return {
    book: 'PAPER',
    enabled: true,
    equity: MOCK_PAPER_EQUITY,
    cash: dec(equityCurve[equityCurve.length - 1] - 0.31, 10),
    unrealized: '0.3120000000',
    realized_today: '0.1000000000',
    day_pnl: MOCK_PAPER_DAY_PNL,
    drawdown_pct: MOCK_PAPER_DRAWDOWN_PCT,
    peak_equity: '20.7400000000',
    fees_paid: '0.0240000000',
    funding_paid: '0.0011000000',
    margin_used: '104.6500000000',
    open_positions: 3,
  };
}

export function mockLiveBook(): BookState {
  return {
    book: 'LIVE',
    enabled: scenario.liveEnabled,
    equity: scenario.liveEnabled ? '240.5000000000' : '0.0000000000',
    cash: scenario.liveEnabled ? '240.1900000000' : '0.0000000000',
    unrealized: scenario.liveEnabled ? '0.3100000000' : '0',
    realized_today: scenario.liveEnabled ? '0.0000000000' : '0',
    day_pnl: scenario.liveEnabled ? '0.3100000000' : '0',
    drawdown_pct: scenario.liveEnabled ? 0.0 : 0,
    peak_equity: scenario.liveEnabled ? '240.5000000000' : '0',
    fees_paid: scenario.liveEnabled ? '0.0100000000' : '0',
    funding_paid: '0',
    margin_used: scenario.liveEnabled ? '104.6500000000' : '0',
    open_positions: scenario.liveEnabled ? 1 : 0,
  };
}

export function mockStatus(): StatusResponse {
  const stale = scenario.mode === 'stale';
  const base: StatusResponse = {
    env: 'demo',
    instance_id: 'nd-host-5f2a91c4',
    code_version: 'neeldesk-1.0.0',
    execution_mode: 'MIRROR',
    server_time: iso(0),
    display_tz: 'Asia/Dhaka',
    uptime_seconds: 36_412,
    allow_live: false,
    live_block_reason: 'ALLOW_LIVE is false',
    preflight: {
      passed: true,
      at: iso(-3 * 3600 * 1000),
      config_hash: 'c41f9a7e2d6b',
      hash_matches: true,
      valid_hours: 24,
    },
    kill_switch: { state: 'IDLE', run_id: null, since: null, detail: null },
    feeds: {
      public: { connected: true, latency_ms: 42, age_seconds: stale ? 41.2 : 0.3, stale },
      market: { connected: true, latency_ms: 55, age_seconds: stale ? 52.9 : 0.4, stale },
      private: { connected: !stale, latency_ms: 61, age_seconds: stale ? 63.1 : 0.2, stale },
      rest: { connected: true, latency_ms: 88, age_seconds: stale ? 77.4 : 1.1, stale },
    },
    books: [mockPaperBook(), mockLiveBook()],
    alerts: mockAlerts(),
    ai: {
      model: 'gpt-6.3-astra',
      api_surface: 'responses',
      reasoning_effort: 'high',
      queue_depth: 0,
      circuit_breaker_open: false,
      tokens_today: 123_456,
      cost_today_usd: '1.2300',
    },
  };
  if (stale) {
    base.preflight = { ...base.preflight, passed: true, at: iso(-31 * 3600 * 1000), hash_matches: true };
  }
  return base;
}

export function mockAlerts(): AlertItem[] {
  if (scenario.mode === 'empty') return [];
  return [
    {
      id: 1,
      at: iso(-18 * 60 * 1000),
      level: 'CRITICAL',
      code: 'FOREIGN_INSTANCE',
      message: 'Another NEELDESK instance_id was detected on the exchange — new entries are blocked.',
      book: null,
      context: { foreign_instance_id: 'nd-host-99ac01ff' },
      acknowledged_at: null,
    },
    {
      id: 2,
      at: iso(-52 * 60 * 1000),
      level: 'WARNING',
      code: 'FUNDING_ELEVATED',
      message: 'DOGEUSDT funding rate 0.031% exceeds the configured warning band.',
      book: 'PAPER',
      context: { symbol: 'DOGEUSDT', funding_rate: '0.00031000' },
      acknowledged_at: null,
    },
    {
      id: 3,
      at: iso(-4 * 3600 * 1000),
      level: 'INFO',
      code: 'PREFLIGHT_PASSED',
      message: 'Preflight self-test passed; config hash c41f9a7e2d6b recorded.',
      book: null,
      context: {},
      acknowledged_at: iso(-3.5 * 3600 * 1000),
    },
  ];
}

export function mockLiveGate(): LiveGateResponse {
  return {
    allow_live: false,
    preflight_ok: true,
    preflight_at: iso(-3 * 3600 * 1000),
    preflight_hash_matches: true,
    reauth_ok: false,
    checks: [
      { id: 'allow_live', ok: false, detail: 'ALLOW_LIVE is false in the effective configuration' },
      { id: 'preflight', ok: true, detail: 'passed 3h ago (valid 24h)' },
      { id: 'preflight_hash', ok: true, detail: 'config unchanged since preflight' },
      { id: 'reauth', ok: false, detail: 're-authentication required within the last 5 minutes' },
    ],
    paper_evidence: {
      closed_trades: 12,
      sample_size_ok: false,
      expectancy_r: null,
      win_rate: null,
      profit_factor: null,
      net_pnl: '0.4100000000',
      since: iso(-21 * 24 * 3600 * 1000),
    },
  };
}

export function mockSession(): SessionResponse {
  return {
    authenticated: scenario.authenticated,
    user: scenario.authenticated ? 'admin' : null,
    expires_at: scenario.authenticated ? iso(12 * 3600 * 1000) : null,
    reauth_until: null,
  };
}

/* ------------------------------------------------------------------ */
/* §4 Market data                                                      */
/* ------------------------------------------------------------------ */

export function mockStrip(items = SYMBOLS.length): MarketStripResponse {
  const stale = scenario.mode === 'stale';
  return {
    as_of: iso(0),
    items: SYMBOLS.slice(0, items).map((s, i) => ({
      symbol: s.symbol,
      last: lastPrice(s),
      change_pct_24h: s.change24h,
      mark_price: lastPrice(s, 0.00004),
      funding_rate: dec(s.funding, 8),
      quote_volume_24h: dec(s.quoteVol, 2),
      spread_bps: s.spreadBps,
      quality: quality(stale ? 30 + i * 4 : 0.3 + i * 0.1, stale),
    })),
  };
}

function candlesFor(seed: SymbolSeed, timeframe: string, limit: number): Candle[] {
  const stepMs = timeframe === '15m' ? 15 * 60_000 : timeframe === '1h' ? 3600_000 : 60_000;
  const anchor = Math.floor(NOW() / stepMs) * stepMs;
  const local = mulberry32(seed.symbol.length * 7919 + limit);
  const out: Candle[] = [];
  let close = seed.base * 0.96;
  for (let i = limit - 1; i >= 0; i--) {
    const t = anchor - i * stepMs;
    const open = close;
    const drift = seed.change24h / 100 / limit * 6;
    const move = (local() - 0.5) * seed.base * 0.004 + seed.base * drift;
    close = Math.max(seed.base * 0.5, open + move);
    const high = Math.max(open, close) + local() * seed.base * 0.0016;
    const low = Math.min(open, close) - local() * seed.base * 0.0016;
    out.push({
      time: new Date(t).toISOString().replace(/\.\d{3}Z$/, 'Z'),
      open: dec(open, 2),
      high: dec(high, 2),
      low: dec(low, 2),
      close: dec(close, 2),
      volume: dec(120 + local() * 900, 3),
    });
  }
  return out;
}

function overlayFrom(candles: Candle[], period: number): OverlayPoint[] {
  const k = 2 / (period + 1);
  let ema = Number(candles[0].close);
  return candles.map((c) => {
    ema = Number(c.close) * k + ema * (1 - k);
    return { time: c.time, value: dec(ema, 2) };
  });
}

function vwapFrom(candles: Candle[]): OverlayPoint[] {
  let pv = 0;
  let vv = 0;
  const anchor = candles.length - Math.min(96, candles.length);
  return candles.map((c, i) => {
    if (i >= anchor) {
      const typical = (Number(c.high) + Number(c.low) + Number(c.close)) / 3;
      pv += typical * Number(c.volume);
      vv += Number(c.volume);
    }
    const value = vv > 0 ? pv / vv : Number(c.close);
    return { time: c.time, value: dec(value, 2) };
  });
}

export function mockChart(symbol: string, timeframe = '15m', limit = 300): ChartResponse {
  const seed = SYMBOLS.find((s) => s.symbol === symbol) ?? SYMBOLS[0];
  const candles = candlesFor(seed, timeframe, limit);
  const stale = scenario.mode === 'stale';
  const last = candles[candles.length - 1];
  const stop = Number(last.close) * 0.996;
  const entryMin = Number(last.close) * 0.9995;
  const entryMax = Number(last.close) * 1.0006;
  return {
    symbol: seed.symbol,
    timeframe,
    regime: seed.regime,
    candles,
    overlays: {
      ema20: overlayFrom(candles, 20),
      ema50: overlayFrom(candles, 50),
      vwap: vwapFrom(candles),
    },
    markers: [
      {
        time: candles[Math.max(0, candles.length - 26)].time,
        type: 'ENTRY',
        side: 'LONG',
        price: candles[Math.max(0, candles.length - 26)].close,
        label: 'S1 entry',
        qty: '0.010',
      },
      {
        time: candles[Math.max(0, candles.length - 9)].time,
        type: 'TARGET',
        side: 'LONG',
        price: dec(Number(last.close) * 1.004, 2),
        label: 'S1 +1R',
        qty: '0.003',
      },
    ],
    plan: {
      plan_id: 'plan_ab12cd34',
      state: 'ARMED',
      direction: 'LONG',
      entry_zone: [dec(entryMin, 2), dec(entryMax, 2)],
      stop_loss: dec(stop, 2),
      take_profits: [
        { r: 1, price: dec(Number(last.close) * 1.004, 2), close_pct: 30 },
        { r: 2, price: dec(Number(last.close) * 1.008, 2), close_pct: 30 },
      ],
      trigger: { type: 'CLOSE_ABOVE', timeframe, price: dec(entryMax, 2) },
    },
    headline: {
      label: 'Session PnL',
      book: 'PAPER',
      value: MOCK_PAPER_DAY_PNL,
      unit: 'USDT',
    },
    quality: quality(stale ? 38.5 : 0.4, stale),
  };
}

export function mockDepth(symbol = 'BTCUSDT', limit = 20): DepthResponse {
  const seed = SYMBOLS.find((s) => s.symbol === symbol) ?? SYMBOLS[0];
  const stale = scenario.mode === 'stale';
  const mid = seed.base;
  const tick = 0.1;
  const local = mulberry32(seed.symbol.length * 31 + limit);
  const bids = [];
  const asks = [];
  let bidTotal = 0;
  let askTotal = 0;
  for (let i = 0; i < limit; i++) {
    const bq = 0.2 + local() * 2.4;
    const aq = 0.2 + local() * 2.4;
    bidTotal += bq;
    askTotal += aq;
    bids.push({
      price: dec(mid - tick * (i + 1), 2),
      qty: dec(bq, 3),
      total: dec(bidTotal, 3),
    });
    asks.push({
      price: dec(mid + tick * (i + 1), 2),
      qty: dec(aq, 3),
      total: dec(askTotal, 3),
    });
  }
  return {
    symbol: seed.symbol,
    as_of: iso(0),
    spread: dec(tick * 2, 2),
    spread_bps: seed.spreadBps,
    bids,
    asks,
    quality: quality(stale ? 44.1 : 0.2, stale),
  };
}

export function mockTape(symbol = 'BTCUSDT', limit = 60): TapeResponse {
  const seed = SYMBOLS.find((s) => s.symbol === symbol) ?? SYMBOLS[0];
  const local = mulberry32(seed.symbol.length * 977);
  const prints = [];
  // An empty scenario models a session in which no aggressive print crossed the book at
  // all: the tape is genuinely empty rather than "zero prints at a fabricated price".
  if (scenario.mode === 'empty') {
    return { symbol: seed.symbol, prints: [], quality: quality(0.5) };
  }
  for (let i = 0; i < limit; i++) {
    const buy = local() > 0.46;
    prints.push({
      ts: iso(-i * 640),
      price: dec(seed.base * (1 + (local() - 0.5) * 0.0004), 2),
      qty: dec(0.002 + local() * 0.42, 4),
      side: buy ? ('BUY' as const) : ('SELL' as const),
      is_maker: local() > 0.7,
    });
  }
  return { symbol: seed.symbol, prints, quality: quality(0.5) };
}

export function mockScanner(): ScannerResponse {
  return {
    as_of: iso(0),
    universe_size: 25,
    items: SYMBOLS.map((s, i) => ({
      rank: i + 1,
      symbol: s.symbol,
      quote_volume_24h: dec(s.quoteVol, 2),
      spread_bps: s.spreadBps,
      listing_days: 900 + i * 340,
      regime: s.regime,
      atr_pct_14: 0.8 + i * 0.31,
      // Usually empty: a setup signal names a symbol only when it actually fired today.
      signals_today: (i % 3 === 0 ? [] : [(['S1', 'S2', 'S4', 'AGENT'] as SetupId[])[i % 4]]) as SetupId[],
      min_order_notional: dec(s.base < 1 ? 5 : 50, 2),
      min_margin_at_1x: dec(s.base < 1 ? 5 : 50, 2),
      last: lastPrice(s),
      notes:
        i === 0
          ? 'funding elevated'
          : i === 5
            ? 'realized vol spike, spread widening'
            : i === 3
              ? 'squeeze: BB width 12th percentile'
              : '',
    })),
  };
}

export function mockStrategyMatrix(): StrategyMatrixResponse {
  const rows: StrategyMatrixResponse['rows'] = [
    {
      setup: 'S0',
      state: 'ACTIVE',
      signals_today: 2,
      shadow_net_pnl: '120.5000000000',
      ai_net_pnl: null,
      sparkline: ['0', '12.4', '31.8', '44.1', '61.0', '89.2', '120.5'],
      open_shadow_positions: 1,
      open_ai_positions: 0,
      separate: true,
    },
    {
      setup: 'S1',
      state: 'ACTIVE',
      signals_today: 5,
      shadow_net_pnl: '-30.0000000000',
      ai_net_pnl: '0.4100000000',
      sparkline: ['0', '-0.5', '-0.3', '0.1', '0.2', '0.35', '0.41'],
      open_shadow_positions: 0,
      open_ai_positions: 1,
      separate: false,
    },
    {
      setup: 'S2',
      state: 'IDLE',
      signals_today: 3,
      shadow_net_pnl: '58.2400000000',
      ai_net_pnl: '-0.1200000000',
      sparkline: ['0', '4.1', '9.9', '21.3', '33.0', '48.7', '58.24'],
      open_shadow_positions: 0,
      open_ai_positions: 0,
      separate: false,
    },
    {
      setup: 'S3',
      state: 'PAUSED',
      signals_today: 0,
      shadow_net_pnl: '-11.7000000000',
      ai_net_pnl: null,
      sparkline: ['0', '-3.2', '-6.1', '-8.0', '-9.4', '-10.9', '-11.7'],
      open_shadow_positions: 0,
      open_ai_positions: 0,
      separate: false,
    },
    {
      setup: 'S4',
      state: 'IDLE',
      signals_today: 1,
      shadow_net_pnl: '8.9300000000',
      ai_net_pnl: null,
      sparkline: ['0', '1.1', '2.4', '4.0', '5.2', '7.1', '8.93'],
      open_shadow_positions: 0,
      open_ai_positions: 0,
      separate: false,
    },
    {
      setup: 'AGENT',
      state: 'ACTIVE',
      signals_today: 4,
      shadow_net_pnl: null,
      ai_net_pnl: '0.1800000000',
      sparkline: ['0', '0.02', '0.05', '0.11', '0.14', '0.16', '0.18'],
      open_shadow_positions: 0,
      open_ai_positions: 0,
      separate: true,
    },
  ];
  return { rows: scenario.mode === 'empty' ? [] : rows };
}

/* ------------------------------------------------------------------ */
/* §5 Plans, positions, orders, fills                                  */
/* ------------------------------------------------------------------ */

export function mockPositions(): PositionsResponse {
  const rows: PositionRow[] = [
    {
      id: 1,
      book: 'PAPER',
      symbol: 'BTCUSDT',
      plan_id: 'plan_ab12cd34',
      side: 'LONG',
      qty: '0.010',
      entry_price: '104650.00',
      mark_price: '104700.00',
      unrealized_pnl: '0.5000000000',
      return_pct: 0.48,
      leverage: 10,
      isolated_margin: '104.6500000000',
      stop_price: '104200.00',
      liquidation_price: '94100.00',
      protection_state: 'PROTECTED',
      realized_pnl: '0',
      fees_paid: '0.0100000000',
      funding_paid: '0.0002000000',
      exposure_pct: 25.0,
      opened_at: iso(-2.4 * 3600 * 1000),
      closed_at: null,
      close_reason: null,
      is_foreign: false,
      loss_at_stop: '-4.5000000000',
    },
    {
      id: 2,
      book: 'PAPER',
      symbol: 'ETHUSDT',
      plan_id: 'plan_ef56gh78',
      side: 'SHORT',
      qty: '0.240',
      entry_price: '3899.10',
      mark_price: '3884.55',
      unrealized_pnl: '3.4920000000',
      return_pct: 1.12,
      leverage: 5,
      isolated_margin: '187.1600000000',
      stop_price: '3961.40',
      liquidation_price: '4520.00',
      protection_state: 'PROTECTED',
      realized_pnl: '0',
      fees_paid: '0.0090000000',
      funding_paid: '0.0004000000',
      exposure_pct: 44.7,
      opened_at: iso(-6.1 * 3600 * 1000),
      closed_at: null,
      close_reason: null,
      is_foreign: false,
      loss_at_stop: '-14.9500000000',
    },
    {
      id: 3,
      book: 'PAPER',
      symbol: 'DOGEUSDT',
      plan_id: null,
      side: 'LONG',
      qty: '1200',
      entry_price: '0.37900',
      mark_price: '0.38412',
      unrealized_pnl: '6.1440000000',
      return_pct: 1.35,
      leverage: 3,
      isolated_margin: '151.6000000000',
      stop_price: null,
      liquidation_price: '0.25100',
      protection_state: 'UNPROTECTED',
      realized_pnl: '0',
      fees_paid: '0.0100000000',
      funding_paid: '0.0009000000',
      exposure_pct: 36.2,
      opened_at: iso(-0.7 * 3600 * 1000),
      closed_at: null,
      close_reason: null,
      is_foreign: true,
      loss_at_stop: '0',
    },
  ];
  const totals = {
    unrealized: '10.1360000000',
    realized_today: '0.1000000000',
    margin_used: '443.4100000000',
    loss_at_stop: '-19.4500000000',
    exposure_pct: 105.9,
  };
  if (scenario.mode === 'empty') return { positions: [], totals: { ...totals, unrealized: '0', margin_used: '0', loss_at_stop: '0', exposure_pct: 0 } };
  return { positions: rows, totals };
}

export function mockOrders(): { orders: OrderRow[] } {
  const orders: OrderRow[] = [
    {
      order_id: '8471002331',
      client_order_id: 'ND_5f2a91c4_PAPER_ab12cd34_ENTRY_1',
      book: 'PAPER',
      symbol: 'BTCUSDT',
      side: 'BUY',
      order_type: 'LIMIT',
      role: 'ENTRY',
      qty: '0.010',
      price: '104660.00',
      stop_price: null,
      reduce_only: false,
      status: 'NEW',
      filled_qty: '0',
      avg_price: null,
      created_at: iso(-9 * 60 * 1000),
      reject_reason: null,
    },
    {
      order_id: '8471002344',
      client_order_id: 'ND_5f2a91c4_PAPER_ab12cd34_STOP_2',
      book: 'PAPER',
      symbol: 'BTCUSDT',
      side: 'SELL',
      order_type: 'STOP_MARKET',
      role: 'STOP',
      qty: '0.010',
      price: null,
      stop_price: '104200.00',
      reduce_only: true,
      status: 'NEW',
      filled_qty: '0',
      avg_price: null,
      created_at: iso(-9 * 60 * 1000),
      reject_reason: null,
    },
    {
      order_id: '8470998120',
      client_order_id: 'ND_5f2a91c4_PAPER_ef56gh78_TP1_3',
      book: 'PAPER',
      symbol: 'ETHUSDT',
      side: 'BUY',
      order_type: 'TAKE_PROFIT_MARKET',
      role: 'TARGET',
      qty: '0.072',
      price: null,
      stop_price: '3860.00',
      reduce_only: true,
      status: 'FILLED',
      filled_qty: '0.072',
      avg_price: '3859.80',
      created_at: iso(-5.8 * 3600 * 1000),
      reject_reason: null,
    },
    {
      order_id: '8470981702',
      client_order_id: 'ND_5f2a91c4_PAPER_zz99yy11_ENTRY_4',
      book: 'PAPER',
      symbol: 'XRPUSDT',
      side: 'BUY',
      order_type: 'MARKET',
      role: 'ENTRY',
      qty: '900',
      price: null,
      stop_price: null,
      reduce_only: false,
      status: 'REJECTED',
      filled_qty: '0',
      avg_price: null,
      created_at: iso(-7.2 * 3600 * 1000),
      reject_reason: 'INSUFFICIENT_MIN_NOTIONAL: qty 900 below valid_min_qty for XRPUSDT',
    },
  ];
  return { orders: scenario.mode === 'empty' ? [] : orders };
}

export function mockAlgoOrders() {
  const algo_orders = [
    {
      client_algo_id: 'ND_5f2a91c4_PAPER_ab12cd34_STOP_A1',
      exchange_algo_id: 'ALGO_77812003',
      book: 'PAPER' as const,
      symbol: 'BTCUSDT',
      order_type: 'STOP_MARKET',
      side: 'SELL' as const,
      trigger_price: '104200.00',
      working_type: 'MARK_PRICE',
      qty: '0.010',
      close_position: true,
      reduce_only: true,
      status: 'NEW',
      triggered_at: null,
      created_at: iso(-9 * 60 * 1000),
    },
    {
      client_algo_id: 'ND_5f2a91c4_PAPER_ef56gh78_TRAIL_A2',
      exchange_algo_id: 'ALGO_77811988',
      book: 'PAPER' as const,
      symbol: 'ETHUSDT',
      order_type: 'TRAILING_STOP_MARKET',
      side: 'BUY' as const,
      trigger_price: '3940.00',
      working_type: 'CONTRACT_PRICE',
      qty: '0.168',
      close_position: false,
      reduce_only: true,
      status: 'NEW',
      triggered_at: null,
      created_at: iso(-5.9 * 3600 * 1000),
    },
  ];
  return { algo_orders: scenario.mode === 'empty' ? [] : algo_orders };
}

export function mockFills(limit = 24): { fills: FillRow[] } {
  const roles = ['ENTRY', 'TARGET', 'STOP', 'TRAIL', 'REDUCE'];
  const fills: FillRow[] = Array.from({ length: Math.min(limit, 14) }, (_, i) => {
    const seed = SYMBOLS[i % SYMBOLS.length];
    const buy = i % 2 === 0;
    return {
      id: 9000 - i,
      book: 'PAPER' as const,
      symbol: seed.symbol,
      plan_id: `plan_${(i + 11).toString(16)}ab12`,
      side: buy ? ('BUY' as const) : ('SELL' as const),
      qty: dec(0.004 + (i % 5) * 0.03, 4),
      price: dec(seed.base * (1 + (i % 7) * 0.0003), 2),
      fee: dec(0.004 + (i % 3) * 0.002, 6),
      realized_pnl: dec((i % 4 === 0 ? -1 : 1) * (0.12 + (i % 6) * 0.21), 6),
      is_maker: i % 3 === 0,
      role: roles[i % roles.length],
      ts: iso(-i * 5.5 * 60 * 1000),
      sensitivity: 'BASE_CONSERVATIVE',
    };
  });
  return { fills: scenario.mode === 'empty' ? [] : fills };
}

export function mockExecutionFeed(limit = 60): { events: ExecutionEvent[] } {
  const kinds = ['FILL', 'ORDER', 'ALGO', 'CANCEL', 'REJECT'] as const;
  const events: ExecutionEvent[] = Array.from({ length: Math.min(limit, 22) }, (_, i) => {
    const seed = SYMBOLS[i % SYMBOLS.length];
    const kind = kinds[i % kinds.length];
    const buy = i % 2 === 0;
    const status =
      kind === 'FILL' ? 'FILLED' : kind === 'REJECT' ? 'REJECTED' : kind === 'CANCEL' ? 'CANCELED' : 'NEW';
    const text =
      kind === 'FILL'
        ? `${i % 2 === 0 ? 'entry' : 'target'} filled`
        : kind === 'ORDER'
          ? 'limit order accepted'
          : kind === 'ALGO'
            ? 'stop algo placed (MARK_PRICE)'
            : kind === 'CANCEL'
              ? 'unfilled entry cancelled at deadline'
              : 'rejected: INSUFFICIENT_MIN_NOTIONAL';
    return {
      ts: iso(-i * 47 * 1000),
      book: 'PAPER' as const,
      kind,
      symbol: seed.symbol,
      side: buy ? ('BUY' as const) : ('SELL' as const),
      qty: dec(0.004 + (i % 4) * 0.02, 4),
      price: dec(seed.base, 2),
      status,
      text,
    };
  });
  return { events: scenario.mode === 'empty' ? [] : events };
}

export function mockPlans() {
  return {
    plans: [
      {
        plan_id: 'plan_ab12cd34',
        decision_id: 'dec_9f31aa',
        meeting_id: 'mtg_20261220_1504_btcusdt',
        symbol: 'BTCUSDT',
        setup: 'S1' as SetupId,
        regime: 'TREND_UP' as Regime,
        direction: 'LONG' as Direction,
        state: 'ARMED' as const,
        book_states: [
          {
            book: 'PAPER' as const,
            state: 'ARMED' as const,
            protection_state: 'UNPROTECTED' as const,
            qty: '0.010',
            filled_qty: '0',
            avg_entry: '0',
            stop_price: '104200.00',
            divergence: null,
          },
        ],
        trigger: { type: 'CLOSE_ABOVE' as const, timeframe: '15m', price: '104700.00' },
        entry_zone: ['104600.00', '104700.00'] as [Decimal, Decimal],
        stop_loss: '104200.00',
        take_profits: [
          { r: 1, price: '105000.00', close_pct: 30 },
          { r: 2, price: '105400.00', close_pct: 30 },
        ],
        trail: { mode: 'ATR' as const, atr_mult: 2.5 },
        margin_pct: '25.0',
        leverage: 10,
        loss_at_stop_usdt: '5.00',
        valid_until: iso(42 * 60 * 1000),
        time_stop_bars: 8,
        confidence: 0.62,
        size_reason:
          'Entry-to-stop distance is 0.48% of price; at 25% of PAPER equity and 10x the notional is 0.010 BTC (1,046 USDT) which clears min_order_notional 50 USDT with 4.6x headroom. Weak funding tailwind keeps size at the lower half of the allowed band.',
        thesis:
          'Pullback into the 20/50 EMA cluster inside a 4h TREND_UP regime with order-flow delta positive for three consecutive 15m closes.',
        evidence: [
          { field: 'ema20_15m', value: '104512.40' },
          { field: 'aggressive_delta_15m', value: '182.4' },
          { field: 'funding_rate', value: '0.00010000' },
        ],
        critic_verdict: 'APPROVE' as const,
        critic_premortem:
          'Pre-mortem: the trade fails if the 104,600 shelf is swept and 104,200 breaks on a funding-driven long squeeze. Verified: loss_at_stop 5.00 USDT = 25% x 20.41 equity x 10x x 0.48%; liquidation at 94,100 is far beyond the stop, so the stop is reachable before liquidation.',
        revision_no: 0,
        created_at: iso(-11 * 60 * 1000),
        updated_at: iso(-9 * 60 * 1000),
      },
    ],
  };
}

/* ------------------------------------------------------------------ */
/* §6 Meetings & journal                                               */
/* ------------------------------------------------------------------ */

const ROLES = [
  'technical',
  'orderflow',
  'derivatives',
  'news',
  'position_manager',
  'reviewer',
  'bull',
  'bear',
  'head_trader',
  'critic',
] as const;

function transcriptFor(meetingId: string): TranscriptEntry[] {
  const entries: TranscriptEntry[] = [];
  let seq = 1;
  for (const role of ROLES.slice(0, 6)) {
    entries.push({
      seq: seq++,
      role,
      phase: 'REPORT',
      round: 0,
      at: iso(-14 * 60 * 1000 + seq * 900),
      summary:
        role === 'news'
          ? 'No news provider configured; reporting "no data" with event_block=false.'
          : role === 'reviewer'
            ? 'Base rate for (S1, BTCUSDT, TREND_UP): 34 closed trades, expectancy +0.14R.'
            : role === 'position_manager'
              ? 'Exposure 105.9% of equity across 3 positions; loss-at-stop -19.45 USDT; margin available 62.10 USDT.'
              : `${role} independent report: trend continuation favoured, invalidation below 104,200.`,
      payload: {
        role,
        pre_vote: role === 'news' ? 'NO_TRADE' : role === 'position_manager' ? null : 'LONG',
        confidence: Number((0.55 + seq * 0.02).toFixed(2)),
        cited_fields:
          role === 'technical'
            ? ['ema20_15m', 'ema50_15m', 'close_15m', 'rsi_15m']
            : role === 'orderflow'
              ? ['aggressive_delta_15m', 'depth_imbalance', 'force_orders_15m']
              : role === 'derivatives'
                ? ['funding_rate', 'open_interest_delta_1h', 'ls_ratio_top_traders']
                : ['context_package'],
        invalidation: 'violates if 15m closes below 104,200 with negative delta',
        ...(role === 'news' ? { event_block: false, block_reason: null, data_status: 'NO_PROVIDER' } : {}),
        ...(role === 'reviewer' ? { sample_size: 34, base_rate_r: 0.14 } : {}),
      },
    });
  }
  for (const role of ['bull', 'bear'] as const) {
    entries.push({
      seq: seq++,
      role,
      phase: 'DEBATE',
      round: 1,
      at: iso(-12 * 60 * 1000 + seq * 900),
      summary:
        role === 'bull'
          ? 'Strongest LONG case: higher-low sequence intact, funding still flat, spot premium positive.'
          : 'Strongest SHORT case: perp open interest rose into the highs while CVD flattened — an exhaustion signature.',
      payload: {
        role,
        round: 1,
        argument:
          role === 'bull'
            ? 'Three consecutive higher lows on 15m with rising volume; reclaim of the 20 EMA on the last close.'
            : 'Open interest +4.1% while price stalled; if 104,600 fails the book thins to 104,180.',
        rebuttal_to: role === 'bull' ? 'bear' : 'bull',
      },
    });
  }
  entries.push({
    seq: seq++,
    role: 'head_trader',
    phase: 'QUESTION',
    round: 1,
    at: iso(-11 * 60 * 1000),
    summary: 'Q: what invalidates the pullback thesis inside the next three 15m candles?',
    payload: { role: 'head_trader', questions: ['What invalidates inside 3 candles?', 'Is funding still flat?'] },
  });
  for (const role of ROLES.slice(0, 3)) {
    entries.push({
      seq: seq++,
      role,
      phase: 'DEBATE',
      round: 2,
      at: iso(-10 * 60 * 1000 + seq * 700),
      summary: `${role} answers: invalidation unchanged; stop held at 104,200; no evidence of a regime flip.`,
      payload: { role, round: 2, answer: 'invalidation confirmed at 104,200', confidence_shift: 0.02 },
    });
  }
  entries.push({
    seq: seq++,
    role: 'head_trader',
    phase: 'PLAN',
    round: 0,
    at: iso(-9 * 60 * 1000),
    summary: 'Plan authored: CLOSE_ABOVE 104,700 trigger, 25% margin at 10x, stop 104,200, TP1 +1R / TP2 +2R.',
    payload: {
      role: 'head_trader',
      plan: {
        direction: 'LONG',
        trigger: { type: 'CLOSE_ABOVE', timeframe: '15m', price: '104700.0' },
        entry_zone: ['104600.0', '104700.0'],
        stop_loss: '104200.0',
        take_profits: [
          { r: 1, price: '105000.0', close_pct: 30 },
          { r: 2, price: '105400.0', close_pct: 30 },
        ],
        margin_pct: 25.0,
        leverage: 10,
        loss_at_stop_usdt: '5.00',
      },
    },
  });
  entries.push({
    seq: seq++,
    role: 'critic',
    phase: 'PRE_MORTEM',
    round: 0,
    at: iso(-8.4 * 60 * 1000),
    summary: 'APPROVE after verifying notional, stop distance vs liquidation, R multiples and data timestamps.',
    payload: {
      role: 'critic',
      verdict: 'APPROVE',
      checked: {
        min_order_notional: '50.00 <= 1046.50 OK',
        loss_at_stop_usdt: '5.00 matches margin_pct x equity x leverage x stop distance',
        stop_vs_liquidation: '104,200 well above 94,100',
        data_age_seconds: 0.4,
      },
    },
  });
  void meetingId;
  return entries;
}

export function mockMeetings(): { meetings: MeetingView[] } {
  const mk = (
    id: string,
    symbol: string,
    setup: SetupId,
    status: string,
    decision: MeetingView['decision'],
    decisionReason: string,
  ): MeetingView => ({
    meeting_id: id,
    decision_id: `dec_${id.slice(-6)}`,
    symbol,
    setup,
    regime: 'TREND_UP',
    trigger_kind: 'SETUP_SIGNAL',
    trigger_timeframe: '15m',
    started_at: iso(-14 * 60 * 1000),
    deadline_at: iso(-4 * 60 * 1000),
    completed_at: iso(-8.4 * 60 * 1000),
    status,
    decision,
    decision_reason: decisionReason,
    plan_id: decision === 'LONG' ? 'plan_ab12cd34' : null,
    news_status: 'NO_PROVIDER',
    token_cost_usd: '0.0120',
    tokens_in: 12_412,
    tokens_out: 3_188,
    votes: [
      {
        role: 'technical',
        phase: 'PRE',
        direction: 'NO_TRADE',
        confidence: 0.51,
        changed_from_pre_vote: false,
        reason: 'pre: waiting for the retest to hold',
        at: iso(-13.5 * 60 * 1000),
      },
      {
        role: 'technical',
        phase: 'FINAL',
        direction: 'LONG',
        confidence: 0.7,
        changed_from_pre_vote: true,
        reason: 'retest held and the 20 EMA was reclaimed on the last close',
        at: iso(-8.6 * 60 * 1000),
      },
      {
        role: 'orderflow',
        phase: 'PRE',
        direction: 'LONG',
        confidence: 0.6,
        changed_from_pre_vote: false,
        reason: 'aggressive delta positive for three closes',
        at: iso(-13.4 * 60 * 1000),
      },
      {
        role: 'orderflow',
        phase: 'FINAL',
        direction: 'LONG',
        confidence: 0.66,
        changed_from_pre_vote: false,
        reason: 'delta held through the debate',
        at: iso(-8.6 * 60 * 1000),
      },
      {
        role: 'derivatives',
        phase: 'PRE',
        direction: 'LONG',
        confidence: 0.55,
        changed_from_pre_vote: false,
        reason: 'funding flat, OI rising with price',
        at: iso(-13.3 * 60 * 1000),
      },
      {
        role: 'derivatives',
        phase: 'FINAL',
        direction: 'SHORT',
        confidence: 0.52,
        changed_from_pre_vote: true,
        reason: 'bear rebuttal on OI/CVD divergence was not answered convincingly',
        at: iso(-8.5 * 60 * 1000),
      },
      {
        role: 'head_trader',
        phase: 'PRE',
        direction: 'LONG',
        confidence: 0.6,
        changed_from_pre_vote: false,
        reason: 'trend continuation with tight invalidation',
        at: iso(-13.2 * 60 * 1000),
      },
      {
        role: 'head_trader',
        phase: 'FINAL',
        direction: 'LONG',
        confidence: 0.62,
        changed_from_pre_vote: false,
        reason: '3/4 majority with Head Trader included',
        at: iso(-8.4 * 60 * 1000),
      },
    ],
    transcript: transcriptFor(id),
    rejected_reason: decision === 'NO_TRADE' ? 'Quorum not reached (2/4 including Head Trader)' : null,
  });

  const meetings: MeetingView[] = [
    mk('mtg_20261220_1504_btcusdt', 'BTCUSDT', 'S1', 'COMPLETED', 'LONG', '3/4 including Head Trader'),
    mk('mtg_20261220_1345_ethusdt', 'ETHUSDT', 'S2', 'COMPLETED', 'SHORT', '3/4 including Head Trader'),
    mk('mtg_20261220_1102_dogeusdt', 'DOGEUSDT', 'S4', 'REJECTED', 'NO_TRADE', 'Critic veto upheld after one revision'),
    mk('mtg_20261220_0930_xrpusdt', 'XRPUSDT', 'S3', 'EXPIRED', 'NO_TRADE', 'Meeting deadline exceeded — fail-closed'),
  ];
  return { meetings: scenario.mode === 'empty' ? [] : meetings };
}

export function mockMeeting(id: string): MeetingView {
  const { meetings } = mockMeetings();
  return meetings.find((m) => m.meeting_id === id) ?? meetings[0];
}

export function mockJournal(): { trades: JournalTrade[] } {
  const setups: SetupId[] = ['S0', 'S1', 'S2', 'S3', 'S4', 'AGENT'];
  const trades: JournalTrade[] = Array.from({ length: 12 }, (_, i) => {
    const seed = SYMBOLS[i % SYMBOLS.length];
    const win = i % 3 !== 0;
    const entry = seed.base * 0.995;
    const exit = win ? entry * 1.004 : entry * 0.998;
    return {
      id: 400 + i,
      book: 'PAPER' as const,
      symbol: seed.symbol,
      setup: setups[i % setups.length],
      side: i % 2 === 0 ? ('LONG' as const) : ('SHORT' as const),
      qty: dec(0.004 + (i % 4) * 0.02, 4),
      entry_price: dec(entry, 2),
      exit_price: dec(exit, 2),
      realized_pnl: dec(win ? 0.18 + (i % 5) * 0.21 : -(0.12 + (i % 4) * 0.17), 6),
      r_multiple: Number((win ? 1.1 + (i % 3) * 0.4 : -1.0).toFixed(2)),
      fees: dec(0.008 + (i % 3) * 0.003, 6),
      funding: dec((i % 4) * 0.0007, 6),
      opened_at: iso(-(i + 1) * 5.3 * 3600 * 1000),
      closed_at: iso(-(i + 1) * 4.1 * 3600 * 1000),
      close_reason: win ? 'TARGET' : i % 2 === 0 ? 'STOP' : 'TIME_STOP',
      review_note:
        i === 0
          ? 'Clean pullback entry; the trailing stop gave back 0.3R versus the channel exit.'
          : i === 3
            ? 'Stop filled 0.11% through the level on a gap; PAPER pessimistic sensitivity would have been -0.94R.'
            : null,
      plan_id: `plan_${(i + 21).toString(16)}ab12`,
      regime: seed.regime,
      mae_pct: -0.42 - (i % 3) * 0.1,
      mfe_pct: 0.61 + (i % 4) * 0.22,
    };
  });
  return { trades: scenario.mode === 'empty' ? [] : trades };
}

/* ------------------------------------------------------------------ */
/* §7 Performance & measurement                                        */
/* ------------------------------------------------------------------ */

export function mockPerformance(window: 'all' | '30d' | '7d' | 'today' = '30d'): PerformanceResponse {
  const equity = equityCurve.map((v, i) => ({
    ts: iso(-(equityCurve.length - i) * 30 * 60 * 1000),
    book: 'PAPER' as const,
    value: dec(v, 4),
  }));
  const shadow = equityCurve.map((v, i) => ({
    ts: iso(-(equityCurve.length - i) * 30 * 60 * 1000),
    book: 'SHADOW' as const,
    value: dec(10_000 + (v - EQUITY_START) * 41.2, 4),
  }));
  let peak = -Infinity;
  const drawdown = equityCurve.map((v, i) => {
    peak = Math.max(peak, v);
    return {
      ts: iso(-(equityCurve.length - i) * 30 * 60 * 1000),
      book: 'PAPER' as const,
      value: Number((((v - peak) / peak) * 100).toFixed(4)),
    };
  });
  return {
    window,
    series: { equity: [...equity, ...shadow], drawdown },
    books: [
      {
        book: 'PAPER',
        label: 'AI PAPER',
        net_pnl: '0.4100000000',
        fees: '0.0240000000',
        funding: '0.0011000000',
        ai_cost: '0.3000000000',
        trades: 12,
        sample_size_ok: false,
        win_rate: null,
        expectancy_r: null,
        profit_factor: null,
        sharpe: null,
        max_drawdown_pct: 0.83,
        avg_r: null,
      },
      {
        book: 'SHADOW',
        label: 'Code-only shadow',
        net_pnl: '145.9700000000',
        fees: '18.4000000000',
        funding: '2.1000000000',
        ai_cost: '0',
        trades: 41,
        sample_size_ok: true,
        win_rate: 0.561,
        expectancy_r: 0.12,
        profit_factor: 1.34,
        sharpe: 0.87,
        max_drawdown_pct: 6.2,
        avg_r: 0.11,
      },
    ],
    by_setup: [
      { setup: 'S0', ai: { net_pnl: '0', trades: 0, expectancy_r: null }, shadow: { net_pnl: '120.50', trades: 18, expectancy_r: 0.14 } },
      { setup: 'S1', ai: { net_pnl: '0.41', trades: 6, expectancy_r: null }, shadow: { net_pnl: '-30.00', trades: 9, expectancy_r: -0.08 } },
      { setup: 'S2', ai: { net_pnl: '-0.12', trades: 4, expectancy_r: null }, shadow: { net_pnl: '58.24', trades: 8, expectancy_r: 0.19 } },
      { setup: 'S3', ai: { net_pnl: '0', trades: 0, expectancy_r: null }, shadow: { net_pnl: '-11.70', trades: 4, expectancy_r: -0.11 } },
      { setup: 'S4', ai: { net_pnl: '0', trades: 0, expectancy_r: null }, shadow: { net_pnl: '8.93', trades: 2, expectancy_r: 0.06 } },
      { setup: 'AGENT', ai: { net_pnl: '0.18', trades: 2, expectancy_r: null }, shadow: { net_pnl: '0', trades: 0, expectancy_r: null } },
    ],
    by_symbol: SYMBOLS.slice(0, 5).map((s, i) => ({
      symbol: s.symbol,
      ai: { net_pnl: dec(i % 2 === 0 ? 0.24 : -0.11, 4), trades: 2 + i, expectancy_r: null },
      shadow: { net_pnl: dec(20 + i * 7.5, 2), trades: 6 + i, expectancy_r: Number((0.09 + i * 0.01).toFixed(3)) },
    })),
    by_regime: (['TREND_UP', 'TREND_DOWN', 'RANGE', 'SQUEEZE', 'SHOCK'] as Regime[]).map((r, i) => ({
      regime: r,
      ai: { net_pnl: dec(0.31 - i * 0.09, 4), trades: 1 + i, expectancy_r: null },
      shadow: { net_pnl: dec(60 - i * 22, 2), trades: 12 - i, expectancy_r: Number((0.16 - i * 0.05).toFixed(3)) },
    })),
    versus_shadow: { ai_net_pct: 2.05, shadow_net_pct: 1.1, verdict: 'AI ahead', sample_size_ok: false },
    versus_buy_hold: { symbol: 'BTCUSDT', buy_hold_pct: 3.2, ai_pct: 2.05, vol_matched: false },
  };
}

export function mockPlaybook(): PlaybookResponse {
  const setups: PlaybookResponse['setups'] = [
    { setup: 'S0', title: 'Core slow trend', regime: 'liquid coins', long_only: true, trigger: 'daily close breaks Donchian channels', benchmark_stop: 'trailing channel', risk_pct: 0.2, enabled: true, stats: { trades: 40, expectancy_r: 0.12, sample_size_ok: true } },
    { setup: 'S1', title: 'Pullback continuation', regime: 'TREND_UP / TREND_DOWN', long_only: false, trigger: 'retest of EMA20 inside an established trend holds on a 15m close', benchmark_stop: 'swing low / ATR 2.5', risk_pct: 0.5, enabled: true, stats: { trades: 9, expectancy_r: null, sample_size_ok: false } },
    { setup: 'S2', title: 'Range breakout', regime: 'SQUEEZE', long_only: false, trigger: 'close outside the 20-bar range with volume expansion', benchmark_stop: 'range mid / ATR 3.0', risk_pct: 0.5, enabled: true, stats: { trades: 8, expectancy_r: 0.19, sample_size_ok: false } },
    { setup: 'S3', title: 'Mean reversion', regime: 'RANGE', long_only: false, trigger: '2.5 sigma stretch from VWAP with rejection wick', benchmark_stop: 'VWAP + 0.5 ATR', risk_pct: 0.5, enabled: false, stats: { trades: 4, expectancy_r: -0.11, sample_size_ok: false } },
    { setup: 'S4', title: 'Crowding fade', regime: 'SHOCK', long_only: false, trigger: 'funding + OI percentile extreme with CVD divergence', benchmark_stop: 'ATR 3.5', risk_pct: 0.5, enabled: true, stats: { trades: 2, expectancy_r: null, sample_size_ok: false } },
  ];
  const challenger_rules: PlaybookResponse['challenger_rules'] = [
    {
      id: 'ch_8f21ab90',
      version: 3,
      status: 'PAPER_CHALLENGER',
      description: 'S1: require 15m aggressive delta > 0 and funding below the 60th percentile before arming the retest entry.',
      supporting_trades: 34,
      baseline_stats: { trades: 34, expectancy_r: 0.09, win_rate: 0.5, profit_factor: 1.11 },
      challenger_stats: { trades: 34, expectancy_r: 0.17, win_rate: 0.56, profit_factor: 1.42 },
      created_at: iso(-6 * 24 * 3600 * 1000),
      promoted_at: null,
      rolled_back_at: null,
    },
    {
      id: 'ch_1c77de02',
      version: 2,
      status: 'ROLLED_BACK',
      description: 'S2: skip breakouts whose 24h quote volume ranks below the 40th percentile.',
      supporting_trades: 31,
      baseline_stats: { trades: 31, expectancy_r: 0.19, win_rate: 0.55, profit_factor: 1.31 },
      challenger_stats: { trades: 31, expectancy_r: 0.04, win_rate: 0.45, profit_factor: 1.02 },
      created_at: iso(-21 * 24 * 3600 * 1000),
      promoted_at: null,
      rolled_back_at: iso(-9 * 24 * 3600 * 1000),
    },
  ];
  const review_observations: PlaybookResponse['review_observations'] = [
    { id: 'rv_71a2', created_at: iso(-2 * 3600 * 1000), scope: 'TRADE', plan_id: 'plan_ef56gh78', symbol: 'ETHUSDT', setup: 'S2', sample_size: 31, observation: 'Derivatives voter has been wrong on 4 of the last 5 SHORT calls when funding was below 0.01%; consider down-weighting its confidence in that bucket.' },
    { id: 'rv_70f9', created_at: iso(-26 * 3600 * 1000), scope: 'REJECTED_PLAN', plan_id: 'plan_zz99yy11', symbol: 'XRPUSDT', setup: 'S3', sample_size: 44, observation: 'Rejected S3 plans would have lost 0.8R on average across 44 samples — the Critic veto is adding value here.' },
    { id: 'rv_6fe1', created_at: iso(-3 * 24 * 3600 * 1000), scope: 'SETUP', plan_id: null, symbol: null, setup: 'S1', sample_size: 34, observation: 'Confidence bucket 0.6–0.8 realises a 0.58 win rate against 0.71 expected — calibration is over-confident by 0.13.' },
  ];
  const agent_scores: AgentScore[] = [
    { role: 'technical', trades: 31, correct: 19, accuracy: 0.613, brier: 0.212, confidence_bucket: '0.6-0.8' },
    { role: 'orderflow', trades: 31, correct: 17, accuracy: 0.548, brier: 0.238, confidence_bucket: '0.6-0.8' },
    { role: 'derivatives', trades: 31, correct: 14, accuracy: 0.452, brier: 0.271, confidence_bucket: '0.4-0.6' },
    { role: 'head_trader', trades: 31, correct: 20, accuracy: 0.645, brier: 0.204, confidence_bucket: '0.6-0.8' },
    { role: 'news', trades: 12, correct: 8, accuracy: 0.667, brier: 0.198, confidence_bucket: '0.4-0.6' },
    { role: 'bull', trades: 24, correct: 13, accuracy: 0.542, brier: 0.245, confidence_bucket: '0.4-0.6' },
    { role: 'bear', trades: 24, correct: 12, accuracy: 0.5, brier: 0.251, confidence_bucket: '0.4-0.6' },
    { role: 'critic', trades: 31, correct: 22, accuracy: 0.71, brier: 0.187, confidence_bucket: '0.8-1.0' },
  ];
  if (scenario.mode === 'empty') {
    return { setups, challenger_rules: [], review_observations: [], agent_scores: [] };
  }
  return { setups, challenger_rules, review_observations, agent_scores };
}

export function mockBacktestRuns(): { runs: BacktestRun[] } {
  const completed: BacktestRun = {
    run_id: 'bt_20261218_0912',
    status: 'COMPLETED',
    started_at: iso(-2 * 24 * 3600 * 1000),
    finished_at: iso(-2 * 24 * 3600 * 1000 + 428_000),
    setups: ['S0', 'S1'],
    symbols: ['BTCUSDT', 'ETHUSDT'],
    slippage_model: 'PROXY_SLIPPAGE',
    results: {
      windows: [
        { window: 'TRAIN', start: iso(-420 * 24 * 3600 * 1000), end: iso(-240 * 24 * 3600 * 1000), trades: 62, net_pnl: '812.40', expectancy_r: 0.17, max_drawdown_pct: 5.1, bootstrap: { expectancy_r_ci95: [0.04, 0.31], drawdown_ci95: [3.0, 7.4] } },
        { window: 'VALIDATION', start: iso(-240 * 24 * 3600 * 1000), end: iso(-180 * 24 * 3600 * 1000), trades: 21, net_pnl: '148.90', expectancy_r: 0.09, max_drawdown_pct: 6.4, bootstrap: { expectancy_r_ci95: [-0.12, 0.28], drawdown_ci95: [3.9, 9.1] } },
        { window: 'TEST', start: iso(-180 * 24 * 3600 * 1000), end: iso(-120 * 24 * 3600 * 1000), trades: 40, net_pnl: '236.10', expectancy_r: 0.11, max_drawdown_pct: 6.2, bootstrap: { expectancy_r_ci95: [-0.02, 0.24], drawdown_ci95: [3.1, 9.8] } },
      ],
      parameter_sets_tried: 24,
      overfitting_note:
        '24 parameter sets were evaluated across 3 walk-forward folds; the reported TEST window is the only out-of-sample measurement. With 24 tried sets the deflated expectancy is ~0.06R, so treat 0.11R as an upper bound.',
      oos_note:
        'Purged and embargoed walk-forward: 2 bars purged before each test fold and a 1-bar embargo after, so no label leaks across the boundary.',
      survivorship_note: 'point-in-time universe, delisted symbols included',
      buy_hold: { symbol: 'BTCUSDT', return_pct: 42.0, vol_matched: false },
    },
    error: null,
  };
  const running: BacktestRun = {
    run_id: 'bt_20261220_1540',
    status: 'RUNNING',
    started_at: iso(-4 * 60 * 1000),
    finished_at: null,
    setups: ['S2', 'S3', 'S4'],
    symbols: ['SOLUSDT', 'XRPUSDT'],
    slippage_model: 'PROXY_SLIPPAGE',
    results: null,
    error: null,
  };
  return { runs: scenario.mode === 'empty' ? [] : [running, completed] };
}

export function mockBacktestRun(id: string): BacktestRun {
  const { runs } = mockBacktestRuns();
  return runs.find((r) => r.run_id === id) ?? runs[0];
}

/* ------------------------------------------------------------------ */
/* §8 Settings & logs                                                  */
/* ------------------------------------------------------------------ */

export const MOCK_SETTINGS_VALUES: Record<string, string> = {
  NEELDESK_ENV: 'demo',
  INSTANCE_ID: 'nd-host-5f2a91c4',
  EXECUTION_MODE: 'MIRROR',
  ALLOW_LIVE: 'false',
  PAPER_START_BALANCE: '20.00',
  BENCHMARK_BALANCE: '10000',
  DISPLAY_TZ: 'Asia/Dhaka',
  MEETING_DEADLINE_SECONDS: '600',
  MAX_DEBATE_ROUNDS: '2',
  SAMPLE_SIZE_MIN_TRADES: '30',
  PAPER_LATENCY_MS: '150',
  PAPER_QUEUE_FACTOR: '1.0',
  PAPER_SENSITIVITY_MODE: 'BASE_CONSERVATIVE',
  SLIPPAGE_MODEL: 'PROXY_SLIPPAGE',
  STOP_WORKING_TYPE: 'MARK_PRICE',
  TARGET_WORKING_TYPE: 'CONTRACT_PRICE',
  LOGIN_RATE_LIMIT_PER_MINUTE: '10',
  NEWS_PROVIDER: '',
  MAX_DATA_AGE_SECONDS: '5',
  STALE_FEED_CEILING_SECONDS: '15',
  RISK_PCT_S0: '0.2',
  RISK_PCT_S1_S4: '0.5',
  TELEGRAM_ENABLED: 'false',
  DATABASE_URL: 'postgresql+asyncpg://neeldesk:••••••••@127.0.0.1:5432/neeldesk',
  BINANCE_API_KEY: '••••••••••••abcd',
  BINANCE_API_SECRET: '••••••••••••••••',
  OPENAI_API_KEY: '••••••••••••••••',
  TELEGRAM_BOT_TOKEN: '••••••••••••••••',
  DASHBOARD_PASSWORD_HASH: '••••••••••••••••',
};

export function mockSettings(): SettingsResponse {
  return {
    env: 'demo',
    values: scenario.mode === 'empty' ? {} : MOCK_SETTINGS_VALUES,
    secret_keys: ['BINANCE_API_KEY', 'BINANCE_API_SECRET', 'OPENAI_API_KEY', 'TELEGRAM_BOT_TOKEN', 'DASHBOARD_PASSWORD_HASH'],
    config_hash: 'c41f9a7e2d6b8a04f1c93e77b20d5a61',
    read_only_keys: ['NEELDESK_ENV', 'INSTANCE_ID', 'DATABASE_URL'],
  };
}

export function mockLogs(limit = 200): { entries: LogEntry[] } {
  const loggers = ['neeldesk.engine', 'neeldesk.execution.paper', 'neeldesk.agents.meeting', 'neeldesk.exchange.ws', 'neeldesk.api'];
  const levels = ['DEBUG', 'INFO', 'INFO', 'INFO', 'WARNING', 'ERROR'];
  const messages = [
    'fast loop tick: 8 symbols, 0 stale feeds',
    'PAPER entry filled 0.010 BTCUSDT @ 104650.00 (latency 150ms, book walk 2 levels)',
    'meeting mtg_20261220_1504_btcusdt: phase 1 reports received from 6 roles in 4.2s',
    'public ws reconnect attempt 1 scheduled in 500ms',
    'stop algo attached: ND_5f2a91c4_PAPER_ab12cd34_STOP_A1 trigger 104200.00 workingType MARK_PRICE',
    'critic veto on plan_zz99yy11: loss_at_stop_usdt 5.00 does not match stop distance x qty',
    'rest latency 88ms above the 80ms soft ceiling',
  ];
  const entries: LogEntry[] = Array.from({ length: Math.min(limit, 60) }, (_, i) => ({
    at: iso(-i * 23 * 1000),
    level: levels[i % levels.length],
    logger: loggers[i % loggers.length],
    message: messages[i % messages.length],
    context: i % 5 === 0 ? { symbol: SYMBOLS[i % SYMBOLS.length].symbol, latency_ms: 88 } : {},
  }));
  return { entries: scenario.mode === 'empty' ? [] : entries };
}

/* ------------------------------------------------------------------ */
/* Live-frame synthesis (mock WebSocket)                               */
/* ------------------------------------------------------------------ */

let tick = 0;

/** Deterministic drift so the mock "live" feed moves without being random per run. */
export function nextTick(): number {
  tick += 1;
  return tick;
}

export function mockTick(): number {
  return tick;
}

export function resetMockState(): void {
  tick = 0;
  scenario = { mode: 'ok', liveEnabled: false, authenticated: true };
}

export function mockAgents(): AgentsResponse {
  const now = Date.now();
  const iso = (agoSeconds: number) => new Date(now - agoSeconds * 1000).toISOString();
  const row = (
    role: string,
    name: string,
    job: string,
    over: Partial<AgentRow> = {},
  ): AgentRow => ({
    role,
    name,
    job,
    status: 'idle',
    task: null,
    symbol: null,
    meeting_id: null,
    busy_since: null,
    last_action: null,
    last_at: null,
    calls: 0,
    errors: 0,
    last_error: null,
    tokens_in: 0,
    tokens_out: 0,
    active_calls: 0,
    waiting_on: [],
    ...over,
  });
  const agents: AgentRow[] = [
    row('scanner', 'Scanner', 'Picks candidate symbols and setups', {
      last_action: 'Proposed BTCUSDT S1', last_at: iso(120), calls: 4,
    }),
    row('technical', 'Technical Analyst', 'Chart structure, indicators and a pre-vote', {
      status: 'working', task: 'technical on BTCUSDT', symbol: 'BTCUSDT', meeting_id: 'mtg_demo',
      busy_since: iso(6), active_calls: 1, calls: 3, tokens_in: 5200, tokens_out: 840,
      last_action: 'Pre-vote LONG (0.62)', last_at: iso(40),
    }),
    row('orderflow', 'Order-Flow Analyst', 'Depth, aggressive flow and liquidity', {
      status: 'working', task: 'orderflow on BTCUSDT', symbol: 'BTCUSDT', meeting_id: 'mtg_demo',
      busy_since: iso(5), active_calls: 1, calls: 3, last_action: 'Bids stacked below 97', last_at: iso(41),
    }),
    row('derivatives', 'Derivatives Analyst', 'Funding, open interest, basis', {
      last_action: 'Funding neutral, OI rising', last_at: iso(38), calls: 3,
    }),
    row('news', 'News Analyst', 'Headline and event risk; can block', {
      last_action: 'No news provider configured', last_at: iso(39), calls: 3,
    }),
    row('bull', 'Bull Advocate', 'Argues the strongest LONG case'),
    row('bear', 'Bear Advocate', 'Argues the strongest SHORT case'),
    row('head_trader', 'Head Trader', 'Deciding vote and trade plan', {
      status: 'waiting', task: 'Waiting for Bull Advocate, Bear Advocate', symbol: 'BTCUSDT',
      meeting_id: 'mtg_demo', busy_since: iso(4), waiting_on: ['bull', 'bear'],
      last_action: 'Final vote LONG', last_at: iso(300), calls: 2,
    }),
    row('critic', 'Critic', 'Pre-mortem and hard veto', {
      status: 'error', last_action: 'Failed: LLMError: timeout', last_at: iso(90),
      errors: 1, last_error: 'LLMError: timeout', calls: 1,
    }),
    row('position_manager', 'Position Manager', 'Exposure report and position management', {
      last_action: 'Flat, full margin available', last_at: iso(37), calls: 3,
    }),
    row('reviewer', 'Reviewer', 'Base rates and post-trade review', {
      last_action: 'No history for S1/BTCUSDT', last_at: iso(36), calls: 3,
    }),
  ];
  const events: AgentEvent[] = [
    { seq: 6, at: iso(5), role: 'orderflow', kind: 'start', text: 'Started: orderflow on BTCUSDT', symbol: 'BTCUSDT', meeting_id: 'mtg_demo' },
    { seq: 5, at: iso(6), role: 'technical', kind: 'start', text: 'Started: technical on BTCUSDT', symbol: 'BTCUSDT', meeting_id: 'mtg_demo' },
    { seq: 4, at: iso(40), role: 'technical', kind: 'note', text: 'Pre-vote LONG (0.62)', symbol: 'BTCUSDT', meeting_id: 'mtg_demo' },
    { seq: 3, at: iso(90), role: 'critic', kind: 'error', text: 'Failed: LLMError: timeout', symbol: 'ETHUSDT', meeting_id: 'mtg_prev' },
    { seq: 2, at: iso(300), role: 'head_trader', kind: 'done', text: 'Answered head trader vote on ETHUSDT', symbol: 'ETHUSDT', meeting_id: 'mtg_prev' },
    { seq: 1, at: iso(310), role: 'scanner', kind: 'note', text: 'Proposed ETHUSDT S2', symbol: 'ETHUSDT', meeting_id: 'mtg_prev' },
  ];
  return { as_of: new Date(now).toISOString(), working: 2, waiting: 1, agents, events };
}
