# NEELDESK — Frozen HTTP/WebSocket API Contract (v1)

This file is the interface contract between the FastAPI backend (`src/neeldesk/api/`)
and the React dashboard (`frontend/`).  Both sides are implemented against it.
Any change requires bumping the `v` field and updating both sides plus
`DECISIONS.md`.

* Base URL: `http://127.0.0.1:8420` (configurable via `DASHBOARD_HOST`/`DASHBOARD_PORT`).
* All JSON. All timestamps ISO-8601 UTC with `Z`.
* All money is a **string** (decimal-safe, never a float). Parse with a decimal library.
* Authentication: signed `HttpOnly`, `SameSite=Lax` session cookie set by
  `POST /api/auth/login`. Unauthenticated calls to `/api/*` (except the auth and
  health routes) return `401 {"error":"unauthenticated"}`.
* Errors: non-2xx always returns `{"error": "<code>", "message": "<human text>"}`.
* Every money figure carries a `book` tag. PAPER and LIVE are never summed.
* Statistics read `null` until the sample size reaches 30 closed trades; the UI
  must render `n/a` for `null`.

---

## 1. Conventions

```ts
type Book = "PAPER" | "LIVE";
type Decimal = string;            // decimal-safe string, e.g. "1234.5678901234"
type ISODate = string;            // "2026-12-20T15:04:05Z"
type Direction = "LONG" | "SHORT";
type SetupId = "S0" | "S1" | "S2" | "S3" | "S4" | "AGENT";
type Regime = "TREND_UP" | "TREND_DOWN" | "RANGE" | "SQUEEZE" | "SHOCK";
type PlanState = "DETECTED"|"MEETING"|"ARMED"|"ENTERING"|"OPEN"|"CLOSED"|"REVIEWED"|"REJECTED"|"EXPIRED"|"INVALIDATED";
type ProtectionState = "UNPROTECTED"|"PROTECTION_PENDING"|"PROTECTED"|"EXITING";
type KillSwitchState = "IDLE"|"CLOSING"|"FLAT_VERIFIED"|"FAILED_PROTECTED"|"FAILED_UNPROTECTED";

interface DataQuality {
  as_of: ISODate;
  age_seconds: number;
  stale: boolean;                 // age_seconds > configured max
}
```

---

## 2. Authentication

| Method | Path | Body | Response |
|---|---|---|---|
| `GET` | `/api/health` | – | `{"ok":true,"version":"1.0.0","env":"demo","uptime_seconds":123}` |
| `POST` | `/api/auth/login` | `{username,password}` | `{"ok":true,"user":"admin","expires_at":ISODate}` |
| `POST` | `/api/auth/logout` | – | `{"ok":true}` |
| `GET` | `/api/auth/session` | – | `{"authenticated":bool,"user":string\|null,"expires_at":ISODate\|null,"reauth_until":ISODate\|null}` |
| `POST` | `/api/auth/reauth` | `{password}` | `{"ok":true,"reauth_until":ISODate}` |

`POST /api/auth/login` is rate limited (`LOGIN_RATE_LIMIT_PER_MINUTE`, default 10/min).
`reauth_until` is required for LIVE enable/disable, protection-setting changes and
kill-switch reset; when absent or in the past the backend returns
`403 {"error":"reauth_required"}`.

---

## 3. System status & mode switches

### `GET /api/status`

```json
{
  "env": "demo",
  "instance_id": "nd-host-ab12cd34",
  "code_version": "neeldesk-1.0.0",
  "execution_mode": "MIRROR",
  "server_time": "2026-12-20T15:04:05Z",
  "display_tz": "Asia/Dhaka",
  "uptime_seconds": 3600,
  "allow_live": false,
  "live_block_reason": "ALLOW_LIVE is false",
  "preflight": {"passed": true, "at": "2026-12-20T12:00:00Z", "config_hash": "…", "hash_matches": true, "valid_hours": 24},
  "kill_switch": {"state": "IDLE", "run_id": null, "since": null, "detail": null},
  "feeds": {
    "public": {"connected": true, "latency_ms": 42, "age_seconds": 0.3, "stale": false},
    "market": {"connected": true, "latency_ms": 55, "age_seconds": 0.4, "stale": false},
    "private": {"connected": true, "latency_ms": 61, "age_seconds": 0.2, "stale": false},
    "rest":   {"connected": true, "latency_ms": 88, "age_seconds": 1.1, "stale": false}
  },
  "books": [
    {"book":"PAPER","enabled":true,"equity":"20.4100000000","cash":"20.1000000000",
     "unrealized":"0.3100000000","realized_today":"0.1000000000","day_pnl":"0.4100000000",
     "drawdown_pct":0.0,"peak_equity":"20.4100000000","fees_paid":"0.0200000000",
     "funding_paid":"0.0010000000","margin_used":"5.0000000000","open_positions":1},
    {"book":"LIVE","enabled":false,"equity":"0.0000000000","cash":"0.0000000000",
     "unrealized":"0","realized_today":"0","day_pnl":"0","drawdown_pct":0,
     "peak_equity":"0","fees_paid":"0","funding_paid":"0","margin_used":"0","open_positions":0}
  ],
  "alerts": [{"id":1,"at":ISODate,"level":"CRITICAL","code":"FOREIGN_INSTANCE","message":"…","book":null}],
  "ai": {"model":"gpt-6.3-astra","api_surface":"responses","reasoning_effort":"high",
         "queue_depth":0,"circuit_breaker_open":false,"tokens_today":123456,
         "cost_today_usd":"1.2300"}
}
```

### `GET /api/books` → `{"books":[<same objects as status.books>]}`

### `POST /api/books/{book}/toggle`

Body `{"enabled": true}`. Enabling `LIVE` additionally requires:
`ALLOW_LIVE=true`, a passing `preflight` within 24 h whose `config_hash` matches
the running config, a fresh re-auth, and `{"confirm": true}` in the body.
Failures return `409 {"error":"live_gate","message":"…","checks":[{...}]}`.

```json
{"ok": true, "book": "LIVE", "enabled": true, "warning": "no loss limit; whole balance at risk"}
```

### `GET /api/live/gate` → live-enable preconditions + PAPER evidence

```json
{
  "allow_live": false,
  "preflight_ok": true,
  "preflight_at": ISODate,
  "preflight_hash_matches": true,
  "reauth_ok": true,
  "checks": [{"id":"allow_live","ok":false,"detail":"ALLOW_LIVE is false"},
             {"id":"preflight","ok":true,"detail":"passed 3h ago"},
             {"id":"preflight_hash","ok":true,"detail":"config unchanged"},
             {"id":"reauth","ok":true,"detail":"re-authenticated 2m ago"}],
  "paper_evidence": {"closed_trades": 12, "sample_size_ok": false,
                     "expectancy_r": null, "win_rate": null, "profit_factor": null,
                     "net_pnl":"0.41","since":ISODate}
}
```

### `POST /api/execution-mode` — body `{"mode":"MIRROR"|"INDEPENDENT"}` (needs re-auth) → `{"ok":true,"mode":"MIRROR"}`

### `POST /api/kill-switch` — body `{"confirm": true, "scope": "ALL"|"LIVE"}` → `{"ok":true,"run_id":"ks_…","state":"CLOSING"}`

### `GET /api/kill-switch` → `{"state":KillSwitchState,"run_id":string|null,"since":ISODate|null,"detail":{…}}`

### `POST /api/kill-switch/reset` (needs re-auth) → `{"ok":true,"state":"IDLE"}`

---

## 4. Market data

### `GET /api/market/strip` → watched symbols for the top price strip

```json
{"as_of": ISODate, "items": [
  {"symbol":"BTCUSDT","last":"104625.20","change_pct_24h":1.23,"mark_price":"104630.00",
   "funding_rate":"0.00010000","quote_volume_24h":"1234567890.00","spread_bps":0.4,
   "quality":{"as_of":ISODate,"age_seconds":0.4,"stale":false}}
]}
```

### `GET /api/chart/{symbol}?timeframe=15m&limit=300`

```json
{
  "symbol":"BTCUSDT","timeframe":"15m","regime":"TREND_UP",
  "candles":[{"time":ISODate,"open":"…","high":"…","low":"…","close":"…","volume":"…"}],
  "overlays":{
    "ema20":[{"time":ISODate,"value":"…"}],
    "ema50":[…], "vwap":[…],
    "bollinger":{"upper":[…],"middle":[…],"lower":[…]}
  },
  "markers":[{"time":ISODate,"type":"ENTRY"|"EXIT"|"STOP"|"TARGET","side":"LONG"|"SHORT",
              "price":"…","label":"S1 +1R","qty":"0.010"}],
  "plan":{"plan_id":"plan_…","state":"ARMED","direction":"LONG",
          "entry_zone":["104600.0","104700.0"],"stop_loss":"104200.0",
          "take_profits":[{"r":1,"price":"105000.0","close_pct":30}],
          "trigger":{"type":"CLOSE_ABOVE","timeframe":"15m","price":"104700.0"}},
  "headline":{"label":"Session PnL","book":"PAPER","value":"0.4100000000","unit":"USDT"},
  "quality":{"as_of":ISODate,"age_seconds":0.4,"stale":false}
}
```

### `GET /api/depth/{symbol}?limit=20`

```json
{"symbol":"BTCUSDT","as_of":ISODate,"spread":"0.10","spread_bps":0.1,
 "bids":[{"price":"104625.10","qty":"1.234","total":"1.234"}],
 "asks":[…],"quality":{…}}
```

### `GET /api/tape/{symbol}?limit=50`

```json
{"symbol":"BTCUSDT","prints":[{"ts":ISODate,"price":"104625.20","qty":"0.012","side":"BUY","is_maker":false}]}
```

### `GET /api/scanner`

```json
{"as_of":ISODate,"universe_size":25,"items":[
  {"rank":1,"symbol":"BTCUSDT","quote_volume_24h":"…","spread_bps":0.4,"listing_days":2100,
   "regime":"TREND_UP","atr_pct_14":1.2,"signals_today":["S1"],
   "min_order_notional":"50.00","min_margin_at_1x":"50.00","last":"104625.20",
   "notes":"funding elevated"}
]}
```

### `GET /api/strategy-matrix` — one row per setup, AI book next to code-only shadow

```json
{"rows":[
  {"setup":"S0","state":"ACTIVE","signals_today":2,"shadow_net_pnl":"120.50","ai_net_pnl":null,
   "sparkline":["0","1.2","2.4"],"open_shadow_positions":1,"open_ai_positions":0,
   "separate":true},
  {"setup":"S1","state":"IDLE","signals_today":5,"shadow_net_pnl":"-30.00","ai_net_pnl":"0.41",
   "sparkline":["0","-0.5","-0.3"],"open_shadow_positions":0,"open_ai_positions":1,
   "separate":false}
]}
```

---

## 5. Plans, positions, orders, fills

### `GET /api/plans?status=active|all&book=` → `{"plans":[<PlanView>]}`

```json
{
  "plan_id":"plan_ab12","decision_id":"dec_…","meeting_id":"mtg_…",
  "symbol":"BTCUSDT","setup":"S1","regime":"TREND_UP","direction":"LONG",
  "state":"ARMED","book_states":[{"book":"PAPER","state":"ARMED","protection_state":"UNPROTECTED",
    "qty":"0.010","filled_qty":"0","avg_entry":"0","stop_price":"104200.0",
    "divergence":null}],
  "trigger":{"type":"CLOSE_ABOVE","timeframe":"15m","price":"104700.0"},
  "entry_zone":["104600.0","104700.0"],"stop_loss":"104200.0",
  "take_profits":[{"r":1,"price":"105000.0","close_pct":30},{"r":2,"price":"105400.0","close_pct":30}],
  "trail":{"mode":"ATR","atr_mult":2.5},
  "margin_pct":"25.0","leverage":10,"loss_at_stop_usdt":"5.00",
  "valid_until":ISODate,"time_stop_bars":8,"confidence":0.62,
  "size_reason":"…","thesis":"…","evidence":[{"field":"rsi_15m","value":"41.2"}],
  "critic_verdict":"APPROVE","critic_premortem":"…","revision_no":0,
  "created_at":ISODate,"updated_at":ISODate
}
```

### `GET /api/positions?book=PAPER|LIVE|ALL&open=true|false`

```json
{"positions":[
  {"id":1,"book":"PAPER","symbol":"BTCUSDT","plan_id":"plan_ab12","side":"LONG",
   "qty":"0.010","entry_price":"104650.0","mark_price":"104700.0",
   "unrealized_pnl":"0.5000000000","return_pct":0.48,"leverage":10,
   "isolated_margin":"104.6500000000","stop_price":"104200.0","liquidation_price":"94100.0",
   "protection_state":"PROTECTED","realized_pnl":"0","fees_paid":"0.01","funding_paid":"0",
   "exposure_pct":25.0,"opened_at":ISODate,"closed_at":null,"close_reason":null,
   "is_foreign":false,"loss_at_stop":"-4.5000000000"}
],
"totals":{"unrealized":"0.5000000000","realized_today":"0.1000000000",
          "margin_used":"104.6500000000","loss_at_stop":"-4.5000000000","exposure_pct":25.0}}
```

### `GET /api/orders?book=&status=open|all` → `{"orders":[{"order_id","client_order_id","book","symbol","side","order_type","role","qty","price","stop_price","reduce_only","status","filled_qty","avg_price","created_at","reject_reason"}]}`

### `GET /api/algo-orders?book=` → `{"algo_orders":[{"client_algo_id","exchange_algo_id","book","symbol","order_type","side","trigger_price","working_type","qty","close_position","reduce_only","status","triggered_at","created_at"}]}`

### `GET /api/fills?book=&limit=100` → `{"fills":[{"id","book","symbol","plan_id","side","qty","price","fee","realized_pnl","is_maker","role","ts","sensitivity"}]}`

### `GET /api/execution-feed?limit=60`

```json
{"events":[{"ts":ISODate,"book":"PAPER","kind":"FILL"|"ORDER"|"CANCEL"|"REJECT"|"ALGO",
            "symbol":"BTCUSDT","side":"BUY","qty":"0.010","price":"104650.0",
            "status":"FILLED","text":"entry filled"}]}
```

---

## 6. Meetings & journal

### `GET /api/agents?limit=100` → live agent activity

Powers the dashboard's **Agents** page (polled every 2 s). In-memory only: the durable record stays in the meeting transcript.

```json
{
  "as_of": "ISO-8601",
  "working": 2,
  "agents": [{
    "role": "technical", "name": "Technical Analyst", "job": "…",
    "status": "idle | working | error",
    "task": "technical on BTCUSDT", "symbol": "BTCUSDT", "meeting_id": "mtg_…",
    "busy_since": "ISO-8601 | null",
    "last_action": "…", "last_at": "ISO-8601 | null",
    "calls": 3, "errors": 0, "last_error": null,
    "tokens_in": 5200, "tokens_out": 840, "active_calls": 1
  }],
  "events": [{
    "seq": 6, "at": "ISO-8601", "role": "technical",
    "kind": "start | done | error | note", "text": "…",
    "symbol": "BTCUSDT", "meeting_id": "mtg_…"
  }]
}
```

`agents` always lists the 11 desk roles in display order; `events` is newest first and capped at 300. Without a running engine the response is `{"agents": [], "events": [], "working": 0}`.

### `GET /api/meetings?limit=50&status=` → `{"meetings":[{...}]}`

```json
{"meeting_id":"mtg_…","decision_id":"dec_…","symbol":"BTCUSDT","setup":"S1","regime":"TREND_UP",
 "trigger_kind":"SETUP_SIGNAL","trigger_timeframe":"15m","started_at":ISODate,
 "deadline_at":ISODate,"completed_at":ISODate,"status":"COMPLETED","decision":"LONG",
 "decision_reason":"3/4 including Head Trader","plan_id":"plan_…","news_status":"NO_PROVIDER",
 "token_cost_usd":"0.0120","tokens_in":12000,"tokens_out":3000,
 "votes":[{"role":"technical","phase":"FINAL","direction":"LONG","confidence":0.7,
           "changed_from_pre_vote":false,"reason":"…","at":ISODate}],
 "transcript":[{"seq":1,"role":"technical","phase":"REPORT","round":0,"at":ISODate,
                "summary":"…","payload":{…}}],
 "rejected_reason":null}
```

### `GET /api/meetings/{meeting_id}` → the same object with the full transcript and every agent payload.

### `GET /api/journal?limit=100` → `{"trades":[{...}]}` — closed positions with realised PnL, R multiple, fees, funding, review note.

---

## 7. Performance & measurement

### `GET /api/performance?window=all|30d|7d|today`

```json
{
  "window":"30d",
  "series":{"equity":[{"ts":ISODate,"book":"PAPER","value":"20.41"}],
            "drawdown":[{"ts":ISODate,"book":"PAPER","value":-0.4}]},
  "books":[
    {"book":"PAPER","label":"AI PAPER","net_pnl":"0.41","fees":"0.02","funding":"0.001",
     "ai_cost":"0.30","trades":12,"sample_size_ok":false,"win_rate":null,
     "expectancy_r":null,"profit_factor":null,"sharpe":null,"max_drawdown_pct":0.4,
     "avg_r":null}
  ],
  "by_setup":[{"setup":"S1","ai":{"net_pnl":"…","trades":5,"expectancy_r":null},
               "shadow":{"net_pnl":"…","trades":40,"expectancy_r":0.12}}],
  "by_symbol":[…],"by_regime":[…],
  "versus_shadow":{"ai_net_pct":2.05,"shadow_net_pct":1.10,"verdict":"AI ahead","sample_size_ok":false},
  "versus_buy_hold":{"symbol":"BTCUSDT","buy_hold_pct":3.2,"ai_pct":2.05,"vol_matched":false}
}
```

### `GET /api/playbook`

```json
{"setups":[{"setup":"S0","title":"Core slow trend","regime":"liquid coins","long_only":true,
            "trigger":"daily close breaks Donchian channels","benchmark_stop":"trailing channel",
            "risk_pct":0.2,"enabled":true,"stats":{"trades":40,"expectancy_r":0.12,"sample_size_ok":true}}],
 "challenger_rules":[{"id":"ch_…","version":1,"status":"PAPER_CHALLENGER","description":"…",
                      "supporting_trades":34,"baseline_stats":{…},"challenger_stats":{…},
                      "created_at":ISODate,"promoted_at":null,"rolled_back_at":null}],
 "review_observations":[{"id":"rv_…","created_at":ISODate,"scope":"TRADE","plan_id":"…",
                         "symbol":"BTCUSDT","setup":"S1","sample_size":31,"observation":"…"}],
 "agent_scores":[{"role":"technical","trades":31,"correct":19,"accuracy":0.61,"brier":0.21,
                  "confidence_bucket":"0.6-0.8"}]}
```

### `GET /api/backtest/runs` / `POST /api/backtest/run` / `GET /api/backtest/runs/{id}`

`POST` body:
```json
{"setups":["S0","S1"],"symbols":["BTCUSDT"],"start_date":"2024-01-01","end_date":"2025-01-01",
 "train_days":180,"validation_days":60,"test_days":60,"step_days":60,
 "slippage_model":"PROXY_SLIPPAGE","risk_pct":0.5,"balance":"10000"}
```
→ `202 {"run_id":"bt_…","status":"QUEUED"}`

`GET /api/backtest/runs/{id}`:
```json
{"run_id":"bt_…","status":"COMPLETED","started_at":ISODate,"finished_at":ISODate,
 "setups":["S0","S1"],"symbols":["BTCUSDT"],"slippage_model":"PROXY_SLIPPAGE",
 "results":{"windows":[{"window":"TEST","start":ISODate,"end":ISODate,"trades":40,
             "net_pnl":"…","expectancy_r":0.11,"max_drawdown_pct":6.2,
             "bootstrap":{"expectancy_r_ci95":[-0.02,0.24],"drawdown_ci95":[3.1,9.8]}}],
            "parameter_sets_tried":24,"overfitting_note":"…","oos_note":"…",
            "survivorship_note":"point-in-time universe, delisted symbols included",
            "buy_hold":{"symbol":"BTCUSDT","return_pct":42.0,"vol_matched":false}},
 "error":null}
```

---

## 8. Settings & logs

### `GET /api/settings` → effective configuration with secrets masked

```json
{"env":"demo","values":{"EXECUTION_MODE":"MIRROR","PAPER_START_BALANCE":"20.00","…":"…"},
 "secret_keys":["BINANCE_API_KEY","BINANCE_API_SECRET","OPENAI_API_KEY","TELEGRAM_BOT_TOKEN"],
 "config_hash":"…","read_only_keys":["NEELDESK_ENV","INSTANCE_ID","DATABASE_URL"]}
```

### `PUT /api/settings` — body `{"values":{"KEY":"VALUE",…}}` (needs re-auth) → `{"ok":true,"changed":["KEY"],"config_hash":"…","preflight_invalidated":true}`

### `GET /api/logs?limit=200&level=` → `{"entries":[{"at":ISODate,"level":"INFO","logger":"neeldesk.engine","message":"…","context":{}}]}`

### `GET /api/alerts?limit=100` → `{"alerts":[{"id","at","level","code","message","book","context","acknowledged_at"}]}`

### `POST /api/alerts/{id}/ack` → `{"ok":true}`

---

## 9. Live WebSocket

### `WS /ws/live`

Server pushes newline-delimited JSON frames. The client sends
`{"type":"subscribe","channels":["status","market","positions","orders","fills","meetings","logs","depth:BTCUSDT","tape:BTCUSDT","chart:BTCUSDT:15m"]}`
and `{"type":"ping"}`.

```json
{"type":"status","data":{…same shape as GET /api/status…}}
{"type":"market","data":{"items":[…]}}
{"type":"positions","data":{…same shape as GET /api/positions…}}
{"type":"orders","data":{…}}
{"type":"fills","data":{"fills":[…]}}
{"type":"execution","data":{"events":[…]}}
{"type":"meeting","data":{…meeting view…}}
{"type":"logs","data":{"entries":[…]}}
{"type":"depth","symbol":"BTCUSDT","data":{…}}
{"type":"tape","symbol":"BTCUSDT","data":{…}}
{"type":"chart","symbol":"BTCUSDT","timeframe":"15m","data":{…last candle + markers…}}
{"type":"pong","data":{"server_time":ISODate}}
{"type":"error","data":{"code":"…","message":"…"}}
```

Frames are sent at most every 500 ms per channel (coalesced). When a feed goes
stale the server keeps sending the last payload with `quality.stale = true` so
the UI can grey the panel rather than freeze.

---

## 10. UI requirements the contract must support

* Desk at 1920×1080 with **no page scroll** and 8–10 live panels:
  top strip · chart · depth ladder · trade tape · strategy matrix ·
  execution feed · positions + recent fills + totals · session PnL.
* Every panel has explicit `loading`, `empty`, `error` and `stale` states.
* Text never below 11 px; tabular numerals; compact monospace labels.
* Mobile (≤ 480 px) is a reordered single column, not a shrunk desktop grid.
* PAPER/LIVE switch pair in the top bar; LIVE-on is unmistakable (persistent banner).
* Kill switch is always reachable in the top bar.
* The headline PnL number is plain — no glow, pulse or profit animation.
* Drawdown and daily PnL sit next to the headline number.
* Realized and unrealized PnL are always shown apart.
* Win rate / profit factor / expectancy / Sharpe show sample size and read `n/a`
  below 30 closed trades.
