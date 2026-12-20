"""Database engine construction for NEELDESK.

* PostgreSQL 15+ through ``DATABASE_URL`` (``psycopg`` v3 async driver, with
  ``asyncpg`` accepted for compatibility).
* SQLite through ``aiosqlite`` for unit tests that must not need a database
  server; the schema is created from the same ORM metadata and the same
  idempotent migrations run on top.
* TimescaleDB is *optional*: when the extension is available, ``candles`` and
  ``equity_snapshots`` become hypertables; otherwise plain B-tree indexed
  tables are used with identical behaviour (DECISIONS.md D-01).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from neeldesk.config import Settings


@dataclass(slots=True)
class DatabaseInfo:
    backend: str
    server_version: str
    timescaledb: bool
    database: str
    host: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "server_version": self.server_version,
            "timescaledb": self.timescaledb,
            "database": self.database,
            "host": self.host,
        }


def normalize_url(url: str) -> str:
    """Normalise a user-supplied SQLAlchemy URL to an async driver URL.

    Accepts ``postgresql://`` (SQLAlchemy default sync driver), ``postgres://``
    (Heroku-style) and the async forms.
    """
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    if url.startswith("sqlite://") and "aiosqlite" not in url:
        return "sqlite+aiosqlite://" + url[len("sqlite://") :]
    return url


def is_postgres(url: str) -> bool:
    backend = make_url(normalize_url(url)).get_backend_name()
    return backend.startswith("postgresql")


def is_sqlite(url: str) -> bool:
    return make_url(normalize_url(url)).get_backend_name().startswith("sqlite")


def create_engine(settings: Settings, *, url: str | None = None, pool: bool = True) -> AsyncEngine:
    """Create the async engine for the configured (or supplied) database."""
    target = normalize_url(url or settings.database_url)
    engine_kwargs: dict[str, Any] = {"echo": settings.database_echo, "future": True}
    if is_sqlite(target):
        engine_kwargs["connect_args"] = {"timeout": 30}
        if pool:
            # A single writer keeps SQLite's locking predictable in tests.
            engine_kwargs["poolclass"] = NullPool
    else:
        engine_kwargs.update(
            pool_size=10,
            max_overflow=10,
            pool_pre_ping=True,
            pool_recycle=1800,
            connect_args={"application_name": "neeldesk", "server_settings": {}},
        )
        if not pool:  # pragma: no cover - used by short-lived CLI probes
            engine_kwargs["poolclass"] = NullPool
    engine = create_async_engine(target, **engine_kwargs)

    if is_sqlite(target):
        @event.listens_for(engine.sync_engine, "connect")
        def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:  # pragma: no cover
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

    return engine


def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@asynccontextmanager
async def session_scope(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """Transactional session scope: commit on success, roll back on error."""
    session = factory()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


async def probe_database(engine: AsyncEngine) -> DatabaseInfo:
    """Collect backend, version and TimescaleDB availability."""
    async with engine.connect() as conn:
        backend = engine.url.get_backend_name()
        if backend.startswith("postgresql"):
            version_row = await conn.execute(text("SHOW server_version"))
            version = str(version_row.scalar() or "")
            ts_row = await conn.execute(
                text("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'")
            )
            available = int(ts_row.scalar() or 0) > 0
            installed = False
            if available:
                ext = await conn.execute(
                    text("SELECT count(*) FROM pg_extension WHERE extname = 'timescaledb'")
                )
                installed = int(ext.scalar() or 0) > 0
            return DatabaseInfo(
                backend="postgresql",
                server_version=version,
                timescaledb=available and installed,
                database=engine.url.database or "",
                host=engine.url.host or "",
            )
        version_row = await conn.execute(text("SELECT sqlite_version()"))
        return DatabaseInfo(
            backend="sqlite",
            server_version=str(version_row.scalar() or ""),
            timescaledb=False,
            database=engine.url.database or "",
            host="",
        )


async def wait_for_database(engine: AsyncEngine, timeout: float = 30.0) -> None:
    """Retry ``SELECT 1`` until the database answers or the timeout expires."""
    deadline = asyncio.get_running_loop().time() + timeout
    last: Exception | None = None
    while asyncio.get_running_loop().time() < deadline:
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return
        except Exception as exc:  # pragma: no cover - depends on environment
            last = exc
            await asyncio.sleep(1.0)
    raise RuntimeError(f"Database did not become available within {timeout}s: {last}")


__all__ = [
    "DatabaseInfo",
    "create_engine",
    "is_postgres",
    "is_sqlite",
    "normalize_url",
    "probe_database",
    "session_factory",
    "session_scope",
    "wait_for_database",
]