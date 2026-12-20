"""Idempotent schema migrations for NEELDESK.

There is no Alembic dependency: the schema is created from the ORM metadata and
then brought forward by a small, ordered, idempotent migration list.  This keeps
``neeldesk setup``, ``neeldesk migrate`` and test bootstrap on exactly the same
code path on Windows and Linux, with or without TimescaleDB.

Rules
-----
* Every migration must be safe to run twice.
* Migrations are recorded in ``system_state`` under ``schema_version``.
* TimescaleDB conversion is *optional*: when the extension is installed the
  time-series tables become hypertables; otherwise the identical plain tables
  remain (no feature depends on TimescaleDB — spec section 3.1).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from neeldesk.db.models import Base

logger = logging.getLogger("neeldesk.db.migrations")

SCHEMA_VERSION = 1

#: Tables that become hypertables when TimescaleDB is available.
TIMESERIES_TABLES: tuple[tuple[str, str], ...] = (
    ("candles", "open_time"),
    ("equity_snapshots", "ts"),
    ("funding_rates", "funding_time"),
)


@dataclass(slots=True)
class MigrationResult:
    version: int
    created_tables: list[str]
    applied: list[str]
    timescaledb: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "created_tables": self.created_tables,
            "applied": self.applied,
            "timescaledb": self.timescaledb,
        }


async def _table_names(conn: AsyncConnection) -> set[str]:
    def _sync(sync_conn):  # pragma: no cover - driver shim
        return set(inspect(sync_conn).get_table_names())

    return await conn.run_sync(_sync)


async def timescaledb_available(conn: AsyncConnection) -> bool:
    """True when the TimescaleDB extension is both available and installed."""
    if conn.engine.url.get_backend_name().startswith("sqlite"):
        return False
    try:
        result = await conn.execute(
            text("SELECT count(*) FROM pg_extension WHERE extname = 'timescaledb'")
        )
        return int(result.scalar() or 0) > 0
    except Exception:  # pragma: no cover - permissions
        return False


async def _ensure_timescaledb(conn: AsyncConnection) -> bool:
    """Try to enable TimescaleDB; never fatal when it is unavailable."""
    if conn.engine.url.get_backend_name().startswith("sqlite"):
        return False
    try:
        result = await conn.execute(
            text("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'")
        )
        if int(result.scalar() or 0) == 0:
            return False
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
        return await timescaledb_available(conn)
    except Exception as exc:  # pragma: no cover - depends on server
        logger.info("TimescaleDB not enabled (%s); using plain tables", exc)
        return False


async def _make_hypertables(conn: AsyncConnection) -> list[str]:
    """Convert time-series tables to hypertables when TimescaleDB is present."""
    converted: list[str] = []
    for table, column in TIMESERIES_TABLES:
        try:
            await conn.execute(
                text(
                    "SELECT create_hypertable(:table, :column, "
                    "if_not_exists => TRUE, migrate_data => TRUE)"
                ),
                {"table": table, "column": column},
            )
            converted.append(table)
        except Exception as exc:  # pragma: no cover - depends on server
            logger.debug("hypertable conversion skipped for %s: %s", table, exc)
    return converted


# --------------------------------------------------------------------------
# Ordered, idempotent migrations
# --------------------------------------------------------------------------

Migration = Callable[[AsyncConnection], Awaitable[None]]
_MIGRATIONS: list[tuple[int, str, Migration]] = []


def migration(version: int, name: str) -> Callable[[Migration], Migration]:
    def decorator(func: Migration) -> Migration:
        _MIGRATIONS.append((version, name, func))
        return func

    return decorator


@migration(1, "baseline_schema")
async def _migrate_baseline(conn: AsyncConnection) -> None:
    """Create the baseline schema from ORM metadata (no-op when present)."""
    await conn.run_sync(Base.metadata.create_all)


async def _get_schema_version(conn: AsyncConnection) -> int:
    try:
        result = await conn.execute(
            text("SELECT value FROM system_state WHERE key = 'schema_version'")
        )
        raw = result.scalar()
    except Exception:
        return 0
    if raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


async def _set_schema_version(conn: AsyncConnection, version: int) -> None:
    """Upsert ``schema_version`` in a dialect-agnostic way."""
    dialect = conn.engine.url.get_backend_name()
    if dialect.startswith("postgresql"):
        await conn.execute(
            text(
                "INSERT INTO system_state (key, value, updated_at) "
                "VALUES ('schema_version', :v, now()) "
                "ON CONFLICT (key) DO UPDATE SET value = :v, updated_at = now()"
            ),
            {"v": str(version)},
        )
    else:
        await conn.execute(
            text(
                "INSERT INTO system_state (key, value, updated_at) "
                "VALUES ('schema_version', :v, CURRENT_TIMESTAMP) "
                "ON CONFLICT(key) DO UPDATE SET value = :v, updated_at = CURRENT_TIMESTAMP"
            ),
            {"v": str(version)},
        )


async def run_migrations(engine: AsyncEngine, *, use_timescale: bool = True) -> MigrationResult:
    """Create/refresh the schema and record the resulting version."""
    async with engine.begin() as conn:
        before = await _table_names(conn)
        ts_enabled = False
        if use_timescale:
            ts_enabled = await _ensure_timescaledb(conn)

        applied: list[str] = []
        for version, name, func in sorted(_MIGRATIONS, key=lambda m: m[0]):
            await func(conn)
            applied.append(f"{version}:{name}")

        after = await _table_names(conn)
        created = sorted(after - before)

        if ts_enabled:
            await _make_hypertables(conn)

        await _set_schema_version(conn, SCHEMA_VERSION)

    return MigrationResult(
        version=SCHEMA_VERSION,
        created_tables=created,
        applied=applied,
        timescaledb=ts_enabled,
    )


async def ensure_seed_rows(engine: AsyncEngine, *, paper_balance: str = "20.00") -> None:
    """Insert the default book rows and initial system state.

    A fresh database (or a reset) always starts PAPER on and LIVE off
    (spec section 2).  ``ensure_seed_rows`` is idempotent.
    """
    from decimal import Decimal

    async with engine.begin() as conn:
        for book, enabled in (("PAPER", True), ("LIVE", False)):
            balance = Decimal(paper_balance) if book == "PAPER" else Decimal("0")
            dialect = conn.engine.url.get_backend_name()
            if dialect.startswith("postgresql"):
                await conn.execute(
                    text(
                        "INSERT INTO books (book, enabled, start_balance, cash_balance, "
                        "realized_pnl, fees_paid, funding_paid, peak_equity, updated_at) "
                        "VALUES (:b, :e, :s, :c, 0, 0, 0, :c, now()) "
                        "ON CONFLICT (book) DO NOTHING"
                    ),
                    {"b": book, "e": enabled, "s": balance, "c": balance},
                )
            else:
                await conn.execute(
                    text(
                        "INSERT INTO books (book, enabled, start_balance, cash_balance, "
                        "realized_pnl, fees_paid, funding_paid, peak_equity, updated_at) "
                        "VALUES (:b, :e, :s, :c, 0, 0, 0, :c, CURRENT_TIMESTAMP) "
                        "ON CONFLICT(book) DO NOTHING"
                    ),
                    {"b": book, "e": enabled, "s": balance, "c": balance},
                )
        defaults = {
            "live_enabled": "false",
            "live_confirmed_at": "",
            "kill_switch_state": "IDLE",
            "preflight_config_hash": "",
            "preflight_passed_at": "",
            "schema_version": str(SCHEMA_VERSION),
        }
        for key, value in defaults.items():
            dialect = conn.engine.url.get_backend_name()
            if dialect.startswith("postgresql"):
                await conn.execute(
                    text(
                        "INSERT INTO system_state (key, value, updated_at) "
                        "VALUES (:k, :v, now()) ON CONFLICT (key) DO NOTHING"
                    ),
                    {"k": key, "v": value},
                )
            else:
                await conn.execute(
                    text(
                        "INSERT INTO system_state (key, value, updated_at) "
                        "VALUES (:k, :v, CURRENT_TIMESTAMP) ON CONFLICT(key) DO NOTHING"
                    ),
                    {"k": key, "v": value},
                )


__all__ = [
    "MigrationResult",
    "SCHEMA_VERSION",
    "TIMESERIES_TABLES",
    "ensure_seed_rows",
    "run_migrations",
    "timescaledb_available",
]
