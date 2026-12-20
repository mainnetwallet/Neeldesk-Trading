# NEELDESK on a Linux VPS (Ubuntu 24.04)

The recommended home for NEELDESK, and the only sensible place for LIVE: static IP,
always on, no sleep.

**You need:** an Ubuntu **24.04** VPS (about 2 GB RAM, 20 GB disk) in a region Binance
Futures serves (not the US), and SSH access with a normal user that has `sudo`.
Ubuntu 22.04 does not ship Python 3.12 in its default repositories; use 24.04.

---

## 1. First time only (one-time setup)

### 1a. Install the tools

```bash
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv git nodejs npm chrony tmux nano
python3.12 --version
```

The last line must print `Python 3.12.x`.

If `apt` cannot find `python3.12` (newer Ubuntu releases ship a newer Python), install
the tools without it and get Python 3.12 from `uv` after step 1b:

```bash
sudo apt-get install -y git nodejs npm chrony tmux nano curl
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.12
```

### 1b. Download the project

```bash
cd ~
git clone https://github.com/mainnetwallet/Neeldesk-Trading.git || (cd Neeldesk-Trading && git pull)
cd ~/Neeldesk-Trading
```

Only if you used the `uv` fallback above, also create the Python 3.12 environment now
(`setup` reuses it):

```bash
uv venv --clear --python 3.12 .venv
```

### 1c. Configure (nothing to edit)

```bash
git pull
cp .env.example .env
chmod 600 .env
```

`.env.example` is already set for testing: SQLite database, the AI router
(`https://apirouterclaude.onrender.com/v1`) with its key, `NEELDESK_ENV=demo`,
`ALLOW_LIVE=false`, and a preset session secret. Dashboard login: user `admin`,
password `1234`.

The Binance keys are still placeholders, so the dashboard and PAPER book run but exchange
calls that need a key will fail. Add your **demo/testnet** `BINANCE_API_KEY` /
`BINANCE_API_SECRET` later with `nano .env`. If your router uses a different model name,
set `OPENAI_MODEL` too.

These defaults are for local testing only. Before any LIVE use, set a real dashboard
password and your own keys, and follow `RUNBOOK.md`.

### 1d. (Only for LIVE) use PostgreSQL instead of SQLite

LIVE must not run on SQLite. Skip this step for PAPER / demo.

```bash
sudo apt-get install -y postgresql postgresql-client
sudo systemctl enable --now chrony postgresql
sudo -u postgres psql -c "CREATE ROLE neeldesk LOGIN PASSWORD 'CHOOSE_A_STRONG_PASSWORD';"
sudo -u postgres psql -c "CREATE DATABASE neeldesk OWNER neeldesk;"
```

Then set in `.env`:

```text
DATABASE_URL=postgresql+psycopg://neeldesk:CHOOSE_A_STRONG_PASSWORD@127.0.0.1:5432/neeldesk
```

### 1e. Install and run

```bash
chmod +x neeldesk.sh
./neeldesk.sh setup
./neeldesk.sh start
```

`setup` takes a few minutes. When `start` prints `Dashboard listening on
http://127.0.0.1:8420`, the server is up. Press `Ctrl+C` to stop it for now; the next
section shows how to keep it running after you close SSH.

---

## 2. Every time after that (the second command)

Paste this **one line** after logging in over SSH:

```bash
tmux new -As neeldesk 'cd ~/Neeldesk-Trading && ./neeldesk.sh start'
```

`tmux` keeps NEELDESK running after you close SSH.

| Action | How |
|---|---|
| Leave it running and exit | Press `Ctrl+B`, release, then press `D` |
| Come back and watch the logs | `tmux attach -t neeldesk` |
| Stop NEELDESK | `cd ~/Neeldesk-Trading && ./neeldesk.sh stop` |
| Check it | `cd ~/Neeldesk-Trading && ./neeldesk.sh status` |

### Open the dashboard from your own computer

The dashboard listens on `127.0.0.1` only, which is deliberate. Reach it through an SSH
tunnel (run this on **your PC**, not on the VPS):

```bash
ssh -L 8420:127.0.0.1:8420 YOUR_USER@YOUR_VPS_IP
```

Then open **http://127.0.0.1:8420** on your PC. Never expose plain HTTP to the internet;
for a public address use Caddy with HTTPS (`deploy/Caddyfile.example`).

---

## Optional: start automatically on boot (systemd)

For a production LIVE host, run NEELDESK as a service under its own account. The full,
tested procedure is in `RUNBOOK.md`, section 2 ("Install as a service"). Once installed,
the second command becomes:

```bash
sudo systemctl start neeldesk
```

and logs are `sudo journalctl -u neeldesk -f`.

## Update to the latest code

```bash
cd ~/Neeldesk-Trading
./neeldesk.sh stop
git pull
./neeldesk.sh setup
tmux new -As neeldesk 'cd ~/Neeldesk-Trading && ./neeldesk.sh start'
```

## If something goes wrong

| Problem | Fix |
|---|---|
| `another instance is running` | `./neeldesk.sh status`, then `./neeldesk.sh stop` |
| Dashboard shows `frontend_not_built` | `./neeldesk.sh setup` |
| HTTP 451 from Binance | The VPS region is blocked; move to a supported region |
| `-1021` timestamp errors | `sudo systemctl enable --now chrony` |
| `setup` asks `Admin password for PostgreSQL user 'postgres'` | Your `.env` is from an old clone and still points at PostgreSQL. Press `Ctrl+C`, then run `git pull`, `cp .env.example .env` and `./neeldesk.sh setup` again |
| `uv venv`: `A virtual environment already exists` | Fine, it is already there. Use `uv venv --clear --python 3.12 .venv` to rebuild it |
| Anything else | `./neeldesk.sh status` and `RUNBOOK.md`, section 9 |

Before any LIVE trade, complete the checklist in `RUNBOOK.md`, section 1.
