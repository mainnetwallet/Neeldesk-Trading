/**
 * NEELDESK — TypeScript mirror of `docs/API_CONTRACT.md` (v1).
 *
 * THE CONTRACT IS THE AUTHORITY. Every shape below is transcribed from it verbatim;
 * do not invent fields here. Anything the dashboard needs that the contract does not
 * expose must be reported as an ambiguity rather than invented client-side.
 */

/* ------------------------------------------------------------------ */
/* §1 Conventions                                                      */
/* ------------------------------------------------------------------ */

export type Book = 'PAPER' | 'LIVE';

/** Money and every other decimal figure is a decimal-safe STRING. Never parse to float for math. */
export type Decimal = string;

/** ISO-8601 UTC timestamp with trailing `Z`. */
export type ISODate = string;

export type Direction = 'LONG' | 'SHORT';
export type SetupId = 'S0' | 'S1' | 'S2' | 'S3' | 'S4' | 'AGENT';
export type Regime = 'TREND_UP' | 'TREND_DOWN' | 'RANGE' | 'SQUEEZE' | 'SHOCK';
export type PlanState =
  | 'DETECTED'
  | 'MEETING'
  | 'ARMED'
  | 'ENTERING'
  | 'OPEN'
  | 'CLOSED'
  | 'REVIEWED'
  | 'REJECTED'
  | 'EXPIRED'
  | 'INVALIDATED';
export type ProtectionState =
  | 'UNPROTECTED'
  | 'PROTECTION_PENDING'
  | 'PROTECTED'
  | 'EXITING';
export type KillSwitchState =
  | 'IDLE'
  | 'CLOSING'
  | 'FLAT_VERIFIED'
  | 'FAILED_PROTECTED'
  | 'FAILED_UNPROTECTED';

export type ExecutionMode = 'MIRROR' | 'INDEPENDENT';

export interface DataQuality {
  as_of: ISODate;
  age_seconds: number;
  /** age_seconds > configured max. When true the panel must grey out and show the age. */
  stale: boolean;
}

/** §1: non-2xx always returns `{error, message}`. */
export interface ApiErrorBody {
  error: string;
  message: string;
}

/** `/api/live/gate` failures carry gate checks alongside the error. */
export interface GateCheck {
  id: string;
  ok: boolean;
  detail: string;
}

export interface LiveGateErrorBody extends ApiErrorBody {
  error: 'live_gate';
  checks?: GateCheck[];
}

/* ------------------------------------------------------------------ */
/* §2 Authentication                                                   */
/* ------------------------------------------------------------------ */

export interface HealthResponse {
  ok: boolean;
  version: string;
  env: string;
  uptime_seconds: number;
}

export interface LoginResponse {
  ok: boolean;
  user: string;
  expires_at: ISODate;
}

export interface SessionResponse {
  authenticated: boolean;
  user: string | null;
  expires_at: ISODate | null;
  /** While in the future, LIVE toggle / settings writes / kill-switch reset are permitted. */
  reauth_until: ISODate | null;
}

export interface ReauthResponse {
  ok: boolean;
  reauth_until: ISODate;
}

/* ------------------------------------------------------------------ */
/* §3 System status & mode switches                                    */
/* ------------------------------------------------------------------ */

export type FeedName = 'public' | 'market' | 'private' | 'rest';

export interface FeedState {
  connected: boolean;
  latency_ms: number;
  age_seconds: number;
  stale: boolean;
}

export interface BookState {
  book: Book;
  enabled: boolean;
  equity: Decimal;
  cash: Decimal;
  unrealized: Decimal;
  realized_today: Decimal;
  day_pnl: Decimal;
  drawdown_pct: number;
  peak_equity: Decimal;
  fees_paid: Decimal;
  funding_paid: Decimal;
  margin_used: Decimal;
  open_positions: number;
}

export type AlertLevel = 'INFO' | 'WARNING' | 'CRITICAL';

export interface AlertItem {
  id: number;
  at: ISODate;
  level: AlertLevel;
  code: string;
  message: string;
  book: Book | null;
  context?: Record<string, unknown> | null;
  acknowledged_at?: ISODate | null;
}

export interface PreflightInfo {
  passed: boolean;
  at: ISODate | null;
  config_hash: string | null;
  hash_matches: boolean;
  valid_hours: number;
}

export interface KillSwitchInfo {
  state: KillSwitchState;
  run_id: string | null;
  since: ISODate | null;
  detail: Record<string, unknown> | null;
}

export interface AiInfo {
  model: string;
  api_surface: string;
  reasoning_effort: string;
  queue_depth: number;
  circuit_breaker_open: boolean;
  tokens_today: number;
  cost_today_usd: Decimal;
}

export interface StatusResponse {
  env: string;
  instance_id: string;
  code_version: string;
  execution_mode: ExecutionMode;
  server_time: ISODate;
  /** All dashboard clocks render in this zone. */
  display_tz: string;
  uptime_seconds: number;
  allow_live: boolean;
  /** Why LIVE is unavailable; surfaced in the LIVE switch tooltip. */
  live_block_reason: string | null;
  preflight: PreflightInfo;
  kill_switch: KillSwitchInfo;
  feeds: Record<FeedName, FeedState>;
  books: BookState[];
  alerts: AlertItem[];
  ai: AiInfo;
}

export interface BooksResponse {
  books: BookState[];
}

export interface BookToggleResponse {
  ok: boolean;
  book: Book;
  enabled: boolean;
  warning?: string;
}

export interface PaperEvidence {
  closed_trades: number;
  sample_size_ok: boolean;
  /** null until sample size reaches 30 closed trades — render `n/a`. */
  expectancy_r: number | null;
  win_rate: number | null;
  profit_factor: number | null;
  net_pnl: Decimal;
  since: ISODate;
}

export interface LiveGateResponse {
  allow_live: boolean;
  preflight_ok: boolean;
  preflight_at: ISODate | null;
  preflight_hash_matches: boolean;
  reauth_ok: boolean;
  checks: GateCheck[];
  paper_evidence: PaperEvidence;
}

export interface KillSwitchPostResponse {
  ok: boolean;
  run_id: string;
  state: KillSwitchState;
}

export interface KillSwitchGetResponse extends KillSwitchInfo {}

export interface OkResponse {
  ok: boolean;
}

export interface ExecutionModeResponse {
  ok: boolean;
  mode: ExecutionMode;
}

/* ------------------------------------------------------------------ */
/* §4 Market data                                                      */
/* ------------------------------------------------------------------ */

export interface StripItem {
  symbol: string;
  last: Decimal;
  change_pct_24h: number;
  mark_price: Decimal;
  funding_rate: Decimal;
  quote_volume_24h: Decimal;
  spread_bps: number;
  /** Per-symbol staleness dot source. */
  quality: DataQuality;
}

export interface MarketStripResponse {
  as_of: ISODate;
  items: StripItem[];
}

export interface Candle {
  time: ISODate;
  open: Decimal;
  high: Decimal;
  low: Decimal;
  close: Decimal;
  volume: Decimal;
}

export interface OverlayPoint {
  time: ISODate;
  value: Decimal;
}

export interface BollingerOverlay {
  upper: OverlayPoint[];
  middle: OverlayPoint[];
  lower: OverlayPoint[];
}

export interface ChartOverlays {
  ema20: OverlayPoint[];
  ema50: OverlayPoint[];
  vwap: OverlayPoint[];
  bollinger?: BollingerOverlay;
}

export type MarkerType = 'ENTRY' | 'EXIT' | 'STOP' | 'TARGET';

export interface ChartMarker {
  time: ISODate;
  type: MarkerType;
  side: Direction;
  price: Decimal;
  label: string;
  qty?: Decimal;
}

export interface TakeProfitLevel {
  r: number;
  price: Decimal;
  close_pct: number;
}

export interface PlanTrigger {
  type: 'CLOSE_ABOVE' | 'CLOSE_BELOW' | 'LIMIT_TOUCH' | 'STOP_ENTRY' | 'MARKET';
  timeframe: string;
  price: Decimal;
}

export interface ChartPlanView {
  plan_id: string;
  state: PlanState;
  direction: Direction;
  entry_zone: [Decimal, Decimal];
  stop_loss: Decimal;
  take_profits: TakeProfitLevel[];
  trigger: PlanTrigger;
}

export interface ChartHeadline {
  label: string;
  book: Book;
  value: Decimal;
  unit: string;
}

export interface ChartResponse {
  symbol: string;
  timeframe: string;
  regime: Regime;
  candles: Candle[];
  overlays: ChartOverlays;
  markers: ChartMarker[];
  plan: ChartPlanView | null;
  headline: ChartHeadline | null;
  quality: DataQuality;
  /** Only on "older candles" pages: false once the exchange has no earlier history. */
  has_more?: boolean;
}

export interface DepthLevel {
  price: Decimal;
  qty: Decimal;
  /** Cumulative quantity from the top of book. */
  total: Decimal;
}

export interface DepthResponse {
  symbol: string;
  as_of: ISODate;
  spread: Decimal;
  spread_bps: number;
  bids: DepthLevel[];
  asks: DepthLevel[];
  quality: DataQuality;
}

export interface TapePrint {
  ts: ISODate;
  price: Decimal;
  qty: Decimal;
  side: 'BUY' | 'SELL';
  is_maker: boolean;
}

export interface TapeResponse {
  symbol: string;
  prints: TapePrint[];
  quality?: DataQuality;
}

export interface ScannerItem {
  rank: number;
  symbol: string;
  quote_volume_24h: Decimal;
  spread_bps: number;
  listing_days: number;
  regime: Regime;
  atr_pct_14: number;
  signals_today: SetupId[];
  min_order_notional: Decimal;
  min_margin_at_1x: Decimal;
  last: Decimal;
  notes: string;
}

export interface ScannerResponse {
  as_of: ISODate;
  universe_size: number;
  items: ScannerItem[];
}

export type MatrixState = 'ACTIVE' | 'IDLE' | 'PAUSED' | 'DISABLED' | string;

export interface StrategyMatrixRow {
  setup: SetupId;
  state: MatrixState;
  signals_today: number;
  /** Code-only shadow book result (always decimal string). */
  shadow_net_pnl: Decimal | null;
  /** AI book result; null when the setup has no AI trades yet. */
  ai_net_pnl: Decimal | null;
  sparkline: Decimal[];
  open_shadow_positions: number;
  open_ai_positions: number;
  /** true for S0 / AGENT rows, which the contract requires listed apart from S1–S4. */
  separate: boolean;
}

export interface StrategyMatrixResponse {
  rows: StrategyMatrixRow[];
}

/* ------------------------------------------------------------------ */
/* §5 Plans, positions, orders, fills                                  */
/* ------------------------------------------------------------------ */

export interface BookPlanState {
  book: Book;
  state: PlanState;
  protection_state: ProtectionState;
  qty: Decimal;
  filled_qty: Decimal;
  avg_entry: Decimal;
  stop_price: Decimal;
  /** Non-null when PAPER and LIVE executions diverge in MIRROR mode. */
  divergence: string | null;
}

export interface PlanEvidence {
  field: string;
  value: string;
}

export interface PlanView {
  plan_id: string;
  decision_id: string;
  meeting_id: string;
  symbol: string;
  setup: SetupId;
  regime: Regime;
  direction: Direction;
  state: PlanState;
  book_states: BookPlanState[];
  trigger: PlanTrigger;
  entry_zone: [Decimal, Decimal];
  stop_loss: Decimal;
  take_profits: TakeProfitLevel[];
  trail: { mode: 'ATR' | 'CHANNEL' | 'NONE'; atr_mult: number };
  margin_pct: Decimal;
  leverage: number;
  loss_at_stop_usdt: Decimal;
  valid_until: ISODate;
  time_stop_bars: number;
  confidence: number;
  size_reason: string;
  thesis: string;
  evidence: PlanEvidence[];
  critic_verdict: 'APPROVE' | 'VETO';
  critic_premortem: string;
  revision_no: number;
  created_at: ISODate;
  updated_at: ISODate;
}

export interface PlansResponse {
  plans: PlanView[];
}

export interface PositionRow {
  id: number;
  book: Book;
  symbol: string;
  plan_id: string | null;
  side: Direction;
  qty: Decimal;
  entry_price: Decimal;
  mark_price: Decimal;
  unrealized_pnl: Decimal;
  return_pct: number;
  leverage: number;
  isolated_margin: Decimal;
  stop_price: Decimal | null;
  liquidation_price: Decimal | null;
  protection_state: ProtectionState;
  realized_pnl: Decimal;
  fees_paid: Decimal;
  funding_paid: Decimal;
  exposure_pct: number;
  opened_at: ISODate;
  closed_at: ISODate | null;
  close_reason: string | null;
  /** Foreign manual positions are displayed and counted but never touched. */
  is_foreign: boolean;
  loss_at_stop: Decimal;
}

export interface PositionTotals {
  unrealized: Decimal;
  realized_today: Decimal;
  margin_used: Decimal;
  loss_at_stop: Decimal;
  exposure_pct: number;
}

export interface PositionsResponse {
  positions: PositionRow[];
  totals: PositionTotals;
}

export interface OrderRow {
  order_id: string;
  client_order_id: string;
  book: Book;
  symbol: string;
  side: 'BUY' | 'SELL';
  order_type: string;
  role: string;
  qty: Decimal;
  price: Decimal | null;
  stop_price: Decimal | null;
  reduce_only: boolean;
  status: string;
  filled_qty: Decimal;
  avg_price: Decimal | null;
  created_at: ISODate;
  reject_reason: string | null;
}

export interface OrdersResponse {
  orders: OrderRow[];
}

export interface AlgoOrderRow {
  client_algo_id: string;
  exchange_algo_id: string | null;
  book: Book;
  symbol: string;
  order_type: string;
  side: 'BUY' | 'SELL';
  trigger_price: Decimal;
  working_type: string;
  qty: Decimal;
  close_position: boolean;
  reduce_only: boolean;
  status: string;
  triggered_at: ISODate | null;
  created_at: ISODate;
}

export interface AlgoOrdersResponse {
  algo_orders: AlgoOrderRow[];
}

export interface FillRow {
  id: number;
  book: Book;
  symbol: string;
  plan_id: string | null;
  side: 'BUY' | 'SELL';
  qty: Decimal;
  price: Decimal;
  fee: Decimal;
  realized_pnl: Decimal;
  is_maker: boolean;
  role: string;
  ts: ISODate;
  /** PAPER fill-model sensitivity tag (OPTIMISTIC | BASE_CONSERVATIVE | PESSIMISTIC). */
  sensitivity?: string | null;
}

export interface FillsResponse {
  fills: FillRow[];
}

export type ExecutionKind = 'FILL' | 'ORDER' | 'CANCEL' | 'REJECT' | 'ALGO';

export interface ExecutionEvent {
  ts: ISODate;
  book: Book;
  kind: ExecutionKind;
  symbol: string;
  side: 'BUY' | 'SELL';
  qty: Decimal;
  price: Decimal | null;
  status: string;
  text: string;
}

export interface ExecutionFeedResponse {
  events: ExecutionEvent[];
}

/* ------------------------------------------------------------------ */
/* §6 Meetings & journal                                               */
/* ------------------------------------------------------------------ */

export type MeetingStatus =
  | 'RUNNING'
  | 'COMPLETED'
  | 'REJECTED'
  | 'EXPIRED'
  | 'ABORTED'
  | string;

export type MeetingPhase = 'REPORT' | 'DEBATE' | 'QUESTION' | 'VOTE' | 'PLAN' | 'PRE_MORTEM' | string;

export interface MeetingVote {
  role: string;
  phase: 'PRE' | 'FINAL' | string;
  direction: Direction | 'NO_TRADE';
  confidence: number;
  changed_from_pre_vote: boolean;
  reason: string;
  at: ISODate;
}

export interface TranscriptEntry {
  seq: number;
  role: string;
  phase: MeetingPhase;
  round: number;
  at: ISODate;
  summary: string;
  payload: Record<string, unknown>;
}

export interface MeetingView {
  meeting_id: string;
  decision_id: string;
  symbol: string;
  setup: SetupId;
  regime: Regime;
  trigger_kind: string;
  trigger_timeframe: string;
  started_at: ISODate;
  deadline_at: ISODate;
  completed_at: ISODate | null;
  status: MeetingStatus;
  decision: Direction | 'NO_TRADE' | null;
  decision_reason: string | null;
  plan_id: string | null;
  news_status: 'OK' | 'NO_PROVIDER' | 'PROVIDER_ERROR' | string;
  token_cost_usd: Decimal;
  tokens_in: number;
  tokens_out: number;
  votes: MeetingVote[];
  transcript: TranscriptEntry[];
  rejected_reason: string | null;
}

export interface MeetingsResponse {
  meetings: MeetingView[];
}

/** §6: closed positions with realised PnL, R multiple, fees, funding, review note. */
export interface JournalTrade {
  id: number | string;
  book: Book;
  symbol: string;
  setup: SetupId;
  side: Direction;
  qty: Decimal;
  entry_price: Decimal;
  exit_price: Decimal;
  realized_pnl: Decimal;
  r_multiple: number | null;
  fees: Decimal;
  funding: Decimal;
  opened_at: ISODate;
  closed_at: ISODate;
  close_reason: string | null;
  review_note: string | null;
  plan_id: string | null;
  regime?: Regime | null;
  mae_pct?: number | null;
  mfe_pct?: number | null;
}

export interface JournalResponse {
  trades: JournalTrade[];
}

/* ------------------------------------------------------------------ */
/* §7 Performance & measurement                                        */
/* ------------------------------------------------------------------ */

export type PerfWindow = 'all' | '30d' | '7d' | 'today';

export interface SeriesPoint {
  ts: ISODate;
  book: Book | 'SHADOW';
  value: Decimal;
}

export interface DrawdownPoint {
  ts: ISODate;
  book: Book | 'SHADOW';
  value: number;
}

export interface PerfBook {
  book: Book | 'SHADOW';
  label: string;
  net_pnl: Decimal;
  fees: Decimal;
  funding: Decimal;
  ai_cost: Decimal;
  trades: number;
  sample_size_ok: boolean;
  win_rate: number | null;
  expectancy_r: number | null;
  profit_factor: number | null;
  sharpe: number | null;
  max_drawdown_pct: number | null;
  avg_r: number | null;
}

export interface PerfBucket {
  setup?: SetupId;
  symbol?: string;
  regime?: Regime;
  ai?: { net_pnl: Decimal; trades: number; expectancy_r: number | null };
  shadow?: { net_pnl: Decimal; trades: number; expectancy_r: number | null };
}

export interface PerformanceResponse {
  window: PerfWindow;
  series: { equity: SeriesPoint[]; drawdown: DrawdownPoint[] };
  books: PerfBook[];
  by_setup: PerfBucket[];
  by_symbol: PerfBucket[];
  by_regime: PerfBucket[];
  versus_shadow: { ai_net_pct: number; shadow_net_pct: number; verdict: string; sample_size_ok: boolean };
  versus_buy_hold: { symbol: string; buy_hold_pct: number; ai_pct: number; vol_matched: boolean };
}

export interface PlaybookStats {
  trades: number;
  expectancy_r: number | null;
  sample_size_ok: boolean;
}

export interface PlaybookSetup {
  setup: SetupId;
  title: string;
  regime: string;
  long_only: boolean;
  trigger: string;
  benchmark_stop: string;
  risk_pct: number;
  enabled: boolean;
  stats: PlaybookStats;
}

export interface ChallengerRule {
  id: string;
  version: number;
  status: 'PAPER_CHALLENGER' | 'PROMOTED' | 'ROLLED_BACK' | string;
  description: string;
  supporting_trades: number;
  baseline_stats: Record<string, unknown>;
  challenger_stats: Record<string, unknown>;
  created_at: ISODate;
  promoted_at: ISODate | null;
  rolled_back_at: ISODate | null;
}

export interface ReviewObservation {
  id: string;
  created_at: ISODate;
  scope: string;
  plan_id: string | null;
  symbol: string | null;
  setup: SetupId | null;
  sample_size: number;
  observation: string;
}

export interface AgentScore {
  role: string;
  trades: number;
  correct: number;
  accuracy: number | null;
  brier: number | null;
  confidence_bucket: string;
}

export interface PlaybookResponse {
  setups: PlaybookSetup[];
  challenger_rules: ChallengerRule[];
  review_observations: ReviewObservation[];
  agent_scores: AgentScore[];
}

export interface BacktestRunRequest {
  setups: SetupId[];
  symbols: string[];
  start_date: string;
  end_date: string;
  train_days: number;
  validation_days: number;
  test_days: number;
  step_days: number;
  slippage_model: 'PROXY_SLIPPAGE' | 'L2' | string;
  risk_pct: number;
  balance: Decimal;
}

export interface BootstrapCI {
  expectancy_r_ci95: [number, number];
  drawdown_ci95: [number, number];
}

export interface BacktestWindow {
  window: 'TRAIN' | 'VALIDATION' | 'TEST' | string;
  start: ISODate;
  end: ISODate;
  trades: number;
  net_pnl: Decimal;
  expectancy_r: number | null;
  max_drawdown_pct: number | null;
  bootstrap: BootstrapCI;
}

export interface BacktestResults {
  windows: BacktestWindow[];
  parameter_sets_tried: number;
  overfitting_note: string;
  oos_note: string;
  survivorship_note: string;
  buy_hold: { symbol: string; return_pct: number; vol_matched: boolean };
}

export interface BacktestRun {
  run_id: string;
  status: 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'FAILED' | string;
  started_at: ISODate | null;
  finished_at: ISODate | null;
  setups: SetupId[];
  symbols: string[];
  slippage_model: string;
  results: BacktestResults | null;
  error: string | null;
}

export interface BacktestRunsResponse {
  runs: BacktestRun[];
}

export interface BacktestRunPostResponse {
  run_id: string;
  status: string;
}

/* ------------------------------------------------------------------ */
/* §8 Settings & logs                                                  */
/* ------------------------------------------------------------------ */

export interface SettingsResponse {
  env: string;
  values: Record<string, string>;
  secret_keys: string[];
  config_hash: string;
  read_only_keys: string[];
}

export interface SettingsPutResponse {
  ok: boolean;
  changed: string[];
  config_hash: string;
  preflight_invalidated: boolean;
}

export type LogLevel = 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR' | 'CRITICAL' | string;

export interface LogEntry {
  at: ISODate;
  level: LogLevel;
  logger: string;
  message: string;
  context: Record<string, unknown>;
}

export interface LogsResponse {
  entries: LogEntry[];
}

export interface AlertsResponse {
  alerts: AlertItem[];
}

/* ------------------------------------------------------------------ */
/* §9 Live WebSocket                                                   */
/* ------------------------------------------------------------------ */

export type LiveChannelName =
  | 'status'
  | 'market'
  | 'positions'
  | 'orders'
  | 'fills'
  | 'meetings'
  | 'logs'
  | `depth:${string}`
  | `tape:${string}`
  | `chart:${string}:${string}`;

export interface WsSubscribeFrame {
  type: 'subscribe';
  channels: string[];
}

export interface WsUnsubscribeFrame {
  type: 'unsubscribe';
  channels: string[];
}

export interface WsPingFrame {
  type: 'ping';
}

export type WsClientFrame = WsSubscribeFrame | WsUnsubscribeFrame | WsPingFrame;

export interface WsStatusFrame {
  type: 'status';
  data: StatusResponse;
}
export interface WsMarketFrame {
  type: 'market';
  data: MarketStripResponse;
}
export interface WsPositionsFrame {
  type: 'positions';
  data: PositionsResponse;
}
export interface WsOrdersFrame {
  type: 'orders';
  data: OrdersResponse;
}
export interface WsFillsFrame {
  type: 'fills';
  data: FillsResponse;
}
export interface WsExecutionFrame {
  type: 'execution';
  data: ExecutionFeedResponse;
}
export interface WsMeetingFrame {
  type: 'meeting';
  data: MeetingView;
}
export interface WsLogsFrame {
  type: 'logs';
  data: LogsResponse;
}
export interface WsDepthFrame {
  type: 'depth';
  symbol: string;
  data: DepthResponse;
}
export interface WsTapeFrame {
  type: 'tape';
  symbol: string;
  data: TapeResponse;
}
export interface WsChartFrame {
  type: 'chart';
  symbol: string;
  timeframe: string;
  data: Partial<ChartResponse> & { quality?: DataQuality };
}
export interface WsPongFrame {
  type: 'pong';
  data: { server_time: ISODate };
}
export interface WsErrorFrame {
  type: 'error';
  data: { code: string; message: string };
}

export type WsServerFrame =
  | WsStatusFrame
  | WsMarketFrame
  | WsPositionsFrame
  | WsOrdersFrame
  | WsFillsFrame
  | WsExecutionFrame
  | WsMeetingFrame
  | WsLogsFrame
  | WsDepthFrame
  | WsTapeFrame
  | WsChartFrame
  | WsPongFrame
  | WsErrorFrame;

/* ------------------------------------------------------------------ */
/* UI-only helpers                                                     */
/* ------------------------------------------------------------------ */

/** Explicit lifecycle state every panel/page must render. */
export type LoadState = 'loading' | 'ready' | 'empty' | 'error';

export interface AsyncResource<T> {
  state: LoadState;
  data: T | null;
  error: string | null;
  /** Server-side freshness of the payload, when the contract supplies `quality`. */
  quality: DataQuality | null;
}

/* ------------------------------------------------------------------ */
/* Agents (live activity)                                              */
/* ------------------------------------------------------------------ */

export type AgentStatus = 'idle' | 'working' | 'waiting' | 'error';

export interface AgentRow {
  role: string;
  name: string;
  job: string;
  status: AgentStatus;
  /** What the agent is working on right now; null when idle. */
  task: string | null;
  symbol: string | null;
  meeting_id: string | null;
  busy_since: ISODate | null;
  last_action: string | null;
  last_at: ISODate | null;
  calls: number;
  errors: number;
  last_error: string | null;
  tokens_in: number;
  tokens_out: number;
  active_calls: number;
  /** Roles this agent asked a question and is waiting on; empty unless `status` is `waiting`. */
  waiting_on: string[];
}

export interface AgentEvent {
  seq: number;
  at: ISODate;
  role: string;
  kind: 'start' | 'done' | 'error' | 'note' | string;
  text: string;
  symbol: string | null;
  meeting_id: string | null;
}

/** `GET /api/agents`: the roster and a newest-first activity feed. */
export interface AgentsResponse {
  as_of: ISODate;
  working: number;
  /** Agents blocked on a teammate's answer. */
  waiting: number;
  agents: AgentRow[];
  events: AgentEvent[];
}
