# NEELDESK — Master Engineering Plan (`PLAN.md`)

Autonomous Binance USDⓈ-M Futures Trading Agent (`PAPER` and `LIVE`) with Two-Speed Execution Loop, 11-Agent Trade Meeting, Code-Only Shadow Benchmark, Walk-Forward Backtester, and High-Density Web Terminal.

---

## 1. System Architecture Overview

NEELDESK is architected as a single, self-contained, native cross-platform application (Windows PowerShell 5.1/7+ and Ubuntu LTS Linux VPS, **zero Docker**) powered by **Python 3.12** (FastAPI, asyncio, Pydantic v2, SQLAlchemy 2.0 + asyncpg/psycopg, httpx, websockets, Decimal arithmetic) and a compiled **React 18 + TypeScript + Vite + Tailwind CSS + `lightweight-charts`** frontend served directly by the FastAPI process in production.

### Core Architectural Pillars
1. **Strict Environment & Host Allowlist Guard (`neeldesk.exchange.guard`)**:
   - Enforced at the lowest HTTP and WebSocket transport layer before any socket opens or packet leaves.
   - Maps `NEELDESK_ENV` (`prod`, `demo`, `testnet`, `test`) to explicit allowlists of REST and WebSocket hosts.
   - Any environment/host mismatch or unknown custom URL override in `.env` is immediately rejected.
   - When `NEELDESK_ENV != "prod"`, any mutating request (order placement, cancellation, algo order creation, leverage/margin modification) targeting a mainnet host (`fapi.binance.com`, `fstream.binance.com`) raises `HostSecurityViolationError`.
2. **Two-Speed Execution Loop (`neeldesk.engine`)**:
   - **Fast Loop (Deterministic Code, sub-second tick)**: Ingests routed WebSocket streams (`/public`, `/market`, `/private`), updates order books/candles/indicators, watches `ARMED` plans, checks spread/entry-zone/data-age, fires entries, manages `UNPROTECTED -> PROTECTION_PENDING -> PROTECTED -> EXITING` stop state machine, updates trailing stops, and runs the independent Kill Switch.
   - **Slow Loop (11-Agent AI Meeting, asynchronous)**: Triggered on 15m candle close setups (`S0`–`S4`) or `Scanner` proposals. Enforces a strict deadline (default 10m), parallel phase-1 analyst reports, max 2 debate rounds, 4-voter quorum (≥3 of 4 including Head Trader), Critic pre-mortem & single-revision veto gate, producing a validated `TradePlan` JSON object.
3. **Dual-Book `Executor` Architecture (`neeldesk.execution`)**:
   - `PaperExecutor` and `LiveExecutor` implement the unified `Executor` interface.
   - Supports **Mirror** (default: one AI decision sized as `margin_pct` of each active book's own equity and validated against each book's filters, logging any divergence) and **Independent** modes.
   - **Default State**: `PAPER` on (`20 USDT` configurable), `LIVE` off.
   - **LIVE Gate**: Requires `ALLOW_LIVE=true`, passing `preflight` (with self-test and matching config hash) within the last 24h, and authenticated UI confirmation displaying current PAPER evidence and full-balance risk warning.
4. **Full Agent Autonomy + Hard Technical Safety (`neeldesk.validation`)**:
   - No artificial caps on risk per trade, position size, leverage (up to exchange bracket max), exposure, or drawdown. Code **never clamps or resizes** agent parameters.
   - Central validator rejects only technically impossible or unsafe orders: exchange filter violations (`min_order_notional`, step/tick after floor rounding), insufficient available margin after serialized `MarginReservation`, stale data, wrong-side stop, or stop at/beyond liquidation price.
   - Every NEELDESK order/algo-order carries client ID `ND_<instance_id8>_<book>_<plan_short>_<role>_<seq>`. Foreign manual positions/orders (`FOREIGN`) are displayed and counted in exposure but never touched; symbols with foreign activity are skipped. If another NEELDESK `instance_id` is detected on the exchange, new entries are blocked and a CRITICAL alert is raised.

---

## 2. Repository Layout

```text
Neeldask/
├── PLAN.md                         # Master architecture & milestone plan
├── AGENTS.md                       # 11-agent specifications, contracts, prompts & meeting rules
├── DECISIONS.md                    # Architectural, API, math, and ambiguity decisions log
├── PROGRESS.md                     # Milestone tracking, test status, resume state
├── README.md                       # Copy-paste quick-starts for Windows PowerShell & Linux VPS
├── RUNBOOK.md                      # Production ops, security, backups, restore, VPS & IP guide
├── .env.example                    # Documented configuration template
├── .gitattributes                  # Cross-platform line-ending enforcement
├── .gitignore                      # Ignore rules
├── pyproject.toml                  # Python 3.12 package & dependency specification
├── uv.lock / requirements.lock     # Pinned reproducible Python lockfiles
├── neeldesk.ps1                    # Windows PowerShell 5.1 & 7 wrapper (no PS7-only syntax)
├── neeldesk.sh                     # Linux / POSIX shell wrapper
├── deploy/
│   ├── neeldesk.service            # Linux systemd unit with exponential backoff
│   ├── neeldesk-task.xml           # Windows Task Scheduler XML definition
│   └── Caddyfile.example           # Reverse proxy HTTPS configuration
├── .github/workflows/
│   └── ci.yml                      # Matrix CI for windows-latest and ubuntu-latest
├── src/neeldesk/
│   ├── __init__.py
│   ├── version.py
│   ├── config.py                   # Pydantic Settings, config hashing for preflight, override logger
│   ├── cli.py                      # Cross-platform CLI: setup, start, stop, restart, status, preflight, migrate, backup, restore, install-service, kill, test
│   ├── logging_setup.py            # Single-process rotating file logger + structured DB/WS log stream
│   ├── lock.py                     # PostgreSQL advisory lock + cross-platform PID lockfile
│   ├── db/
│   │   ├── engine.py               # Async SQLAlchemy engine (PostgreSQL 15+ / TimescaleDB optional + SQLite test adapter)
│   │   ├── models.py               # ORM models: books, plans, orders, algo_orders, positions, fills, meetings, votes, candles, reservations, preflight_runs, alerts, reviewer_rules, system_state
│   │   └── migrations.py           # Idempotent schema migration & TimescaleDB hypertable detector
│   ├── exchange/
│   │   ├── guard.py                # Per-environment REST/WS host allowlist & non-prod mainnet write blocker
│   │   ├── models.py               # Exchange filters (LOT_SIZE, MARKET_LOT_SIZE, MIN_NOTIONAL), brackets, client IDs
│   │   ├── rest.py                 # Binance USDⓈ-M REST + Algo Order API (/fapi/v1/algoOrder, etc.) + clock sync + 429/418/451 handlers
│   │   └── ws.py                   # Routed WebSocket manager (/public, /market, /private) + listenKey renewal
│   ├── data/
│   │   ├── indicators.py           # EMA, VWAP, RSI, MACD, ATR, Bollinger, ADX, Volume Profile, Market Structure
│   │   ├── regime.py               # 4h/1h Regime classifier (TREND_UP, TREND_DOWN, RANGE, SQUEEZE, SHOCK)
│   │   ├── chart_renderer.py       # Pure-Python PNG candlestick + indicator + plan zone renderer (zero C/system deps)
│   │   ├── scanner.py              # Universe filter (volume, spread, listing age) & setup candidate ranker
│   │   ├── news.py                 # Configurable RSS/API news provider with safe "no data" / fail-closed semantics
│   │   └── context.py              # Timestamped ContextPackage builder with data quality & min_order_notional
│   ├── strategies/
│   │   ├── setups.py               # S0 (Donchian multi-lookback), S1 (Pullback), S2 (Breakout), S3 (Reversion), S4 (Crowding)
│   │   ├── benchmark.py            # Code-only shadow book executor (10,000 USDT default, 0.2% S0 / 0.5% S1-S4 risk)
│   │   └── backtest.py             # Walk-forward backtester (point-in-time, funding, L2/PROXY_SLIPPAGE, bootstrap CIs)
│   ├── execution/
│   │   ├── validator.py            # Central order & plan validator (never resizes/clamps; checks min_notional, liq, stop side, margin)
│   │   ├── margin.py               # Serialized per-book MarginReservation manager
│   │   ├── state_machine.py        # Plan lifecycle (DETECTED->MEETING->ARMED->ENTERING->OPEN->CLOSED->REVIEWED) & Protection (UNPROTECTED->PROTECTION_PENDING->PROTECTED->EXITING)
│   │   ├── base.py                 # Abstract Executor interface
│   │   ├── paper.py                # Conservative PAPER executor (depth-walk latency, trade-through limits, gap stops, pessimistic/optimistic sensitivity)
│   │   ├── live.py                 # LIVE Binance executor with Algo Order stops/TPs/trailing
│   │   ├── reconcile.py            # Startup & continuous reconciliation (OURS, ORPHAN, FOREIGN, FOREIGN_INSTANCE)
│   │   └── kill_switch.py          # Independent persisted Kill Switch (CLOSING, FLAT_VERIFIED, FAILED_PROTECTED, FAILED_UNPROTECTED)
│   ├── agents/
│   │   ├── llm.py                  # OpenAI Responses API + Chat Completions fallback, reasoning effort detector, rate-limit priority queue, circuit breaker
│   │   ├── schemas.py              # Strict JSON Schemas & Pydantic models for all 11 agents and TradePlan
│   │   ├── prompts/                # Versioned prompt files for all 11 agents
│   │   ├── meeting.py              # 5-stage Trade Meeting orchestrator + Position Manager + Reviewer calibration & challenger logic
│   │   └── analytics.py            # Agent vote scoring, confidence calibration, rejected-plan tracking
│   ├── services/
│   │   ├── preflight.py            # Read-only preflight + deterministic safety self-test + config hash verification
│   │   ├── telegram.py             # Telegram alert dispatcher & whitelisted command bot (/status, /pause, /closeall)
│   │   └── backup.py               # Encrypted pg_dump backup, retention policy, and verified restore
│   └── api/
│       ├── auth.py                 # PBKDF2/Argon2 password hashing, rate-limited login, signed HttpOnly session cookies, re-auth verification
│       ├── app.py                  # FastAPI application, control endpoint (/internal/control/stop), WebSocket live broadcast, static SPA serving
│       └── routes.py               # REST endpoints for Desk, Scanner, Meetings, Journal, Performance, Playbook, Backtest, Settings, Modes, Kill Switch
├── frontend/
│   ├── package.json
│   ├── tsconfig.json
│   ├── vite.config.ts
│   ├── playwright.config.ts
│   ├── src/
│   │   ├── main.tsx
│   │   ├── App.tsx
│   │   ├── types/
│   │   ├── components/             # TopBar, LeftNav, CandleChart, DepthLadder, TradeTape, StrategyMatrix, ExecutionFeed, PositionsTable, SessionPnL, MeetingTranscript, ArmedPlans, LiveConfirmModal, KillSwitchModal
│   │   └── pages/                  # DeskPage, ScannerPage, MeetingsPage, JournalPage, PerformancePage, PlaybookPage, BacktestPage, SettingsPage, LoginPage
│   └── tests/
│       ├── unit/                   # Vitest unit & component tests
│       └── e2e/                    # Playwright 1920x1080 no-scroll density, states, and 390px mobile tests
└── tests/
    ├── conftest.py
    ├── test_guard_and_hosts.py
    ├── test_indicators_and_regime.py
    ├── test_setups_and_s0.py
    ├── test_validator_and_margin.py
    ├── test_protection_and_kill.py
    ├── test_paper_and_live_executor.py
    ├── test_reconcile_and_foreign.py
    ├── test_agents_and_meeting.py
    ├── test_shadow_and_backtest.py
    ├── test_modes_and_preflight.py
    └── test_cli_and_platform.py
```

---

## 3. Milestones & Verification Gates

1. **Milestone 1 — Skeleton, Database, Cross-Platform CLI & Setup Scripts**:
   - Config, logging, single-instance lock, DB models & migrations, `neeldesk` CLI, `neeldesk.ps1`, `neeldesk.sh`, `.env.example`.
2. **Milestone 2 — Data, Indicators, Regime, Scanner & Exchange Guard**:
   - Host allowlist guard, Binance REST/Algo/WS client, pure-Python PNG chart renderer, indicators, regime classifier, Scanner.
3. **Milestone 3 — Setups, State Machine, Validation & Protection**:
   - S0–S4 detectors, central validator, `min_order_notional` math, serialized `MarginReservation`, plan & protection state machines, Kill Switch.
4. **Milestone 4 — PAPER and LIVE Executors & Reconciliation**:
   - Conservative `PaperExecutor` (with sensitivity modes), `LiveExecutor` (Algo Order API), Mirror/Independent orchestrator, startup & runtime reconciliation (`OURS`, `ORPHAN`, `FOREIGN`, `FOREIGN_INSTANCE`).
5. **Milestone 5 — Code-Only Shadow Book & Walk-Forward Backtester**:
   - Shadow book (`BENCHMARK_BALANCE=10000`), point-in-time walk-forward backtester with purge/embargo, funding, L2/proxy slippage, and bootstrap confidence intervals.
6. **Milestone 6 — 11 Agents & Trade Meeting Orchestrator**:
   - OpenAI Responses/Chat client with reasoning-effort probe, priority queue, and circuit breaker; versioned prompts & strict schemas for all 11 roles; 5-stage meeting flow; Position Manager; Reviewer challenger system.
7. **Milestone 7 — High-Density Dashboard & Telegram Alerts**:
   - Full React/TypeScript/Tailwind/`lightweight-charts` UI with 1920×1080 zero-scroll Desk (9 live panels), 8 navigation views, authentication, LIVE re-auth modal, and Telegram `/status`, `/pause`, `/closeall`.
8. **Milestone 8 — Measurement, Failure/Safety/Playwright Tests, Security & Docs**:
   - Complete unit, failure, safety, platform, mode, Vitest, and Playwright E2E suites; `deploy/` service files; CI workflow; `README.md` and `RUNBOOK.md`.
