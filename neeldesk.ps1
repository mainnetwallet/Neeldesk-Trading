<#
.SYNOPSIS
    NEELDESK launcher for Windows PowerShell 5.1 and PowerShell 7+.

.DESCRIPTION
    A thin wrapper around the Python CLI. All real logic lives in
    src\neeldesk\cli.py, so the Windows and Linux entry points can never drift
    apart. This script forwards every argument to `neeldesk.cli`, sets
    PYTHONPATH to the repo's src directory, and passes the exit code through.

    This file MUST stay compatible with Windows PowerShell 5.1, which ships with
    Windows 10/11 and Server 2016+. It deliberately uses no PowerShell 7-only
    syntax:

      * no `&&` or `||` pipeline chains
      * no null-coalescing `??` or null-conditional `?.`
      * no ternary `? :`
      * no `-Parallel` on ForEach-Object
      * no `ForEach-Object -Parallel`, no `using namespace`
      * no `$IsWindows` / `$IsLinux` / `$IsMacOS` automatic variables

    Only [CmdletBinding()], param(), $args and &-invocation are used.

.PARAMETER Help
    Show usage information and exit.

.EXAMPLE
    # Recommended invocation (bypasses the execution policy for this one call
    # without changing any machine-wide or user-wide setting):
    powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 setup

.EXAMPLE
    # PowerShell 7:
    pwsh -ExecutionPolicy Bypass -File .\neeldesk.ps1 status --json

.EXAMPLE
    # From an already-open, appropriately-scoped shell:
    .\neeldesk.ps1 start

.EXAMPLE
    # Arguments with spaces are quoted normally:
    .\neeldesk.ps1 backup --out-dir "D:\NEELDESK Backups"

.EXAMPLE
    # Extra pytest arguments after `--`:
    .\neeldesk.ps1 test -- -k test_cli

.NOTES
    Execution policy
    ----------------
    Windows blocks unsigned local scripts by default. The permanent fix is an
    elevated, per-machine setting:

        Set-ExecutionPolicy -Scope LocalMachine -ExecutionPolicy RemoteSigned

    The per-invocation alternative, which never changes machine state, is the
    `-ExecutionPolicy Bypass -File` form shown above. Never use
    `Set-ExecutionPolicy Unrestricted`.

    Exit codes
    ----------
    0   success
    1   failure
    2   usage error
    3   another NEELDESK instance already holds the lock
    4   the local control endpoint is unavailable
    5   preflight failed
    6   restore consistency check failed

    Interpreter resolution order
    ----------------------------
    1. $env:NEELDESK_PYTHON          (explicit override)
    2. <repo>\.venv\Scripts\python.exe   (created by `setup`)
    3. python.exe on PATH
#>

[CmdletBinding()]
param(
    [switch]$Help
)

# --- Usage block -------------------------------------------------------------
function Show-NeeldeskUsage {
    $usage = @'
NEELDESK - autonomous Binance USD-M futures trading desk (Windows launcher)

Usage:
  .\neeldesk.ps1 <command> [options]

Commands:
  setup              Idempotent 3-step installation (check / install / database)
  start              Run in the foreground (data, engine, API, dashboard)
  stop               Request a graceful stop through the local control endpoint
  restart            Stop, then start
  status             Show environment, database, lock and health status
  preflight          Read-only safety checks (never places an order)
  migrate            Run idempotent database migrations and seed rows
  backup             Create an encrypted backup of the database
  restore [file]     Decrypt, restore and verify a backup
  install-service    Register the Task Scheduler task (needs Administrator)
  kill               Trigger the kill switch (--scope LIVE|ALL)
  test               Run pytest (and Vitest when frontend\ exists)

Global options:
  --help, -h         Show this help (or `.\neeldesk.ps1 <command> --help`)
  --json             Machine-readable JSON output
  --verbose, -v      Extra diagnostic output
  --dry-run          Show what would be done without changing anything
  --database-url URL Override DATABASE_URL for a single command
  --version          Print the version and exit

Recommended invocation (no machine state is changed):
  powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 setup

Examples:
  .\neeldesk.ps1 setup check
  $env:DATABASE_URL = "sqlite+aiosqlite:///./neeldesk.db"
  .\neeldesk.ps1 migrate
  .\neeldesk.ps1 status --json
  .\neeldesk.ps1 backup --out-dir "D:\NEELDESK Backups"
  .\neeldesk.ps1 test -- -k test_cli

Linux users run ./neeldesk.sh instead.
'@
    Write-Host $usage
}

# --- Help --------------------------------------------------------------------
if ($Help.IsPresent) {
    Show-NeeldeskUsage
    exit 0
}

# --- Repo root ---------------------------------------------------------------
# $PSScriptRoot is defined for script files in PowerShell 2.0 and later, so it is
# safe in 5.1. It is empty only when the text is pasted into a console session.
$RepoRoot = $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($RepoRoot)) {
    $RepoRoot = (Get-Location).ProviderPath
}
$SrcPath = Join-Path -Path $RepoRoot -ChildPath "src"

# --- No arguments: print usage ----------------------------------------------
if ($args.Count -eq 0) {
    Show-NeeldeskUsage
    exit 0
}

# `-h` / `--help` / `help` as the first token show our own usage.
$FirstArg = [string]$args[0]
if ($FirstArg -eq "-h" -or $FirstArg -eq "--help" -or $FirstArg -eq "help") {
    Show-NeeldeskUsage
    exit 0
}

if (-not (Test-Path -LiteralPath $SrcPath -PathType Container)) {
    Write-Host ("neeldesk.ps1: source directory not found: " + $SrcPath) -ForegroundColor Red
    Write-Host "This script must live in the NEELDESK repository root." -ForegroundColor Red
    exit 1
}

# --- Interpreter discovery ---------------------------------------------------
$PythonExe = $null

if (-not [string]::IsNullOrWhiteSpace($env:NEELDESK_PYTHON)) {
    if (Test-Path -LiteralPath $env:NEELDESK_PYTHON -PathType Leaf) {
        $PythonExe = $env:NEELDESK_PYTHON
    }
    else {
        Write-Host ("neeldesk.ps1: NEELDESK_PYTHON=" + $env:NEELDESK_PYTHON + " does not exist") -ForegroundColor Red
        exit 1
    }
}

if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    $VenvPython = Join-Path -Path $RepoRoot -ChildPath ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $VenvPython -PathType Leaf) {
        $PythonExe = $VenvPython
    }
}

if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    # Get-Command returns $null when python.exe is absent, which is a normal
    # condition here rather than an error, so -ErrorAction is explicit.
    $PathPython = Get-Command -Name "python.exe" -ErrorAction SilentlyContinue
    if ($null -ne $PathPython) {
        $PythonExe = $PathPython.Source
    }
}

if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    Write-Host "neeldesk.ps1: no Python interpreter found." -ForegroundColor Red
    Write-Host ""
    Write-Host "Install Python 3.12+ and re-run '.\neeldesk.ps1 setup', or set NEELDESK_PYTHON"
    Write-Host "to an existing interpreter path. An elevated PowerShell is required:"
    Write-Host ""
    Write-Host "    winget install --id Python.Python.3.12 -e --source winget"
    Write-Host ""
    Write-Host "Linux users run ./neeldesk.sh instead."
    exit 1
}

# --- Environment -------------------------------------------------------------
# Prepend ours so an inherited PYTHONPATH cannot shadow the project's modules.
if ([string]::IsNullOrWhiteSpace($env:PYTHONPATH)) {
    $env:PYTHONPATH = $SrcPath
}
else {
    $env:PYTHONPATH = $SrcPath + [System.IO.Path]::PathSeparator + $env:PYTHONPATH
}
# UTF-8 everywhere so log lines and file paths with non-ASCII characters work.
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

# --- Forward every argument to the CLI --------------------------------------
# & invokes the executable directly (no cmd.exe, so quoting and paths with
# spaces are preserved exactly). $args splats unchanged.
& $PythonExe -m "neeldesk.cli" @args
$ExitCode = $LASTEXITCODE

if ($null -eq $ExitCode) {
    # Defensive: a launched process always sets $LASTEXITCODE, but never let the
    # wrapper report success for an unknown outcome.
    $ExitCode = 1
}

exit $ExitCode