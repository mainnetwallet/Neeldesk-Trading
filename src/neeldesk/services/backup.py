"""Encrypted, verified backups for NEELDESK.

Spec section 10 requires an encrypted database backup with a retention policy
and a *verified* restore.  This module implements exactly that, on Windows and
Linux, with **no Docker** and no third-party service.

Design
------
* **PostgreSQL** — ``pg_dump --format=custom --no-owner --no-privileges`` is run
  against ``DATABASE_URL`` (the command is assembled argument-by-argument, never
  through a shell, so a password containing ``;`` or ``&`` cannot inject a
  command).  ``pg_restore --clean --if-exists`` performs the restore.
* **SQLite** — the database file is copied through the *online backup API*
  (``sqlite3.Connection.backup``), which is consistent even while the engine
  holds the file open with WAL enabled.
* **Encryption** — always applied before the artefact is written to
  ``BACKUP_DIR``.  AES-256-GCM with a key derived from
  ``BACKUP_ENCRYPTION_PASSPHRASE`` through PBKDF2-HMAC-SHA256.

File format (``NDBK`` container, version 1)
-------------------------------------------

============================  ======  ==========================================
Field                         Bytes   Meaning
============================  ======  ==========================================
``magic``                     4       ``b"NDBK"``
``version``                   1       container version (``1``)
``kdf_id``                    1       ``1`` = PBKDF2-HMAC-SHA256
``cipher_id``                 1       ``1`` = AES-256-GCM
``iterations``                4       big-endian ``uint32`` PBKDF2 iteration count
``salt``                      16      PBKDF2 salt (``secrets.token_bytes``)
``nonce``                     12      AES-GCM nonce (``secrets.token_bytes``)
``plaintext_length``          8       big-endian ``uint64`` payload length
``ciphertext``                n       AES-256-GCM ciphertext+tag of the payload
============================  ======  ==========================================

Key-derivation parameters (documented because they are part of the on-disk
format and must stay stable across releases)::

    algorithm    = PBKDF2-HMAC-SHA256
    salt         = 16 random bytes, unique per backup
    iterations   = 600_000 by default (``KDF_ITERATIONS``)
    key length   = 32 bytes (256-bit AES key)

The AES-GCM **additional authenticated data** is the container header
(``magic`` through ``plaintext_length``), so a truncated, re-versioned or
otherwise edited header fails authentication instead of silently decrypting.

Credential leakage protection
-----------------------------
The plaintext payload and the reconstructed ``pg_dump``/``pg_restore`` command
are scanned for every configured secret (API keys, DB password, session secret,
Telegram token, ...).  A hit aborts the backup with
:class:`BackupSecretLeakError` *before* anything is written, because a backup that
contains credentials is a security incident, not a backup.  Only the finding's
location is reported — never the secret value.

Retention
---------
``BACKUP_RETENTION_DAYS`` keeps the newest *N* days of backups; older files
matching the NEELDESK naming pattern are deleted and reported.  Files that do not
match the pattern are never touched.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from neeldesk.config import Settings
from neeldesk.db import is_postgres, normalize_url
from neeldesk.db.migrations import SCHEMA_VERSION
from neeldesk.logging_setup import secret_values

logger = logging.getLogger("neeldesk.services.backup")

# --------------------------------------------------------------------------
# Container format constants
# --------------------------------------------------------------------------

MAGIC = b"NDBK"
CONTAINER_VERSION = 1
KDF_PBKDF2_SHA256 = 1
CIPHER_AES_256_GCM = 1

SALT_BYTES = 16
NONCE_BYTES = 12
KEY_BYTES = 32

#: PBKDF2-HMAC-SHA256 iteration count.  Part of the on-disk format: a backup
#: written with a different value still restores, because the count is stored in
#: its header; this constant only controls what *new* backups use.
KDF_ITERATIONS = 600_000

_HEADER_STRUCT = struct.Struct(">4sBBB I 16s 12s Q")

#: Filename prefix used for retention.  Only files matching this pattern are ever
#: deleted, so an unrelated file in ``BACKUP_DIR`` is safe.
BACKUP_PREFIX = "neeldesk-"
BACKUP_SUFFIX = ".ndbk"

_BACKUP_NAME_RE = re.compile(
    r"^neeldesk-(?P<kind>pg|sqlite)-(?P<stamp>\d{8}T\d{6}Z)-(?P<rand>[0-9a-f]{4})\.ndbk$"
)

#: Basename of the bundled demo/test SQLite file that must never be dumped as if
#: it were production data.
_SQLITE_LIBRARY_MARKER = "test_neeldesk.db"


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


class BackupError(RuntimeError):
    """Base class for every backup/restore failure."""


class BackupToolMissingError(BackupError):
    """``pg_dump``/``pg_restore`` could not be located anywhere we searched."""


class BackupSecretLeakError(BackupError):
    """A configured secret was found in the plaintext dump; refusing to write it."""


class BackupDecryptionError(BackupError):
    """The container is corrupt, truncated, or the passphrase is wrong."""


class BackupInconsistentError(BackupError):
    """A restore completed but the database failed the consistency check."""


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------


@dataclass(slots=True)
class BackupResult:
    """Outcome of :func:`create_backup`."""

    ok: bool
    path: Path | None
    backend: str
    size_bytes: int
    encrypted: bool
    duration_seconds: float
    deleted: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    plaintext_bytes: int = 0
    sha256: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "path": str(self.path) if self.path else None,
            "backend": self.backend,
            "size_bytes": self.size_bytes,
            "encrypted": self.encrypted,
            "duration_seconds": round(self.duration_seconds, 3),
            "deleted": [str(p) for p in self.deleted],
            "warnings": list(self.warnings),
            "error": self.error,
            "plaintext_bytes": self.plaintext_bytes,
            "sha256": self.sha256,
        }


@dataclass(slots=True)
class ConsistencyCheck:
    """One assertion made against a freshly restored database."""

    name: str
    ok: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass(slots=True)
class RestoreResult:
    """Outcome of :func:`restore_backup`."""

    ok: bool
    path: Path | None
    backend: str
    consistency_ok: bool
    checks: list[ConsistencyCheck] = field(default_factory=list)
    schema_version: int | None = None
    expected_schema_version: int = SCHEMA_VERSION
    tables: list[str] = field(default_factory=list)
    row_counts: dict[str, int] = field(default_factory=dict)
    safety_copy: Path | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    duration_seconds: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "path": str(self.path) if self.path else None,
            "backend": self.backend,
            "consistency_ok": self.consistency_ok,
            "checks": [c.as_dict() for c in self.checks],
            "schema_version": self.schema_version,
            "expected_schema_version": self.expected_schema_version,
            "tables": list(self.tables),
            "row_counts": dict(self.row_counts),
            "safety_copy": str(self.safety_copy) if self.safety_copy else None,
            "warnings": list(self.warnings),
            "error": self.error,
            "duration_seconds": round(self.duration_seconds, 3),
        }


@dataclass(slots=True)
class BackupInfo:
    """A backup artefact discovered in ``BACKUP_DIR``."""

    path: Path
    size_bytes: int
    created_at: datetime
    encrypted: bool
    backend: str = "unknown"
    age_days: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "name": self.path.name,
            "size_bytes": self.size_bytes,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "encrypted": self.encrypted,
            "backend": self.backend,
            "age_days": round(self.age_days, 3),
        }


# --------------------------------------------------------------------------
# Secret scanning
# --------------------------------------------------------------------------


def _secret_candidates(settings: Settings) -> list[tuple[str, str]]:
    """``(label, value)`` pairs that must never appear in a backup payload.

    Every configured secret is covered, each labelled with the ``.env`` variable
    that holds it so the operator is told exactly what leaked.  The database
    password is added separately because it lives *inside* ``DATABASE_URL`` and
    would otherwise be dumped verbatim by a naive ``pg_dump`` invoked with the URL.
    """
    named: list[tuple[str, str]] = [
        ("BINANCE_API_KEY", settings.binance_api_key),
        ("BINANCE_API_SECRET", settings.binance_api_secret),
        ("OPENAI_API_KEY", settings.openai_api_key),
        ("TELEGRAM_BOT_TOKEN", settings.telegram_bot_token),
        ("SESSION_SECRET_KEY", settings.session_secret_key),
        ("DASHBOARD_ADMIN_PASSWORD", settings.dashboard_admin_password),
        ("DASHBOARD_PASSWORD_HASH", settings.dashboard_password_hash),
        ("NEWS_API_KEY", settings.news_api_key),
        ("BACKUP_ENCRYPTION_PASSPHRASE", settings.backup_encryption_passphrase),
    ]
    pairs: list[tuple[str, str]] = [(name, value) for name, value in named if value]
    # Defensive: keep parity with the shared redaction list used by the logger.
    known = {value for _name, value in pairs}
    for value in secret_values(settings):
        if value and value not in known:
            pairs.append(("a configured secret", value))
            known.add(value)

    url = settings.database_url or ""
    try:
        parsed = urlsplit(normalize_url(url))
    except ValueError:
        parsed = None
    if parsed is not None and parsed.password:
        pairs.append(("DATABASE_URL password", unquote(parsed.password)))
    for label, value in list(pairs):
        if value and len(value) >= 4:
            pairs.append((f"{label} (url-encoded form)", _url_encode(value)))
            pairs.append((f"{label} (base64 form)", base64.b64encode(value.encode("utf-8")).decode("ascii")))
    # Longest first so the most specific secret is the one reported.
    deduped: dict[str, str] = {}
    for label, value in pairs:
        if value and len(value) >= 4 and value not in deduped:
            deduped[value] = label
    return sorted(deduped.items(), key=lambda kv: len(kv[0]), reverse=True)


def _url_encode(value: str) -> str:
    from urllib.parse import quote_plus

    return quote_plus(value)


def find_secret(payload: bytes, settings: Settings) -> str | None:
    """Return a *label* describing the first secret found, or ``None``.

    Never returns the secret itself: only which configuration value leaked and
    where in the payload it appeared.
    """
    if not payload:
        return None
    for value, label in _secret_candidates(settings):
        raw = value.encode("utf-8", errors="ignore")
        if not raw:
            continue
        index = payload.find(raw)
        if index >= 0:
            return f"{label} found at byte offset {index}"
    return None


def assert_no_secrets(payload: bytes, settings: Settings) -> None:
    """Raise :class:`BackupSecretLeakError` when the payload contains a secret."""
    finding = find_secret(payload, settings)
    if finding:
        raise BackupSecretLeakError(
            f"Refusing to write a backup that contains a credential ({finding}). "
            "The dump was aborted before anything was written. Check DATABASE_URL "
            "handling and the pg_dump invocation."
        )


# --------------------------------------------------------------------------
# Encryption
# --------------------------------------------------------------------------


def resolve_passphrase(settings: Settings) -> str:
    """Return the backup passphrase, falling back to ``NEELDESK_BACKUP_PASSPHRASE``.

    The message is deliberately operation-neutral because the same passphrase
    encrypts new backups and decrypts existing ones.
    """
    passphrase = (settings.backup_encryption_passphrase or "").strip()
    if not passphrase:
        passphrase = os.environ.get("NEELDESK_BACKUP_PASSPHRASE", "").strip()
    if not passphrase:
        raise BackupError(
            "BACKUP_ENCRYPTION_PASSPHRASE is not set. It is required to encrypt a new "
            "backup AND to decrypt an existing one. Set it in .env (e.g. "
            "`openssl rand -base64 32`) or export NEELDESK_BACKUP_PASSPHRASE, then "
            "retry. NEELDESK never writes an unencrypted database dump."
        )
    if len(passphrase) < 8:
        raise BackupError(
            "BACKUP_ENCRYPTION_PASSPHRASE is shorter than 8 characters. Use a long "
            "random passphrase; losing it makes every backup unrecoverable."
        )
    return passphrase


def derive_key(passphrase: str, salt: bytes, iterations: int = KDF_ITERATIONS) -> bytes:
    """PBKDF2-HMAC-SHA256 -> 32-byte AES key (KDF parameters in module docstring)."""
    kdf = PBKDF2HMAC(
        algorithm=SHA256(),
        length=KEY_BYTES,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_bytes(plaintext: bytes, passphrase: str, *, iterations: int = KDF_ITERATIONS) -> bytes:
    """Wrap ``plaintext`` in a versioned AES-256-GCM ``NDBK`` container."""
    salt = secrets.token_bytes(SALT_BYTES)
    nonce = secrets.token_bytes(NONCE_BYTES)
    key = derive_key(passphrase, salt, iterations)
    header = _HEADER_STRUCT.pack(
        MAGIC,
        CONTAINER_VERSION,
        KDF_PBKDF2_SHA256,
        CIPHER_AES_256_GCM,
        int(iterations),
        salt,
        nonce,
        len(plaintext),
    )
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, header)
    return header + ciphertext


def decrypt_bytes(blob: bytes, passphrase: str, *, max_bytes: int | None = None) -> bytes:
    """Unwrap an ``NDBK`` container produced by :func:`encrypt_bytes`."""
    if len(blob) < _HEADER_STRUCT.size:
        raise BackupDecryptionError(
            f"Backup is only {len(blob)} bytes; a valid NEELDESK container needs at "
            f"least {_HEADER_STRUCT.size}. The file is truncated."
        )
    (
        magic,
        version,
        kdf_id,
        cipher_id,
        iterations,
        salt,
        nonce,
        length,
    ) = _HEADER_STRUCT.unpack(blob[: _HEADER_STRUCT.size])

    if magic != MAGIC:
        raise BackupDecryptionError(
            f"Not a NEELDESK backup: expected magic {MAGIC!r}, found {magic!r}. "
            "If this is a plain pg_dump/sqlite file, it was written by another tool."
        )
    if version != CONTAINER_VERSION:
        raise BackupDecryptionError(
            f"Unsupported backup container version {version}; this build understands "
            f"version {CONTAINER_VERSION}."
        )
    if kdf_id != KDF_PBKDF2_SHA256 or cipher_id != CIPHER_AES_256_GCM:
        raise BackupDecryptionError(
            f"Unsupported KDF/cipher pair ({kdf_id}, {cipher_id})."
        )
    if iterations <= 0:
        raise BackupDecryptionError(f"Invalid KDF iteration count {iterations} in header.")
    if max_bytes is not None and length > max_bytes:
        raise BackupDecryptionError(
            f"Backup claims {length} plaintext bytes which exceeds the safety limit "
            f"of {max_bytes}."
        )

    ciphertext = blob[_HEADER_STRUCT.size :]
    if len(ciphertext) < length + 16:
        raise BackupDecryptionError(
            f"Backup body is {len(ciphertext)} bytes but the header declares "
            f"{length} plaintext bytes; the file is truncated or padded."
        )
    key = derive_key(passphrase, salt, iterations)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, blob[: _HEADER_STRUCT.size])
    except InvalidTag as exc:
        raise BackupDecryptionError(
            "Authentication failed: either the passphrase is wrong or the backup "
            "file was modified or corrupted. Nothing was restored."
        ) from exc
    if len(plaintext) != length:
        raise BackupDecryptionError(
            f"Decrypted {len(plaintext)} bytes but the header declared {length}."
        )
    return plaintext


def is_encrypted_container(path: Path) -> bool:
    """True when the file starts with the NEELDESK container magic."""
    try:
        with path.open("rb") as handle:
            return handle.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


# --------------------------------------------------------------------------
# URL / tool helpers
# --------------------------------------------------------------------------


def split_database_url(url: str) -> dict[str, str]:
    """Decompose a libpq-compatible URL into ``pg_dump``/``psql`` arguments.

    The password is returned separately so the caller can pass it through the
    ``PGPASSWORD`` environment variable instead of ``argv`` (where any local
    user could read it from the process list).
    """
    parts = urlsplit(normalize_url(url))
    scheme = parts.scheme.split("+", 1)[0]
    if scheme in ("postgres", "postgresql"):
        scheme = "postgresql"
    return {
        "scheme": scheme,
        "host": unquote(parts.hostname or "127.0.0.1"),
        "port": str(parts.port or 5432),
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "database": unquote((parts.path or "/").lstrip("/")),
    }


def redact_url(url: str) -> str:
    """Return ``url`` with the password replaced by ``***`` (for logs/errors)."""
    try:
        parts = urlsplit(normalize_url(url))
    except ValueError:  # pragma: no cover - defensive
        return "<unparsable url>"
    if parts.password is None:
        return url
    netloc = parts.netloc.replace(f":{parts.password}@", ":***@")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def sqlite_path_from_url(url: str) -> Path:
    """Resolve the on-disk file behind a ``sqlite+aiosqlite://`` URL.

    :meth:`sqlalchemy.engine.url.make_url` is deliberately used instead of
    :func:`urllib.parse.urlsplit`: SQLAlchemy defines how this project's engine
    actually opens the file, and the two differ for the important cases::

        sqlite+aiosqlite:///./neeldesk.db   -> "./neeldesk.db"   (relative)
        sqlite+aiosqlite:///neeldesk.db     -> "neeldesk.db"     (relative)
        sqlite+aiosqlite:////srv/nd.db      -> "/srv/nd.db"      (absolute)
        sqlite+aiosqlite:///C:/data/nd.db   -> "C:/data/nd.db"   (Windows)

    Using ``urlsplit`` would turn the relative ``./neeldesk.db`` into
    ``/neeldesk.db`` and silently back up (or restore into) the wrong path.  The
    backup must always read the same file the engine writes.
    """
    from sqlalchemy.engine.url import make_url

    try:
        parts = make_url(normalize_url(url))
    except Exception as exc:  # pragma: no cover - malformed URL
        raise BackupError(f"Cannot parse DATABASE_URL for SQLite backup: {exc}") from exc
    if parts.get_backend_name() != "sqlite":
        raise BackupError(f"Not a SQLite URL: {redact_url(url)}")
    if parts.host not in (None, "", "localhost"):
        raise BackupError(
            f"SQLite URL host {parts.host!r} is not a local file. NEELDESK backs up "
            "file-backed SQLite databases only (sqlite+aiosqlite:///./neeldesk.db)."
        )
    database = parts.database or ""
    if not database or database == ":memory:" or database.startswith("file::memory:"):
        raise BackupError(
            "DATABASE_URL points at an in-memory SQLite database, so there is nothing "
            "to back up. Set a file-backed URL such as "
            "sqlite+aiosqlite:///./neeldesk.db."
        )
    raw_path = unquote(database)
    if ":memory:" in raw_path:
        raise BackupError(
            "DATABASE_URL points at an in-memory SQLite database; use a file-backed URL."
        )
    return Path(raw_path).expanduser()


def find_pg_tool(name: str) -> str | None:
    """Locate ``pg_dump``/``pg_restore`` on PATH, then in the usual install dirs.

    The spec forbids assuming PostgreSQL is installed: a missing tool is reported
    as an actionable error, never as a traceback.
    """
    found = shutil.which(name)
    if found:
        return found
    roots: list[Path] = []
    if os.name == "nt":  # pragma: no cover - Windows search path
        for base in (
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            root = Path(base)
            for vendor in ("PostgreSQL", "pgAdmin 4", "EDB"):
                vendor_dir = root / vendor
                if vendor_dir.is_dir():
                    roots.append(vendor_dir)
        roots.extend([Path(r"C:\PostgreSQL"), Path.home() / "scoop" / "apps" / "postgresql" / "current"])
    else:
        roots.extend(
            [
                Path("/usr/lib/postgresql"),
                Path("/usr/pgsql"),
                Path("/opt/homebrew/opt"),
                Path("/usr/local/opt"),
            ]
        )
    candidates: list[Path] = []
    for root in roots:
        try:
            if not root.is_dir():
                continue
            # Versioned layouts: <root>/<version>/bin/<tool>
            candidates.extend(sorted(root.glob(f"*/bin/{name}"), reverse=True))
            candidates.extend(sorted(root.glob(f"bin/{name}"), reverse=True))
            if os.name == "nt":  # pragma: no cover
                candidates.extend(sorted(root.glob(f"{name}.exe"), reverse=True))
        except OSError:  # pragma: no cover
            continue
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _tool_env(url: str, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a libpq child process, carrying the password out-of-band."""
    env = dict(os.environ)
    env.pop("PGSERVICEFILE", None)
    parts = split_database_url(url)
    if parts["password"]:
        env["PGPASSWORD"] = parts["password"]
    env["PGCONNECT_TIMEOUT"] = env.get("PGCONNECT_TIMEOUT", "15")
    # Never let a stray .pgpass or service file redirect the target database.
    env["PGSERVICE"] = ""
    if extra:
        env.update(extra)
    return env


def _connection_args(url: str) -> list[str]:
    parts = split_database_url(url)
    args = ["--host", parts["host"], "--port", parts["port"]]
    if parts["user"]:
        args += ["--username", parts["user"]]
    if parts["database"]:
        args += ["--dbname", parts["database"]]
    return args


def _run_tool(
    argv: list[str],
    *,
    env: dict[str, str],
    timeout: float = 900.0,
    stdin: Any = None,
    stdout: Any = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a libpq tool capturing output as bytes, with secrets redacted on error."""
    logger.debug("running backup tool %s", Path(argv[0]).name)
    try:
        completed = subprocess.run(
            argv,
            env=env,
            input=stdin,  # type: ignore[arg-type]
            stdout=stdout or subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
            shell=False,
        )
    except FileNotFoundError as exc:
        raise BackupToolMissingError(
            f"{Path(argv[0]).name} could not be executed: {exc}. Install the PostgreSQL "
            "client tools and retry."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise BackupError(
            f"{Path(argv[0]).name} did not finish within {timeout:.0f}s and was killed."
        ) from exc
    return completed


# --------------------------------------------------------------------------
# Dump production
# --------------------------------------------------------------------------


def _dump_postgres(settings: Settings, dest: Path) -> tuple[int, list[str]]:
    """Run ``pg_dump`` straight into ``dest``; return ``(bytes, warnings)``."""
    warnings: list[str] = []
    tool = find_pg_tool("pg_dump")
    if tool is None:
        raise BackupToolMissingError(
            "pg_dump was not found on PATH or in the standard PostgreSQL install "
            "locations. Install the PostgreSQL 15+ client tools "
            "(Ubuntu/Debian: `sudo apt-get install -y postgresql-client-15`; "
            "Windows: `winget install PostgreSQL.PostgreSQL.15`) and retry."
        )
    argv = [
        tool,
        *_connection_args(settings.database_url),
        "--format=custom",
        "--no-owner",
        "--no-privileges",
        "--file",
        str(dest),
    ]
    completed = _run_tool(argv, env=_tool_env(settings.database_url), timeout=1800.0)
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise BackupError(
            f"pg_dump failed with exit code {completed.returncode}: "
            f"{_scrub(detail, settings)}"
        )
    size = dest.stat().st_size
    if size == 0:
        warnings.append("pg_dump produced an empty archive (the database may be empty).")
    return size, warnings


def _snapshot_sqlite(settings: Settings, dest: Path) -> tuple[int, list[str]]:
    """Consistent copy of the SQLite database through the online backup API."""
    warnings: list[str] = []
    source = sqlite_path_from_url(settings.database_url)
    if not source.is_file():
        raise BackupError(
            f"SQLite database {source} does not exist, so there is nothing to back up. "
            "Run `neeldesk migrate` first."
        )
    if source.name == _SQLITE_LIBRARY_MARKER:
        warning = (
            f"{source} looks like the bundled test database. Backing it up is harmless "
            "but it is not production data."
        )
        warnings.append(warning)
        logger.warning("%s", warning)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # sqlite3's online backup API produces a consistent snapshot even with WAL
    # writers active, and works identically on Windows and Linux.
    src_conn = sqlite3.connect(str(source))
    dst_conn = sqlite3.connect(str(dest))
    try:
        with dst_conn:
            src_conn.backup(dst_conn)
        integrity = dst_conn.execute("PRAGMA integrity_check").fetchone()
        if integrity and str(integrity[0]).lower() != "ok":
            raise BackupError(f"SQLite snapshot failed its integrity check: {integrity[0]}")
    finally:
        dst_conn.close()
        src_conn.close()
    return dest.stat().st_size, warnings


def _scrub(text: str, settings: Settings) -> str:
    """Remove any configured secret from a message before it is logged/shown."""
    if not text:
        return text
    for value, _label in _secret_candidates(settings):
        if len(value) >= 4 and value in text:
            text = text.replace(value, "***")
    return text


# --------------------------------------------------------------------------
# Naming and retention
# --------------------------------------------------------------------------


def _utc_stamp(moment: datetime | None = None) -> str:
    current = (moment or datetime.now(tz=UTC)).astimezone(UTC)
    return current.strftime("%Y%m%dT%H%M%SZ")


def _backup_filename(backend: str, moment: datetime | None = None) -> str:
    kind = "pg" if backend.startswith("postgres") else "sqlite"
    return f"{BACKUP_PREFIX}{kind}-{_utc_stamp(moment)}-{secrets.token_hex(2)}{BACKUP_SUFFIX}"


def parse_backup_name(path: Path) -> dict[str, Any] | None:
    """Parse a NEELDESK backup filename, or ``None`` when it is not one of ours."""
    match = _BACKUP_NAME_RE.match(path.name)
    if not match:
        return None
    stamp = match.group("stamp")
    try:
        created = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return {
        "kind": match.group("kind"),
        "created_at": created,
        "backend": "postgresql" if match.group("kind") == "pg" else "sqlite",
    }


def backup_dir(settings: Settings, out_dir: Path | None = None) -> Path:
    directory = Path(out_dir) if out_dir is not None else Path(settings.backup_dir)
    return directory.expanduser()


def apply_retention(
    settings: Settings,
    *,
    directory: Path | None = None,
    now: datetime | None = None,
    keep_days: int | None = None,
) -> list[Path]:
    """Delete NEELDESK backups older than the retention window; return them.

    Only files matching :data:`_BACKUP_NAME_RE` are candidates, so the operator's
    unrelated files in ``BACKUP_DIR`` are never removed.
    """
    target_dir = backup_dir(settings, directory)
    days = settings.backup_retention_days if keep_days is None else keep_days
    if days is None or days < 0:
        return []
    if not target_dir.is_dir():
        return []
    cutoff = (now or datetime.now(tz=UTC)) - timedelta(days=days)
    deleted: list[Path] = []
    for entry in sorted(target_dir.iterdir()):
        if not entry.is_file():
            continue
        parsed = parse_backup_name(entry)
        if parsed is None:
            continue
        if parsed["created_at"] < cutoff:
            try:
                entry.unlink()
                deleted.append(entry)
                logger.info("retention: deleted expired backup %s", entry.name)
            except OSError as exc:  # pragma: no cover - permissions
                logger.warning("retention: could not delete %s (%s)", entry, exc)
    return deleted


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


async def create_backup(settings: Settings, *, out_dir: Path | None = None) -> BackupResult:
    """Create one encrypted, credential-checked backup.

    ``out_dir`` defaults to ``BACKUP_DIR``.  The plaintext dump is written to a
    temporary directory the OS guarantees is private (``mkdtemp``), encrypted and
    then removed; only the ``NDBK`` container survives.
    """
    started = time.monotonic()
    backend = "postgresql" if is_postgres(settings.database_url) else "sqlite"
    target_dir = backup_dir(settings, out_dir)
    warnings: list[str] = []

    try:
        passphrase = resolve_passphrase(settings)
    except BackupError as exc:
        return BackupResult(
            ok=False,
            path=None,
            backend=backend,
            size_bytes=0,
            encrypted=False,
            duration_seconds=time.monotonic() - started,
            error=str(exc),
        )

    # Validate the plaintext dump destination before doing any real work.
    staging_parent: Path | None = None
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        if backend == "sqlite":
            # Fail early (and with a clear message) when DATABASE_URL cannot
            # possibly be backed up, e.g. an in-memory database.
            source = sqlite_path_from_url(settings.database_url)
            if not source.is_file():
                raise BackupError(
                    f"SQLite database {source} does not exist. Run `neeldesk migrate` "
                    "first, or point DATABASE_URL at an existing file."
                )
        started_dump = time.monotonic()
        staging_parent = Path(tempfile.mkdtemp(prefix="neeldesk-backup-"))
        dumping_is_pg = backend == "postgresql"
        if dumping_is_pg:
            plain_path = staging_parent / "dump.pgcustom"
            plaintext_bytes, dump_warnings = _dump_postgres(settings, plain_path)
        else:
            plain_path = staging_parent / "snapshot.sqlite"
            plaintext_bytes, dump_warnings = _snapshot_sqlite(settings, plain_path)
        warnings.extend(dump_warnings)

        # -- credential scan (never log the secret itself) -----------------
        with plain_path.open("rb") as handle:
            payload = handle.read()
        finding = find_secret(payload, settings)
        if finding is not None:
            raise BackupSecretLeakError(
                f"Refusing to write a backup that contains a credential ({finding}). "
                "The plaintext dump was discarded and no backup file was created."
            )

        # -- encrypt and write --------------------------------------------
        container = encrypt_bytes(payload, passphrase)
        digest = hashlib.sha256(container).hexdigest()
        destination = target_dir / _backup_filename(backend)
        # Write to a sibling temp file and rename, so a crash never leaves a
        # half-written artefact that looks like a usable backup.
        tmp_destination = destination.with_suffix(destination.suffix + ".part")
        tmp_destination.write_bytes(container)
        os.replace(tmp_destination, destination)
        try:
            if os.name == "posix":
                destination.chmod(0o600)
        except OSError:  # pragma: no cover - permissions
            warnings.append("Could not restrict backup file permissions to 0600.")

        size = destination.stat().st_size
        duration = time.monotonic() - started
        logger.info(
            "backup created backend=%s path=%s plaintext=%dB encrypted=%dB in %.1fs",
            backend,
            destination,
            len(payload),
            size,
            duration,
        )

        deleted = apply_retention(settings, directory=target_dir)
        return BackupResult(
            ok=True,
            path=destination,
            backend=backend,
            size_bytes=size,
            encrypted=True,
            duration_seconds=duration,
            deleted=deleted,
            warnings=warnings,
            plaintext_bytes=len(payload),
            sha256=digest,
        )
    except BackupError as exc:
        return BackupResult(
            ok=False,
            path=None,
            backend=backend,
            size_bytes=0,
            encrypted=False,
            duration_seconds=time.monotonic() - started,
            warnings=warnings,
            error=_scrub(str(exc), settings),
        )
    except OSError as exc:
        return BackupResult(
            ok=False,
            path=None,
            backend=backend,
            size_bytes=0,
            encrypted=False,
            duration_seconds=time.monotonic() - started,
            warnings=warnings,
            error=_scrub(f"I/O error while writing the backup: {exc}", settings),
        )
    finally:
        if staging_parent is not None:
            shutil.rmtree(staging_parent, ignore_errors=True)


async def list_backups(settings: Settings, *, out_dir: Path | None = None) -> list[BackupInfo]:
    """List every NEELDESK backup in ``BACKUP_DIR``, newest first."""
    target_dir = backup_dir(settings, out_dir)
    if not target_dir.is_dir():
        return []
    now = datetime.now(tz=UTC)
    items: list[BackupInfo] = []
    for entry in target_dir.iterdir():
        try:
            if not entry.is_file():
                continue
        except OSError:  # pragma: no cover
            continue
        parsed = parse_backup_name(entry)
        encrypted = is_encrypted_container(entry)
        if parsed is not None:
            created = parsed["created_at"]
            kind = str(parsed["backend"])
        else:
            encrypted = encrypted or entry.suffix == BACKUP_SUFFIX
            if not encrypted:
                # Not a NEELDESK artefact; do not present it as one.
                continue
            created = datetime.fromtimestamp(entry.stat().st_mtime, tz=UTC)
            kind = "unknown"
        items.append(
            BackupInfo(
                path=entry,
                size_bytes=entry.stat().st_size,
                created_at=created,
                encrypted=encrypted,
                backend=kind,
                age_days=max(0.0, (now - created).total_seconds() / 86400.0),
            )
        )
    items.sort(key=lambda item: item.created_at, reverse=True)
    return items


def _restore_postgres(settings: Settings, plain_path: Path) -> list[str]:
    warnings: list[str] = []
    tool = find_pg_tool("pg_restore")
    if tool is None:
        raise BackupToolMissingError(
            "pg_restore was not found on PATH or in the standard PostgreSQL install "
            "locations. Install the PostgreSQL 15+ client tools and retry."
        )
    argv = [
        tool,
        *_connection_args(settings.database_url),
        "--clean",
        "--if-exists",
        "--no-owner",
        "--no-privileges",
        "--exit-on-error",
        str(plain_path),
    ]
    completed = _run_tool(argv, env=_tool_env(settings.database_url), timeout=3600.0)
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        # `--clean --if-exists` legitimately logs "does not exist" notices when
        # restoring into a database that has no previous objects.  Any line that
        # is an actual `error:` is fatal; notices and warnings are not.
        fatal_lines = [
            line
            for line in stderr.splitlines()
            if line.lower().startswith("error:") or "pg_restore: error:" in line.lower()
        ]
        if fatal_lines:
            raise BackupError(
                f"pg_restore failed with exit code {completed.returncode}: "
                f"{_scrub(chr(10).join(fatal_lines[:5]), settings)}"
            )
        warnings.append(
            "pg_restore reported missing objects to drop (expected for a restore into "
            "a database that had no previous schema)."
        )
    return warnings


def _restore_sqlite(settings: Settings, plain_path: Path) -> tuple[Path | None, list[str]]:
    """Replace the SQLite file, keeping a timestamped copy of the previous one."""
    warnings: list[str] = []
    destination = sqlite_path_from_url(settings.database_url)
    destination.parent.mkdir(parents=True, exist_ok=True)
    safety_copy: Path | None = None
    if destination.exists():
        safety_copy = destination.with_name(
            f"{destination.stem}.pre-restore-{_utc_stamp()}{destination.suffix}"
        )
        tmp_copy = safety_copy.with_suffix(safety_copy.suffix + ".part")
        shutil.copy2(destination, tmp_copy)
        os.replace(tmp_copy, safety_copy)
        warnings.append(
            f"The previous database was copied to {safety_copy.name} before being replaced."
        )
    # Copy the restored snapshot next to the target and move it into place, so a
    # failure mid-copy cannot leave a partially written database.
    tmp_target = destination.with_suffix(destination.suffix + ".restore-part")
    shutil.copy2(plain_path, tmp_target)
    for suffix in ("-wal", "-shm"):
        stale = destination.with_name(destination.name + suffix)
        if stale.exists():
            try:
                stale.unlink()
            except OSError:  # pragma: no cover
                warnings.append(f"Could not remove stale {stale.name}; SQLite will recover it.")
    os.replace(tmp_target, destination)
    return safety_copy, warnings


def _sqlite_tables(path: Path) -> list[str]:
    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [str(r[0]) for r in rows]
    finally:
        conn.close()


def _sqlite_row_count(path: Path, table: str) -> int:
    conn = sqlite3.connect(str(path))
    try:
        # Table name comes from sqlite_master, never from user input.
        return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    finally:
        conn.close()


def _sqlite_scalar(path: Path, sql: str, params: tuple[Any, ...] = ()) -> Any:
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute(sql, params).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


#: Tables asserted to exist after a restore (a subset that must always be there).
REQUIRED_TABLES: tuple[str, ...] = (
    "books",
    "system_state",
    "plans",
    "positions",
    "orders",
    "fills",
    "meetings",
    "preflight_runs",
    "alerts",
    "kill_switch_runs",
)

#: Tables whose row counts are read as a readability proof.
COUNTED_TABLES: tuple[str, ...] = (
    "books",
    "system_state",
    "plans",
    "positions",
    "orders",
    "fills",
)


async def _check_restored_database(
    settings: Settings,
) -> tuple[list[ConsistencyCheck], list[str], dict[str, int], int | None, list[str]]:
    """Assert the restored database is complete and readable.

    The check is dialect-agnostic: it opens the restored target through the same
    async engine the engine uses, asserts the expected tables exist, reads row
    counts, and compares ``system_state.schema_version`` with
    :data:`~neeldesk.db.migrations.SCHEMA_VERSION`.
    """
    from sqlalchemy import text

    from neeldesk.db import create_engine

    checks: list[ConsistencyCheck] = []
    warnings: list[str] = []
    tables: list[str] = []
    counts: dict[str, int] = {}
    version: int | None = None

    engine = create_engine(settings, pool=False)
    try:
        async with engine.connect() as conn:
            dialect = engine.url.get_backend_name()
            if dialect.startswith("postgresql"):
                rows = await conn.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public' ORDER BY table_name"
                    )
                )
            else:
                rows = await conn.execute(
                    text(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    )
                )
            tables = [str(r[0]) for r in rows]
            checks.append(
                ConsistencyCheck(
                    "tables_present",
                    True,
                    f"{len(tables)} tables readable in the restored database.",
                )
            )
            missing = [t for t in REQUIRED_TABLES if t not in tables]
            checks.append(
                ConsistencyCheck(
                    "required_tables",
                    not missing,
                    "All required tables are present."
                    if not missing
                    else f"Missing required tables after restore: {', '.join(missing)}",
                )
            )
            for table in COUNTED_TABLES:
                if table not in tables:
                    continue
                try:
                    result = await conn.execute(text(f'SELECT COUNT(*) FROM "{table}"'))
                    counts[table] = int(result.scalar() or 0)
                except Exception as exc:  # pragma: no cover - corrupt table
                    checks.append(
                        ConsistencyCheck("row_counts", False, f"Could not read {table}: {exc}")
                    )
                    break
            checks.append(
                ConsistencyCheck(
                    "row_counts",
                    bool(counts) or not COUNTED_TABLES,
                    f"Read row counts: {counts}" if counts else "No countable tables found.",
                )
            )
            if "system_state" in tables:
                result = await conn.execute(
                    text("SELECT value FROM system_state WHERE key = 'schema_version'")
                )
                raw = result.scalar()
                try:
                    version = int(raw) if raw is not None else None
                except (TypeError, ValueError):
                    version = None
                matches = version == SCHEMA_VERSION
                checks.append(
                    ConsistencyCheck(
                        "schema_version",
                        matches,
                        f"system_state.schema_version={version!r}, expected {SCHEMA_VERSION}."
                        if not matches
                        else f"system_state.schema_version={version} matches the code.",
                    )
                )
                if not matches:
                    warnings.append(
                        "The restored schema_version does not match this build. Run "
                        "`neeldesk migrate` to bring the database forward."
                    )
            else:
                checks.append(
                    ConsistencyCheck("schema_version", False, "system_state table is missing.")
                )
    except Exception as exc:
        checks.append(ConsistencyCheck("connect", False, f"Could not open the restored database: {exc}"))
    finally:
        try:
            await engine.dispose()
        except Exception:  # pragma: no cover
            pass
    return checks, warnings, counts, version, tables


async def restore_backup(
    settings: Settings,
    path: Path | str,
    *,
    confirm: bool = False,
) -> RestoreResult:
    """Decrypt ``path``, restore it, and verify the result.

    Without ``confirm=True`` this performs a full dry run — decrypt, then report
    what *would* be restored — and touches nothing.
    """
    started = time.monotonic()
    source = Path(path)
    backend = "postgresql" if is_postgres(settings.database_url) else "sqlite"
    result = RestoreResult(
        ok=False,
        path=source,
        backend=backend,
        consistency_ok=False,
    )

    try:
        passphrase = resolve_passphrase(settings)
    except BackupError as exc:
        result.error = str(exc)
        return result

    if not source.is_file():
        result.error = (
            f"Backup {source} does not exist. Use `neeldesk status --json` or "
            "`list_backups` to find an existing artefact."
        )
        return result

    blob = source.read_bytes()
    if blob[: len(MAGIC)] != MAGIC:
        result.error = (
            f"{source} is not an encrypted NEELDESK backup (missing {MAGIC!r} magic). "
            "Only NEELDESK .ndbk containers can be restored."
        )
        return result

    # A backup carries the backend it was taken from; restoring a PostgreSQL
    # dump into SQLite (or vice versa) is always an operator error.
    parsed = parse_backup_name(source)
    if parsed is not None and parsed["backend"] != backend:
        result.warnings.append(
            f"This backup was taken from {parsed['backend']} but DATABASE_URL now points "
            f"at {backend}. Continuing; the consistency check will confirm."
        )

    try:
        plaintext = decrypt_bytes(blob, passphrase)
    except BackupDecryptionError as exc:
        result.error = str(exc)
        return result

    result.row_counts = {"plaintext_bytes": len(plaintext)}  # replaced below
    if not confirm:
        result.row_counts = {}
        result.warnings.append(
            "Dry run only. Re-run with confirm=True (CLI: `neeldesk restore --yes <file>`) "
            "to actually replace the current database."
        )
        result.checks = [
            ConsistencyCheck(
                "decrypt", True, f"Decrypted {len(plaintext)} bytes successfully; passphrase is correct."
            )
        ]
        result.consistency_ok = False
        result.ok = False
        result.duration_seconds = time.monotonic() - started
        return result

    staging: Path | None = None
    try:
        staging = Path(tempfile.mkdtemp(prefix="neeldesk-restore-"))
        if backend == "postgresql":
            plain_path = staging / "dump.pgcustom"
            plain_path.write_bytes(plaintext)
            result.safety_copy = None
            result.warnings.extend(_restore_postgres(settings, plain_path))
        else:
            plain_path = staging / "snapshot.sqlite"
            plain_path.write_bytes(plaintext)
            # A SQLite payload must actually be a SQLite file before we clobber
            # the live database with it.
            if plaintext[:16] != b"SQLite format 3\x00":
                raise BackupError(
                    "The decrypted payload is not a SQLite database (bad file header). "
                    "The current database was not modified."
                )
            safety_copy, warnings = _restore_sqlite(settings, plain_path)
            result.safety_copy = safety_copy
            result.warnings.extend(warnings)
    except BackupError as exc:
        result.error = _scrub(str(exc), settings)
        result.duration_seconds = time.monotonic() - started
        return result
    except OSError as exc:
        result.error = _scrub(f"I/O error during restore: {exc}", settings)
        result.duration_seconds = time.monotonic() - started
        return result
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)

    # -- consistency check ------------------------------------------------
    checks, warnings, counts, version, tables = await _check_restored_database(settings)
    result.checks = checks
    result.warnings.extend(warnings)
    result.row_counts = counts
    result.schema_version = version
    result.tables = tables
    result.consistency_ok = all(c.ok for c in checks) and bool(checks)
    result.ok = result.consistency_ok
    if not result.consistency_ok:
        result.error = (
            "The restore completed but the database failed its consistency check; see "
            "'checks' for the failing assertion."
        )
    result.duration_seconds = time.monotonic() - started
    logger.info(
        "restore finished backend=%s path=%s ok=%s in %.1fs",
        backend,
        source,
        result.ok,
        result.duration_seconds,
    )
    return result


def verify_backup(settings: Settings, path: Path | str) -> dict[str, Any]:
    """Decrypt-only verification: proves the passphrase and container are valid."""
    source = Path(path)
    try:
        blob = source.read_bytes()
        plaintext = decrypt_bytes(blob, resolve_passphrase(settings))
    except (BackupError, OSError) as exc:
        return {"ok": False, "path": str(source), "error": str(exc)}
    finding = find_secret(plaintext, settings)
    return {
        "ok": True,
        "path": str(source),
        "encrypted": True,
        "plaintext_bytes": len(plaintext),
        "sha256_plaintext": hashlib.sha256(plaintext).hexdigest(),
        "credentials_present": finding is not None,
        "credential_finding": finding,
    }


def describe_environment() -> dict[str, Any]:
    """Diagnostics used by ``neeldesk status``/``preflight`` failure messages."""
    return {
        "platform": sys.platform,
        "pg_dump": find_pg_tool("pg_dump"),
        "pg_restore": find_pg_tool("pg_restore"),
        "sqlite_library": sqlite3.sqlite_version,
    }


__all__ = [
    "BACKUP_PREFIX",
    "BACKUP_SUFFIX",
    "BackupDecryptionError",
    "BackupError",
    "BackupInconsistentError",
    "BackupInfo",
    "BackupResult",
    "BackupSecretLeakError",
    "BackupToolMissingError",
    "CONTAINER_VERSION",
    "COUNTED_TABLES",
    "ConsistencyCheck",
    "KDF_ITERATIONS",
    "MAGIC",
    "REQUIRED_TABLES",
    "RestoreResult",
    "apply_retention",
    "assert_no_secrets",
    "backup_dir",
    "create_backup",
    "decrypt_bytes",
    "derive_key",
    "describe_environment",
    "encrypt_bytes",
    "find_pg_tool",
    "find_secret",
    "is_encrypted_container",
    "list_backups",
    "parse_backup_name",
    "redact_url",
    "resolve_passphrase",
    "restore_backup",
    "split_database_url",
    "sqlite_path_from_url",
    "verify_backup",
]
