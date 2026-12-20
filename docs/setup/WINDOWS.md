# NEELDESK on Windows 10 / 11

Runs NEELDESK on a Windows PC with PowerShell 5.1 or 7.

> **PAPER / demo is the safe default.** A home PC sleeps, reboots and changes IP, which
> breaks the Binance IP whitelist and leaves positions unmanaged. Run LIVE on a VPS
> (see `VPS.md`), not on a home PC.

**You need:** Windows 10/11, about 2 GB free storage, a working internet connection.

---

## 1. First time only (one-time setup)

### 1a. Install the tools

Open **PowerShell as Administrator** (right-click Start, "Terminal (Admin)") and run:

```powershell
winget install --id Python.Python.3.12 -e
winget install --id OpenJS.NodeJS.LTS -e
winget install --id Git.Git -e
```

**Close PowerShell and open a new normal (non-admin) PowerShell** so the new programs
are found. Check:

```powershell
python --version
node --version
git --version
```

`python --version` must print `Python 3.12.x`.

### 1b. Download the project

```powershell
cd $HOME
git clone https://github.com/mainnetwallet/Neeldesk-Trading.git
cd Neeldesk-Trading
```

### 1c. Configure (one value to add)

```powershell
Copy-Item .env.example .env

# Adds your AI key (UTF-8 without BOM, safe on PowerShell 5.1). Replace YOUR_KEY first.
$p = Join-Path (Get-Location) ".env"
$t = [IO.File]::ReadAllText($p, [Text.Encoding]::UTF8) -replace '(?m)^OPENAI_API_KEY=.*$', 'OPENAI_API_KEY=YOUR_KEY'
[IO.File]::WriteAllText($p, $t, (New-Object Text.UTF8Encoding($false)))
```

Replace `YOUR_KEY` with your AI router key. That is the only value you add.

`.env.example` is already set for testing: SQLite database, the AI router
(`https://apirouterclaude.onrender.com/v1`), `NEELDESK_ENV=demo`, `ALLOW_LIVE=false`, and an
automatically generated session secret. Dashboard login: user `admin`, password
`neeldesk-test`.

The Binance keys are still placeholders, so the dashboard and PAPER book run but exchange
calls that need a key will fail. Add your **demo/testnet** `BINANCE_API_KEY` /
`BINANCE_API_SECRET` later with `notepad .env`. If your router uses a different model name,
set `OPENAI_MODEL` too.

These defaults are for local testing only. Before any LIVE use, set a real dashboard
password and your own keys, and follow `RUNBOOK.md`.

### 1d. Install and run

```powershell
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 setup
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 start
```

`setup` takes several minutes (Python packages and the dashboard build). When `start`
prints `Dashboard listening on http://127.0.0.1:8420`, open that address in your browser
and log in as `admin` with password `neeldesk-test`.

If Windows Firewall asks about Python, choose **Private networks** only.

---

## 2. Every time after that (the second command)

Open PowerShell and paste this **one line**:

```powershell
cd $HOME\Neeldesk-Trading; powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 start
```

Then open **http://127.0.0.1:8420** in your browser.

**To stop:** press `Ctrl+C` in that window, or from another window run
`powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 stop`.

Keep the PowerShell window open while NEELDESK runs, and stop Windows from sleeping
(Settings, System, Power: set "Sleep" to **Never** while plugged in).

---

## Update to the latest code

```powershell
cd $HOME\Neeldesk-Trading
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 stop
git pull
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 setup
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 start
```

## If something goes wrong

| Problem | Fix |
|---|---|
| `python` or `node` not found | Close and reopen PowerShell; if still missing, repeat step 1a |
| `running scripts is disabled` | Use the full `powershell -ExecutionPolicy Bypass -File ...` form shown above |
| `another instance is running` | `.\neeldesk.ps1 status`, then `.\neeldesk.ps1 stop` |
| Dashboard shows `frontend_not_built` | Run the `setup` command again |
| Binance timestamp errors (`-1021`) | Settings, Time and language, Date and time: turn on "Set time automatically" and click "Sync now" |
| Anything else | Run `.\neeldesk.ps1 status` and see `RUNBOOK.md`, section 9 |
