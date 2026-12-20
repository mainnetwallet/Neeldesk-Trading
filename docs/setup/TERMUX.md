# NEELDESK on Android (Termux)

Runs NEELDESK on an Android phone inside an Ubuntu environment (`proot-distro`), so
the normal Linux install works unchanged.

> **PAPER / demo only.** Do not run LIVE on a phone. Android can pause or kill the
> app at any time, and nothing will trail your stops while it is stopped. A phone also
> uses SQLite, and LIVE must not use SQLite (see `RUNBOOK.md`, section 1).

**You need:** Android 8+, about 3 GB free storage, a working internet connection.
Install **Termux from F-Droid** (the Play Store build is outdated and breaks `pkg`).

---

## 1. First time only (one-time setup)

### 1a. In Termux

```bash
pkg update -y && pkg upgrade -y
pkg install -y proot-distro git
proot-distro install ubuntu
```

### 1b. Enter Ubuntu

```bash
proot-distro login ubuntu
```

The prompt changes to `root@localhost:~#`. **Everything from here runs inside Ubuntu.**
(`pkg` and `proot-distro` do not work inside Ubuntu; they are Termux commands. To go
back to Termux, type `exit`.)

### 1c. Install the tools

```bash
apt update && apt install -y git curl nano nodejs
npm --version
```

If the last line says `npm: command not found`, run `apt install -y npm`.

### 1d. Get Python 3.12

NEELDESK needs **Python 3.12**, and newer Ubuntu images do not have a `python3.12`
package (they ship a newer Python). `uv` downloads the exact version for you:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.12
```

### 1e. Download the project and create its Python 3.12 environment

```bash
cd ~
git clone https://github.com/mainnetwallet/Neeldesk-Trading.git
cd Neeldesk-Trading
uv venv --python 3.12 .venv
.venv/bin/python --version
```

The last line must print `Python 3.12.x`. `setup` reuses this `.venv`.

### 1f. Configure

```bash
cp .env.example .env
sed -i 's#^DATABASE_URL=.*#DATABASE_URL=sqlite+aiosqlite:///./neeldesk.db#' .env
nano .env
```

The `sed` line sets `DATABASE_URL` to SQLite for you, so leave that line alone. In nano,
change these lines (save with `Ctrl+O`, `Enter`, then `Ctrl+X`):

| Line | Set it to |
|---|---|
| `DASHBOARD_ADMIN_PASSWORD` | your own password |
| `SESSION_SECRET_KEY` | a long random string (make one with `head -c 32 /dev/urandom \| od -An -tx1 \| tr -d ' \n'`) |
| `BINANCE_API_KEY` / `BINANCE_API_SECRET` | your **demo/testnet** key |
| `OPENAI_API_KEY` | your key |

Leave `NEELDESK_ENV=demo` and `ALLOW_LIVE=false`.

### 1g. Install and run

```bash
chmod +x neeldesk.sh
./neeldesk.sh setup
./neeldesk.sh start
```

`setup` takes several minutes (it installs Python packages and builds the dashboard).
When `start` prints `Dashboard listening on http://127.0.0.1:8420`, open that address in
your phone's browser and log in as `admin` with your password.

---

## 2. Every time after that (the second command)

Open Termux (not Ubuntu) and paste this **one line**:

```bash
termux-wake-lock; proot-distro login ubuntu -- bash -lc "cd ~/Neeldesk-Trading && ./neeldesk.sh start"
```

Then open **http://127.0.0.1:8420** in the browser.

`termux-wake-lock` stops Android from sleeping Termux while NEELDESK runs.

**To stop:** press `Ctrl+C` in Termux, then run `termux-wake-unlock`.

---

## Keeping it alive

- Phone Settings, Apps, Termux, Battery: set to **Unrestricted / Don't optimize**.
- Keep the Termux notification visible. Swiping Termux away from recent apps can end it.
- Keep the screen on or the phone charging for long runs.

## Update to the latest code

```bash
proot-distro login ubuntu -- bash -lc "cd ~/Neeldesk-Trading && git pull && ./neeldesk.sh setup"
```

## If something goes wrong

| Problem | Fix |
|---|---|
| `Unable to locate package python3.12` | Normal on new Ubuntu. Follow step 1d (uv) instead of `apt` |
| `pkg: Cannot run 'pkg' command as root` | You are inside Ubuntu. `pkg` only works in Termux; type `exit` first |
| `uv: command not found` | Run `export PATH="$HOME/.local/bin:$PATH"` and try again |
| Dashboard shows `frontend_not_built` | Run `./neeldesk.sh setup` again |
| `another instance is running` | `./neeldesk.sh status`, then `./neeldesk.sh stop` |
| `npm` runs out of memory during `setup` | Close other apps and run `./neeldesk.sh setup` again; it resumes |
| Binance timestamp errors (`-1021`) | Turn on automatic date and time in Android settings |
| Anything else | Run `./neeldesk.sh status` and see `RUNBOOK.md`, section 9 |
