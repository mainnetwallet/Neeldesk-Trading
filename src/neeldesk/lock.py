"""Single-instance protection for NEELDESK.

Two independent mechanisms are used together (spec section 3.1):

1. **PostgreSQL advisory lock** — a session-level ``pg_try_advisory_lock`` on a
   dedicated connection.  This is the authoritative guard: a second ``start``
   against the same database is refused even from another directory.
2. **Lock file** — ``.neeldesk.lock`` in the working directory holding
   ``{pid, instance_id, started_at, token}``, used for the graceful ``stop``
   handshake and for runtimes without PostgreSQL (unit tests, SQLite).

This module also owns the runtime token file ``.neeldesk.runtime.json`` that
authenticates the local control endpoint, so ``stop`` works without POSIX
signals on Windows.
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from neeldesk.version import CODE_VERSION

LOCK_FILE_NAME = ".neeldesk.lock"
RUNTIME_FILE_NAME = ".neeldesk.runtime.json"

#: Fixed advisory-lock key for NEELDESK ("neeldesk" in ASCII, 0x6e65656c6465736b
#: truncated to a signed 64-bit integer that is stable across platforms).
ADVISORY_LOCK_KEY = 0x6E65656C6465736B - (1 << 64) if 0x6E65656C6465736B >= (1 << 63) else 0x6E65656C6465736B


class LockError(RuntimeError):
    """Raised when another NEELDESK instance already owns the database."""


def _pid_alive(pid: int) -> bool:
    """Cross-platform process liveness check."""
    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
        return False


@dataclass(slots=True)
class LockInfo:
    pid: int
    instance_id: str
    started_at: str
    token: str
    host: str
    code_version: str = CODE_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "instance_id": self.instance_id,
            "started_at": self.started_at,
            "token": self.token,
            "host": self.host,
            "code_version": self.code_version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LockInfo":
        return cls(
            pid=int(data.get("pid", 0)),
            instance_id=str(data.get("instance_id", "")),
            started_at=str(data.get("started_at", "")),
            token=str(data.get("token", "")),
            host=str(data.get("host", "")),
            code_version=str(data.get("code_version", "")),
        )


def read_lock_file(path: Path | None = None) -> LockInfo | None:
    """Read and parse the lock file, returning ``None`` when absent/corrupt."""
    target = path or Path(LOCK_FILE_NAME)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return LockInfo.from_dict(data)


def lock_is_stale(info: LockInfo | None) -> bool:
    """A lock file is stale when its PID is gone or it cannot be parsed."""
    if info is None:
        return True
    return not _pid_alive(info.pid)


class InstanceLock:
    """Holds the advisory lock + lock file for the lifetime of the process."""

    def __init__(
        self,
        engine: AsyncEngine | None,
        *,
        instance_id: str,
        workdir: Path | None = None,
        port: int = 0,
    ) -> None:
        self._engine = engine
        self._instance_id = instance_id
        self._workdir = workdir or Path(".")
        self._conn: AsyncConnection | None = None
        self._info: LockInfo | None = None
        self._port = port
        self._acquired = False

    # -- properties --------------------------------------------------------
    @property
    def info(self) -> LockInfo | None:
        return self._info

    @property
    def lock_path(self) -> Path:
        return self._workdir / LOCK_FILE_NAME

    @property
    def runtime_path(self) -> Path:
        return self._workdir / RUNTIME_FILE_NAME

    @property
    def acquired(self) -> bool:
        return self._acquired

    # -- acquisition -------------------------------------------------------
    async def acquire(self) -> LockInfo:
        """Acquire the advisory lock (PostgreSQL) and write the lock file.

        Raises :class:`LockError` when another live instance holds it.
        """
        existing = read_lock_file(self.lock_path)
        if existing and not lock_is_stale(existing) and existing.pid != os.getpid():
            raise LockError(
                f"Another NEELDESK instance is already running (pid={existing.pid}, "
                f"instance_id={existing.instance_id}, started_at={existing.started_at}). "
                "Refusing to start a second copy against the same working directory."
            )

        if self._engine is not None and not self._engine.url.get_backend_name().startswith("sqlite"):
            await self._acquire_pg()

        token = secrets.token_hex(24)
        info = LockInfo(
            pid=os.getpid(),
            instance_id=self._instance_id,
            started_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            token=token,
            host=socket.gethostname(),
        )
        self._write_lock_file(info)
        self._write_runtime_file(info, self._port)
        self._info = info
        self._acquired = True
        return info

    async def _acquire_pg(self) -> None:
        assert self._engine is not None
        conn = await self._engine.connect()
        try:
            result = await conn.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": ADVISORY_LOCK_KEY}
            )
            got = bool(result.scalar())
        except Exception:
            await conn.close()
            raise
        if not got:
            holder = ""
            try:
                row = await conn.execute(
                    text(
                        "SELECT pid, state, query FROM pg_stat_activity "
                        "WHERE pid = ANY(pg_locks.pid) "
                        "  AND locktype = 'advisory' AND objid = :objid"
                    ),
                    {"objid": ADVISORY_LOCK_KEY & 0xFFFFFFFF},
                )
                first = row.first()
                if first:
                    holder = f" (held by backend pid={first[0]})"
            except Exception:  # pragma: no cover - diagnostics only
                holder = ""
            await conn.close()
            raise LockError(
                "Another NEELDESK process holds the PostgreSQL advisory lock for this "
                f"database{holder}. Refusing to start a second copy."
            )
        # The session-level advisory lock lives as long as this connection.
        self._conn = conn

    def _write_lock_file(self, info: LockInfo) -> None:
        try:
            self.lock_path.write_text(json.dumps(info.as_dict(), indent=2), encoding="utf-8")
        except OSError as exc:  # pragma: no cover - permissions
            raise LockError(f"Cannot write lock file {self.lock_path}: {exc}") from exc

    def _write_runtime_file(self, info: LockInfo, port: int) -> None:
        payload = {
            "pid": info.pid,
            "instance_id": info.instance_id,
            "token": info.token,
            "port": port,
            "started_at": info.started_at,
            "control_url": f"http://127.0.0.1:{port}/api/internal/control" if port else "",
        }
        try:
            self.runtime_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            _restrict_permissions(self.runtime_path)
        except OSError:  # pragma: no cover - non-fatal
            pass

    def update_port(self, port: int) -> None:
        self._port = port
        if self._info is not None:
            self._write_runtime_file(self._info, port)

    # -- release -----------------------------------------------------------
    async def release(self) -> None:
        if self._conn is not None:
            try:
                await self._conn.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": ADVISORY_LOCK_KEY}
                )
            except Exception:  # pragma: no cover - connection already gone
                pass
            try:
                await self._conn.close()
            except Exception:  # pragma: no cover
                pass
            self._conn = None
        for path in (self.lock_path, self.runtime_path):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:  # pragma: no cover
                if exc.errno not in (errno.ENOENT, errno.EACCES):
                    raise
        self._acquired = False


def _restrict_permissions(path: Path) -> None:
    """Best-effort ``chmod 600``; on Windows rely on the user-profile ACL."""
    if os.name == "posix":
        try:
            path.chmod(0o600)
        except OSError:  # pragma: no cover
            pass
    else:  # pragma: no cover - Windows path
        try:
            import subprocess

            current_user = os.environ.get("USERNAME", "")
            if current_user:
                subprocess.run(
                    ["icacls", str(path), "/inheritance:r", "/grant:r", f"{current_user}:F"],
                    check=False,
                    capture_output=True,
                )
        except Exception:
            pass


def read_runtime_info(path: Path | None = None) -> dict[str, Any] | None:
    """Read ``.neeldesk.runtime.json`` (used by ``stop``/``status``)."""
    target = path or Path(RUNTIME_FILE_NAME)
    try:
        raw = target.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def force_remove_stale_files(workdir: Path | None = None) -> list[str]:
    """Remove lock/runtime files whose owning process is gone."""
    base = workdir or Path(".")
    removed: list[str] = []
    info = read_lock_file(base / LOCK_FILE_NAME)
    if info is not None and lock_is_stale(info):
        (base / LOCK_FILE_NAME).unlink(missing_ok=True)
        removed.append(LOCK_FILE_NAME)
        (base / RUNTIME_FILE_NAME).unlink(missing_ok=True)
        removed.append(RUNTIME_FILE_NAME)
    elif info is None and (base / RUNTIME_FILE_NAME).exists():
        # No lock file at all -> runtime file is orphaned.
        runtime = read_runtime_info(base / RUNTIME_FILE_NAME)
        pid = int(runtime.get("pid", 0)) if runtime else 0
        if not _pid_alive(pid):
            (base / RUNTIME_FILE_NAME).unlink(missing_ok=True)
            removed.append(RUNTIME_FILE_NAME)
    return removed


__all__ = [
    "ADVISORY_LOCK_KEY",
    "InstanceLock",
    "LOCK_FILE_NAME",
    "LockError",
    "LockInfo",
    "RUNTIME_FILE_NAME",
    "force_remove_stale_files",
    "lock_is_stale",
    "read_lock_file",
    "read_runtime_info",
]