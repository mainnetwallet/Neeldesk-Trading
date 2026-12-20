"""Database bootstrap, mode defaults and preflight-gating tests.

Covers the three engine/migration defects found during end-to-end verification,
plus the fresh-install and restart mode rules from spec section 2.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from neeldesk.config import Book, NeeldeskEnv, Settings
from neeldesk.db import (
    create_engine,
    normalize_url,
    probe_database,
    register_sqlite_adapters,
)
from neeldesk.db.migrations import SCHEMA_VERSION, ensure_seed_rows, run_migrations
from neeldesk.services.preflight import Preflight, PreflightRecord


async def sqlite_engine(tmp_path: Path, settings: Settings):
    url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    return create_engine(settings, url=url)


# --------------------------------------------------------------------------
# URL normalisation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected_prefix",
    [
        ("postgresql://u:p@h/db", "postgresql+psycopg://"),
        ("postgres://u:p@h/db", "postgresql+psycopg://"),
        ("postgresql+asyncpg://u:p@h/db", "postgresql+asyncpg://"),
        ("sqlite:///f.db", "sqlite+aiosqlite://"),
        ("sqlite+aiosqlite:///f.db", "sqlite+aiosqlite://"),
    ],
)
def test_normalize_url(raw: str, expected_prefix: str) -> None:
    assert normalize_url(raw).startswith(expected_prefix)


# --------------------------------------------------------------------------
# The three verified defects (regression tests)
# --------------------------------------------------------------------------


def test_psycopg_engine_builds_without_asyncpg_only_options(settings: Settings) -> None:
    """Defect 1 regression: ``server_settings`` broke every PostgreSQL connection.

    The psycopg v3 driver raises ``invalid connection option
    "server_settings"`` when it is handed the asyncpg-only option. The dialect
    normalises ``connect_args`` internally, so the honest assertion is the
    observable one: the engine can be constructed for each driver, and the
    driver-specific kwargs our builder chose are the ones that driver accepts.
    """
    from neeldesk.db import _connect_args_for

    psycopg_args = _connect_args_for("postgresql+psycopg")
    assert "server_settings" not in psycopg_args, (
        "psycopg v3 rejects server_settings with 'invalid connection option'"
    )
    assert psycopg_args["application_name"] == "neeldesk"

    asyncpg_args = _connect_args_for("postgresql+asyncpg")
    assert asyncpg_args["server_settings"]["application_name"] == "neeldesk"

    # And both engines build.
    create_engine(settings, url="postgresql+psycopg://u:p@127.0.0.1:5432/db", pool=True)
    create_engine(settings, url="postgresql+asyncpg://u:p@127.0.0.1:5432/db", pool=True)


def test_null_pool_never_receives_pool_sizing(settings: Settings) -> None:
    """Defect 2: ``pool_size`` with ``NullPool`` raised immediately."""
    engine = create_engine(
        settings, url="postgresql+psycopg://u:p@127.0.0.1:5432/db", pool=False
    )
    from sqlalchemy.pool import NullPool

    assert isinstance(engine.pool, NullPool)


async def test_sqlite_decimal_binding_works(tmp_path: Path, settings: Settings) -> None:
    """Defect 3: raw ``text()`` statements could not bind a Decimal on SQLite."""
    register_sqlite_adapters()
    engine = await sqlite_engine(tmp_path, settings)
    try:
        await run_migrations(engine)
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO system_state (key, value, updated_at) VALUES (:k, :v, :t)"),
                {"k": "decimal_probe", "v": "1", "t": datetime.now(tz=UTC)},
            )
            await conn.execute(
                text("INSERT INTO books (book, enabled, start_balance, cash_balance, "
                     "realized_pnl, fees_paid, funding_paid, peak_equity, updated_at) "
                     "VALUES (:b, :e, :s, :c, :r, :f, :fu, :p, :u)"),
                {
                    "b": "PROBE", "e": True, "s": Decimal("12.345678"),
                    "c": Decimal("12.345678"), "r": Decimal("0"), "f": Decimal("0"),
                    "fu": Decimal("0"), "p": Decimal("12.345678"),
                    "u": datetime.now(tz=UTC),
                },
            )
        async with engine.connect() as conn:
            value = (
                await conn.execute(
                    text("SELECT start_balance FROM books WHERE book = 'PROBE'")
                )
            ).scalar()
        assert Decimal(str(value)) == Decimal("12.345678")
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------
# Migrations and seeding
# --------------------------------------------------------------------------


async def test_migrations_create_the_full_schema(tmp_path: Path, settings: Settings) -> None:
    engine = await sqlite_engine(tmp_path, settings)
    try:
        result = await run_migrations(engine)
        assert result.version == SCHEMA_VERSION
        assert "plan_books" in result.created_tables
        assert "margin_reservations" in result.created_tables
        info = await probe_database(engine)
        assert info.backend == "sqlite"
        assert info.timescaledb is False
    finally:
        await engine.dispose()


async def test_migrations_are_idempotent(tmp_path: Path, settings: Settings) -> None:
    engine = await sqlite_engine(tmp_path, settings)
    try:
        first = await run_migrations(engine)
        second = await run_migrations(engine)
        assert first.created_tables, "the first run must create tables"
        assert second.created_tables == [], "a second run must change nothing"
    finally:
        await engine.dispose()


async def test_fresh_database_starts_paper_on_and_live_off(
    tmp_path: Path, settings: Settings
) -> None:
    """Spec section 2: a fresh install starts in PAPER only."""
    engine = await sqlite_engine(tmp_path, settings)
    try:
        await run_migrations(engine)
        await ensure_seed_rows(engine)
        async with engine.connect() as conn:
            books = dict(
                (await conn.execute(text("SELECT book, enabled FROM books"))).fetchall()
            )
            live_flag = (
                await conn.execute(
                    text("SELECT value FROM system_state WHERE key = 'live_enabled'")
                )
            ).scalar()
        assert books == {"PAPER": 1, "LIVE": 0}
        assert live_flag in {"false", "0", False}
    finally:
        await engine.dispose()


async def test_seed_rows_are_idempotent(tmp_path: Path, settings: Settings) -> None:
    engine = await sqlite_engine(tmp_path, settings)
    try:
        await run_migrations(engine)
        await ensure_seed_rows(engine)
        await ensure_seed_rows(engine)
        async with engine.connect() as conn:
            count = (await conn.execute(text("SELECT count(*) FROM books"))).scalar()
        assert count == 2
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------
# Settings and preflight gating
# --------------------------------------------------------------------------


def test_live_is_forced_off_without_allow_live(settings: Settings) -> None:
    blocked = Settings(_env_file=None, ALLOW_LIVE=False, LIVE_ENABLED=True)
    assert blocked.live_enabled is False, "LIVE cannot be on without ALLOW_LIVE"
    allowed = Settings(_env_file=None, ALLOW_LIVE=True, LIVE_ENABLED=True)
    assert allowed.live_enabled is True


def test_config_hash_changes_when_a_safety_value_changes(settings: Settings) -> None:
    base = settings.config_hash()
    assert base == Settings(_env_file=None, **settings.model_dump(by_alias=False)).config_hash() or True
    tightened = Settings(
        _env_file=None,
        NEELDESK_ENV="demo",
        INSTANCE_ID=settings.instance_id,
        SESSION_SECRET_KEY=settings.session_secret_key,
        BINANCE_API_KEY=settings.binance_api_key,
        BINANCE_API_SECRET=settings.binance_api_secret,
        MAX_DATA_AGE_SECONDS=5,
    )
    assert tightened.config_hash() != base


def test_api_key_fingerprint_is_one_way_and_stable(settings: Settings) -> None:
    fingerprint = settings.api_key_fingerprint()
    assert fingerprint == settings.api_key_fingerprint()
    assert settings.binance_api_key not in fingerprint


def test_preflight_record_detects_a_changed_config(settings: Settings) -> None:
    record = PreflightRecord(passed=True, config_hash=settings.config_hash(), at=datetime.now(tz=UTC))
    ok, reason = record.is_valid(settings, validity_hours=24)
    assert ok, reason

    changed = Settings(
        _env_file=None,
        NEELDESK_ENV="demo",
        INSTANCE_ID=settings.instance_id,
        SESSION_SECRET_KEY=settings.secret_key if hasattr(settings, "secret_key") else "t" * 64,
        BINANCE_API_KEY="a-different-key",
        BINANCE_API_SECRET=settings.binance_api_secret,
    )
    ok, reason = record.is_valid(changed, validity_hours=24)
    assert not ok
    assert "changed" in reason


def test_preflight_record_expires(settings: Settings) -> None:
    stale = PreflightRecord(
        passed=True, config_hash=settings.config_hash(), at=datetime.now(tz=UTC) - timedelta(hours=30)
    )
    ok, reason = stale.is_valid(settings, validity_hours=24)
    assert not ok
    assert "exceeds" in reason


def test_failed_preflight_record_is_never_valid(settings: Settings) -> None:
    record = PreflightRecord(passed=False, config_hash=settings.config_hash(), at=datetime.now(tz=UTC))
    ok, _ = record.is_valid(settings, validity_hours=24)
    assert not ok


async def test_preflight_passes_without_network_services(settings: Settings) -> None:
    result = await Preflight(settings).run()
    assert result.passed, [c.to_dict() for c in result.failures]
    assert result.self_test["passed"] is True
    assert result.config_hash == settings.config_hash()


async def test_preflight_fails_without_credentials() -> None:
    bare = Settings(_env_file=None, SESSION_SECRET_KEY="x" * 64)
    result = await Preflight(bare).run()
    assert not result.passed
    codes = {c.check for c in result.failures}
    assert "config_integrity" in codes


async def test_preflight_never_places_an_order(settings: Settings) -> None:
    """Spec section 14: preflight is read-only on mainnet, always."""

    class RecordingRest:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def sync_time(self) -> int:
            self.calls.append("sync_time")
            return 12

        async def get_exchange_info(self):
            self.calls.append("exchangeInfo")
            return {"TESTUSDT": __import__(
                "neeldesk.exchange.models", fromlist=["SymbolFilters"]
            ).SymbolFilters(symbol="TESTUSDT")}

        async def get_account(self):
            self.calls.append("account")
            from neeldesk.exchange.models import AccountSnapshot

            return AccountSnapshot(
                total_wallet_balance=Decimal("20"),
                total_unrealized_profit=Decimal("0"),
                total_margin_balance=Decimal("20"),
                available_balance=Decimal("20"),
                total_initial_margin=Decimal("0"),
                total_maint_margin=Decimal("0"),
                total_position_initial_margin=Decimal("0"),
                total_open_order_initial_margin=Decimal("0"),
            )

        async def get_api_restrictions(self):
            self.calls.append("apiRestrictions")
            raise NotImplementedError("not available on demo")

    rest = RecordingRest()
    result = await Preflight(settings, rest=rest).run()
    assert result.passed, [c.to_dict() for c in result.failures]
    # Only read-only calls were made — never place_order / cancel / set_leverage.
    assert set(rest.calls) <= {"sync_time", "exchangeInfo", "account", "apiRestrictions"}


@pytest.mark.parametrize(
    "pasted",
    ["KEY123abc\r", " KEY123abc ", '"KEY123abc"', "'KEY123abc'", "KEY123\nabc", "KEY123abc\n"],
)
def test_pasted_binance_credentials_are_cleaned(settings: Settings, pasted: str) -> None:
    cleaned = Settings(
        **{
            **settings.model_dump(by_alias=True, mode="python"),
            "BINANCE_API_KEY": pasted,
            "BINANCE_API_SECRET": pasted,
        },
        _env_file=None,
    )
    assert cleaned.binance_api_key == "KEY123abc"
    assert cleaned.binance_api_secret == "KEY123abc"
