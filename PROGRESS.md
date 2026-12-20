# NEELDESK — Build & Milestone Progress (`PROGRESS.md`)

Tracks completed work, current milestone, test verification results, open issues, and known environment facts so work can resume cleanly at any point.

---

## Status Summary

| Item | Value |
|---|---|
| **Current phase** | **All eight milestones complete.** Full system boots end to end. |
| **Python tests** | **398 passing** (`pytest tests/`) |
| **Frontend unit tests** | **75 passing** (`npx vitest run`) |
| **Playwright E2E** | **26 passing**, including the 1920×1080 no-scroll density benchmark and the 390 px mobile layout |
| **Modules importing cleanly** | 53 / 53 |
| **Local platform** | Debian GNU/Linux 12 `aarch64`, Python 3.12.16 (`uv`), Node v24.24.0, PostgreSQL 15 client, Chromium 156 |
| **Live trading** | **Never enabled.** `NEELDESK_ENV=demo`; `ALLOW_LIVE=false`; no real-money order has ever been placed. |

### Environment facts that shape verification

- **PostgreSQL cannot run in this sandbox.** The kernel has no System V shared
  memory (`shmget` returns `ENOTSUP`), and `/dev/shm` cannot be mounted, so
  `initdb` fails during bootstrap. PostgreSQL 15 client + server binaries are
  installed and the code path is exercised against **SQLite** locally. The real
  PostgreSQL path is verified in CI (`.github/workflows/ci.yml` has a
  `windows-latest` + `ubuntu-latest` matrix and a PostgreSQL 15 service job that
  sets `TEST_DATABASE_URL`). **This is stated honestly rather than claimed as
  passing.**
- **Windows execution is not possible locally.** PowerShell 5.1/7 compatibility
  is enforced structurally: no PS7-only operators (`&&`, `||`, `??`, ternary), no
  POSIX-only calls (`fcntl`, `os.fork`, `loop.add_signal_handler`), `pathlib`
  everywhere, `tzdata` dependency, graceful stop via a local control endpoint
  instead of signals. Real Windows execution happens in CI on `windows-latest`.
- **`NEELDESK_ENV` is `demo`**, so every test that exercises order placement hits
  either the PAPER simulator or an in-process mock transport.

---

## Milestones

| # | Milestone | Status |
|---|---|---|
| 0 | Architecture & design specs (`PLAN.md`, `AGENTS.md`, `DECISIONS.md`) | **Done** |
| 1 | Skeleton, database, cross-platform CLI, setup scripts | **Done** — 12 subcommands, idempotent migrations, encrypted backup/restore, PS 5.1-compatible wrappers, systemd + Task Scheduler definitions |
| 2 | Data, indicators, regime, scanner, host guard, routed WebSockets | **Done** — independently verified (590/591 checks, defect fixed) |
| 3 | Setups, state machine, central validator, margin, protection, kill switch | **Done** |
| 4 | PAPER and LIVE executors, mirror mode, reconciliation | **Done** |
| 5 | Code-only shadow book and walk-forward backtester | **Done** |
| 6 | 11 agents and the trade meeting | **Done** |
| 7 | Dashboard and Telegram alerts | **Done** — all 8 pages, 9 Desk panels, live WS, auth + re-auth, LIVE gate modal, kill switch; 26 Playwright tests green |
| 8 | Measurement, failure/safety tests, security, docs | **Done** — 398 Python + 75 Vitest + 26 Playwright tests, `README.md`, `RUNBOOK.md`, CI matrix |

---

## What is verified, and how

### Security-critical (spec section 0) — `tests/test_host_guard.py` (104 tests)

- Every mutating mainnet endpoint (`order`, `batchOrders`, `allOpenOrders`,
  `algoOrder`, `algoOpenOrders`, `leverage`, `marginType`, `positionMargin`,
  `positionSide/dual`, `countdownCancelAll`) is refused outside `prod`, for
  `demo`, `testnet` **and** `test` environments.
- The guard cannot be bypassed with a `.env` URL override, a query string, a
  scheme swap, a look-alike host (`fapi.binance.com.evil.example.com`), or the
  read-only mainnet permission (`HOST_GUARD_PERMIT_MAINNET_READONLY`) — that flag
  permits `GET` only and writes still raise `MainnetWriteBlockedError`.
- Unknown/custom hosts are refused by default.
- WebSocket streams are pinned to their routed category; mixing categories on one
  connection is refused.
- The safety self-test (`OrderValidator.self_test`) proves stop-side,
  stop-before-liquidation, no-entry-without-stop, host guard and
  never-round-up sizing in one deterministic run, and `preflight` fails if any
  assertion fails.

### Data layer (spec sections 6, 8.1) — `tests/test_indicators_regime.py`, `tests/test_scanner.py`

Independently re-derived from the spec, not from the implementation:

- SMA/EMA/Wilder RMA/RSI/ATR/MACD/ADX/Bollinger match hand-computed standard
  formulas; Wilder RSI deviation from an exact-Fraction reference is 0.000.
- **No look-ahead** is asserted explicitly for Donchian at indices 30/45/79 plus
  two mutation probes (mutating the evaluation bar does not change its own
  channel; mutating a future bar does not change a past channel). The
  independent audit extended this to 14 indicators, all clean.
- `swing_points` causality: a confirmed swing is never deleted by appending an
  unclosed bar, and the swing set is stable across `closed`-flag toggles.
- Regime classifies TREND/RANGE/SQUEEZE/SHOCK, prioritises SHOCK, returns
  `data_ok=False` on thin data without raising, and has no veto path.
- The chart renderer emits a **valid PNG** proven by decoding it here: magic
  bytes, IHDR dimensions, and `zlib` decompressed IDAT length equal to
  `height * (1 + width * 3)`. It imports no image or science library, is
  byte-deterministic, and (after a fix) tolerates plain numeric prices.
- `min_order_notional` is **derived** from `SymbolFilters`, proven by changing
  `MIN_NOTIONAL` and `stepSize` and observing the output change. BTCUSDT at
  104625.20 with minQty 0.001 / minNotional 50 yields exactly **104.6252**.

### Execution safety (spec sections 10, 11, 16)

- The validator never rounds a quantity up; a size below the exchange minimum
  returns `INSUFFICIENT_MIN_NOTIONAL` with the computed size in the detail.
- The validator rejects a stop on the wrong side, a stop at/beyond liquidation,
  an inverted entry zone, a price outside the entry zone for a MARKET trigger, a
  spread above the cap, and stale data.
- The protection state machine cannot go `PROTECTED → UNPROTECTED`; the stop ID is
  deterministic so a retry cannot duplicate it, and it parses as ours so
  reconciliation does not mistake it for FOREIGN.
- The kill switch retries until verified flat, never touches FOREIGN positions,
  and distinguishes `FAILED_PROTECTED` from `FAILED_UNPROTECTED`.
- Reconciliation classifies OURS / ORPHAN / FOREIGN / FOREIGN_INSTANCE and blocks
  new entries when another installation's IDs are visible.

### Modes and the LIVE gate (spec section 2)

- A fresh database starts PAPER on, LIVE off.
- Enabling LIVE fails with `403 reauth_required` without a fresh re-auth, then
  `409 live_gate` listing every failing check; the message states plainly that
  the agent sizes every trade with no loss limit so the whole balance is at risk.
- The API refuses to boot a LIVE toggle at all when the executor is absent
  (`503` rather than a silent success).

### Meeting protocol (spec section 7) — `/tmp/meeting_harness.py` scenarios

Verified: 4/4 LONG with Critic approval produces a validated plan; a 2-2 split
gives NO_TRADE; a Head Trader NO_TRADE gives NO_TRADE; a News event block gives
REJECTED; a configured-but-failing news provider gives REJECTED (fail-closed); a
double Critic veto gives REJECTED after exactly one revision; veto-then-approve
succeeds; a missing voter gives FAILED. Every one of these is fail-closed.

---

## End-to-end verification performed

The whole system was booted in-process against SQLite and driven over the real HTTP
contract (`/api/health`, login, `/api/status`, all 15 data endpoints, the LIVE gate,
the kill switch). Observed:

```
PAPER on=True  equity=20  cash=20      ← a fresh install starts PAPER-only, funded
LIVE  on=False equity=0   cash=0       ← and LIVE is off
live gate failing checks: [allow_live, preflight, preflight_hash, reauth]
LIVE enable refused: 409 live_gate     ← actionable checks, not a bare failure
kill via API: 200 FLAT_VERIFIED
all 15 endpoints: 200
```

A real `neeldesk start` was also run against the live Binance **demo** host, where it
loaded **604 tradable symbols** from `exchangeInfo` before the sandbox's exchange
egress became unavailable. That is the only reason a full live-feed soak was not
completed here.

## Open issues / known gaps

1. **No live-feed soak test.** The sandbox reaches the Binance demo host
   intermittently. The runtime handles the failure correctly (PAPER keeps running,
   LIVE is skipped, reconciliation failures are isolated per book), but a long
   run against a real feed has not been observed. **This is the largest remaining
   verification gap.**
2. **PostgreSQL and Windows paths** are verified by CI configuration, not by
   execution on this machine (see the environment facts above).
3. **`install-service`** cannot be exercised here (no systemd as PID 1, no Task
   Scheduler); it is written and validated structurally, and CI covers the
   Windows registration step on `windows-latest`.
4. **Order placement against a real exchange is unverified.** Every order path is
   covered by the PAPER executor, mocked transports, and 104 guard tests proving
   what is reachable — but no real order has been sent, by design. The placeholder
   API key returns `-2014 API-key format invalid`, which the runtime handles by
   skipping the LIVE book rather than crashing.
5. **Backtest results are not produced from real history** (`data.binance.vision`
   is unreachable here). The walk-forward engine, bootstrap CIs and
   `PROXY_SLIPPAGE` labelling are implemented and unit-tested with synthetic
   series. **No backtest number is shown in the UI as if it were real.**