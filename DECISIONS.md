# NEELDESK — Engineering & Architectural Decisions (`DECISIONS.md`)

Every design choice, external API verification, mathematical definition, cross-platform compatibility decision, and resolution of potential prompt ambiguity is recorded here.

---

## 1. Cross-Platform Stack & Event Loop Decisions (Section 3 & 3.1)

### D-01: Database Driver & Async ORM (`psycopg` v3 + `asyncpg` + SQLAlchemy 2.0)
- **Context**: Must work natively on both Windows (PowerShell 5.1/7, where Python defaults to `ProactorEventLoop` or `SelectorEventLoop`) and Linux VPS without POSIX-only assumptions.
- **Decision**: Use **SQLAlchemy 2.0 Async** (`sqlalchemy.ext.asyncio`) with **`psycopg[binary]` (v3)** and **`asyncpg`** support for PostgreSQL 15+, plus **`aiosqlite`** for zero-external-dependency unit test execution when `TEST_DATABASE_URL` is not pointing to a live PostgreSQL instance (and full PostgreSQL test coverage against a temporary database when `TEST_DATABASE_URL` is set or local PostgreSQL is running).
- **TimescaleDB**: Detected dynamically via `SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb'`. If installed and enabled, `candles` and `equity_snapshots` are converted to hypertables via `create_hypertable(..., if_not_exists => TRUE)`. If absent, standard B-Tree indexed `(symbol, timeframe, open_time)` PostgreSQL tables are used with zero functional differences.

### D-02: HTTP & WebSocket Client Libraries (`httpx` + `websockets`)
- **Context**: Must run cleanly on Windows `asyncio` event loops and Linux without C-compile failures or POSIX signals.
- **Decision**: Use `httpx.AsyncClient` for REST calls (Binance USDⓈ-M API, OpenAI API, Telegram API, RSS/News feeds) and `websockets` for Binance routed WebSocket streams and internal control/live-UI streams. Both are pure-Python/wheel-distributed and verified on Windows and Linux.

### D-03: Pure-Python Chart Renderer (Zero System Libraries)
- **Context**: Section 3.1 requires: *"Chart images for the agents are rendered by a pure-Python library with no system packages."*
- **Decision**: Implement `src/neeldesk/data/chart_renderer.py` using a custom pure-Python rasterizer + `zlib`/`struct` PNG encoder (with optional `Pillow` enhancement if installed, but zero C/system library requirement). Renders multi-panel OHLCV candlesticks, EMA20/EMA50/VWAP overlays, Bollinger Bands, entry zone bands, stop-loss/take-profit lines, and volume bars directly to valid PNG bytes and Base64 data URLs for multimodal LLM consumption.

### D-04: Graceful Shutdown & Single-Instance Locking Without POSIX Signals
- **Context**: Windows does not support `loop.add_signal_handler` or `fcntl`.
- **Decision**:
  1. **Graceful Stop**: `neeldesk stop` sends an authenticated local POST request to `http://127.0.0.1:<PORT>/api/internal/control/stop` using a locally generated runtime token stored in `.neeldesk.runtime.json` (restricted permissions). This cleanly triggers FastAPI/engine shutdown on both Windows and Linux without POSIX signals.
  2. **Single-Instance Lock**: Combines a PostgreSQL session-level advisory lock (`pg_try_advisory_lock(78696976)`) on the active database connection with a cross-platform lockfile (`.neeldesk.lock`) containing `{pid, instance_id, started_at}` verified via cross-platform process existence check (`psutil` / OS task list). If either lock is held, a second `neeldesk start` refuses to run with a clear exit code.

---

## 2. Binance USDⓈ-M Futures API & Host Allowlist Decisions (Sections 0, 2, 8.1, 11)

### D-05: Per-Environment REST & WebSocket Host Allowlist
- **Context**: Section 0 mandates strict code-level host allowlisting by `NEELDESK_ENV` (`prod`, `demo`, `testnet`) so that no real-money order can ever be placed during building or testing, and URL overrides from `.env` cannot bypass the check.
- **Decision**:
  - `prod`:
    - REST allowlist: `{"fapi.binance.com"}`
    - WS allowlist: `{"fstream.binance.com"}`
  - `demo`:
    - REST allowlist: `{"demo-fapi.binance.com", "testnet.binancefuture.com"}`
    - WS allowlist: `{"fstream.binancefuture.com", "dstream.binancefuture.com"}`
  - `testnet`:
    - REST allowlist: `{"testnet.binancefuture.com", "demo-fapi.binance.com"}`
    - WS allowlist: `{"fstream.binancefuture.com"}`
  - **Enforcement**: Every REST and WebSocket request parses `urllib.parse.urlparse(url).hostname` and checks:
    1. Hostname must be in the active `NEELDESK_ENV` allowlist (unknown/custom hosts are rejected immediately).
    2. When `NEELDESK_ENV != "prod"`, any request to `fapi.binance.com` or `fstream.binance.com`—even if someone attempts to force it via URL override—is rejected, and specifically any order-placing, order-cancelling, algo-order, or leverage/margin-changing method (`POST`, `PUT`, `DELETE` on `/fapi/v1/order`, `/fapi/v1/algoOrder`, `/fapi/v1/batchOrders`, `/fapi/v1/allOpenOrders`, `/fapi/v1/algoOpenOrders`, `/fapi/v1/leverage`, `/fapi/v1/marginType`, `/fapi/v1/positionMargin`) is hard-blocked before any network I/O.

### D-06: Binance USDⓈ-M Algo Order API Verification & Trigger Price Choice
- **Context**: Section 11 specifies using the Algo Order API for conditional stops, take-profits, and trailing stops, and requires verifying endpoints and choosing trigger price type (`MARK_PRICE` vs `CONTRACT_PRICE`).
- **Verification & Decision**:
  - Verified Binance USDⓈ-M Conditional Algo Order endpoints:
    - `POST /fapi/v1/algoOrder` (`algoType=CONDITIONAL`, `type` in `{"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT", "TRAILING_STOP_MARKET"}`, `clientAlgoId`, `symbol`, `side`, `positionSide="BOTH"`, `triggerPrice` / `stopPrice`, `workingType`, `reduceOnly="true"` / `closePosition="true"`).
    - `GET /fapi/v1/algoOrder` (query single by `algoId` or `clientAlgoId`).
    - `DELETE /fapi/v1/algoOrder` (cancel single by `algoId` or `clientAlgoId`).
    - `GET /fapi/v1/openAlgoOrders` (list open conditional algo orders).
    - `GET /fapi/v1/allAlgoOrders` (query conditional algo order history).
    - `DELETE /fapi/v1/algoOpenOrders` (cancel all open algo orders for `symbol`).
  - **Demo/Testnet Note**: On Binance Futures Demo/Testnet (`demo-fapi.binance.com` / `testnet.binancefuture.com`), conditional algo endpoints (`/fapi/v1/algoOrder`) may return HTTP 404 or unsupported error codes depending on testnet deployment state. In `LiveExecutor`, `/fapi/v1/algoOrder` is the primary conditional order interface; tests cover full `/fapi/v1/algoOrder` lifecycle and `ALGO_UPDATE` WebSocket events via deterministic exchange mocks and demo verification.
  - **Trigger Price Type (`workingType`)**:
    - **Stop-Loss (`STOP_MARKET`)**: Uses `workingType="MARK_PRICE"` to prevent manipulative single-wick last-price scam wicks on thin books from prematurely stopping out valid positions, and because liquidation is governed by Mark Price.
    - **Take-Profit (`TAKE_PROFIT_MARKET`) & Trailing Stop (`TRAILING_STOP_MARKET`)**: Uses `workingType="CONTRACT_PRICE"` (last traded price) by default so profit targets trigger as soon as real trades print at the target level, configurable per plan.

### D-07: Routed WebSocket Endpoints (`/public`, `/market`, `/private`)
- **Context**: Section 11 mandates separate WebSocket connections for the three routed categories (`wss://<host>/public/...`, `wss://<host>/market/...`, `wss://<host>/private/...`) and forbids mixing streams from different categories on one connection.
- **Decision**: `RoutedWebSocketManager` maintains three strictly isolated connection pools:
  1. `PUBLIC`: `bookTicker`, `depth@100ms` / `depth20@100ms` (connects to `/public/ws` or `/public/stream?streams=...`).
  2. `MARKET`: `aggTrade`, `markPrice@1s`, `kline_<interval>`, `ticker`, `forceOrder` (connects to `/market/ws` or `/market/stream?streams=...`).
  3. `PRIVATE`: User Data Stream authenticated with `listenKey` (`ACCOUNT_UPDATE`, `ORDER_TRADE_UPDATE`, `ALGO_UPDATE`, `MARGIN_CALL`, `ACCOUNT_CONFIG_UPDATE`) (connects to `/private/ws/<listenKey>`).
  - Attempting to subscribe a stream to the wrong category raises `WebSocketCategoryMismatchError`.

---

## 3. PAPER Fill Model & Financial Math (Sections 6, 8.1, 10, 11)

### D-08: Conservative PAPER Fill Model & Sensitivity Modes
- **Context**: Section 11 requires a conservative PAPER fill model with simulated latency, L2 book walk, trade-through limit fills, stop gap handling, real maker/taker fees, funding accrual, and pessimistic/optimistic sensitivity reporting.
- **Decision**:
  1. **Marketable Orders (`MARKET`, triggered `STOP_MARKET`)**:
     - Wait `PAPER_LATENCY_MS` (default `150` ms) from trigger timestamp, take the snapshot of the L2 order book at `t + latency`, and walk the available levels (`asks` for BUY, `bids` for SELL) to compute volume-weighted average execution price. If L2 depth is thinner than order quantity, remaining quantity fills at worst visible level plus an impact penalty (`max(tick_size, 5 bps * excess_ratio)`).
  2. **Limit Orders (`LIMIT`, `LIMIT_TOUCH`)**:
     - **A touch (`high == limit_price` or `low == limit_price`) is never enough.** A BUY limit at $P$ fills only when `aggTrade` prints strictly below $P$ (`trade_price < P`) or when cumulative volume printed at $P$ after order arrival exceeds estimated queue ahead (`queue_ahead_qty = visible_level_qty_at_arrival * queue_factor`, default `queue_factor = 1.0`). Partial fills occur proportionally to volume printed beyond the queue.
  3. **Stop Orders & Price Gaps**:
     - Trigger on `MARK_PRICE` (matching `LiveExecutor`). Once triggered, execute as a marketable order walking the current book; if price gapped past `stop_loss` (e.g., candle opened or trade printed 2% past stop), the fill occurs at the gapped book prices—never artificially capped at `stop_loss`.
  4. **Sensitivity Modes (`OPTIMISTIC`, `BASE_CONSERVATIVE`, `PESSIMISTIC`)**:
     - `BASE_CONSERVATIVE`: 150ms latency, 100% queue ahead, standard book walk.
     - `PESSIMISTIC`: 350ms latency, 150% queue ahead, +2 bps extra adverse slippage per marketable fill.
     - `OPTIMISTIC`: 50ms latency, 30% queue ahead, top-of-book fill when depth suffices.
     - Every PAPER fill records its baseline fill price alongside simulated `pessimistic_pnl` and `optimistic_pnl` deltas so the Performance page displays exact fill-model sensitivity.

### D-09: Minimum Order Size & Partial Target Splitting (Section 8.1)
- **Decision**:
  - From `/fapi/v1/exchangeInfo`, for each symbol we extract `tick_size` (`PRICE_FILTER.tickSize`), `step_size` (`LOT_SIZE.stepSize`), `min_qty` (`max(LOT_SIZE.minQty, MARKET_LOT_SIZE.minQty)`), and `min_notional` (`MIN_NOTIONAL.notional`).
  - At current reference price $P$:
    $$\text{raw\_min\_qty} = \max\left(\text{min\_qty},\ \frac{\text{min\_notional}}{P}\right)$$
    $$\text{valid\_min\_qty} = \left\lceil \frac{\text{raw\_min\_qty}}{\text{step\_size}} \right\rceil \times \text{step\_size}$$
    $$\text{min\_order\_notional} = \text{valid\_min\_qty} \times P$$
    $$\text{min\_margin} = \frac{\text{min\_order\_notional}}{\text{leverage}}$$
  - When validating a `TradePlan`:
    - Total quantity $Q = \left\lfloor \frac{\text{equity} \times (\text{margin\_pct}/100) \times \text{leverage}}{P \times \text{step\_size}} \right\rfloor \times \text{step\_size}$.
    - If $Q < \text{valid\_min\_qty}$ or $Q \times P < \text{min\_notional}$, the validator **rejects** the plan (`INSUFFICIENT_MIN_NOTIONAL`) and **never rounds $Q$ up**.
    - For partial `take_profits`: each partial leg $q_i = \lfloor (Q \times \text{close\_pct}_i / 100) / \text{step\_size} \rfloor \times \text{step\_size}$ and the remainder $Q - \sum q_i$ are checked against `valid_min_qty`. As required by Section 8.1 (*"Partial targets and the remainder must each be valid orders; if the position is too small to split, use a single exit"*), when $Q \ge \text{valid\_min\_qty}$ but splitting into partial targets would make a leg or the remainder smaller than `valid_min_qty`, the executor collapses the exit into a single 100% target/trail exit without altering total position size $Q$.

### D-10: Strategy Ambiguity Resolutions (Section 6 & Section 16)
- **S0 Multi-Lookback Donchian Sizing**:
  - Lookbacks $L \in \{5, 10, 20, 30, 60, 90, 150, 250, 360\}$ completed daily candles.
  - For each lookback $N \in L$: Upper channel $U_N = \max(\text{High}_{t-N \dots t-1})$, Exit channel $E_N = \min(\text{Low}_{t-M \dots t-1})$ where $M = \text{round}(N/2)$.
  - Lookback $N$ transitions to `IN_TREND = 1` when $\text{Close}_{t} > U_N$ (strictly above) and remains `1` until $\text{Close}_{t} < E_N$ (strictly below).
  - Active share $w = \frac{1}{|L|} \sum_{N \in L} \mathbb{I}(\text{IN\_TREND}_N)$.
  - Active stop for S0 is the highest exit channel among active lookbacks,ratcheted upward so **the stop never moves down**: $\text{Stop}_t = \max(\text{Stop}_{t-1}, \max_{N \text{ active}} E_N)$.
- **Setup Tagging (`setup` vs `AGENT`)**:
  - Per Section 6: *"`setup` names a signal only when the trade follows that signal's direction, otherwise it is `AGENT`."* Enforced both in `HeadTrader` instructions and in code validation.
