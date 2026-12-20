"""NEELDESK cross-platform command line interface.

One CLI for Windows (PowerShell 5.1/7 via ``neeldesk.ps1``) and Linux
(``neeldesk.sh``).  Everything is ``pathlib`` + UTF-8, asynchronous work runs
under :func:`asyncio.run`, and **no POSIX-only facility is used**: there is no
``fcntl``, no ``os.fork``, and no ``loop.add_signal_handler``.  Shutdown is
requested through the authenticated local control endpoint described in
DECISIONS.md D-04, which behaves identically on both platforms.

Subcommands
-----------
``setup``            idempotent three-step installation (check / install / provision)
``start``            foreground run of data, engine, API and dashboard
``stop``             authenticated local stop, then stale-file cleanup
``restart``          ``stop`` followed by ``start``
``status``           environment, database, lock and health snapshot
``preflight``        read-only safety checks; never places an order
``migrate``          idempotent migrations + seed rows
``backup``           encrypted backup (delegates to ``neeldesk.services.backup``)
``restore``          verified restore with a consistency check
``install-service``  systemd unit (Linux) or Task Scheduler task (Windows)
``kill``             kill switch through the live app, or a persisted request
``test``             ``pytest`` and ``npm test``

Exit codes
----------
``0`` success · ``1`` failure · ``2`` usage error (argparse) · ``3`` another
instance already holds the lock · ``4`` control endpoint unavailable ·
``5`` preflight failed · ``6`` consistency check failed.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from neeldesk.version import CODE_VERSION, __version__

logger = logging.getLogger("neeldesk.cli")

# --------------------------------------------------------------------------
# Exit codes
# --------------------------------------------------------------------------

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_ALREADY_RUNNING = 3
EXIT_CONTROL_UNAVAILABLE = 4
EXIT_PREFLIGHT_FAILED = 5
EXIT_CONSISTENCY_FAILED = 6
EXIT_INTERRUPTED = 130

#: Files the CLI persists in the working directory.  All are in ``.gitignore``.
KILL_SWITCH_REQUEST_FILE = ".neeldesk.kill_request.json"
PREFLIGHT_RESULT_FILE = ".neeldesk.preflight.json"
RUNTIME_FILE_NAME = ".neeldesk.runtime.json"
LOCK_FILE_NAME = ".neeldesk.lock"

MIN_PYTHON = (3, 12)
MIN_POSTGRES_MAJOR = 15
MIN_PG_DUMP_MAJOR = 15

#: Modules the ``start`` command needs.  Kept in one place so the error message
#: naming a missing module is always precise.
API_APP_MODULE = "neeldesk.api.app"
ENGINE_APP_MODULE = "neeldesk.engine.app"
PREFLIGHT_MODULE = "neeldesk.services.preflight"


# --------------------------------------------------------------------------
# Console output
# --------------------------------------------------------------------------


class Console:
    """Human-friendly progress output with ``[ok]``/``[warn]``/``[fail]`` prefixes.

    Every method is safe to call on a Windows console that cannot encode an
    arbitrary glyph: the writer degrades to ASCII rather than raising
    ``UnicodeEncodeError``.

    In ``--json`` mode all human progress is written to **stderr** so that stdout
    carries exactly one parseable JSON document and nothing else.  That lets
    ``neeldesk status --json | jq .`` work while the operator still sees progress.
    """

    def __init__(self, *, verbose: bool = False, json_mode: bool = False, stream: Any = None) -> None:
        self.verbose = verbose
        self.json_mode = json_mode
        if stream is not None:
            self._stream = stream
        elif json_mode:
            self._stream = sys.stderr
        else:
            self._stream = sys.stdout
        self._ascii_only = self._detect_ascii_only()

    @staticmethod
    def _detect_ascii_only() -> bool:
        stream = sys.stderr if sys.stdout is None else sys.stdout
        encoding = getattr(stream, "encoding", None) or "utf-8"
        try:
            "✓".encode(encoding)
            return False
        except (UnicodeEncodeError, LookupError):
            return True

    def _emit(self, text: str) -> None:
        if self._ascii_only:
            text = text.encode("ascii", errors="replace").decode("ascii")
        try:
            print(text, file=self._stream, flush=True)
        except UnicodeEncodeError:  # pragma: no cover - last-resort guard
            print(text.encode("ascii", errors="replace").decode("ascii"), file=self._stream)

    # -- prefixes ----------------------------------------------------------
    def ok(self, message: str) -> None:
        self._emit(f"[ok] {message}")

    def warn(self, message: str) -> None:
        self._emit(f"[warn] {message}")

    def fail(self, message: str) -> None:
        self._emit(f"[fail] {message}")

    def info(self, message: str) -> None:
        self._emit(f"[info] {message}")

    def step(self, message: str) -> None:
        self._emit(f"==> {message}")

    def debug(self, message: str) -> None:
        if self.verbose:
            self._emit(f"[debug] {message}")

    def plain(self, message: str = "") -> None:
        self._emit(message)

    def heading(self, title: str) -> None:
        self._emit("")
        self._emit(title)
        self._emit("-" * max(8, min(len(title), 72)))

    def emit_json(self, payload: Any) -> None:
        """Machine-readable output; always plain ASCII-safe JSON."""
        emit_json(payload)


def emit_json(payload: Any) -> None:
    """Write a JSON document to stdout (used by ``--json`` modes)."""
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, default=str))
    sys.stdout.write("\n")
    sys.stdout.flush()


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def is_windows() -> bool:
    return os.name == "nt"


def repo_root() -> Path:
    """Repository root, derived from this file's location (``src/neeldesk``)."""
    return Path(__file__).resolve().parents[2]


def utc_now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_private(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically and restrict permissions best-effort."""
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    restrict_file(path)


def restrict_file(path: Path) -> bool:
    """``chmod 600`` on POSIX, ``icacls`` on Windows.  Best effort."""
    if not path.exists():
        return False
    if os.name == "posix":
        try:
            path.chmod(0o600)
            return True
        except OSError:  # pragma: no cover - exotic filesystem
            return False
    return _icacls_restrict(path)  # pragma: no cover - Windows path


def _icacls_restrict(path: Path) -> bool:  # pragma: no cover - Windows only
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if not user:
        return False
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            check=False,
            capture_output=True,
            shell=False,
        )
        return True
    except OSError:
        return False


def restrict_env_file(path: Path, console: Console) -> None:
    """Restrict permissions on ``.env`` (spec section 3.1 step 2)."""
    if not path.is_file():
        return
    if os.name == "posix":
        try:
            current = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            console.warn(f"Could not read permissions of {path}; skipping.")
            return
        if current & 0o077:
            try:
                path.chmod(0o600)
                console.ok(f"Restricted {path.name} to 0600 (was {oct(current)}).")
            except OSError as exc:
                console.warn(f"Could not restrict {path.name} to 0600: {exc}")
        else:
            console.info(f"{path.name} permissions already restricted ({oct(current)}).")
    else:  # pragma: no cover - Windows
        if _icacls_restrict(path):
            console.ok(f"Restricted {path.name} with icacls (owner-only).")
        else:
            console.warn(
                f"Could not restrict {path.name} with icacls. Run PowerShell as "
                "Administrator, or move the file to an NTFS folder without inherited "
                "permissions."
            )


@dataclass(slots=True)
class Command:
    """A subprocess we intend to run, described so ``--dry-run`` can print it."""

    argv: list[str]
    description: str
    cwd: Path | None = None
    env: dict[str, str] | None = None
    shell: bool = False

    def render(self) -> str:
        return " ".join(_quote(a) for a in self.argv)


def _quote(part: str) -> str:
    """Quote one argv element for display only (never for execution)."""
    if not part:
        return '""'
    if re.search(r"[\s\"'&|<>()^]", part):
        return '"' + part.replace('"', '\\"') + '"'
    return part


def which(name: str) -> str | None:
    return shutil.which(name)


def run_command(
    command: Command,
    console: Console,
    *,
    dry_run: bool = False,
    timeout: float | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess with a clear log line; ``shell=False`` always."""
    console.debug(f"$ {command.render()}")
    if dry_run:
        console.info(f"[dry-run] would run: {command.render()}")
        return subprocess.CompletedProcess(command.argv, 0, "", "")
    argv = list(command.argv)
    if is_windows() and not command.shell and argv:
        # CreateProcess only auto-appends ``.exe``, so a bare ``npm`` (``npm.cmd``) is not
        # found. ``which`` honours PATHEXT and returns the real ``npm.cmd`` path.
        argv[0] = which(argv[0]) or argv[0]
    try:
        completed = subprocess.run(
            argv,
            cwd=str(command.cwd) if command.cwd else None,
            env=command.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=command.shell,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        if check:
            raise CliError(f"{command.description}: {command.argv[0]} not found on PATH ({exc})")
        console.warn(f"{command.description}: {command.argv[0]} not found on PATH")
        return subprocess.CompletedProcess(command.argv, 127, "", str(exc))
    except subprocess.TimeoutExpired as exc:
        if check:
            raise CliError(f"{command.description}: timed out after {timeout:.0f}s")
        console.warn(f"{command.description}: timed out after {timeout:.0f}s")
        return subprocess.CompletedProcess(command.argv, 124, "", str(exc))
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else "no output"
        raise CliError(f"{command.description} failed (exit {completed.returncode}): {tail}")
    return completed


class CliError(RuntimeError):
    """A user-facing failure; ``main`` turns it into ``[fail]`` plus exit code 1."""


def command_exists(name: str) -> bool:
    return which(name) is not None


# --------------------------------------------------------------------------
# Settings loading
# --------------------------------------------------------------------------


def load_settings(*, env_file: Path | None = None, console: Console | None = None):
    """Load :class:`~neeldesk.config.Settings` with a clear failure message.

    ``DATABASE_URL`` may legitimately be a PostgreSQL URL that no local server
    answers; loading the *settings* never requires a reachable database, so this
    only fails on invalid configuration.
    """
    from neeldesk.config import reload_settings

    if env_file is not None:
        os.environ["NEELDESK_ENV_FILE"] = str(env_file)
    try:
        return reload_settings()
    except Exception as exc:  # pydantic ValidationError and friends
        message = f"Configuration is invalid: {exc}"
        if console is not None:
            console.fail(message)
            console.plain(
                "Fix the offending value in .env (see .env.example for every documented "
                "variable) and run the command again."
            )
            raise CliError(message) from exc
        raise


def database_url_override(args: argparse.Namespace) -> str | None:
    """``--database-url`` wins over ``DATABASE_URL`` for single commands."""
    return getattr(args, "database_url", None)


def apply_database_url_override(settings, url: str | None):
    """Return settings whose ``database_url`` is overridden when requested."""
    if not url:
        return settings
    from neeldesk.db import normalize_url

    normalized = normalize_url(url)
    object.__setattr__(settings, "database_url", normalized)
    return settings


def database_kind(url: str) -> str:
    from neeldesk.db import is_postgres

    try:
        return "postgresql" if is_postgres(url) else "sqlite"
    except Exception:
        return "unknown"


def safe_database_url(url: str) -> str:
    """A URL safe to print: the password is replaced by ``***``."""
    from neeldesk.services import backup as backup_service

    return backup_service.redact_url(url)


# --------------------------------------------------------------------------
# Database helpers shared by migrate/status/backup/restore
# --------------------------------------------------------------------------


async def _run_migrations(settings, *, console: Console | None = None):
    """Migrations + seed rows on the configured database.  Idempotent."""
    from neeldesk.db.migrations import ensure_seed_rows, run_migrations

    engine = make_probe_engine(settings)
    try:
        result = await run_migrations(engine)
        await ensure_seed_rows(engine, paper_balance=str(settings.paper_start_balance))
        return result
    finally:
        await engine.dispose()


def make_probe_engine(settings):
    """Build a short-lived engine for read-only probes (the caller disposes it).

    ``pool=False`` selects SQLAlchemy's ``NullPool``, which is right for a probe
    that opens one connection and exits: no pooled connections are left behind.
    Both defects this helper previously worked around (psycopg rejecting an
    asyncpg-only ``server_settings`` argument, and ``NullPool`` being given pool
    sizing) are fixed in :func:`neeldesk.db.create_engine`, so this now simply
    delegates to it.
    """
    from neeldesk.db import create_engine

    return create_engine(settings, pool=False)


async def probe_database_info(settings):
    """Return ``DatabaseInfo`` or raise a clear error naming the backend."""
    from neeldesk.db import probe_database

    engine = make_probe_engine(settings)
    try:
        return await probe_database(engine)
    finally:
        await engine.dispose()


async def table_names(settings) -> list[str]:
    from sqlalchemy import text

    engine = make_probe_engine(settings)
    try:
        async with engine.connect() as conn:
            if engine.url.get_backend_name().startswith("postgresql"):
                rows = await conn.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema='public' ORDER BY table_name"
                    )
                )
            else:
                rows = await conn.execute(
                    text(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    )
                )
            return [str(r[0]) for r in rows]
    finally:
        await engine.dispose()


async def schema_version_of(settings) -> int | None:
    from sqlalchemy import text

    engine = make_probe_engine(settings)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(
                text("SELECT value FROM system_state WHERE key='schema_version'")
            )
            raw = result.scalar()
            try:
                return int(raw) if raw is not None else None
            except (TypeError, ValueError):
                return None
    except Exception:
        return None
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------
# Step 1: `setup check` — detect the toolchain
# --------------------------------------------------------------------------


@dataclass
class CheckResult:
    name: str
    ok: bool
    version: str
    required: str
    install: list[str] = field(default_factory=list)
    install_hint: str = ""
    detail: str = ""
    optional: bool = False
    #: Structured extras (e.g. ``{"server_reachable": False}``) so callers never
    #: have to re-parse the human-readable ``detail`` string.
    facts: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "version": self.version,
            "required": self.required,
            "detail": self.detail,
            "optional": self.optional,
            "facts": self.facts,
            "install": " ".join(_quote(p) for p in self.install) if self.install else "",
            "install_hint": self.install_hint,
        }


def detect_os() -> dict[str, str]:
    system = platform.system().lower()
    release = platform.release()
    machine = platform.machine()
    distro = ""
    family = "unknown"
    if system == "linux":
        family = "debian"
        try:
            text = Path("/etc/os-release").read_text(encoding="utf-8")
            values = dict(
                line.split("=", 1)
                for line in text.splitlines()
                if "=" in line and not line.startswith("#")
            )
            distro = values.get("PRETTY_NAME", "").strip().strip('"')
            ident = (values.get("ID", "") + " " + values.get("ID_LIKE", "")).lower()
            if any(name in ident for name in ("rhel", "fedora", "centos", "rocky", "almalinux")):
                family = "rhel"
            elif "alpine" in ident:
                family = "alpine"
            elif "suse" in ident:
                family = "suse"
        except OSError:  # pragma: no cover
            distro = ""
        if not distro:
            distro = f"Linux {release}"
    elif system == "darwin":
        family = "macos"
        distro = f"macOS {platform.mac_ver()[0]}"
    elif system == "windows":
        family = "windows"
        distro = f"Windows {platform.version()}"
    else:  # pragma: no cover - other platforms
        distro = f"{platform.system()} {release}"
    return {
        "system": system,
        "family": family,
        "distro": distro,
        "machine": machine,
        "python": platform.python_version(),
        "platform": sys.platform,
    }


def _has_elevated_rights() -> bool:
    """True when the current process is root/Administrator."""
    if os.name == "posix":
        try:
            return os.geteuid() == 0
        except AttributeError:  # pragma: no cover
            return False
    try:  # pragma: no cover - Windows only
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover
        return False


def _python_install_command(osinfo: dict[str, str]) -> tuple[list[str], str]:
    if osinfo["family"] == "windows":
        return (
            ["winget", "install", "--id", "Python.Python.3.12", "-e", "--source", "winget"],
            "Requires an elevated PowerShell (Run as Administrator).",
        )
    if osinfo["family"] == "macos":
        return (["brew", "install", "python@3.12"], "Requires Homebrew.")
    if osinfo["family"] == "rhel":
        return (
            ["sudo", "dnf", "install", "-y", "python3.12", "python3.12-pip"],
            "Requires sudo on RHEL/Fedora/Rocky.",
        )
    return (
        ["sudo", "apt-get", "install", "-y", "python3.12", "python3.12-venv"],
        "Requires sudo on Ubuntu/Debian.",
    )


def _postgres_install_command(osinfo: dict[str, str]) -> tuple[list[str], str]:
    if osinfo["family"] == "windows":
        return (
            [
                "winget",
                "install",
                "--id",
                "PostgreSQL.PostgreSQL.15",
                "-e",
                "--source",
                "winget",
            ],
            "Requires an elevated PowerShell (Run as Administrator). Installs the "
            "server, psql, pg_dump and pg_restore.",
        )
    if osinfo["family"] == "macos":
        return (["brew", "install", "postgresql@15"], "Requires Homebrew.")
    if osinfo["family"] == "rhel":
        return (
            [
                "sudo",
                "dnf",
                "install",
                "-y",
                "postgresql-server",
                "postgresql-contrib",
            ],
            "Requires sudo; then run `sudo postgresql-setup --initdb`.",
        )
    return (
        ["sudo", "apt-get", "install", "-y", "postgresql-15", "postgresql-client-15"],
        "Requires sudo on Ubuntu/Debian (the PGDG apt repository provides version 15).",
    )


def _node_install_command(osinfo: dict[str, str]) -> tuple[list[str], str]:
    if osinfo["family"] == "windows":
        return (
            ["winget", "install", "--id", "OpenJS.NodeJS.LTS", "-e", "--source", "winget"],
            "Requires an elevated PowerShell (Run as Administrator).",
        )
    if osinfo["family"] == "macos":
        return (["brew", "install", "node@lts"], "Requires Homebrew.")
    if osinfo["family"] == "rhel":
        return (
            ["sudo", "dnf", "install", "-y", "nodejs", "npm"],
            "Requires sudo; NodeSource provides current LTS builds.",
        )
    return (
        ["sudo", "apt-get", "install", "-y", "nodejs", "npm"],
        "Requires sudo; NodeSource provides current LTS builds.",
    )


def _parse_python_version(text: str) -> tuple[int, ...] | None:
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not match:
        return None
    return tuple(int(g) for g in match.groups(default="0"))


def check_python() -> CheckResult:
    version = platform.python_version()
    parsed = _parse_python_version(version) or (0, 0, 0)
    ok = parsed[:2] >= MIN_PYTHON
    result = CheckResult(
        name="Python",
        ok=ok,
        version=version,
        required=f">= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
        detail=f"running interpreter: {sys.executable}",
    )
    if not ok:
        osinfo = detect_os()
        result.install, result.install_hint = _python_install_command(osinfo)
    return result


def check_postgres(*, timeout: float = 5.0) -> CheckResult:
    """Detect PostgreSQL 15+ via ``psql --version`` **or** a real connection.

    The sandbox note matters here: PostgreSQL may be installed but unable to run
    (no SysV shared memory).  A binary that exists but a server that refuses
    connections is reported as installed-but-unreachable, not as missing.
    """
    result = CheckResult(
        name="PostgreSQL",
        ok=False,
        version="",
        required=f">= {MIN_POSTGRES_MAJOR}",
    )
    psql = which("psql")
    version_ok = False
    if psql:
        completed = subprocess.run(
            [psql, "--version"], capture_output=True, text=True, check=False, shell=False
        )
        raw = (completed.stdout or completed.stderr or "").strip()
        result.version = raw
        parsed = _parse_python_version(raw)
        version_ok = bool(parsed and parsed[0] >= MIN_POSTGRES_MAJOR)
        result.detail = f"psql found at {psql}"
        if not version_ok:
            result.detail += f" but it looks older than {MIN_POSTGRES_MAJOR}"
    else:
        result.detail = "psql not found on PATH (no PostgreSQL client tools installed)"

    client_ok = command_exists("pg_dump")
    server_ok, server_detail = _try_postgres_connection(timeout=timeout)
    if server_ok:
        result.detail += f"; server reachable ({server_detail})"
    elif version_ok or client_ok:
        result.detail += (
            f"; installed but NO server is reachable ({server_detail}) — PostgreSQL can "
            "be present yet unable to start (for example a container without SysV shared "
            "memory: shmget returns ENOTSUP)"
        )
    else:
        result.detail += f"; no server reachable ({server_detail})"

    # `ok` means the *server* is usable, which is what migrations/start need.
    result.ok = server_ok
    result.install, result.install_hint = _postgres_install_command(detect_os())
    result.facts = {
        "psql_found": bool(psql),
        "version_ok": version_ok,
        "client_tools": client_ok,
        "server_reachable": server_ok,
        "server_detail": server_detail,
        "installed_but_unreachable": (version_ok or client_ok) and not server_ok,
    }
    return result


def _try_postgres_connection(*, timeout: float = 5.0) -> tuple[bool, str]:
    """Attempt a direct connection to a local PostgreSQL server.

    Uses a short-lived synchronous ``psycopg`` connection so this check never
    depends on the project's settings or on an event loop.
    """
    candidates: list[str] = []
    env_url = os.environ.get("DATABASE_URL", "")
    if env_url.startswith("postgres"):
        candidates.append(env_url)
    candidates.append("postgresql://postgres@127.0.0.1:5432/postgres")
    try:
        import psycopg
    except Exception:  # pragma: no cover - psycopg is a hard dependency
        return False, "psycopg is not importable"
    last = "no attempt made"
    for url in candidates:
        try:
            normalized = re.sub(r"^postgresql\+psycopg", "postgresql", url)
            with psycopg.connect(normalized, connect_timeout=int(timeout)) as conn:
                conn.execute("SELECT 1")
            return True, "SELECT 1 succeeded"
        except Exception as exc:
            last = _short_error(exc)
    return False, last


def _short_error(exc: BaseException) -> str:
    text = str(exc).strip().splitlines()
    return text[0] if text else exc.__class__.__name__


def check_node() -> CheckResult:
    result = CheckResult(name="Node.js", ok=False, version="", required="LTS (>= 18)")
    node = which("node")
    if node:
        completed = subprocess.run(
            [node, "--version"], capture_output=True, text=True, check=False, shell=False
        )
        result.version = (completed.stdout or "").strip() or (completed.stderr or "").strip()
        parsed = _parse_python_version(result.version)
        result.ok = bool(parsed and parsed[0] >= 18)
        result.detail = f"found {node}"
        if parsed and parsed[0] % 2 == 0 and parsed[0] >= 18:
            result.detail += " (even major = LTS line)"
    else:
        result.detail = "node not found on PATH"
    result.install, result.install_hint = _node_install_command(detect_os())
    result.facts = {"node_found": bool(node), "npm": command_exists("npm")}
    if not command_exists("npm"):
        result.detail += "; npm is missing (Node.js ships it; check PATH)"
    return result


def check_pg_tools() -> CheckResult:
    """``pg_dump``/``pg_restore`` are needed by ``neeldesk backup``/``restore``."""
    from neeldesk.pgtools import find_pg_tool

    dump = find_pg_tool("pg_dump")
    restore = find_pg_tool("pg_restore")
    result = CheckResult(
        name="PostgreSQL client tools",
        ok=bool(dump and restore),
        version=", ".join(filter(None, [dump or "", restore or ""])),
        required="pg_dump + pg_restore 15+",
        detail=(
            f"pg_dump={dump or 'not found'}; pg_restore={restore or 'not found'}"
        ),
        optional=True,
    )
    result.install, result.install_hint = _postgres_install_command(detect_os())
    return result


def check_venv() -> CheckResult:
    python = venv_python()
    result = CheckResult(
        name="Virtualenv",
        ok=python.exists(),
        version=str(python) if python.exists() else "",
        required=".venv",
        detail=f"{python} {'exists' if python.exists() else 'is missing'}",
    )
    return result


def venv_dir(root: Path | None = None) -> Path:
    return (root or repo_root()) / ".venv"


def venv_python(root: Path | None = None) -> Path:
    base = venv_dir(root) / ("Scripts" if is_windows() else "bin")
    name = "python.exe" if is_windows() else "python"
    return base / name


def current_python() -> Path:
    """The interpreter used for subprocess work: the venv when it exists."""
    candidate = venv_python()
    if candidate.exists():
        return candidate
    return Path(sys.executable)


def setup_check(
    args: argparse.Namespace, console: Console, *, section: dict[str, Any] | None = None
) -> int:
    """``setup check`` — detect the toolchain and print exact install commands.

    When ``section`` is supplied (the ``setup`` command running all three steps)
    the result is written into it instead of being emitted, so the caller can
    produce exactly one JSON document for the whole command.
    """
    osinfo = detect_os()
    elevated = _has_elevated_rights()
    console.heading("NEELDESK setup — step 1/3: environment check")
    console.plain(f"Platform      : {osinfo['distro']} ({osinfo['system']}/{osinfo['machine']})")
    console.plain(f"Python        : {osinfo['python']}")
    console.plain(f"Elevated      : {'yes' if elevated else 'no (root/Administrator required to install system software)'}")
    console.plain(f"Repository    : {repo_root()}")
    console.plain("")

    checks = [
        check_python(),
        check_postgres(),
        check_node(),
        check_pg_tools(),
        check_venv(),
    ]

    missing_required: list[CheckResult] = []
    for check in checks:
        marker = "[ok]" if check.ok else ("[warn]" if check.optional else "[fail]")
        label = f"{marker} {check.name} {check.required}"
        version = f" — {check.version}" if check.version else ""
        console.plain(f"{label}{version}")
        if check.detail:
            console.plain(f"        {check.detail}")
        if not check.ok and check.install:
            console.plain(f"        install: {check.install_hint}")
            console.plain(f"        command: {' '.join(_quote(p) for p in check.install)}")
        if not check.ok and not check.optional:
            missing_required.append(check)

    console.plain("")
    console.heading("PostgreSQL status")
    pg = checks[1]
    if pg.ok:
        console.ok("PostgreSQL 15+ is present and reachable; the CLI will use it.")
    else:
        if pg.facts.get("installed_but_unreachable"):
            console.warn(
                "PostgreSQL is installed but no server accepted a connection. This is "
                "normal in restricted sandboxes (no SysV shared memory) and means the "
                "PostgreSQL path cannot be verified locally."
            )
        else:
            console.warn("PostgreSQL is NOT installed.")
        console.warn(
            "NEELDESK still runs locally in PAPER-only mode against SQLite. Set in .env:"
        )
        console.plain("    DATABASE_URL=sqlite+aiosqlite:///./neeldesk.db")
        console.plain(
            "    (or pass --database-url sqlite+aiosqlite:///./neeldesk.db to a single\n"
            "     command). LIVE must not be enabled on SQLite."
        )
        console.warn(
            "LIVE trading must not be used on SQLite: the advisory lock and the "
            "encrypted PostgreSQL backups assume a real server."
        )

    console.plain("")
    console.heading("What setup can and cannot do")
    console.plain(
        "Without elevated rights it will: create .venv, install Python dependencies\n"
        "from the pinned lockfile, run database migrations, build the dashboard, and\n"
        "restrict .env permissions (chmod 600 / icacls)."
    )
    console.plain(
        "It cannot, without root/Administrator: install Python, PostgreSQL, Node.js\n"
        "or the PostgreSQL client tools, register a systemd service, or create a\n"
        "Task Scheduler task. Use --install to be offered the exact commands above."
    )

    payload = {
        "platform": osinfo,
        "elevated": elevated,
        "checks": [c.as_dict() for c in checks],
        "missing_required": [c.name for c in missing_required],
        "postgres_reachable": pg.ok,
        "sqlite_fallback_url": "sqlite+aiosqlite:///./neeldesk.db",
    }
    if section is not None:
        section.update(payload)
    elif args.json:
        emit_json(payload)
    if missing_required and args.require_postgres:
        console.fail(
            "--require-postgres was given and these are missing: "
            + ", ".join(c.name for c in missing_required)
        )
        return EXIT_FAILURE
    console.ok("Environment check complete.")
    return EXIT_OK


def _confirm(prompt: str, *, assume_yes: bool = False) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        return False
    try:
        answer = input(f"{prompt} [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes")


# --------------------------------------------------------------------------
# Step 2: local installation (no elevated rights required)
# --------------------------------------------------------------------------


def install_python_dependencies(
    args: argparse.Namespace, console: Console, root: Path
) -> None:
    """Create the venv and install dependencies from the lockfile when present."""
    python = venv_python(root)
    if python.exists():
        console.ok(f"Virtualenv already satisfied ({python}).")
    else:
        console.step("Creating virtual environment (.venv)")
        run_command(
            Command([sys.executable, "-m", "venv", str(venv_dir(root))], "create virtualenv"),
            console,
            dry_run=args.dry_run,
        )
        if not args.dry_run and not python.exists():  # pragma: no cover - unusual venv
            raise CliError(
                f"`python -m venv` did not produce {python}. On Debian/Ubuntu install "
                "python3.12-venv, then retry."
            )

    lockfile = root / "requirements.lock"
    if lockfile.is_file():
        console.info(f"Using pinned lockfile {lockfile.name}.")
        target_python = python if python.exists() else current_python()
        if command_exists("uv"):
            run_command(
                Command(
                    _uv_pip_install_argv(str(target_python), ["-r", str(lockfile)]),
                    "install dependencies (uv)",
                ),
                console,
                dry_run=args.dry_run,
            )
        else:
            run_command(
                Command(
                    [str(target_python), "-m", "pip", "install", "-r", str(lockfile)],
                    "install dependencies (pip)",
                ),
                console,
                dry_run=args.dry_run,
            )
    else:
        console.warn(
            "requirements.lock is absent; installing from pyproject.toml instead. "
            "Run `uv pip compile pyproject.toml -o requirements.lock` to pin versions."
        )
        target_python = python if python.exists() else current_python()
        editable = root
        if command_exists("uv"):
            argv = _uv_pip_install_argv(str(target_python), ["-e", f"{editable}[dev]"])
        else:
            argv = [str(target_python), "-m", "pip", "install", "-e", f"{editable}[dev]"]
        run_command(Command(argv, "install dependencies (editable)"), console, dry_run=args.dry_run)
    console.ok("Python dependencies satisfied.")


def _uv_pip_install_argv(target_python: str, extra: list[str]) -> list[str]:
    """Build a ``uv pip install`` argv that is safe across filesystems.

    ``uv`` defaults to **hardlink** mode, which links installed files back to its
    own cache.  A hardlink cannot span filesystems, and when the cache and the
    virtualenv live on different ones (a tmpfs ``/tmp``, a container bind mount, a
    separate volume) the install appears to succeed while producing **broken
    inodes**: ``os.listdir`` still shows the files, but ``os.stat`` and every
    import fail with ``FileNotFoundError``.  The visible symptom is a confusing
    ``No module named pytest.__main__; 'pytest' is a package and cannot be
    directly executed`` when running the test suite, with no hint about the cause.

    ``--link-mode=copy`` sidesteps this entirely at the cost of some disk space,
    which is the right trade for a setup path that has to work on an unknown
    machine.  ``UV_LINK_MODE`` is honoured by uv itself, so an operator who wants
    hardlinks on a single-filesystem host can still set it.
    """
    return [
        "uv",
        "pip",
        "install",
        "--python",
        target_python,
        "--link-mode",
        "copy",
        *extra,
    ]


def install_frontend(args: argparse.Namespace, console: Console, root: Path) -> None:
    """``npm ci && npm run build`` inside ``frontend/`` when it exists."""
    frontend = root / "frontend"
    package_json = frontend / "package.json"
    if not package_json.is_file():
        console.info("frontend/package.json not found; skipping the dashboard build.")
        return
    if args.skip_frontend:
        console.warn("--skip-frontend was given; skipping the dashboard build.")
        return
    if not command_exists("npm"):
        console.warn(
            "npm is not on PATH, so the dashboard cannot be built. The API still "
            "serves the REST/WebSocket contract; install Node.js LTS and re-run "
            "`neeldesk setup`."
        )
        return
    lock = frontend / "package-lock.json"
    if lock.is_file():
        run_command(
            Command(["npm", "ci"], "install frontend dependencies", cwd=frontend),
            console,
            dry_run=args.dry_run,
            timeout=1800,
        )
    else:
        console.warn("frontend/package-lock.json is absent; falling back to `npm install`.")
        run_command(
            Command(["npm", "install"], "install frontend dependencies", cwd=frontend),
            console,
            dry_run=args.dry_run,
            timeout=1800,
        )
    run_command(
        Command(["npm", "run", "build"], "build the dashboard", cwd=frontend),
        console,
        dry_run=args.dry_run,
        timeout=1800,
    )
    console.ok("Dashboard built into frontend/dist.")


def frontend_needs_build(root: Path) -> bool:
    """True when ``frontend/dist`` is missing or older than the dashboard sources."""
    frontend = root / "frontend"
    if not (frontend / "package.json").is_file():
        return False
    built = frontend / "dist" / "index.html"
    if not built.is_file():
        return True
    built_at = built.stat().st_mtime
    watched: list[Path] = [
        frontend / "package.json",
        frontend / "package-lock.json",
        frontend / "index.html",
        frontend / "vite.config.ts",
        frontend / "tailwind.config.js",
    ]
    src = frontend / "src"
    if src.is_dir():
        watched.extend(p for p in src.rglob("*") if p.is_file())
    return any(p.is_file() and p.stat().st_mtime > built_at for p in watched)


def ensure_frontend_built(args: argparse.Namespace, console: Console, root: Path) -> None:
    """Build the dashboard before ``start`` when it is missing or stale.

    Never fatal: the API serves the REST/WebSocket contract without the dashboard, so a
    failed build only warns.
    """
    if getattr(args, "skip_frontend", False) or not frontend_needs_build(root):
        return
    frontend = root / "frontend"
    if not command_exists("npm"):
        console.warn("Dashboard is missing or stale but npm is not on PATH; skipping the build.")
        return
    console.step("Building the dashboard (missing or out of date)")
    try:
        if not (frontend / "node_modules").is_dir():
            installer = ["npm", "ci"] if (frontend / "package-lock.json").is_file() else ["npm", "install"]
            run_command(Command(installer, "install frontend dependencies", cwd=frontend), console, timeout=1800)
        run_command(Command(["npm", "run", "build"], "build the dashboard", cwd=frontend), console, timeout=1800)
        console.ok("Dashboard built into frontend/dist.")
    except CliError as exc:
        console.warn(f"Dashboard build failed ({exc}); starting without refreshing it.")


def ensure_env_file(args: argparse.Namespace, console: Console, root: Path) -> Path:
    """Create ``.env`` from ``.env.example`` when missing, then restrict it."""
    env_path = root / ".env"
    example = root / ".env.example"
    if env_path.is_file():
        console.ok(".env already exists; leaving it untouched.")
    elif example.is_file():
        if args.dry_run:
            console.info(f"[dry-run] would copy {example.name} to {env_path.name}")
        else:
            shutil.copyfile(example, env_path)
            console.ok("Created .env from .env.example — fill in your secrets before LIVE.")
    else:  # pragma: no cover - repository always ships one
        console.warn("Neither .env nor .env.example exists; configuration comes from the environment only.")
    if not args.dry_run:
        restrict_env_file(env_path, console)
    return env_path


# --------------------------------------------------------------------------
# Step 3: database/role provisioning
# --------------------------------------------------------------------------


PROVISION_SQL_ROLE = "CREATE ROLE {role} LOGIN PASSWORD %(password)s"
PROVISION_SQL_DB = "CREATE DATABASE {database} OWNER {role}"


def parse_postgres_target(url: str) -> dict[str, str]:
    from neeldesk.services import backup as backup_service

    return backup_service.split_database_url(url)


def _identifier(value: str, label: str) -> str:
    """Validate a PostgreSQL identifier before it is interpolated into DDL.

    Role and database names cannot be passed as bind parameters, so they must be
    proven safe before use.  Anything outside ``[A-Za-z_][A-Za-z0-9_$]*`` (or that
    is a quoted-identifier escape) is rejected rather than escaped.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", value or ""):
        raise CliError(
            f"{label} {value!r} is not a valid PostgreSQL identifier. Use letters, "
            "digits and underscores, starting with a letter, at most 63 characters."
        )
    return value


def provision_database(
    args: argparse.Namespace,
    console: Console,
    settings,
    *,
    interactive: bool = True,
) -> int:
    """Create the role and database when they do not exist yet.

    Admin credentials are requested **once** with :func:`getpass.getpass`, used for
    the ``CREATE ROLE``/``CREATE DATABASE`` statements, and then discarded.  They
    are never written to disk, never logged, and never placed in ``argv``.
    """
    from neeldesk.db import is_postgres

    if not is_postgres(settings.database_url):
        console.info("DATABASE_URL is not PostgreSQL; no role/database provisioning is needed.")
        console.plain("    SQLite creates its schema automatically on `neeldesk migrate`.")
        return EXIT_OK

    target = parse_postgres_target(settings.database_url)
    role = _identifier(target["user"], "database role")
    database = _identifier(target["database"], "database name")

    connected, detail = _try_connect_with_url(settings.database_url)
    if connected:
        console.ok(f"DATABASE_URL already connects ({detail}); nothing to provision.")
        return EXIT_OK

    console.warn(f"DATABASE_URL does not connect yet ({detail}).")
    if not interactive or args.no_provision:
        console.plain(
            "  Skipping provisioning. Create the role and database manually, or make\n"
            "  sure DATABASE_URL already points at an existing database:\n"
            f"    CREATE ROLE {role} LOGIN PASSWORD '...';\n"
            f"    CREATE DATABASE {database} OWNER {role};"
        )
        return EXIT_OK

    if args.dry_run:
        console.info(
            f"[dry-run] would prompt for admin credentials and create role {role!r} "
            f"and database {database!r}."
        )
        return EXIT_OK

    if not sys.stdin.isatty():
        console.warn(
            "No interactive terminal is available, so admin credentials cannot be "
            "requested. Provision manually or point DATABASE_URL at an existing database."
        )
        return EXIT_OK

    console.plain("")
    console.plain(
        "PostgreSQL role/database provisioning needs an administrative login ONCE.\n"
        "The credentials are used in memory for the CREATE statements below and are\n"
        "never stored, logged or written to disk."
    )
    console.plain(
        f"  target role     : {role}\n"
        f"  target database : {database}\n"
        f"  server          : {target['host']}:{target['port']}"
    )
    if not args.admin_user:
        console.plain("  Admin user      : postgres (override with --admin-user)")
    admin_user = args.admin_user or "postgres"
    try:
        admin_password = getpass.getpass(f"Admin password for PostgreSQL user {admin_user!r}: ")
    except (EOFError, KeyboardInterrupt):
        console.warn("Provisioning cancelled; no changes were made.")
        return EXIT_OK

    app_password = target["password"]
    if not app_password:
        console.warn(
            "DATABASE_URL has no password for the application role. Add one before "
            "provisioning so the CLI can create the role with the matching password."
        )
        admin_password = ""
        return EXIT_OK

    try:
        created = _provision_with_admin(
            host=target["host"],
            port=int(target["port"]),
            admin_user=admin_user,
            admin_password=admin_password,
            role=role,
            database=database,
            role_password=app_password,
        )
    except CliError as exc:
        console.fail(str(exc))
        return EXIT_FAILURE
    finally:
        admin_password = ""  # discard immediately; never stored or logged
        del admin_password

    for item in created:
        console.ok(item)
    if not created:
        console.info("Role and database already existed; nothing to create.")
    connected, detail = _try_connect_with_url(settings.database_url)
    if connected:
        console.ok(f"DATABASE_URL now connects ({detail}).")
        return EXIT_OK
    console.fail(
        f"Provisioning ran but DATABASE_URL still does not connect ({detail}). Check "
        "pg_hba.conf authentication rules for the new role."
    )
    return EXIT_FAILURE


def _try_connect_with_url(url: str) -> tuple[bool, str]:
    try:
        import psycopg
    except Exception:  # pragma: no cover
        return False, "psycopg is not importable"
    normalized = re.sub(r"^postgresql\+psycopg", "postgresql", url)
    try:
        with psycopg.connect(normalized, connect_timeout=5) as conn:
            conn.execute("SELECT 1")
        return True, "SELECT 1 succeeded"
    except Exception as exc:
        return False, _short_error(exc)


def _provision_with_admin(
    *,
    host: str,
    port: int,
    admin_user: str,
    admin_password: str,
    role: str,
    database: str,
    role_password: str,
) -> list[str]:
    """Create the role/database using a one-shot administrative connection."""
    try:
        import psycopg
        from psycopg import sql
    except Exception as exc:  # pragma: no cover
        raise CliError(f"psycopg is required to provision PostgreSQL: {exc}") from exc

    created: list[str] = []
    try:
        with psycopg.connect(
            host=host,
            port=port,
            user=admin_user,
            password=admin_password,
            dbname="postgres",
            connect_timeout=10,
            autocommit=True,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
                if cur.fetchone() is None:
                    cur.execute(
                        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                            sql.Identifier(role), sql.Literal(role_password)
                        )
                    )
                    created.append(f"Created role {role!r}.")
                else:
                    cur.execute(
                        sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                            sql.Identifier(role), sql.Literal(role_password)
                        )
                    )
                    created.append(f"Role {role!r} already existed; password synced with DATABASE_URL.")

                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,))
                if cur.fetchone() is None:
                    cur.execute(
                        sql.SQL("CREATE DATABASE {} OWNER {}").format(
                            sql.Identifier(database), sql.Identifier(role)
                        )
                    )
                    created.append(f"Created database {database!r} owned by {role!r}.")
                else:
                    created.append(f"Database {database!r} already existed.")
        # Re-open against the application database so the role can create its schema.
        with psycopg.connect(
            host=host,
            port=port,
            user=admin_user,
            password=admin_password,
            dbname=database,
            connect_timeout=10,
            autocommit=True,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("GRANT ALL ON SCHEMA public TO {}").format(sql.Identifier(role))
                )
        created.append(f"Granted schema privileges on {database!r} to {role!r}.")
    except CliError:
        raise
    except Exception as exc:
        raise CliError(
            f"Provisioning failed: {_short_error(exc)}. Verify the admin credentials "
            "and that the server accepts TCP connections (listen_addresses, pg_hba.conf)."
        ) from exc
    return created


# --------------------------------------------------------------------------
# setup command
# --------------------------------------------------------------------------


def _running_in_venv(root: Path) -> bool:
    """True when this process already runs under the project's ``.venv`` interpreter."""
    # `.venv/bin/python` is normally a symlink to the system interpreter, so the
    # executable path cannot tell them apart; `sys.prefix` is the venv directory
    # only for a process started from that venv.
    if not venv_python(root).exists():
        return False
    return Path(sys.prefix).resolve() == venv_dir(root).resolve()


def _resume_setup_in_venv(args: argparse.Namespace, console: Console, root: Path) -> int:
    """Continue ``setup`` under the venv interpreter after dependencies are installed.

    ``setup`` is started with whatever Python is on PATH, which has none of the
    project's dependencies.  Once step 2 has installed them into ``.venv`` the
    remaining work (settings, migrations, provisioning) imports pydantic and
    SQLAlchemy, so it has to run under that interpreter.  Re-launching keeps the
    behaviour identical on Linux, Windows and Termux.
    """
    selected = args.step or args.only
    argv = [
        str(venv_python(root)),
        "-m",
        "neeldesk.cli",
        "setup",
        "install" if selected == "all" else selected,
    ]
    # Options go after the subcommand: the `setup` subparser declares its own
    # copies, and its defaults would overwrite values given before it.
    for flag in ("json", "verbose", "dry_run", "yes", "require_postgres", "skip_frontend", "no_provision"):
        if getattr(args, flag, False):
            argv.append("--" + flag.replace("_", "-"))
    if args.database_url:
        argv += ["--database-url", args.database_url]
    if args.admin_user:
        argv += ["--admin-user", args.admin_user]
    argv.append("--resume-in-venv")
    env = dict(os.environ)
    src = str(root / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    console.step("Continuing setup inside the virtual environment")
    code = subprocess.call(argv, cwd=str(root), env=env)
    if code != EXIT_OK:
        return code
    if selected == "all":
        argv[argv.index("setup") + 1] = "database"
        code = subprocess.call(argv, cwd=str(root), env=env)
    return code


def cmd_setup(args: argparse.Namespace, console: Console) -> int:
    """Idempotent three-step installation."""
    console.heading("NEELDESK setup")
    root = repo_root()
    if args.dry_run:
        console.warn("Dry run: no changes will be written.")

    # The spec fixes the step order; `--only` allows re-running one step.
    # `neeldesk setup check` (positional) and `neeldesk setup --only check` are
    # equivalent; the positional form is what the specification names.
    selected = args.step or args.only
    steps: list[str] = ["check", "install", "database"] if selected == "all" else [selected]
    # Collected so a multi-step run emits exactly ONE JSON document on stdout.
    report: dict[str, Any] = {"ok": True, "steps": steps, "root": str(root), "dry_run": args.dry_run}

    if "check" in steps:
        exit_code = setup_check(args, console, section=report.setdefault("check", {}))
        if exit_code != EXIT_OK and args.require_postgres:
            report["ok"] = False
            _emit_setup_report(args, report)
            return exit_code
        if args.install:
            _offer_system_installs(args, console)

    if "install" in steps:
        console.heading("NEELDESK setup — step 2/3: local installation")
        ensure_env_file(args, console, root)
        if not getattr(args, "resume_in_venv", False):
            install_python_dependencies(args, console, root)
            if not args.dry_run and not _running_in_venv(root) and venv_python(root).exists():
                return _resume_setup_in_venv(args, console, root)
        # Migrations run before the frontend build: the API needs a schema, the
        # dashboard build is the slowest and least critical step.
        settings = load_settings(console=console)
        settings = apply_database_url_override(settings, database_url_override(args))
        try:
            result = asyncio.run(_run_migrations(settings))
            console.ok(
                f"Database ready (schema version {result.version}, "
                f"{len(result.created_tables)} new tables)."
            )
        except Exception as exc:
            console.warn(f"Migrations could not run yet: {_short_error(exc)}")
            console.plain(
                "  If DATABASE_URL points at PostgreSQL that is not running, either start\n"
                "  it or switch to SQLite for local PAPER-only work:\n"
                "    DATABASE_URL=sqlite+aiosqlite:///./neeldesk.db"
            )
            if args.require_postgres:
                return EXIT_FAILURE
        install_frontend(args, console, root)

    if "database" in steps:
        console.heading("NEELDESK setup — step 3/3: database & role")
        settings = load_settings(console=console)
        settings = apply_database_url_override(settings, database_url_override(args))
        exit_code = provision_database(args, console, settings, interactive=not args.no_provision)
        if exit_code != EXIT_OK:
            report["ok"] = False
            _emit_setup_report(args, report)
            return exit_code
        try:
            result = asyncio.run(_run_migrations(settings))
            console.ok(
                f"Schema verified (version {result.version}); "
                f"tables: {', '.join(result.created_tables) if result.created_tables else 'already present'}."
            )
            if result.timescaledb:
                console.ok("TimescaleDB detected: time-series tables are hypertables.")
            else:
                console.info("TimescaleDB not enabled; plain indexed tables are used (no feature loss).")
        except Exception as exc:
            if args.require_postgres:
                console.fail(f"Migrations failed: {_short_error(exc)}")
                return EXIT_FAILURE
            console.warn(f"Migrations could not run: {_short_error(exc)}")

    console.plain("")
    console.ok("setup finished. Next: `neeldesk preflight`, then `neeldesk start`.")
    _emit_setup_report(args, report)
    return EXIT_OK


def _emit_setup_report(args: argparse.Namespace, report: dict[str, Any]) -> None:
    """Emit the single ``setup`` JSON document when ``--json`` was given."""
    if args.json:
        emit_json(report)


def _offer_system_installs(args: argparse.Namespace, console: Console) -> None:
    """Offer the exact system install commands; only run them with confirmation."""
    console.heading("System software installation (--install)")
    if not _has_elevated_rights():
        console.warn(
            "System software installation requires root (Linux) or Administrator "
            "(Windows). Re-run from an elevated shell. NEELDESK will print the exact "
            "commands but will not attempt to elevate itself."
        )
    checks = [check_python(), check_postgres(), check_node()]
    pending = [c for c in checks if not c.ok and c.install]
    if not pending:
        console.ok("Nothing to install: every required component was detected.")
        return
    for check in pending:
        console.plain(f"  {check.name}: {' '.join(_quote(p) for p in check.install)}")
    if args.dry_run:
        console.info("[dry-run] not executing any installer.")
        return
    if not _confirm(
        "Run these install commands now? They require elevated rights.", assume_yes=args.yes
    ):
        console.warn("Skipped. Install the software manually with the commands above, then re-run setup.")
        return
    for check in pending:
        console.step(f"Installing {check.name}")
        completed = run_command(
            Command(list(check.install), f"install {check.name}"), console, check=False
        )
        if completed.returncode == 0:
            console.ok(f"{check.name} installer finished.")
        else:
            console.fail(
                f"{check.name} installer exited {completed.returncode}. Finish it manually "
                "and re-run `neeldesk setup check`."
            )


# --------------------------------------------------------------------------
# start / stop / restart
# --------------------------------------------------------------------------


def _missing_module_error(module: str, purpose: str) -> CliError:
    return CliError(
        f"{purpose} needs the module {module!r}, which does not exist in this build "
        f"(expected file: {Path(module.replace('.', '/')).with_suffix('.py')} under src/). "
        "The data and engine layers under src/neeldesk/ are still being built; "
        "`neeldesk migrate`, `status`, `backup` and `restore` work today."
    )


def cmd_start(args: argparse.Namespace, console: Console) -> int:
    """Foreground run: database, lock, engine and API under one event loop."""
    root = repo_root()
    console.heading("NEELDESK start")
    ensure_frontend_built(args, console, root)
    if is_windows():  # pragma: no cover - Windows only
        # psycopg/aiosqlite behave predictably on the selector loop, and uvicorn
        # is told to use plain asyncio, so uvloop is never required.
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]
            console.debug("using WindowsSelectorEventLoopPolicy")
        except AttributeError:  # pragma: no cover - non-Windows
            pass
    try:
        return asyncio.run(_start_async(args, console, root))
    except KeyboardInterrupt:
        console.plain("")
        console.ok("Interrupted; shutdown complete.")
        return EXIT_OK
    except CliError as exc:
        console.fail(str(exc))
        return EXIT_FAILURE


async def _start_async(args: argparse.Namespace, console: Console, root: Path) -> int:
    from neeldesk.db import wait_for_database
    from neeldesk.lock import InstanceLock, LockError, force_remove_stale_files
    from neeldesk.logging_setup import setup_logging

    settings = load_settings(console=console)
    settings = apply_database_url_override(settings, database_url_override(args))
    if args.port:
        object.__setattr__(settings, "dashboard_port", args.port)
    if args.log_level:
        object.__setattr__(settings, "log_level", args.log_level.upper())

    setup_logging(settings, console=True)
    logger.info("starting %s env=%s", CODE_VERSION, settings.neeldesk_env.value)

    removed = force_remove_stale_files(Path.cwd())
    if removed:
        console.warn(f"Removed stale runtime files: {', '.join(removed)}")

    backend = database_kind(settings.database_url)
    console.info(f"Database backend: {backend} ({safe_database_url(settings.database_url)})")
    engine = make_probe_engine(settings)
    try:
        console.step("Waiting for the database")
        try:
            await wait_for_database(engine, timeout=args.db_timeout)
        except Exception as exc:
            if backend == "sqlite":
                raise CliError(
                    f"SQLite database {safe_database_url(settings.database_url)} could not "
                    f"be opened: {_short_error(exc)}. Run `neeldesk migrate` first."
                ) from exc
            raise CliError(
                f"PostgreSQL did not become available within {args.db_timeout:.0f}s "
                f"({_short_error(exc)}). Check DATABASE_URL and that the server is "
                "running, or use SQLite for local PAPER-only work: "
                "DATABASE_URL=sqlite+aiosqlite:///./neeldesk.db"
            ) from exc
        console.ok("Database reachable.")

        from neeldesk.db.migrations import ensure_seed_rows, run_migrations

        result = await run_migrations(engine)
        from neeldesk.db.environment import DatabaseEnvironmentError, assert_database_environment

        try:
            await assert_database_environment(engine, settings.neeldesk_env)
        except DatabaseEnvironmentError as exc:
            raise CliError(str(exc)) from exc
        await ensure_seed_rows(engine, paper_balance=str(settings.paper_start_balance))
        console.ok(
            f"Migrations applied (schema version {result.version}; "
            f"{len(result.created_tables)} new tables)."
        )

        lock = InstanceLock(
            engine, instance_id=settings.instance_id, workdir=Path.cwd(), port=0
        )
        try:
            info = await lock.acquire()
        except LockError as exc:
            console.fail(str(exc))
            console.plain(
                "  Another instance owns this working directory or the database. Either\n"
                "  stop it (`neeldesk stop`) or use a different working directory."
            )
            return EXIT_ALREADY_RUNNING
        console.ok(f"Instance lock acquired (pid={info.pid}, instance_id={info.instance_id}).")

        try:
            return await _serve(args, console, settings, engine, lock, backend)
        finally:
            await lock.release()
    finally:
        await engine.dispose()


async def _serve(
    args: argparse.Namespace,
    console: Console,
    settings,
    engine,
    lock,
    backend: str,
) -> int:
    """Build and run the API app plus the engine; block until shutdown."""
    import importlib
    import importlib.util

    import uvicorn

    stop_event = asyncio.Event()
    engine_task: asyncio.Task[Any] | None = None
    runtime: Any = None

    api_spec = importlib.util.find_spec(API_APP_MODULE)
    if api_spec is None:
        raise _missing_module_error(API_APP_MODULE, "The dashboard/API server")

    module = importlib.import_module(API_APP_MODULE)
    app_factory: Callable[..., Any] | None = None
    for name in ("create_app", "build_app", "make_app"):
        candidate = getattr(module, name, None)
        if callable(candidate):
            app_factory = candidate
            break
    app_obj = getattr(module, "app", None)
    if app_factory is None and app_obj is None:
        raise CliError(
            f"{API_APP_MODULE} exposes neither `app` nor a create_app()/build_app()/"
            "make_app() factory, so `neeldesk start` cannot serve it."
        )

    def request_stop(*, reason: str = "local control request") -> None:
        if not stop_event.is_set():
            logger.info("shutdown requested (%s)", reason)
            stop_event.set()

    async def stop_callback() -> None:
        """Coroutine handed to the app for the authenticated local control stop."""
        request_stop(reason="authenticated local control endpoint")

    # The runtime token authenticates ``POST /api/internal/control/stop``
    # (DECISIONS.md D-04). It is generated by InstanceLock and published in
    # .neeldesk.runtime.json with 0600 permissions; ``neeldesk stop`` reads the
    # same token, so the two halves of the handshake always agree.
    control_token = lock.info.token if lock.info is not None else None

    kwargs: dict[str, Any] = {
        "settings": settings,
        "engine": engine,
        "request_stop": request_stop,
        "stop_event": stop_event,
        # create_app() accepts these; passing only what the factory declares is
        # handled by _call_factory, so an older/newer signature still works.
        "control_token": control_token,
        "services": {
            "stop_callback": stop_callback,
            "engine": engine,
            "lock": lock,
        },
    }
    if app_factory is not None:
        app = _call_factory(app_factory, kwargs, console)
    else:
        app = app_obj
    # Belt and braces for factories that take no keyword arguments at all: set
    # the module-level fallback the control endpoint also honours.
    if control_token and hasattr(module, "STOP_CALLBACK"):
        try:
            module.STOP_CALLBACK = stop_callback  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - defensive
            pass

    # -- engine (optional while it is still being built) -------------------
    engine_spec = importlib.util.find_spec(ENGINE_APP_MODULE)
    if engine_spec is None:
        console.warn(
            f"The engine module {ENGINE_APP_MODULE!r} does not exist yet, so no "
            "trading loop will run. The API/dashboard will still start. Expected file: "
            "src/neeldesk/engine/app.py"
        )
    else:
        engine_module = importlib.import_module(ENGINE_APP_MODULE)
        runtime = _build_engine_runtime(engine_module, settings, engine, console)
        if runtime is not None:
            engine_task = asyncio.create_task(_run_engine_runtime(runtime, stop_event), name="engine")

    # -- bind the socket before announcing the port ------------------------
    host = args.host or settings.dashboard_host
    port = int(args.port or settings.dashboard_port)
    if port == 0:
        port = _find_free_port(host)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_config=None,
        log_level=settings.log_level.lower(),
        access_log=False,
        # Never require uvloop: the CLI runs on whatever loop asyncio gives it
        # (SelectorEventLoop is forced on Windows in main()).
        loop="asyncio",
    )
    server = uvicorn.Server(config)
    bound_sockets = _prebind(server, console, host, port)
    if bound_sockets:
        # publish the *actual* bound port before serving, so `neeldesk stop` can
        # find the control endpoint even when port 0 was requested
        lock.update_port(int(bound_sockets[0].getsockname()[1]))
        port = int(bound_sockets[0].getsockname()[1])

    console.ok(f"Dashboard listening on http://{host}:{port}")
    console.plain(f"     Environment : {settings.neeldesk_env.value}")
    console.plain(f"     Instance    : {settings.instance_id}")
    console.plain(f"     Database    : {backend} ({safe_database_url(settings.database_url)})")
    console.plain(f"     PAPER       : {'on' if settings.paper_enabled else 'off'}"
                  f" · LIVE: {'on' if settings.live_enabled else 'off'}"
                  f" (ALLOW_LIVE={settings.allow_live})")
    console.plain("     Stop with Ctrl+C, or from another terminal: `neeldesk stop`.")
    if backend == "sqlite":
        console.warn(
            "Running on SQLite: intended for local PAPER-only operation. Do not enable "
            "LIVE on SQLite."
        )

    # -- graceful stop without POSIX signals -------------------------------
    # uvicorn installs its own SIGINT/SIGTERM handler (via signal.signal, which
    # works on Windows too) and exits the loop when it fires, so Ctrl+C is
    # handled on both platforms.  The watcher below additionally lets the
    # authenticated local control endpoint stop the process.
    async def _watch_stop() -> None:
        await stop_event.wait()
        console.plain("")
        console.step("Shutdown requested; stopping the server")
        server.should_exit = True

    watcher = asyncio.create_task(_watch_stop(), name="stop-watcher")
    try:
        await server.serve(sockets=bound_sockets)
    except KeyboardInterrupt:  # pragma: no cover - platform dependent
        console.plain("")
        console.ok("Interrupted; shutting down.")
        server.should_exit = True
    finally:
        stop_event.set()
        watcher.cancel()
        for sock in bound_sockets:
            try:
                sock.close()
            except OSError:  # pragma: no cover
                pass
        if engine_task is not None:
            engine_task.cancel()
            try:
                await engine_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutdown path
                pass
        if runtime is not None:
            await _shutdown_engine_runtime(runtime, console)
    console.ok("Stopped cleanly.")
    return EXIT_OK


def _call_factory(
    factory: Callable[..., Any], kwargs: dict[str, Any], console: Console
) -> Any:
    """Call an app factory, passing only the keyword arguments it accepts."""
    import inspect

    try:
        signature = inspect.signature(factory)
    except (TypeError, ValueError):  # pragma: no cover - builtins
        return factory()
    accepted = {
        name: value
        for name, value in kwargs.items()
        if name in signature.parameters
        or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values())
    }
    console.debug(f"{getattr(factory, '__name__', 'factory')} accepts: {sorted(accepted)}")
    return factory(**accepted)


def _build_engine_runtime(module: Any, settings, engine, console: Console) -> Any | None:
    """Instantiate the engine runtime, tolerating a not-yet-final API surface."""
    for name in ("create_runtime", "build_runtime", "create_engine_runtime", "EngineRuntime"):
        candidate = getattr(module, name, None)
        if candidate is None:
            continue
        try:
            if isinstance(candidate, type):
                return candidate(settings=settings, engine=engine)
            return candidate(settings=settings, engine=engine)
        except TypeError:
            try:
                return candidate(settings, engine)  # type: ignore[misc]
            except Exception as exc:  # noqa: BLE001
                console.warn(f"Could not construct the engine runtime via {name}: {_short_error(exc)}")
                return None
        except Exception as exc:  # noqa: BLE001
            console.warn(f"Could not construct the engine runtime via {name}: {_short_error(exc)}")
            return None
    console.warn(
        f"{ENGINE_APP_MODULE} exposes no create_runtime()/EngineRuntime; the trading "
        "loop will not run. The API/dashboard continues to start."
    )
    return None


async def _run_engine_runtime(runtime: Any, stop_event: asyncio.Event) -> None:
    start = getattr(runtime, "run", None) or getattr(runtime, "start", None)
    if start is None:
        logger.warning("engine runtime has no run()/start() coroutine; skipping")
        return
    try:
        await start()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - one bad loop must not kill the API
        logger.exception("engine runtime stopped with an error: %s", exc)
        stop_event.set()


async def _shutdown_engine_runtime(runtime: Any, console: Console) -> None:
    for name in ("shutdown", "stop", "close"):
        method = getattr(runtime, name, None)
        if callable(method):
            try:
                result = method()
                if asyncio.iscoroutine(result):
                    await result
                console.ok(f"Engine stopped ({name}()).")
            except Exception as exc:  # noqa: BLE001
                console.warn(f"Engine shutdown via {name}() failed: {_short_error(exc)}")
            return


def _find_free_port(host: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _prebind(server: Any, console: Console, host: str, port: int) -> list[Any]:
    """Bind the listening socket ourselves so the bound port is known.

    Binding in the parent (rather than letting uvicorn do it inside the loop)
    gives a clear "port already in use" message and lets ``lock.update_port``
    publish the *actual* port before the server starts serving.  The socket is
    handed to :meth:`uvicorn.Server.serve` as an already-open listener, which is
    supported on Windows and Linux alike.
    """
    try:
        sock = server.config.bind_socket()
    except SystemExit:
        raise CliError(
            f"Could not bind {host}:{port} — the port is already in use. Set a different "
            "DASHBOARD_PORT (or pass --port) and retry."
        ) from None
    except OSError as exc:
        raise CliError(f"Could not bind {host}:{port}: {exc}") from exc
    console.debug(f"listening socket bound on {sock.getsockname()}")
    return [sock]


def read_runtime() -> dict[str, Any] | None:
    """Read ``.neeldesk.runtime.json`` from the current working directory."""
    return _read_json_file(Path.cwd() / RUNTIME_FILE_NAME)


def cmd_stop(args: argparse.Namespace, console: Console) -> int:
    """Authenticated local stop; never uses OS signals."""
    console.heading("NEELDESK stop")
    runtime = read_runtime() if not args.workdir else _read_json_file(Path(args.workdir) / RUNTIME_FILE_NAME)
    if runtime is None:
        console.fail(
            f"No {RUNTIME_FILE_NAME} was found"
            + (f" in {args.workdir}" if args.workdir else " in the current directory")
            + ". There is no running instance this CLI can stop."
        )
        console.plain(
            "  The runtime file is written by `neeldesk start`. If the process is gone but\n"
            "  the file remains, `neeldesk start` removes it automatically."
        )
        removed = _cleanup_stale(console)
        return EXIT_CONTROL_UNAVAILABLE if not removed else EXIT_OK

    pid = int(runtime.get("pid", 0) or 0)
    port = int(runtime.get("port", 0) or 0)
    token = str(runtime.get("token", "") or "")
    control_url = str(runtime.get("control_url", "") or "") or (
        f"http://127.0.0.1:{port}/api/internal/control" if port else ""
    )

    if pid and not _pid_alive(pid):
        console.warn(f"Process {pid} from the runtime file is not running; cleaning up.")
        _cleanup_stale(console)
        return EXIT_OK

    if not control_url or not token:
        console.warn(
            "The runtime file has no control URL or token, so a graceful stop cannot be "
            "requested. Start the instance again to regenerate it."
        )
        return EXIT_CONTROL_UNAVAILABLE

    ok, detail = _post_control(control_url, token, "/stop", console)
    if not ok:
        console.fail(f"Stop request failed: {detail}")
        if pid and _pid_alive(pid):
            console.plain(
                f"  Process {pid} is still running. It did not accept the authenticated "
                "local control request. NEELDESK never sends OS signals; check the "
                "service log, then terminate the process manually if it is unresponsive."
            )
            return EXIT_CONTROL_UNAVAILABLE
        console.warn("The process is already gone; cleaning up runtime files.")
        _cleanup_stale(console)
        return EXIT_OK
    console.ok(f"Stop accepted by {control_url} ({detail}).")

    if not pid:
        _cleanup_stale(console)
        return EXIT_OK
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            console.ok(f"Process {pid} exited.")
            _cleanup_stale(console)
            return EXIT_OK
        time.sleep(0.25)
    console.warn(
        f"Process {pid} did not exit within {args.timeout:.0f}s. It may be finishing a "
        "close/verify sequence; check the log."
    )
    return EXIT_FAILURE


def _pid_alive(pid: int) -> bool:
    """Cross-platform liveness check via psutil (never a POSIX-only call)."""
    if pid <= 0:
        return False
    try:
        import psutil

        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def _post_control(control_url: str, token: str, path: str, console: Console) -> tuple[bool, str]:
    """POST to the local control endpoint with the runtime token as bearer auth."""
    import httpx

    url = control_url.rstrip("/") + path
    headers = {"Authorization": f"Bearer {token}"}
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.post(url, headers=headers, json={})
    except Exception as exc:
        return False, _short_error(exc)
    if response.status_code in (401, 403):
        return False, (
            f"HTTP {response.status_code}: the runtime token was rejected. The running "
            "instance does not match this runtime file."
        )
    if response.status_code >= 400:
        return False, f"HTTP {response.status_code}: {response.text[:200]}"
    try:
        payload = response.json()
        return True, json.dumps(payload)[:200]
    except Exception:
        return True, "accepted"


def _cleanup_stale(console: Console) -> list[str]:
    from neeldesk.lock import force_remove_stale_files

    removed = force_remove_stale_files(Path.cwd())
    if removed:
        console.ok(f"Removed stale files: {', '.join(removed)}")
    else:
        console.debug("No stale lock/runtime files to remove.")
    return removed


def cmd_restart(args: argparse.Namespace, console: Console) -> int:
    console.heading("NEELDESK restart")
    stop_code = cmd_stop(args, console)
    if stop_code not in (EXIT_OK, EXIT_CONTROL_UNAVAILABLE):
        console.fail("Refusing to start because the previous instance could not be stopped.")
        return stop_code
    time.sleep(0.5)
    return cmd_start(args, console)


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------


def _api_health(url: str, timeout: float = 3.0) -> dict[str, Any]:
    import httpx

    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.get(url)
        if response.status_code == 200:
            try:
                payload = response.json()
            except Exception:
                payload = {"raw": response.text[:200]}
            return {"ok": True, "status": response.status_code, "body": payload}
        return {"ok": False, "status": response.status_code, "body": response.text[:200]}
    except Exception as exc:
        return {"ok": False, "status": None, "error": _short_error(exc)}


def collect_status(settings, *, timeout: float = 3.0) -> dict[str, Any]:
    """Everything ``status`` reports, as a JSON-serialisable dict."""
    from neeldesk.lock import read_lock_file, read_runtime_info

    runtime = read_runtime_info(Path.cwd() / RUNTIME_FILE_NAME)
    lock_info = read_lock_file(Path.cwd() / LOCK_FILE_NAME)
    host_url = f"http://{settings.dashboard_host}:{settings.dashboard_port}"
    effective_url = (
        f"http://127.0.0.1:{runtime.get('port')}"
        if runtime and runtime.get("port")
        else host_url
    )

    status: dict[str, Any] = {
        "code_version": CODE_VERSION,
        "version": __version__,
        "generated_at": utc_now_iso(),
        "env": settings.neeldesk_env.value,
        "instance_id": settings.instance_id,
        "display_tz": settings.display_tz,
        "execution_mode": settings.execution_mode.value,
        "paper_enabled": settings.paper_enabled,
        "live_enabled": settings.live_enabled,
        "allow_live": settings.allow_live,
        "config_hash": settings.config_hash(),
        "platform": detect_os(),
        "python": {
            "version": platform.python_version(),
            "executable": sys.executable,
            "venv": str(venv_python()) if venv_python().exists() else None,
        },
        "paths": {
            "root": str(repo_root()),
            "cwd": str(Path.cwd()),
            "env_file": str(repo_root() / ".env") if (repo_root() / ".env").is_file() else None,
            "log_dir": str(settings.log_dir),
            "backup_dir": str(settings.backup_dir),
        },
        "database": {
            "url": safe_database_url(settings.database_url),
            "backend": database_kind(settings.database_url),
            "reachable": False,
            "server_version": None,
            "timescaledb": False,
            "schema_version": None,
            "error": None,
        },
        "lock": {
            "locked": bool(lock_info),
            "stale": None,
            "pid": lock_info.pid if lock_info else None,
            "instance_id": lock_info.instance_id if lock_info else None,
            "started_at": lock_info.started_at if lock_info else None,
            "code_version": lock_info.code_version if lock_info else None,
        },
        "runtime": runtime,
        "running": False,
        "api": {"url": f"{effective_url}/api/health", "ok": False},
        "kill_switch_request": _read_json_file(Path.cwd() / KILL_SWITCH_REQUEST_FILE),
        "preflight": _read_json_file(Path.cwd() / PREFLIGHT_RESULT_FILE),
    }

    if lock_info:
        from neeldesk.lock import lock_is_stale

        status["lock"]["stale"] = lock_is_stale(lock_info)
    if runtime and int(runtime.get("pid", 0) or 0):
        status["running"] = _pid_alive(int(runtime["pid"]))

    # -- database ---------------------------------------------------------
    try:
        info = asyncio.run(probe_database_info(settings))
    except Exception as exc:
        status["database"]["error"] = _short_error(exc)
    else:
        status["database"].update(
            {
                "reachable": True,
                "server_version": info.server_version,
                "timescaledb": info.timescaledb,
                "backend": info.backend,
                "database": info.database,
                "host": info.host,
            }
        )
        try:
            status["database"]["schema_version"] = asyncio.run(schema_version_of(settings))
        except Exception:  # pragma: no cover
            status["database"]["schema_version"] = None

    # -- API --------------------------------------------------------------
    health = _api_health(f"{effective_url}/api/health", timeout=timeout)
    status["api"] = {"url": f"{effective_url}/api/health", **health}
    if health.get("ok"):
        status["running"] = True
    return status


def cmd_status(args: argparse.Namespace, console: Console) -> int:
    settings = load_settings(console=console)
    settings = apply_database_url_override(settings, database_url_override(args))
    status = collect_status(settings, timeout=args.timeout)

    if args.json:
        emit_json(status)
        return EXIT_OK

    console.heading("NEELDESK status")
    console.plain(f"Code version   : {status['code_version']}")
    console.plain(f"Environment    : {status['env'].upper()}")
    console.plain(f"Instance id    : {status['instance_id']}")
    console.plain(f"Platform       : {status['platform']['distro']} ({status['platform']['machine']})")
    console.plain(f"Python         : {status['python']['version']}  {status['python']['executable']}")
    console.plain(f"Execution mode : {status['execution_mode']}")
    console.plain(
        f"Books          : PAPER={'on' if status['paper_enabled'] else 'off'} "
        f"LIVE={'on' if status['live_enabled'] else 'off'} (ALLOW_LIVE={status['allow_live']})"
    )
    console.plain(f"Config hash    : {status['config_hash'][:16]}…")

    db = status["database"]
    console.heading("Database")
    console.plain(f"Backend        : {db['backend']}")
    console.plain(f"URL            : {db['url']}")
    if db["reachable"]:
        console.ok(f"Reachable — server version {db['server_version']}")
        console.plain(f"Schema version : {db.get('schema_version')}")
        console.plain(
            f"TimescaleDB    : {'available and installed' if db['timescaledb'] else 'not available (plain tables are used)'}"
        )
    else:
        console.fail(f"Not reachable: {db.get('error')}")
        if db["backend"] == "postgresql":
            console.plain(
                "  PostgreSQL is configured but not answering. For local PAPER-only use:\n"
                "    DATABASE_URL=sqlite+aiosqlite:///./neeldesk.db"
            )

    console.heading("Runtime")
    lock = status["lock"]
    if lock["locked"]:
        state = "stale (owning process is gone)" if lock["stale"] else "held by a live process"
        prefix = console.warn if lock["stale"] else console.ok
        prefix(f"Instance lock: {state}")
        console.plain(f"Lock owner     : pid={lock['pid']} instance_id={lock['instance_id']}")
        console.plain(f"Started at     : {lock['started_at']} ({lock['code_version']})")
    else:
        console.info("Instance lock: not held")
    runtime = status["runtime"]
    if runtime:
        console.plain(
            f"Runtime file   : pid={runtime.get('pid')} port={runtime.get('port')} "
            f"started={runtime.get('started_at')}"
        )
    folder = "running" if status["running"] else "stopped"
    api = status["api"]
    if api.get("ok"):
        console.ok(f"API /api/health: answering at {api['url']}")
    else:
        console.warn(
            f"API /api/health: not answering at {api.get('url')} "
            f"({api.get('error') or 'HTTP ' + str(api.get('status'))})"
        )
    console.plain(f"State          : {folder}")
    preflight = status.get("preflight")
    if preflight:
        verdict = "passed" if preflight.get("passed") else "FAILED"
        console.plain(
            f"Last preflight : {verdict} at {preflight.get('run_at')} "
            f"(hash {'matches' if preflight.get('config_hash') == status['config_hash'] else 'DIFFERS'})"
        )
    if status.get("kill_switch_request"):
        console.warn(f"Kill-switch request pending: {status['kill_switch_request']}")
    return EXIT_OK if status["running"] or db["reachable"] else EXIT_FAILURE


# --------------------------------------------------------------------------
# preflight
# --------------------------------------------------------------------------


def cmd_preflight(args: argparse.Namespace, console: Console) -> int:
    """Read-only preflight via :class:`neeldesk.services.preflight.Preflight`.

    The authoritative implementation lives in ``neeldesk.services.preflight``;
    this command wires it to the CLI, prints the outcome and persists the result
    (with the configuration hash) so the LIVE gate can verify recency and an
    unchanged configuration.  **No order is ever placed, modified or cancelled.**
    """
    console.heading("NEELDESK preflight (read-only)")
    settings = load_settings(console=console)
    settings = apply_database_url_override(settings, database_url_override(args))

    try:
        from neeldesk.services.preflight import Preflight
    except Exception as exc:  # pragma: no cover - module always present
        console.fail(f"neeldesk.services.preflight is unavailable: {_short_error(exc)}")
        return EXIT_FAILURE

    console.info(
        "Checks: environment, host guard, database, config integrity, prompts, "
        "exchange clock, account permissions, model availability, kill switch, "
        "safety self-test."
    )
    console.warn("This run is strictly read-only: no order is placed or modified.")

    rest_client: Any = None
    try:
        if args.skip_exchange:
            console.info("--skip-exchange: exchange and account reads will be skipped.")
            rest_client = None
        else:
            from neeldesk.exchange.rest import BinanceFuturesRest

            rest_client = BinanceFuturesRest(settings)
        preflight = Preflight(
            settings,
            rest=rest_client,
            db_probe=lambda: _preflight_db_probe(settings),
        )
        result = asyncio.run(preflight.run())
    except Exception as exc:
        console.fail(f"Preflight crashed: {exc.__class__.__name__}: {_short_error(exc)}")
        if getattr(args, "verbose", False):
            import traceback

            traceback.print_exc(file=sys.stderr)
        return EXIT_PREFLIGHT_FAILED
    finally:
        if rest_client is not None:
            try:
                asyncio.run(rest_client.aclose())
            except Exception:  # pragma: no cover - cleanup
                pass

    payload = result.to_dict()
    payload["run_at"] = payload.get("started_at")
    payload["read_only"] = True
    payload["placed_orders"] = False
    payload["exit_code"] = EXIT_OK if result.passed else EXIT_PREFLIGHT_FAILED

    # Human-readable report.
    for check in result.checks:
        status = check.status.value if hasattr(check.status, "value") else str(check.status)
        marker = {"PASS": "[ok]", "WARN": "[warn]", "SKIP": "[info]", "FAIL": "[fail]"}.get(
            status.upper(), "[info]"
        )
        console.plain(f"{marker} {check.check}: {check.detail}")
        remediation = getattr(check, "remediation", "") or ""
        if remediation and status.upper() == "FAIL":
            console.plain(f"        fix: {remediation}")

    if result.self_test:
        # The validator reports `passed` at the top level and one entry per
        # assertion under `checks` (each with `ok`, `name`, `detail`).
        assertions = result.self_test.get("checks", [])
        self_ok = bool(result.self_test.get("passed"))
        total = len(assertions)
        failed_names = [c.get("name", "?") for c in assertions if not c.get("ok")]
        marker = "[ok]" if self_ok else "[fail]"
        detail = "all passed" if self_ok else f"FAILED: {', '.join(failed_names) or 'unknown'}"
        console.plain(f"{marker} safety_self_test: {total} deterministic assertions ({detail})")
        if not self_ok and getattr(args, "verbose", False):
            for assertion in assertions:
                if not assertion.get("ok"):
                    console.plain(f"        {assertion.get('name')}: {assertion.get('detail')}")

    console.plain("")
    console.plain(f"Summary: {result.summary()}")

    # Persist for LIVE gating (on disk + in the database when reachable).
    try:
        _write_json_private(Path.cwd() / PREFLIGHT_RESULT_FILE, payload)
        console.debug(f"preflight result written to {PREFLIGHT_RESULT_FILE}")
    except OSError as exc:  # pragma: no cover
        console.warn(f"Could not persist the preflight result: {_short_error(exc)}")
    try:
        asyncio.run(_store_preflight(settings, payload))
    except Exception as exc:
        console.debug(f"preflight DB record skipped: {_short_error(exc)}")

    if args.json:
        emit_json(payload)
    console.plain("")
    if result.passed:
        console.ok(
            f"Preflight PASSED. config_hash={result.config_hash} (valid for "
            f"{settings.preflight_validity_hours}h). No order was placed."
        )
    else:
        failed = ", ".join(c.check for c in result.failures)
        console.fail(f"Preflight FAILED. Blocking checks: {failed}")
        if result.error:
            console.plain(f"        error: {result.error}")
    return EXIT_OK if result.passed else EXIT_PREFLIGHT_FAILED


async def _preflight_db_probe(settings) -> dict[str, Any]:
    """Database snapshot for :class:`neeldesk.services.preflight.Preflight`.

    Returns the mapping the preflight's ``database`` check expects:
    ``backend``, ``server_version``, ``timescaledb``, ``database`` and ``host``.
    Read-only: it issues a single ``SELECT 1``-style probe and never writes.
    """
    info = await probe_database_info(settings)
    payload = info.as_dict()
    payload["schema_version"] = await schema_version_of(settings)
    return payload


async def _store_preflight(settings, payload: dict[str, Any]) -> None:
    from sqlalchemy import text

    # Mirrors neeldesk.db.models.PreflightRun without importing the ORM class, so
    # the CLI stays usable even if the model layer is mid-refactor.
    self_test = payload.get("self_test") or {}
    engine = make_probe_engine(settings)
    try:
        async with engine.begin() as conn:
            dialect = conn.engine.url.get_backend_name()
            if dialect.startswith("postgresql"):
                await conn.execute(
                    text(
                        "INSERT INTO preflight_runs "
                        "(run_at, passed, config_hash, env, checks, self_test, error) "
                        "VALUES (now(), :passed, :hash, :env, CAST(:checks AS JSON), "
                        "CAST(:self_test AS JSON), NULL)"
                    ),
                    _preflight_binds(payload, self_test),
                )
            else:
                await conn.execute(
                    text(
                        "INSERT INTO preflight_runs "
                        "(run_at, passed, config_hash, env, checks, self_test, error) "
                        "VALUES (CURRENT_TIMESTAMP, :passed, :hash, :env, :checks, :self_test, NULL)"
                    ),
                    _preflight_binds(payload, self_test),
                )
            # Keep the LIVE gate's system_state in step with the on-disk copy.
            for key, value in (
                ("preflight_config_hash", payload["config_hash"]),
                ("preflight_passed_at", payload["run_at"] if payload["passed"] else ""),
            ):
                if dialect.startswith("postgresql"):
                    await conn.execute(
                        text(
                            "INSERT INTO system_state (key, value, updated_at) "
                            "VALUES (:k, :v, now()) "
                            "ON CONFLICT (key) DO UPDATE SET value = :v, updated_at = now()"
                        ),
                        {"k": key, "v": value},
                    )
                else:
                    await conn.execute(
                        text(
                            "INSERT INTO system_state (key, value, updated_at) "
                            "VALUES (:k, :v, CURRENT_TIMESTAMP) "
                            "ON CONFLICT(key) DO UPDATE SET value = :v, updated_at = CURRENT_TIMESTAMP"
                        ),
                        {"k": key, "v": value},
                    )
    finally:
        await engine.dispose()


def _preflight_binds(payload: dict[str, Any], self_test: dict[str, Any]) -> dict[str, Any]:
    return {
        "passed": bool(payload["passed"]),
        "hash": payload["config_hash"],
        "env": payload["env"],
        "checks": json.dumps(payload["checks"]),
        "self_test": json.dumps(self_test),
    }


# --------------------------------------------------------------------------
# migrate
# --------------------------------------------------------------------------


def cmd_migrate(args: argparse.Namespace, console: Console) -> int:
    console.heading("NEELDESK migrate")
    settings = load_settings(console=console)
    settings = apply_database_url_override(settings, database_url_override(args))
    backend = database_kind(settings.database_url)
    console.info(f"Backend: {backend} ({safe_database_url(settings.database_url)})")
    try:
        before = asyncio.run(table_names(settings))
    except Exception:
        before = []
    try:
        result = asyncio.run(_run_migrations(settings))
    except Exception as exc:
        console.fail(f"Migration failed: {_short_error(exc)}")
        if backend == "postgresql":
            console.plain(
                "  PostgreSQL is configured but not answering. To work locally with\n"
                "  SQLite instead, set DATABASE_URL=sqlite+aiosqlite:///./neeldesk.db\n"
                "  PostgreSQL cannot run in some sandboxes (no SysV shared memory)."
            )
        else:
            console.plain("  Check that the directory containing the SQLite file is writable.")
        return EXIT_FAILURE
    after = asyncio.run(table_names(settings))
    new_tables = sorted(set(after) - set(before))

    console.ok(f"Schema at version {result.version}.")
    console.plain(f"Applied migrations : {', '.join(result.applied) or 'none'}")
    console.plain(f"Tables             : {len(after)} total")
    if new_tables:
        console.ok(f"Created tables ({len(new_tables)}): {', '.join(new_tables)}")
    else:
        console.info("Created tables: none (already satisfied).")
    console.plain(
        f"TimescaleDB        : {'hypertables enabled' if result.timescaledb else 'not enabled (plain indexed tables)'}"
    )
    if args.json:
        emit_json(
            {
                "ok": True,
                "version": result.version,
                "applied": result.applied,
                "created_tables": new_tables,
                "all_tables": after,
                "timescaledb": result.timescaledb,
                "backend": backend,
            }
        )
    return EXIT_OK


# --------------------------------------------------------------------------
# backup / restore
# --------------------------------------------------------------------------


def cmd_backup(args: argparse.Namespace, console: Console) -> int:
    """Encrypted backup through :mod:`neeldesk.services.backup`."""
    from neeldesk.services import backup as backup_service

    console.heading("NEELDESK backup")
    settings = load_settings(console=console)
    settings = apply_database_url_override(settings, database_url_override(args))
    out_dir = Path(args.out_dir) if args.out_dir else None
    console.info(
        f"Backend {database_kind(settings.database_url)} → "
        f"{out_dir or settings.backup_dir}"
    )
    if not settings.backup_encryption_passphrase and not os.environ.get(
        "NEELDESK_BACKUP_PASSPHRASE"
    ):
        console.fail(
            "BACKUP_ENCRYPTION_PASSPHRASE is not set. NEELDESK never writes an "
            "unencrypted database dump. Set it in .env, then retry."
        )
        return EXIT_FAILURE
    result = asyncio.run(backup_service.create_backup(settings, out_dir=out_dir))
    for warning in result.warnings:
        console.warn(warning)
    if not result.ok:
        console.fail(f"Backup failed: {result.error}")
        return EXIT_FAILURE
    console.ok(
        f"Backup written: {result.path} ({result.size_bytes:,} bytes, "
        f"{result.plaintext_bytes:,} plaintext bytes encrypted, {result.duration_seconds:.1f}s)"
    )
    console.plain(f"SHA-256 : {result.sha256}")
    if result.deleted:
        console.ok(f"Retention removed {len(result.deleted)} expired backup(s):")
        for path in result.deleted:
            console.plain(f"    {path.name}")
    else:
        console.info(
            f"Retention: nothing to remove (keeping {settings.backup_retention_days} days)."
        )
    if args.json:
        emit_json(result.as_dict())
    return EXIT_OK


def cmd_restore(args: argparse.Namespace, console: Console) -> int:
    """Decrypt, restore and verify."""
    from neeldesk.services import backup as backup_service

    console.heading("NEELDESK restore")
    settings = load_settings(console=console)
    settings = apply_database_url_override(settings, database_url_override(args))

    path = Path(args.path) if args.path else None
    if path is None:
        items = asyncio.run(backup_service.list_backups(settings))
        if not items:
            console.fail(
                f"No backups found in {settings.backup_dir}. Run `neeldesk backup` first."
            )
            return EXIT_FAILURE
        path = items[0].path
        console.info(f"No path given; using the newest backup: {path.name}")

    confirm = args.yes
    if not confirm:
        console.warn(
            "This will REPLACE the current database contents with the backup above."
        )
        if not _confirm(f"Restore {path.name} into {safe_database_url(settings.database_url)}?"):
            console.info("Dry run (no confirmation given). Verifying the backup only.")
            confirm = False

    result = asyncio.run(backup_service.restore_backup(settings, path, confirm=confirm))
    for warning in result.warnings:
        console.warn(warning)
    if not confirm:
        encrypted_ok = any(c.ok for c in result.checks if c.name == "decrypt")
        console.ok("Backup decrypted successfully (passphrase is correct).")
        console.info("Nothing was restored. Re-run with --yes to apply it.")
        if args.json:
            emit_json(result.as_dict())
        return EXIT_OK if encrypted_ok else EXIT_FAILURE

    console.plain("")
    console.heading("Consistency check")
    for check in result.checks:
        marker = "[ok]" if check.ok else "[fail]"
        console.plain(f"{marker} {check.name}: {check.detail}")
    if args.json:
        emit_json(result.as_dict())
    if result.safety_copy:
        console.info(f"Previous database preserved at {result.safety_copy}")
    if result.ok:
        console.ok(
            f"Restore verified: schema_version={result.schema_version}, "
            f"{len(result.tables)} tables, row counts read for "
            f"{', '.join(result.row_counts) or 'no tables'}."
        )
    else:
        console.fail(f"Restore failed: {result.error or 'consistency check did not pass'}")
    return EXIT_OK if result.ok else EXIT_CONSISTENCY_FAILED


# --------------------------------------------------------------------------
# install-service
# --------------------------------------------------------------------------


SYSTEMD_UNIT_NAME = "neeldesk.service"


def cmd_install_service(args: argparse.Namespace, console: Console) -> int:
    console.heading("NEELDESK install-service")
    if is_windows():
        return _install_service_windows(args, console)
    return _install_service_linux(args, console)


def _install_service_linux(args: argparse.Namespace, console: Console) -> int:
    root = repo_root()
    python = venv_python(root)
    if not python.exists():
        console.fail(f"{python} does not exist. Run `neeldesk setup` first.")
        return EXIT_FAILURE
    if not _has_elevated_rights():
        console.fail(
            "Installing a systemd unit requires root. Re-run with sudo:\n"
            "    sudo .venv/bin/python -m neeldesk.cli install-service"
        )
        return EXIT_FAILURE
    if not command_exists("systemctl"):
        console.fail(
            "systemctl was not found, so this host does not use systemd. Use a "
            "different supervisor (or run `neeldesk start` under your own process "
            "manager) and keep the same ExecStart command."
        )
        return EXIT_FAILURE

    template = root / "deploy" / SYSTEMD_UNIT_NAME
    if not template.is_file():
        console.fail(f"Unit template {template} is missing.")
        return EXIT_FAILURE

    user = args.user or "neeldesk"
    rendered = _render_unit(template.read_text(encoding="utf-8"), root=root, python=python, user=user)
    if args.dry_run:
        console.info(f"[dry-run] would install this unit as /etc/systemd/system/{SYSTEMD_UNIT_NAME}:")
        console.plain("")
        console.plain(rendered)
        return EXIT_OK

    target = Path("/etc/systemd/system") / SYSTEMD_UNIT_NAME
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered, encoding="utf-8")
        console.ok(f"Wrote {target}")
    except OSError as exc:
        console.fail(f"Could not write {target}: {_short_error(exc)}")
        return EXIT_FAILURE

    for argv, description in (
        (["systemctl", "daemon-reload"], "reload systemd"),
        (["systemctl", "enable", SYSTEMD_UNIT_NAME], "enable the unit"),
        (["systemctl", "restart", SYSTEMD_UNIT_NAME], "start the service"),
    ):
        completed = run_command(Command(argv, description), console, check=False)
        if completed.returncode != 0:
            console.fail(
                f"{description} failed (exit {completed.returncode}): "
                f"{(completed.stderr or '').strip().splitlines()[-1:] or ['no output']}"
            )
            return EXIT_FAILURE
        console.ok(f"{description} succeeded.")

    # Verification: never claim success without checking.
    enabled = subprocess.run(
        ["systemctl", "is-enabled", SYSTEMD_UNIT_NAME],
        capture_output=True,
        text=True,
        check=False,
        shell=False,
    )
    active = subprocess.run(
        ["systemctl", "is-active", SYSTEMD_UNIT_NAME],
        capture_output=True,
        text=True,
        check=False,
        shell=False,
    )
    enabled_state = (enabled.stdout or enabled.stderr or "").strip()
    active_state = (active.stdout or active.stderr or "").strip()
    if enabled.returncode == 0 and enabled_state == "enabled":
        console.ok(f"Verified: systemctl is-enabled → {enabled_state}")
    else:
        console.warn(f"systemctl is-enabled returned {enabled_state!r}; check the unit manually.")
    console.ok(f"Service state: {active_state} (systemctl is-active)")
    console.plain("")
    console.plain(
        f"  Logs   : journalctl -u {SYSTEMD_UNIT_NAME} -f   "
        f"(and {root / 'logs' / 'service.log'})"
    )
    console.plain(f"  Status : systemctl status {SYSTEMD_UNIT_NAME}")
    if args.json:
        emit_json(
            {
                "ok": True,
                "platform": "linux",
                "unit": str(target),
                "enabled": enabled_state,
                "active": active_state,
                "user": user,
            }
        )
    return EXIT_OK


def _render_unit(template: str, *, root: Path, python: Path, user: str) -> str:
    """Substitute the installation-specific placeholders of the unit template."""
    replacements = {
        "@REPO_ROOT@": str(root),
        "@VENV_PYTHON@": str(python),
        "@SERVICE_USER@": user,
    }
    rendered = template
    for key, value in replacements.items():
        rendered = rendered.replace(key, value)
    return rendered


TASK_NAME = "NEELDESK"


def _install_service_windows(args: argparse.Namespace, console: Console) -> int:  # pragma: no cover - Windows only
    root = repo_root()
    template = root / "deploy" / "neeldesk-task.xml"
    if not template.is_file():
        console.fail(f"Task definition {template} is missing.")
        return EXIT_FAILURE
    if not _has_elevated_rights():
        console.fail(
            "Registering a Task Scheduler task requires Administrator. Re-run from an "
            "elevated PowerShell:\n"
            "    .\\neeldesk.ps1 install-service"
        )
        return EXIT_FAILURE
    user = args.user or os.environ.get("USERNAME", "")
    if not user:
        console.fail(
            "Could not determine the Windows account to run the task. Pass --user "
            "NAME or run from a normal user session."
        )
        return EXIT_FAILURE
    xml = template.read_text(encoding="utf-8")
    xml = xml.replace("@REPO_ROOT@", str(root))
    xml = xml.replace("@SERVICE_USER@", user)
    # Task Scheduler expects the XML declaration to match the file encoding.
    # The template is committed as UTF-8 (diffable, CI-parseable); the staged
    # copy handed to schtasks is UTF-16 LE with a BOM, as documented.
    xml = xml.replace(
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<?xml version="1.0" encoding="UTF-16"?>',
        1,
    )
    staged = Path(tempfile.gettempdir()) / "neeldesk-task.xml"
    staged.write_bytes(xml.encode("utf-16"))
    console.debug(f"staged UTF-16 task definition at {staged}")
    completed = run_command(
        Command(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(staged), "/F"],
            "register the scheduled task",
        ),
        console,
        check=False,
    )
    try:
        staged.unlink(missing_ok=True)
    except OSError:  # pragma: no cover
        pass
    if completed.returncode != 0:
        console.fail(
            f"schtasks /Create failed (exit {completed.returncode}): "
            f"{(completed.stderr or '').strip()}"
        )
        console.plain(
            "  A common cause is a logon type that needs a stored password. "
            "Register interactively with:\n"
            f'    schtasks /Create /TN {TASK_NAME} /XML "<path>" /RU {user} /RP *'
        )
        return EXIT_FAILURE
    query = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME, "/V", "/FO", "LIST"],
        capture_output=True,
        text=True,
        check=False,
        shell=False,
    )
    if query.returncode == 0:
        console.ok(f"Verified: schtasks /Query found task {TASK_NAME!r}.")
    else:
        console.warn("schtasks /Query could not confirm the task; check Task Scheduler.")
    console.plain(
        "  The task runs at system startup as the documented account, with "
        "restart-on-failure configured in deploy/neeldesk-task.xml."
    )
    if args.json:
        emit_json({"ok": True, "platform": "windows", "task": TASK_NAME})
    return EXIT_OK


# --------------------------------------------------------------------------
# kill
# --------------------------------------------------------------------------


def cmd_kill(args: argparse.Namespace, console: Console) -> int:
    console.heading("NEELDESK kill switch")
    scope = (args.scope or "LIVE").upper()
    if scope not in ("LIVE", "ALL"):
        console.fail(f"--scope must be LIVE or ALL, got {args.scope!r}")
        return EXIT_USAGE
    console.warn(
        f"Scope {scope}: "
        + (
            "closes every NEELDESK position and disables the LIVE book."
            if scope == "LIVE"
            else "closes every NEELDESK position in both books and blocks new entries."
        )
    )
    console.plain("FOREIGN positions and orders are never touched.")
    if not args.yes and not _confirm("Trigger the kill switch now?", assume_yes=args.yes):
        console.info("Cancelled; nothing was changed.")
        return EXIT_OK

    runtime = read_runtime()
    app_running = False
    if runtime and int(runtime.get("pid", 0) or 0):
        app_running = _pid_alive(int(runtime["pid"]))
    port = runtime.get("port") if runtime else None
    if port:
        health = _api_health(f"http://127.0.0.1:{port}/api/health")
        app_running = app_running and bool(health.get("ok"))

    if app_running and runtime:
        token = str(runtime.get("token", "") or "")
        control = str(runtime.get("control_url", "") or "") or (
            f"http://127.0.0.1:{runtime.get('port')}/api/internal/control"
        )
        ok, detail = _post_control(control, token, "/kill", console)
        if ok:
            console.ok(f"Kill switch triggered through the running app ({control}/kill).")
            if args.json:
                emit_json({"ok": True, "path": "control_endpoint", "scope": scope, "detail": detail})
            return EXIT_OK
        # The running app currently exposes the kill switch only through the
        # authenticated dashboard route (POST /api/kill-switch, which needs a
        # signed session cookie plus a fresh re-auth). The runtime token unlocks
        # the local control endpoint for `stop` but not for the kill switch, so a
        # 404/403 here is expected rather than a failure of the request itself.
        if "404" in detail or "Not Found" in detail:
            console.warn(
                "The running app has no local-control kill endpoint; its kill switch "
                "is available at POST /api/kill-switch in the dashboard (signed-in "
                "session + re-auth), or by using the persisted request below."
            )
        else:
            console.warn(f"The running app did not accept the kill request ({detail}).")

    # Fallback: persist a request the engine picks up on its next start.
    request = {
        "requested_at": utc_now_iso(),
        "scope": scope,
        "requested_by": args.actor,
        "instance_id": _runtime_instance_or_default(),
        "confirmed": True,
        "note": (
            "Written by `neeldesk kill` because no running instance accepted the local "
            "control request. The engine must consume this file on next start, trigger "
            "the kill switch and then delete it."
        ),
    }
    path = Path.cwd() / KILL_SWITCH_REQUEST_FILE
    try:
        _write_json_private(path, request)
    except OSError as exc:
        console.fail(f"Could not write the kill-switch request: {_short_error(exc)}")
        return EXIT_FAILURE
    console.warn(
        "No running instance accepted the kill request, so a PERSISTED REQUEST was "
        f"written to {path.name} instead."
    )
    console.plain(
        "  This does NOT stop trading by itself: the engine reads and deletes this file\n"
        "  when it next starts. Start the engine, or stop any live trading by other means."
    )
    if args.json:
        emit_json(
            {
                "ok": True,
                "path": "persisted_request",
                "request_file": str(path),
                "scope": scope,
                "warning": "takes effect when the engine next starts",
            }
        )
    return EXIT_OK


def _runtime_instance_or_default() -> str:
    runtime = read_runtime()
    if runtime and runtime.get("instance_id"):
        return str(runtime["instance_id"])
    return os.environ.get("INSTANCE_ID", "")


# --------------------------------------------------------------------------
# test
# --------------------------------------------------------------------------


def cmd_test(args: argparse.Namespace, console: Console) -> int:
    console.heading("NEELDESK test")
    root = repo_root()
    extra = list(args.pytest_args or [])
    if extra and extra[0] == "--":
        extra = extra[1:]
    python = current_python()
    summary: dict[str, Any] = {"suites": [], "ok": True}

    tests_dir = root / "tests"
    if tests_dir.is_dir() or args.force:
        argv = [str(python), "-m", "pytest", "-q"]
        argv += extra or []
        console.step("pytest (tests/)")
        completed = run_command(
            Command(argv, "run pytest", cwd=root), console, check=False, timeout=args.timeout
        )
        ok = completed.returncode == 0
        console.plain((completed.stdout or "").strip()[-2000:])
        if not ok:
            console.fail(f"pytest exited {completed.returncode}")
        summary["suites"].append(
            {"suite": "pytest", "ok": ok, "exit_code": completed.returncode, "argv": argv}
        )
        summary["ok"] = summary["ok"] and ok
    else:
        console.warn("No tests/ directory found; skipping pytest.")

    frontend = root / "frontend"
    if (frontend / "package.json").is_file() and not args.skip_frontend:
        if not command_exists("npm"):
            console.warn("frontend/package.json exists but npm is not on PATH; skipping Vitest.")
        else:
            console.step("Vitest (frontend/)")
            # Extra arguments after `--` are pytest arguments (per the CLI help and
            # the specification); they are never forwarded to npm, which would
            # either ignore or misinterpret a `-k EXPR` filter.
            npm_args = ["npm", args.npm_script]
            completed = run_command(
                Command(npm_args, f"run {args.npm_script}", cwd=frontend),
                console,
                check=False,
                timeout=args.timeout,
            )
            ok = completed.returncode == 0
            console.plain((completed.stdout or "").strip()[-2000:])
            if not ok:
                console.fail(f"npm {args.npm_script} exited {completed.returncode}")
            summary["suites"].append(
                {"suite": f"npm:{args.npm_script}", "ok": ok, "exit_code": completed.returncode}
            )
            summary["ok"] = summary["ok"] and ok
    elif args.skip_frontend:
        console.info("--skip-frontend was given; skipping the frontend test suite.")
    else:
        console.info("No frontend/package.json found; skipping Vitest.")

    console.plain("")
    for suite in summary["suites"]:
        marker = "[ok]" if suite["ok"] else "[fail]"
        console.plain(f"{marker} {suite['suite']} (exit {suite['exit_code']})")
    if summary["ok"]:
        console.ok("All test suites passed.")
    else:
        console.fail("One or more test suites failed.")
    if args.json:
        emit_json(summary)
    return EXIT_OK if summary["ok"] else EXIT_FAILURE


# --------------------------------------------------------------------------
# Argument parsing
# --------------------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON output")
    parser.add_argument("--verbose", "-v", action="store_true", help="extra diagnostic output")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would be done without changing anything (where supported)",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        metavar="URL",
        help="override DATABASE_URL for this command "
        "(postgresql+psycopg://... or sqlite+aiosqlite:///...)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="neeldesk",
        description="NEELDESK — autonomous Binance USDⓈ-M futures trading desk.",
        epilog=(
            "Run `neeldesk <command> --help` for command-specific options. "
            "Windows: .\\neeldesk.ps1 <command>. Linux: ./neeldesk.sh <command>."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"neeldesk {__version__} ({CODE_VERSION})")
    _add_common(parser)
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # -- setup ------------------------------------------------------------
    setup = sub.add_parser(
        "setup",
        help="idempotent three-step installation (check, install, database)",
        description=(
            "Runs three steps in order: (1) detect Python 3.12+, PostgreSQL 15+ and "
            "Node LTS and print the exact install command for this platform, "
            "(2) create the virtualenv, install dependencies, run migrations, build "
            "the dashboard and restrict .env permissions, (3) create the PostgreSQL "
            "role/database using admin credentials requested once and never stored."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common(setup)
    setup.add_argument(
        "step",
        nargs="?",
        choices=["check", "install", "database"],
        default=None,
        help="run one step directly: `neeldesk setup check` (same as --only check)",
    )
    setup.add_argument(
        "--only",
        choices=["all", "check", "install", "database"],
        default="all",
        help="run only one of the three steps (default: all)",
    )
    setup.add_argument("--install", action="store_true", help="offer to install missing system software")
    setup.add_argument("--yes", "-y", action="store_true", help="assume 'yes' for confirmations")
    setup.add_argument(
        "--require-postgres",
        action="store_true",
        help="fail instead of falling back to SQLite when PostgreSQL is unavailable",
    )
    setup.add_argument("--skip-frontend", action="store_true", help="do not build the dashboard")
    setup.add_argument(
        "--no-provision",
        action="store_true",
        help="never prompt for admin credentials to create the role/database",
    )
    setup.add_argument("--admin-user", default=None, help="PostgreSQL admin login (default: postgres)")
    # Internal: set when `setup` re-launches itself inside the freshly built .venv.
    setup.add_argument("--resume-in-venv", action="store_true", help=argparse.SUPPRESS)
    setup.set_defaults(func=cmd_setup)

    # -- start ------------------------------------------------------------
    start = sub.add_parser("start", help="run in the foreground (data, engine, API, dashboard)")
    _add_common(start)
    start.add_argument("--host", default=None, help="bind host (default: DASHBOARD_HOST)")
    start.add_argument("--port", type=int, default=None, help="bind port (default: DASHBOARD_PORT)")
    start.add_argument("--log-level", default=None, help="override LOG_LEVEL for this run")
    start.add_argument(
        "--db-timeout", type=float, default=30.0, help="seconds to wait for the database"
    )
    start.add_argument(
        "--skip-frontend",
        action="store_true",
        help="do not build the dashboard even when it is missing or out of date",
    )
    start.set_defaults(func=cmd_start)

    # -- stop -------------------------------------------------------------
    stop = sub.add_parser("stop", help="request a graceful stop through the local control endpoint")
    _add_common(stop)
    stop.add_argument("--timeout", type=float, default=30.0, help="seconds to wait for exit")
    stop.add_argument("--workdir", default=None, help="directory holding .neeldesk.runtime.json")
    stop.set_defaults(func=cmd_stop)

    # -- restart ----------------------------------------------------------
    restart = sub.add_parser("restart", help="stop, then start")
    _add_common(restart)
    restart.add_argument("--timeout", type=float, default=30.0, help="seconds to wait for exit")
    restart.add_argument("--host", default=None)
    restart.add_argument("--port", type=int, default=None)
    restart.add_argument("--log-level", default=None)
    restart.add_argument("--db-timeout", type=float, default=30.0)
    restart.add_argument("--workdir", default=None, help="directory holding .neeldesk.runtime.json")
    restart.set_defaults(func=cmd_restart)

    # -- status -----------------------------------------------------------
    status = sub.add_parser("status", help="environment, database, lock and health snapshot")
    _add_common(status)
    status.add_argument("--timeout", type=float, default=3.0, help="API health timeout in seconds")
    status.set_defaults(func=cmd_status)

    # -- preflight --------------------------------------------------------
    preflight = sub.add_parser(
        "preflight",
        help="read-only safety checks (config, guard, DB, exchange, account, model, self-test)",
        description=(
            "Performs read-only checks only and NEVER places, modifies or cancels an "
            "order. The result is stored with the configuration hash so LIVE gating "
            "can verify recency and an unchanged configuration."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common(preflight)
    preflight.add_argument("--skip-exchange", action="store_true", help="skip exchange network reads")
    preflight.add_argument("--skip-ai", action="store_true", help="skip the AI model probe")
    preflight.set_defaults(func=cmd_preflight)

    # -- migrate ----------------------------------------------------------
    migrate = sub.add_parser("migrate", help="run idempotent migrations and seed rows")
    _add_common(migrate)
    migrate.set_defaults(func=cmd_migrate)

    # -- backup -----------------------------------------------------------
    backup = sub.add_parser("backup", help="create an encrypted backup")
    _add_common(backup)
    backup.add_argument("--out-dir", default=None, help="destination directory (default: BACKUP_DIR)")
    backup.set_defaults(func=cmd_backup)

    # -- restore ----------------------------------------------------------
    restore = sub.add_parser("restore", help="decrypt, restore and verify a backup")
    _add_common(restore)
    restore.add_argument("path", nargs="?", help="backup file; defaults to the newest backup")
    restore.add_argument("--yes", "-y", action="store_true", help="do not prompt before replacing the database")
    restore.set_defaults(func=cmd_restore)

    # -- install-service --------------------------------------------------
    install_service = sub.add_parser(
        "install-service", help="install the systemd unit (Linux) or Task Scheduler task (Windows)"
    )
    _add_common(install_service)
    install_service.add_argument("--user", default=None, help="service account (default: neeldesk)")
    install_service.set_defaults(func=cmd_install_service)

    # -- kill -------------------------------------------------------------
    kill = sub.add_parser("kill", help="trigger the kill switch")
    _add_common(kill)
    kill.add_argument("--scope", choices=["LIVE", "ALL"], default="LIVE", help="kill-switch scope")
    kill.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")
    kill.add_argument("--actor", default="cli", help="recorded actor for the audit trail")
    kill.set_defaults(func=cmd_kill)

    # -- test -------------------------------------------------------------
    test = sub.add_parser("test", help="run pytest and the frontend test suite")
    _add_common(test)
    test.add_argument("pytest_args", nargs=argparse.REMAINDER, help="extra arguments passed to pytest")
    test.add_argument("--skip-frontend", action="store_true", help="skip the frontend test suite")
    test.add_argument("--npm-script", default="test", help="npm script to run (default: test)")
    test.add_argument("--force", action="store_true", help="run pytest even without a tests/ directory")
    test.add_argument("--timeout", type=float, default=1800.0, help="per-suite timeout in seconds")
    test.set_defaults(func=cmd_test)

    return parser


def _make_streams_tolerant() -> None:
    """Keep non-ASCII output from crashing the CLI on a legacy code page.

    ``--help`` contains characters (an em dash, the circled S in "USD-M") that a
    cp1252 Windows pipe or redirected file cannot encode; ``print`` would then raise
    ``UnicodeEncodeError`` before any command ran.  Substituting ``?`` is always
    better than aborting.  The launchers also export PYTHONUTF8=1, which makes this
    a no-op for them.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (OSError, ValueError):  # pragma: no cover - closed/odd stream
            pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point.  Returns the process exit code."""
    _make_streams_tolerant()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if getattr(args, "command", None) is None:
        parser.print_help()
        return EXIT_USAGE

    console = Console(
        verbose=getattr(args, "verbose", False),
        json_mode=getattr(args, "json", False),
    )
    try:
        return int(args.func(args, console))
    except CliError as exc:
        console.fail(str(exc))
        return EXIT_FAILURE
    except KeyboardInterrupt:
        console.plain("")
        console.warn("Interrupted.")
        return EXIT_INTERRUPTED
    except Exception as exc:  # noqa: BLE001 - the CLI must never show a bare traceback
        if getattr(args, "verbose", False):
            import traceback

            # stderr keeps a --json document on stdout parseable.
            traceback.print_exc(file=sys.stderr)
            console.fail(f"Unexpected error: {exc.__class__.__name__}: {_short_error(exc)}")
        else:
            console.fail(f"Unexpected error: {exc.__class__.__name__}: {_short_error(exc)}")
            console.plain("  Re-run with --verbose for the full traceback.")
        return EXIT_FAILURE


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())


__all__ = [
    "EXIT_ALREADY_RUNNING",
    "EXIT_CONSISTENCY_FAILED",
    "EXIT_CONTROL_UNAVAILABLE",
    "EXIT_FAILURE",
    "EXIT_OK",
    "EXIT_PREFLIGHT_FAILED",
    "EXIT_USAGE",
    "CliError",
    "Console",
    "build_parser",
    "main",
]
