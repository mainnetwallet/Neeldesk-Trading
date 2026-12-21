# NEELDESK

Autonomous Binance USDⓈ-M Futures trading agent for **PAPER** and **LIVE** books, with a code-only benchmark, an 11-agent trade meeting, a walk-forward backtester, and a high-density web terminal.

> **Read this first.** NEELDESK has **no loss limit**. The agent sizes every trade itself, and the most that can be lost is the whole balance the API key can trade. Gaps can fill worse than the stop. Use a **dedicated sub-account or API key**, keep withdrawals disabled, and whitelist the IP. A fresh install starts in **PAPER only with LIVE off**; nothing touches real money until you deliberately turn LIVE on.

---

## What it does

- **Two-speed loop.** Code runs the fast loop on every tick — data, triggers, entries, stops, trailing, protection. The AI runs the slow loop: it holds a trade meeting and produces a Trade Plan *before* price reaches the trigger. The AI plans; code executes.
- **Two books, one interface.** PAPER and LIVE sit behind one `Executor` interface with separate switches, balances, positions and PnL. **Mirror** mode (default) applies one decision to both, sizing as a share of each book's own equity; any divergence is logged and shown.
- **Full autonomy with hard technical safety.** There is no cap on risk per trade, position size, exposure, or drawdown. Code rejects only what cannot work or is unsafe: exchange filters, insufficient margin, stale data, a wrong-side stop, or a stop at or beyond liquidation. **Code never resizes** what the agent chose and never rounds a size up.
- **Protected by construction.** Every position gets a live exchange-side stop immediately after the fill. If the stop cannot be placed, the position is closed. A kill switch flattens everything and turns LIVE off, retrying until the exchange shows each position flat.
- **Measured honestly.** A code-only shadow book and a walk-forward backtester report against the AI book in **percent and R**, never in USDT. Statistics read `n/a` until there are 30 closed trades. Win rate, profit factor and drawdown show their sample size.
- **No real-money accidents while building.** The HTTP and WebSocket clients keep a per-environment allowlist of hosts and refuse any environment/host mismatch, any unknown or custom host (including a `.env` override), and **any order, cancellation or leverage/margin change aimed at a mainnet host whenever `NEELDESK_ENV` is not `prod`**. Tests prove each case.

---

## Requirements

| | |
|---|---|
| Python | **3.12** |
| Database | **PostgreSQL 15+** (`DATABASE_URL`). TimescaleDB optional. SQLite works for local PAPER-only use. |
| Node.js | LTS — **only to build the dashboard**; the running app needs no Node |
| OS | Windows 10/11 or Windows Server (PowerShell 5.1 or 7), or Ubuntu LTS 22.04/24.04 |
| Docker | **Not used. Not supported. Nothing here runs in a container.** |

---

## Setup guides (first run and every run after)

Each guide has the one-time setup and a single command for starting the server again later:

| Where you run it | Guide |
|---|---|
| Android phone (Termux) | [docs/setup/TERMUX.md](docs/setup/TERMUX.md) |
| Windows 10/11 | [docs/setup/WINDOWS.md](docs/setup/WINDOWS.md) |
| Linux VPS (Ubuntu 24.04) | [docs/setup/VPS.md](docs/setup/VPS.md) |

---

## Quick start — Windows PowerShell

```powershell
git clone https://github.com/mainnetwallet/Neeldesk-Trading.git Neeldask
cd Neeldask

# 1. Fill in the configuration
Copy-Item .env.example .env
notepad .env        # see "Configuration" below

# 2. Install (idempotent; safe to run twice)
.\neeldesk.ps1 setup

# 3. Run in the foreground with live logs
.\neeldesk.ps1 start
```

If Windows blocks the script, run it with the documented bypass form:

```powershell
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 setup
```

`install-service` (auto-start on boot) additionally needs **Administrator**.

> `setup` installs Python dependencies with `uv pip install --link-mode copy`.
> `uv` defaults to hardlinks, and a hardlink cannot cross a filesystem boundary:
> when the virtualenv and the uv cache are on different mounts (a tmpfs `/tmp`, a
> container bind mount, a separate volume) the install looks successful but every
> import fails with a confusing `No module named pytest.__main__`. Copying is
> slower and always correct.

---

## Quick start — Linux VPS

```bash
git clone https://github.com/mainnetwallet/Neeldesk-Trading.git Neeldask
cd Neeldask

cp .env.example .env
nano .env           # see "Configuration" below

chmod +x neeldesk.sh
./neeldesk.sh setup

./neeldesk.sh start
```

`install-service` uses `sudo`. Use a non-privileged account to run the service itself.

The dashboard then listens on **http://127.0.0.1:8420**. It is bound to localhost by
default: for remote access put Caddy (see `deploy/Caddyfile.example`) or a VPN in
front of it. **Never expose plain HTTP to the internet.**

---

## Configuration

Everything lives in `.env`; `.env.example` documents every variable. The values you
must set before `start`:

| Variable | Why |
|---|---|
| `NEELDESK_ENV` | `demo`, `testnet` or `prod`. **Keep it on `demo` until you understand the risk.** |
| `BINANCE_DEMO_API_KEY` / `_SECRET` and `BINANCE_LIVE_API_KEY` / `_SECRET` | Two keys, one per set. The LIVE one must be a **dedicated** futures key, withdrawals disabled, IP-whitelisted. |
| `BINANCE_DEMO_*` / `BINANCE_LIVE_*` URLs | `NEELDESK_ENV=demo` uses the DEMO set, `prod` the LIVE set (see RUNBOOK, "Switching between demo and live endpoints"). `BINANCE_REST_URL` / `BINANCE_WS_URL` stay as optional overrides; the guard refuses any URL that does not match `NEELDESK_ENV`. |
| `DATABASE_DEMO_URL` / `DATABASE_LIVE_URL` | Separate databases for demo and live, chosen by `NEELDESK_ENV`. A database refuses to start under the other kind of environment. `DATABASE_URL` stays as an optional override. |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` | The agent team. `preflight` verifies the model and a strict-schema call. |
| `DASHBOARD_ADMIN_PASSWORD` or `DASHBOARD_PASSWORD_HASH` | Dashboard login. The plaintext is hashed on first use; prefer the hash. |
| `ALLOW_LIVE` | Leave **`false`** until you intend to trade real funds. LIVE cannot be enabled without it. |

Optional: `NEWS_PROVIDER` (RSS list or API key), `TELEGRAM_BOT_TOKEN` +
`TELEGRAM_ALLOWED_CHAT_IDS`, `DISPLAY_TZ`.

### PAPER trading behaviour

Out of the box (`ALLOW_LIVE=false`) PAPER reads **real Binance public market data** (read-only, no key) with simulated fills, and uses an exploratory meeting policy: the Head Trader plus one analyst is enough, and analysts with no data abstain. LIVE is always strict, and an exploratory plan is never sent to LIVE. Set `PAPER_MEETING_POLICY=strict` or `MARKET_DATA_SOURCE=exchange` in `.env` for the old behaviour. Details: `AGENTS.md` section 8.

### Enabling LIVE

LIVE requires **all** of the following, and the UI tells you exactly which one is missing:

1. `ALLOW_LIVE=true` in `.env`.
2. A **passing `preflight` from the last 24 hours**, including the safety self-test.
3. An **unchanged configuration** — any change to risk, strategy, URLs, model, prompts or code invalidates the stored result.
4. A fresh **re-authentication** and one explicit confirmation.

The confirmation dialog states plainly that the agent sizes every trade with no loss
limit, so the whole account balance is at risk, and shows the PAPER evidence so far.

```bash
./neeldesk.sh preflight     # read-only; never places an order
```

---

## The CLI

```text
neeldesk setup | start | stop | restart | status | preflight | migrate
         backup | restore | install-service | kill | test
```

| Command | What it does |
|---|---|
| `setup` | Idempotent three-step install: `check` (detects Python/PostgreSQL/Node and prints the exact install command for your platform), then virtualenv + pinned lockfile + migrations + dashboard build + `.env` permissions, then database provisioning. Installs system software only with `--install` **and** a confirmation, because that needs Administrator or `sudo`. |
| `start` | Runs in the foreground with live logs and starts everything: data, engine, API, dashboard. Refuses to start a second copy against the same database. |
| `stop` | Graceful stop through the local control endpoint — no POSIX signals, so it works identically on Windows. |
| `status` | Environment, database, lock owner and health. `--json` for machines. |
| `preflight` | Read-only readiness gate: keys, permissions, base URL, model, filters, balance, clock, self-test. |
| `migrate` | Idempotent schema migration and seed. |
| `backup` / `restore` | Encrypted `pg_dump` (or SQLite online backup), retention policy, and a tested restore with a consistency check. |
| `install-service` | systemd unit on Linux, Task Scheduler task on Windows. |
| `kill` | Kill switch: block entries, cancel pending, turn LIVE off, flatten everything. |
| `test` | Runs pytest and the frontend suite. |

What `setup` **cannot** do without elevated rights: install Python, PostgreSQL, Node,
enable a systemd unit or register a scheduled task. It tells you the exact command to
run and stops, rather than half-installing something.

---

## Layout

```text
PLAN.md          architecture and milestones
AGENTS.md        the 11 agent roles, their contracts and the meeting protocol
DECISIONS.md     every architectural choice, API verification and ambiguity resolution
PROGRESS.md      what is done, what is verified and how, and what is not
RUNBOOK.md       production operations, security, backups, VPS guidance
docs/API_CONTRACT.md   the frozen HTTP/WebSocket contract
```

---

## Tests

```bash
# Python (no database server required; uses SQLite)
PYTHONPATH=src .venv/bin/python -m pytest tests/ -q

# Frontend unit tests
cd frontend && npx vitest run

# End-to-end: 1920x1080 no-scroll density, all states, 390px mobile
cd frontend && npx playwright test
```

CI runs the matrix on `windows-latest` and `ubuntu-latest`, plus a job against a real
PostgreSQL 15 service. See `.github/workflows/ci.yml`.

---

## Safety summary

- PAPER and LIVE never mix. A live state is unmistakable in the UI.
- Every order and algo order carries a NEELDESK client ID with this installation's `instance_id`. Another installation's IDs block new entries and raise a critical alert.
- Manual positions and orders are marked **FOREIGN** and are never touched — not by the engine, not by the kill switch.
- Reconciliation runs before any new entry after a restart. No entry is placed until it finishes.
- Exits, stops and protection never wait for an AI call.
- When anything is unclear or contradictory, the system fails closed: no entry, existing positions stay protected.

## License

MIT.