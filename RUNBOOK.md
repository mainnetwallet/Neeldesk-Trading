# NEELDESK — Production Runbook (`RUNBOOK.md`)

Operational procedures for running NEELDESK on **Windows** or a **Linux VPS**. Every
procedure is written for both targets.

> **The one thing to remember.** NEELDESK has no loss limit. The most that can be lost
> is the whole balance the API key can trade, and a gap can fill worse than the stop.
> Use a dedicated futures sub-account, keep withdrawals disabled, whitelist the IP, and
> run LIVE on a VPS rather than a home PC.

---

## 1. Choosing and hardening the host

### Run LIVE on a VPS, not a home PC

| Problem on a home PC | Consequence |
|---|---|
| Dynamic residential IP | The Binance key's IP whitelist breaks on every reconnect; trading stops. |
| Sleep / hibernate / reboot | The process stops. **Exchange-side stops remain in place**, so open positions stay protected, but nothing trails them, takes profit, or opens new trades. |
| Consumer internet drops | Same: positions are protected but unmanaged. |

A **Linux VPS** in a region Binance Futures serves (not a blocked region such as the US)
with low latency to Binance is the recommended target for LIVE. Windows Server works
too and is a first-class target, but it is still a server.

### Switching between demo and live endpoints

`.env` holds two sets: `BINANCE_DEMO_*` (Demo Trading) and `BINANCE_LIVE_*` (real account). `NEELDESK_ENV`
picks one: `demo`/`testnet` -> DEMO set, `prod` -> LIVE set. To go live set `NEELDESK_ENV=prod`,
`ALLOW_LIVE=true` and the `BINANCE_LIVE_*` key, restart, run `preflight`, then switch LIVE on in the
dashboard. To go back to testing set `NEELDESK_ENV=demo` and restart. Keys are never shared between the sets: the DEMO key is only ever used for demo, the LIVE key only for
prod. Leave `BINANCE_REST_URL` and `BINANCE_WS_URL` empty: when set they override both URL sets and the
switch stops working. Demo and live also use different databases (`DATABASE_DEMO_URL` / `DATABASE_LIVE_URL`, chosen the same
way; live must be PostgreSQL). A database is stamped on its first start and refuses to start under the other
kind of environment, so demo history, `live_enabled`, the kill-switch state and the risk governor's day
baseline can never leak into the real account. Changing the environment or key invalidates the stored preflight.

### Checklist before the first LIVE trade

- [ ] Dedicated sub-account or API key. Nothing else trades with it.
- [ ] **Withdrawals disabled** on the key. Futures trading enabled.
- [ ] **Static IP** on the host, and that IP in the key's whitelist.
- [ ] Time sync running (`chrony` on Linux, Windows Time service on Windows).
- [ ] Firewall: only SSH and the reverse proxy's ports are open. The dashboard stays on `127.0.0.1`.
- [ ] `.env` readable only by the service account (`chmod 600`, or a restricted ACL).
- [ ] `preflight` passing, and dated within the last 24 hours.
- [ ] Backups scheduled and a **restore tested**.
- [ ] External uptime alert pointed at `/api/health` (see §8).

---

## 2. First deployment

### Linux VPS (Ubuntu 22.04 / 24.04)

```bash
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv postgresql postgresql-client nodejs npm chrony

sudo systemctl enable --now chrony postgresql

git clone <repo-url> /opt/neeldesk
cd /opt/neeldesk
cp .env.example .env
chmod 600 .env
nano .env          # set NEELDESK_ENV=demo first, then DATABASE_URL, the Binance key and the OpenAI key

# create the database role/owner (or let `setup` prompt for admin credentials once)
sudo -u postgres psql -c "CREATE ROLE neeldesk LOGIN PASSWORD '<strong-password>';"
sudo -u postgres psql -c "CREATE DATABASE neeldesk OWNER neeldesk;"

./neeldesk.sh setup
./neeldesk.sh preflight
./neeldesk.sh start
```

Install as a service (needs root):

```bash
sudo ./neeldesk.sh install-service
sudo systemctl status neeldesk
sudo journalctl -u neeldesk -f
```

### Windows Server / Windows 10–11

```powershell
# Run PowerShell as Administrator for the install steps
winget install --id Python.Python.3.12 -e
winget install --id PostgreSQL.PostgreSQL.15 -e
winget install --id OpenJS.NodeJS.LTS -e

git clone <repo-url> C:\neeldesk
cd C:\neeldesk
Copy-Item .env.example .env
notepad .env

powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 setup
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 preflight
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 start
```

Install auto-start (needs Administrator):

```powershell
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 install-service
schtasks /Query /TN NEELDESK
```

---

## 3. Day-to-day operation

### Monitoring — what to watch

| Signal | Where | Action when it is wrong |
|---|---|---|
| Feed staleness | Dashboard, grey panel with age | Check the WS connection; the engine keeps stops in place meanwhile |
| `UNPROTECTED` position | Positions table, protection column | **Urgent.** Check `CRITICAL` alerts; the engine will retry then close |
| Kill-switch state not `IDLE` | Top bar | Investigate before re-enabling anything |
| Preflight age | Settings | Run `preflight` again before the 24-hour window lapses |
| Foreign instance alert | Alerts panel | **Stop.** Another installation is using the same account; use one key per installation |
| Drawdown / daily PnL | Top bar next to the headline number | Information only. These never block; they exist so a human can decide |

### Stopping and starting

```bash
./neeldesk.sh stop      # graceful, via the control endpoint
./neeldesk.sh start
./neeldesk.sh restart
./neeldesk.sh status
```

Windows: use `.\neeldesk.ps1` with the same subcommands.

`stop` does **not** cancel exchange-side stops. That is deliberate: stopping the bot must
never leave a position unprotected.

### The kill switch

Triggers: dashboard button, `neeldesk kill`, or `/closeall` on Telegram (with a
confirmation reply).

What it does, in order:

1. Blocks new entries and turns **LIVE off**.
2. Cancels pending entries and armed plans.
3. Cancels open orders and closes every NEELDESK position with reduce-only orders.
4. **Retries until the exchange shows every position flat**, then verifies.
5. Persists the outcome as `FLAT_VERIFIED`, `FAILED_PROTECTED` or `FAILED_UNPROTECTED`, and resumes after a restart.

**`FAILED_UNPROTECTED` is an emergency.** It means a position could not be closed and has
no stop on the exchange. Act manually in the Binance UI immediately. `FAILED_PROTECTED`
means a stop remains in place — survivable, but still needs attention.

Resetting a failed kill switch needs re-authentication in the dashboard.

### Pausing new entries only

`/pause` on Telegram (or the dashboard) stops new entries while keeping every open
position managed and protected. `/resume` re-enables entries.

---

## 4. Restart behaviour (know this before you restart)

On startup NEELDESK **reconciles first, then resumes**. No new entry is placed until
reconciliation has finished.

- The saved switch state is restored: a LIVE book that was on before the restart stays on.
- If `ALLOW_LIVE` is no longer true, LIVE comes back **off** — no new entries — but open LIVE positions are still reconciled and protected, and their exchange stops stay in place.
- Every open order, algo order and position is classified as **OURS** (adopted), **ORPHAN** (cancelled) or **FOREIGN** (never touched).
- A position that reconciliation finds without a stop is re-protected immediately.

Safe restart:

```bash
./neeldesk.sh restart
./neeldesk.sh status        # confirm lock owner, database, health
```

Never delete `.neeldesk.lock` while the process is running. If a crash left a stale
lock, `stop` clears it, or `start` refuses and tells you the owning PID.

---

## 5. Backups

Backups are **encrypted** and never contain credentials (the backup aborts loudly if it
finds any configured secret in the dump).

```bash
./neeldesk.sh backup                       # encrypted dump + retention applied
./neeldesk.sh backup --out-dir /mnt/backups
./neeldesk.sh restore <file> --yes         # decrypt, restore, verify consistency
```

The restore runs a consistency check: expected tables exist, row counts are readable, and
`system_state.schema_version` matches the code. It keeps a copy of the replaced database.

### Schedule it

**Linux (cron):**

```cron
# /etc/cron.d/neeldesk-backup
15 3 * * * neeldesk cd /opt/neeldesk && ./neeldesk.sh backup >> /var/log/neeldesk-backup.log 2>&1
```

**Windows (Task Scheduler):**

```powershell
schtasks /Create /TN "NEELDESK backup" /SC DAILY /ST 03:15 /RU SYSTEM `
  /TR "powershell -ExecutionPolicy Bypass -File C:\neeldesk\neeldesk.ps1 backup"
```

Store the passphrase (`BACKUP_ENCRYPTION_PASSPHRASE`) somewhere other than the host. A
backup you cannot decrypt is not a backup.

**Test a restore at least once before you need it** — into a scratch database, then check
the dashboard opens and the counts look right.

---

## 6. Security

- Secrets live **only** in `.env`. They are never written to logs, the UI, the database or an AI prompt. The log layer scrubs known secret values and common key patterns.
- The dashboard binds to `127.0.0.1`. Remote access goes through a **reverse proxy with HTTPS** (`deploy/Caddyfile.example`) or a VPN. Never plain HTTP over the internet.
- Login is rate limited; the session cookie is `HttpOnly` and `SameSite=Lax`. Enabling LIVE, changing protection settings and resetting the kill switch all require **re-authentication**.
- Binance key permissions are checked at startup where the API allows it. They are **not available on demo/testnet**, so `preflight` warns there instead of failing — verify them by hand on the production key.
- A configuration change invalidates the stored `preflight` result. LIVE cannot be switched on, and a LIVE book already on stops taking new entries, until `preflight` passes again. Open positions stay managed and protected.

### Rotating a key

1. Create the new key on Binance with the same restrictions.
2. Update `BINANCE_API_KEY` / `BINANCE_API_SECRET` in `.env`.
3. `./neeldesk.sh stop`, then `./neeldesk.sh preflight`, then `./neeldesk.sh start`.
4. Revoke the old key on Binance.

---

## 7. Upgrading

```bash
cd /opt/neeldesk
./neeldesk.sh stop
git pull
./neeldesk.sh setup          # idempotent: installs, migrates, rebuilds the dashboard
./neeldesk.sh preflight
./neeldesk.sh start
```

A code or prompt change invalidates `preflight`, which is intended: a behaviour change
must be re-verified before LIVE takes new entries.

**Roll back:** `git checkout <previous-tag>`, then `setup` (migrations are additive and
idempotent), `preflight`, `start`. If a migration must be undone, restore the matching
backup — that is why the backup schedule matters.

---

## 8. Health checks and alerting

```bash
curl -fsS http://127.0.0.1:8420/api/health
# {"ok":true,"version":"neeldesk-1.0.0","env":"demo","uptime_seconds":123}
```

`/api/health` needs no authentication, so a prober can reach it. Point an external uptime
service at it through your HTTPS proxy and alert on two consecutive failures.

Telegram already delivers `CRITICAL` alerts (protection failure, foreign instance,
liquidation, kill-switch failure). Add `/status` to a chat with the bot for a quick look.

---

## 9. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `start` refuses: another instance is running | Advisory lock or lock file held | `./neeldesk.sh status` shows the owner; `stop` it, or clear a stale lock only if that PID is gone |
| `UnknownHostError` on startup | `BINANCE_REST_URL`/`BINANCE_WS_URL` does not match `NEELDESK_ENV` | Point them at the matching endpoint, or set `NEELDESK_ENV=prod` deliberately |
| `MainnetWriteBlockedError` | A write to mainnet while not in `prod` | Intended. Set `NEELDESK_ENV=prod` **and** `ALLOW_LIVE=true` only when you mean it |
| HTTP 451 | Region blocked | Move the host to a region Binance Futures serves |
| `-1021` timestamp errors | Clock skew | Enable `chrony` / Windows Time; `preflight` reports the offset |
| Signed requests failing after an upgrade | Payload encoding rule changed | Update to the current release; the client signs the exact transmitted bytes |
| LIVE switch disabled, "preflight has never passed" | No stored passing preflight | `./neeldesk.sh preflight`, then confirm preflight is under 24 h old |
| LIVE switch disabled, "configuration changed" | Config, prompt or code changed after preflight | Re-run `preflight` |
| Position stuck `UNPROTECTED` | Stop placement and close both failed | **Emergency.** Check `CRITICAL` alerts and act in the Binance UI |
| Dashboard shows `frontend_not_built` | The SPA was never built | `./neeldesk.sh setup`, or `npm run build` in `frontend/` |
| `No module named pytest.__main__; 'pytest' is a package and cannot be directly executed` | `uv` installed with **hardlinks** while the virtualenv and the uv cache sit on different filesystems (a tmpfs `/tmp`, a container bind mount, a separate volume). A hardlink cannot cross a filesystem, so the files are listed but have broken inodes. | `neeldesk setup` already forces `--link-mode=copy`. If you installed by hand, re-run with `uv pip install --link-mode copy -r requirements.lock`, or set `UV_LINK_MODE=copy`. |
| `-2014 API-key format invalid` on every signed call (LIVE book `skipping ... exchange unavailable`) | `BINANCE_API_KEY` is truncated, padded or mistyped. Startup logs its length (never the key). With `NEELDESK_ENV=demo` the key must be a **Demo Trading** key (Binance Demo Trading → API Management), not a key from the live account | Re-copy the whole key and secret into `.env`, restart. A rejected key is re-checked at most every 10 minutes while LIVE is off; switching the LIVE book on re-checks at once |
| `ConnectTimeout` on every REST call while the WebSocket still streams; agents answer "history too thin" | No route from this machine to `BINANCE_REST_URL` (VPN/proxy, DNS, a broken IPv6 route, firewall, or the network/region blocks the host). Candle backfill, filters and derivatives data all come over REST | Run `curl -m 10 -v <BINANCE_REST_URL>/fapi/v1/time` from the same machine; NEELDESK logs this hint after 8 failures in a row. Scanner meetings are skipped, not run blind, while no finished 15m candle exists |
| Telegram commands ignored | Chat ID not in `TELEGRAM_ALLOWED_CHAT_IDS` | Add the numeric chat ID; commands from unknown chats are dropped and logged |

### Logs

```bash
tail -f logs/neeldesk.log
```

Rotation is handled by a single writing process (Windows cannot rename an open file).
The dashboard's log panel reads the same stream over WebSocket.

---

## 10. Behaviour you should expect, and not treat as bugs

- **NO_TRADE is common.** A meeting with no 3-of-4 quorum, a missing voter, a Critic veto, a failing news provider or a missed deadline produces no plan. That is the design.
- **Statistics read `n/a`.** Win rate, profit factor, expectancy and Sharpe stay `n/a` below 30 closed trades, and show their sample size above it.
- **A size below the exchange minimum is skipped, never rounded up.** On a 20 USDT PAPER book many symbols are unreachable; the benchmark uses its own 10,000 USDT balance for exactly this reason.
- **PAPER fills are conservative.** Market orders walk the simulated book after a latency; limit orders need a genuine trade-through, not a touch; stops gap. Results are also shown under pessimistic and optimistic settings.
- **Regime is information, not a block.** Including SHOCK.
- **The headline PnL number is plain.** No glow or pulse — deliberately, so profit does not encourage overtrading.