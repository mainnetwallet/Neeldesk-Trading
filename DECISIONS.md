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
    - WS allowlist: `{"demo-fstream.binance.com", "stream.binancefuture.com", "fstream.binancefuture.com", "dstream.binancefuture.com"}` (the first is the demo WS host named by the official USDⓈ-M general-info page, the second is the testnet stream host named by the official Market Streams page; the default stays `fstream.binancefuture.com`)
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
    - `POST /fapi/v1/algoOrder` (`algoType=CONDITIONAL`, `type` in `{"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT", "TRAILING_STOP_MARKET"}`, `clientAlgoId`, `symbol`, `side`, `positionSide="BOTH"`, `triggerPrice`, `workingType`, `reduceOnly="true"` / `closePosition="true"`; `TRAILING_STOP_MARKET` uses `activatePrice` + `callbackRate` (0.1-20), not `activationPrice`).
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
  3. `PRIVATE`: User Data Stream authenticated with `listenKey` (`ACCOUNT_UPDATE`, `ORDER_TRADE_UPDATE`, `ALGO_UPDATE`, `MARGIN_CALL`, `ACCOUNT_CONFIG_UPDATE`) (connects to `/private/ws?listenKey=<listenKey>&events=<E1>/<E2>` - the listenKey is a query parameter, per the official Important WebSocket Change Notice).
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

---

## 4. Data Layer, Indicator Mathematics & Rendering (Section 6 & 8)

### D-11: Bollinger Bands use population σ; width is a fraction, `_pct_` keys are percent
- **Decision**: `bollinger()` computes the **population** standard deviation (dividing by `n`), matching John Bollinger's own definition. `bollinger().width` is returned as a **fraction** — `(upper - lower) / middle` — while every bundle key carrying the `_pct_` suffix (`bb_width_pct_15m`, etc.) exposes the same quantity multiplied by 100. Both are documented in a unit table in the `compute_indicator_bundle` docstring, because the earlier mismatch (a fraction under a `_pct_` name) was a genuine defect caught in review.

### D-12: Wilder warm-up indices for RSI and ADX
- **Decision**: RSI's first defined value is at index `period` (14 for the default), seeded from exactly `period` real deltas. ADX's first defined value is at index `2 * period - 1`. Directional movement and true range are sliced to the same start index before Wilder smoothing, so DM[i] and TR[i] always describe the same bar. The original implementation prepended a phantom zero (seeding RSI one bar early) and paired each bar's DM with the previous bar's TR; both errors were caught by an independent exact-Fraction reference implementation in review and fixed.

### D-13: Fractal swing confirmation requires exactly `lookback` closed bars on each side
- **Decision**: bar `i` is a swing high when `high[i]` is strictly greater than the `lookback` highs before it and **greater than or equal to** the `lookback` highs after it (strict-before/non-strict-after, so a double top still registers). The right-hand comparison window is **always exactly `lookback` bars** and never grows to `lookback + 1` when the final bar is unclosed. Consequence: a confirmed swing is immutable — appending bars can only *add* swings, never delete one, so the swing set cannot flip when the live bar's `closed` flag toggles. `market_structure` inherits this guarantee.

### D-14: Regime, including SHOCK, is information and never a block
- **Decision**: `regime.py` has no veto, block, allow or approve path; `classify_regime` always returns a `RegimeResult`. With fewer than 60 4h bars or fewer than 60 1h bars it returns `data_ok=False` together with a best-effort label rather than raising or abstaining. It additionally filters malformed (non-`Bar`) entries instead of raising `AttributeError`, because the function is called from the meeting path where an exception would cost a decision.

### D-15: SHOCK percentile comparison is inclusive
- **Decision**: SHOCK triggers when the current 1h ATR% is **greater than or equal to** the configured percentile of the trailing distribution. The boundary is inclusive because SHOCK is a warning-only label: erring toward flagging a shock is the conservative direction, and it never blocks a trade.

### D-16: Scanner composite ranking formula
- **Decision**: the rank score is `0.40 × volume_score + 0.25 × atr_score + 0.20 × spread_score + 0.15 × trend_score`, where each component is percentile-normalised and clamped to `[0, 1]`. Ties break by 24h quote volume (descending) and then by symbol (ascending), which makes the ordering a **total order** and therefore deterministic and independent of input mapping order. The weights are configuration values (`SCANNER_WEIGHT_*`), and the rationale for each weight is recorded in the module docstring.

### D-17: Volume profile bucket assignment and value area growth
- **Decision**: each bar's **entire** volume is assigned to the single bucket containing its typical price `(high + low + close) / 3`. This preserves the POC clusters that make the profile useful; distributing volume across the bar's range was rejected because it smears the POC and makes the level unusable as a trade reference. The 70% value area grows outward from the POC one bucket at a time, always toward the heavier neighbour.

### D-18: Chart renderer bar cap
- **Decision**: the renderer draws at most approximately `plot_width / 2` bars (≈500 at 1280 px) to keep every candle at least two pixels wide. The cap is documented in the docstring and in the returned `ChartRenderResult.rendered_bars` field so a caller never silently believes it is seeing all 3000 bars. Every price accepted by the renderer is coerced through `to_decimal`, so a hand-built plan carrying plain `int`s renders instead of raising — a rendering failure must never take down the engine that is protecting a live position.

### D-19: PAPER mark price and the "no depth" flattening fallback
- **Decision**: the PAPER book's mark price is the order-book mid when a book exists, otherwise the last trade print. A marketable order with **no book at all is rejected** ("refusing to invent a PAPER fill"), because inventing a price would silently fabricate profit. The one exception is an *exit*: the kill switch and stop-failure path may close at the last known mark, because a flattening operation must terminate rather than spin forever while the operator believes the kill switch worked. That fallback is recorded on the fill as `synthetic: true`.

---

## 5. Cross-Platform & Verification Defects Found in End-to-End Testing

Each of these was found by a verification pass, reproduced, fixed at the source, and
covered by a regression test. They are recorded because the *reason* each occurred is a
category of mistake worth avoiding again.

### D-20: `psycopg` vs `asyncpg` connect options must never be conflated
- **Defect**: `create_engine` passed `connect_args={"server_settings": {}}`, which is an **asyncpg-only** option. `psycopg` v3 rejects it with `invalid connection option "server_settings"`, so *every* PostgreSQL connection failed.
- **Fix**: a single `_connect_args_for(target)` helper picks the correct spelling per driver (`application_name` for psycopg, `server_settings.application_name` for asyncpg). One function, so the two drivers cannot drift apart again.

### D-21: `NullPool` takes no pool sizing
- **Defect**: `create_engine(pool=False)` set `poolclass=NullPool` while still passing `pool_size`, which raises at construction. The CLI's short-lived probe path was therefore always broken.
- **Fix**: sizing arguments are only applied when a pooling class is actually used.

### D-22: raw `text()` statements need a SQLite `Decimal` adapter
- **Defect**: SQLAlchemy's ORM binds `Decimal` through its own `Numeric` type, but **raw** `text()` statements hand the value straight to `sqlite3`, which raises `Error binding parameter N: type 'decimal.Decimal' is not supported`. This broke `ensure_seed_rows`, and with it every fresh local start.
- **Fix**: `register_sqlite_adapters()` registers a stdlib `sqlite3` adapter that binds `Decimal` as its exact **string** form (never a float, so no precision is lost). It is a no-op on PostgreSQL and is idempotent.

### D-23: a missing voter is not an abstention
- **Decision**: **all four** voters must respond. The 3-of-4 rule then governs *agreement* among them. An earlier implementation accepted three replies as a quorum, which would let an unreachable analyst silently become an abstention — precisely the failure mode spec section 7.1 closes off. A missing voter now produces `FAILED` with a reason naming the role.

### D-24: a deadline that has already passed is an immediate timeout
- **Decision**: if `deadline_at` is in the past when a meeting starts, the meeting returns `TIMED_OUT` immediately with no plan. Clamping the remaining time to a small positive floor (as an earlier implementation did) let the meeting finish and hand the engine a plan built on a trigger that had already fired. A staleness check downstream would usually catch it, but the meeting itself must refuse.

### D-25: a missing Critic is `FAILED`, a vetoing Critic is `REJECTED`
- **Decision**: the two are distinguished in the persisted status, and the reason text says which. Operators need to tell "the desk said no" from "the desk could not decide", and conflating them hid a real availability problem. A driver-level bug — the stage-5 wrapper overwrote any more specific status with `REJECTED` — was fixed at the same time.

### D-26: the kill switch's audit helper must never raise
- **Decision**: `_describe` reads every position attribute through `getattr` with a default. The kill switch runs in an emergency; a partially-populated position object must not abort the flattening sequence halfway through and leave positions open.

### D-27: PAPER partial-target fills are recorded per target index
- **Defect**: without tracking which take-profit levels had already filled, a later bar still above an earlier target re-filled it, silently closing far more of the position than the benchmark rules allow — which flatters the shadow book.
- **Fix**: `ShadowPosition.filled_targets` records filled indices, so each level fills exactly once.

### D-28: a bar that spans both the stop and a target counts as a loss
- **Decision**: inside a single bar the stop is evaluated **before** the targets. Assuming the favourable outcome when both were possible is the classic way a backtest lies; the honest backtest takes the loss.

### D-29: Windows `PowerShell 5.1` compatibility is enforced, not hoped for
- **Decision**: `neeldesk.ps1` avoids every PowerShell 7-only construct (`&&`, `||`, `??`, the ternary operator, `-Parallel`), and `scripts/check_ps51.py` strips comments and quoted strings before asserting that none appear. Graceful stop uses a token-authenticated local HTTP endpoint rather than POSIX signals, so the same code path works on Windows and Linux. `tzdata` is a dependency because Windows ships no system time-zone database. Real PowerShell 5.1 execution is verified in CI on `windows-latest`; it cannot be verified on the Linux build host, and this document says so rather than claiming otherwise.

### D-30: `uv pip install` must use `--link-mode copy`
- **Defect**: `neeldesk setup` (and both CI install steps) called `uv pip install` with its default **hardlink** mode. A hardlink cannot span a filesystem boundary, so when the virtualenv and the uv cache live on different mounts — a tmpfs `/tmp`, a container bind mount, a separate volume — the install *appears* to succeed while creating **broken inodes**. `os.listdir` still lists the files, but `os.stat` and every import fail with `FileNotFoundError`.
- **Symptom**: `No module named pytest.__main__; 'pytest' is a package and cannot be directly executed`, with nothing pointing at the real cause. Reproduced by cloning the repo into `/tmp` (tmpfs) while the uv cache sat on the `/root` f2fs mount; the identical install worked when the clone was under `/root`.
- **Fix**: a single `_uv_pip_install_argv()` helper forces `--link-mode copy` for both the lockfile and the editable fallback path, and both CI install steps pass the same flag. `UV_LINK_MODE` is still honoured, so an operator on a single-filesystem host can opt back into hardlinks.
- **Why this is recorded**: the failure is invisible in `ls`, survives a reinstall, and produces an error message that names the wrong problem. That combination is worth a permanent note plus a regression test (`tests/test_cli_install.py`).

### D-31: the meeting is demand-driven; agents know the desk and can ask each other
- **Defect**: the classic meeting fires every role at every stage regardless of need — six reports at once (News even with no provider), ten debate calls, four votes — about 19 model calls before the plan, in bursts that hit the router's rate limits and the 503 path.
- **Decision**: `MEETING_MODE=dynamic` (default) runs `DynamicMeetingRunner`. News runs first and only when a provider exists; the three analysts report with at most `MEETING_MAX_PARALLEL` calls in flight; the Head Trader chairs and decides *vote now / consult / NO_TRADE*; Bull, Bear, Reviewer and Position Manager are called only when someone asks. Every agent's system prompt carries the live roster (how many agents, what each does, what to ask it) and the teamwork rules, so an agent can ask any available teammate and the teammate does the task and answers back.
- **What stays code, not choice**: the 3-of-4 quorum including the Head Trader, fail-closed on a missing voter / plan / Critic / failing news provider, the Critic's pre-mortem and single-revision veto, the deterministic `OrderValidator`, the deadline. An ask is a request for work and is answered in its own call; votes are cast in separate calls and counted by code, so no agent can order another to vote or bypass a gate.
- **Bounds** (so "fully dynamic" cannot run away): ask depth (`MEETING_MAX_ASK_DEPTH`), per-agent ask cap, a per-meeting call ceiling with 8 calls always reserved for votes/plan/critic, duplicate asks answered once, asks to oneself / an agent already waiting on the chain / the Scanner / the Critic / an unavailable agent are declined, and agents that hold a vote or the veto cannot be switched off.
- **Deliberate trade-off**: two analysts pre-voting NO_TRADE ends the meeting (`MEETING_EARLY_EXIT`). A flip after debate is theoretically possible in the classic protocol; the dynamic one gives that up to save the calls. Strictly fewer trades, never more risk. `classic` mode restores the old behaviour.
- **Related defect fixed**: `_make_strict` removed `$defs` before collecting them, so every nested object (`trigger`, `take_profits` items, and the new `asks`) reached the model as an empty `{}`. Definitions are now collected first.
- **Changes the preflight hash**: the prompt fingerprint now covers the teamwork rules and the roster, so a stored preflight result is invalidated and must be re-run before LIVE.

### D-32: an agent waits for a teammate for a bounded time, and the dashboard shows the wait
- **Defect**: in the dynamic desk an asker waited for its teammate with no limit other than the whole meeting deadline, so one slow or stuck teammate could burn the entire meeting (and end it as `NO_TRADE`) for an answer that was only optional. The Agents page also gave no sign that an agent was blocked on another: the asker showed `idle` while the teammate worked.
- **Decision**: every ask has its own timeout (`MEETING_ASK_TIMEOUT_SECONDS`, default 180). On expiry the ask is declined with the reason, the asker keeps its own report and the meeting continues. The meeting deadline is checked first, so it still ends the meeting exactly as before. The tracker gained a `waiting` status with `waiting_on`, set when an ask starts and always cleared in a `finally`.
- **What did not change**: no gate, quorum, veto or prompt. The system prompts and teamwork rules are untouched, so the prompt fingerprint and any stored preflight result stay valid.

### D-33: an account-level risk governor above the per-plan validator
- **Defect**: every check in `OrderValidator` is about one plan. Nothing looked at the account: drawdown was measured and charted but never acted on, so after a bad run the desk could keep opening positions (up to the margin available) until the balance was gone, and there was no cap on how many positions or how much combined stop-loss risk could be open.
- **Decision**: `RiskGovernor` (daily loss limit, drawdown halt that lifts itself and re-bases the peak, loss-streak pause with fees counted, max open positions, max combined open risk). It is checked in `FastLoop._enter_book` before the validator, and meetings are not started while every enabled book is blocked. All limits are settings (`RISK_*`), `0` disables a check, and they are per book.
- **What it cannot do, on purpose**: it never closes, reduces or modifies anything that is already open. A governor that force-closed positions could itself cause the losses it exists to prevent; open positions stay with the Position Manager, protection and the kill switch.
- **Defaults** are deliberately loose enough not to bite a normal day (10% daily, 25% drawdown, 4 losses in a row, 3 positions, 6% open risk) and can be tightened per deployment.
- **Changes the preflight hash**: the limits are safety-relevant settings, so they are part of `config_hash()`. A stored preflight is invalidated and must be re-run before LIVE can take entries again.
- **Known gaps**: state is in memory (a restart resets the day and the streak), and the loss streak has no LIVE feed yet.

### D-34: agents know PAPER from LIVE, and PAPER may explore
- **Defect**: PAPER meetings almost always ended `NO_TRADE`. A demo book is thin, derivatives positioning data was missing, and two such analysts are enough to end a meeting, so the PAPER book produced no evidence.
- **Decision**: every agent is told the trading mode. `PAPER_MEETING_POLICY=explore` (default) lowers the PAPER quorum to the Head Trader plus one analyst (with more voters for than against), lets an analyst with no data abstain, and tells agents to take a well-defined trade. LIVE is unchanged, and anything not clearly PAPER is treated as LIVE.
- **Boundary**: a plan made under `explore` carries `paper_only` and `FastLoop._enter_book` refuses it on any other book. Validator, risk governor and Critic gate are untouched.
- **Changes the preflight hash**: the LIVE mode block is part of every LIVE prompt.

### D-35: real public market data for demo PAPER
- **Defect**: demo-fapi has an unrepresentative book, serves no `/futures/data/*`, and its prices are not the real market's.
- **Decision**: with `ALLOW_LIVE=false` in demo/testnet, market data is read from `fapi.binance.com` / `fstream.binance.com`. This is an exception to D-05's per-environment allowlist, kept narrow: a separate guard allows only unsigned `GET` on a fixed path list and the public/market streams, the client holds no credentials, and the process-wide guard and account client are unchanged. Never used with `ALLOW_LIVE=true`, so a demo-exchange LIVE book always sees demo prices. `MARKET_DATA_SOURCE=exchange` turns it off.
