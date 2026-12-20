"""End-to-end runtime integration.

Boots the real :class:`EngineRuntime` against SQLite, wires it into the real
FastAPI app, and drives the whole stack through the HTTP contract.  This is the
test that would have caught the ``book_snapshots`` bug, where every book reported
``equity=0`` while the PAPER book was funded and running.

Nothing here touches the network: no exchange client is reachable, so the runtime
takes its documented offline path.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from neeldesk.api.app import create_app
from neeldesk.api.auth import AuthManager, hash_password
from neeldesk.config import Book, Settings
from neeldesk.db import create_engine
from neeldesk.db.migrations import ensure_seed_rows, run_migrations
from neeldesk.engine.app import EngineRuntime, get_active_runtime, set_active_runtime

# Test-only fixture credential. It authenticates nothing outside this process.
PASSWORD = "test-only-password-not-a-real-secret"


@pytest.fixture()
def runtime_settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        NEELDESK_ENV="demo",
        INSTANCE_ID="nd-runtime-test",
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}",
        SESSION_SECRET_KEY="r" * 64,
        DASHBOARD_ADMIN_USER="admin",
        PAPER_START_BALANCE="20",
        BINANCE_API_KEY="",  # offline: no exchange client is constructed
        BINANCE_API_SECRET="",
        OPENAI_API_KEY="",  # no AI layer; meetings cannot run
        LOG_DIR=tmp_path / "logs",
        BACKUP_DIR=tmp_path / "backups",
    )


async def build_runtime(settings: Settings) -> EngineRuntime:
    engine = create_engine(settings)
    await run_migrations(engine)
    await ensure_seed_rows(engine)
    runtime = EngineRuntime(settings, engine)
    # Assemble without entering the blocking run() loop.
    runtime._build_executors()
    await runtime._load_symbol_filters()
    runtime._build_loop()
    await runtime._reconcile_first()
    return runtime


async def test_runtime_boots_paper_on_and_live_off(runtime_settings: Settings) -> None:
    runtime = await build_runtime(runtime_settings)
    try:
        assert Book.PAPER in runtime.executors
        paper = runtime.executors[Book.PAPER]
        assert paper.enabled is True, "a fresh install starts with PAPER on"

        snapshot = await paper.snapshot()
        assert snapshot.equity == Decimal("20"), "the PAPER book is funded"
        assert snapshot.enabled is True

        # No API key was configured, so there is no LIVE executor at all.
        assert Book.LIVE not in runtime.executors
        assert runtime.kill_switch.state.value == "IDLE"
        assert runtime.health.reconciled is True
    finally:
        await runtime.stop()


async def test_runtime_is_offline_safe(runtime_settings: Settings) -> None:
    """Without an exchange connection the runtime still boots for PAPER use."""
    runtime = await build_runtime(runtime_settings)
    try:
        assert runtime.rest is None
        assert runtime.filters, "reference filters must be loaded for offline PAPER"
        assert runtime.health.symbols_loaded > 0
    finally:
        await runtime.stop()


async def test_reconciliation_runs_before_the_loop(runtime_settings: Settings) -> None:
    """Spec section 2: no new entry until reconciliation has finished."""
    runtime = await build_runtime(runtime_settings)
    try:
        assert runtime.health.reconciled is True
        assert runtime.loop is not None
        # The loop is built but not yet started at this point in the assembly.
        assert runtime.loop.running is False
    finally:
        await runtime.stop()


async def test_status_endpoint_reports_real_paper_equity(runtime_settings: Settings) -> None:
    """Regression: every book reported ``enabled=false, equity=0``.

    The status route read a ``book_snapshots`` cache that nothing populated, so
    the dashboard looked dead while the PAPER book was funded and trading.
    """
    runtime = await build_runtime(runtime_settings)
    set_active_runtime(runtime)
    try:
        auth = AuthManager(
            username="admin",
            password_hash=hash_password(PASSWORD, iterations=10_000),
            secret="r" * 64,
        )
        app = create_app(runtime_settings, services={}, auth=auth, control_token="tok")
        client = TestClient(app)
        assert client.post(
            "/api/auth/login", json={"username": "admin", "password": PASSWORD}
        ).status_code == 200

        body = client.get("/api/status").json()
        books = {b["book"]: b for b in body["books"]}
        assert books["PAPER"]["enabled"] is True
        assert Decimal(books["PAPER"]["equity"]) == Decimal("20")
        assert Decimal(books["PAPER"]["cash"]) == Decimal("20")
        assert body["kill_switch"]["state"] == "IDLE"
        assert body["env"] == "demo"
    finally:
        set_active_runtime(None)
        await runtime.stop()


async def test_runtime_services_cover_the_contract(runtime_settings: Settings) -> None:
    """Every provider the API resolves must exist on the runtime."""
    runtime = await build_runtime(runtime_settings)
    try:
        services = runtime.services()
        for name in (
            "executors",
            "kill_switch",
            "market_strip",
            "chart_provider",
            "depth_provider",
            "tape_provider",
            "positions_provider",
            "plans_provider",
            "orders_provider",
            "algo_orders_provider",
            "fills_provider",
            "execution_feed",
            "performance_provider",
        ):
            assert name in services, f"the runtime must provide {name!r}"
    finally:
        await runtime.stop()


async def test_positions_and_plans_start_empty(runtime_settings: Settings) -> None:
    runtime = await build_runtime(runtime_settings)
    try:
        positions = await runtime.positions_payload("ALL", True)
        assert positions["positions"] == []
        assert Decimal(positions["totals"]["unrealized"]) == 0

        plans = await runtime.plans_payload("active", None)
        assert plans["plans"] == []
    finally:
        await runtime.stop()


async def test_kill_switch_flattens_through_the_runtime(runtime_settings: Settings) -> None:
    runtime = await build_runtime(runtime_settings)
    try:
        result = await runtime.kill_switch.trigger()
        assert result.state.value == "FLAT_VERIFIED"
        assert runtime.executors[Book.PAPER].enabled is False
    finally:
        await runtime.stop()


async def test_paper_book_can_trade_end_to_end(runtime_settings: Settings) -> None:
    """Drive a plan from arming to a protected position entirely in-process."""
    from datetime import UTC, datetime, timedelta

    from neeldesk.events import Event, EventKind

    runtime = await build_runtime(runtime_settings)
    try:
        loop = runtime.loop
        assert loop is not None
        symbol = next(iter(runtime.filters))
        filters = runtime.filters[symbol]

        # Give the PAPER book a book and a price so it can fill.
        from neeldesk.execution.fills import BookLevel, OrderBookSnapshot

        price = Decimal("100").quantize(filters.tick_size)
        paper = runtime.executors[Book.PAPER]
        paper.update_book(
            OrderBookSnapshot(
                symbol=symbol,
                bids=[BookLevel(price=price - filters.tick_size, qty=Decimal("1000"))],
                asks=[BookLevel(price=price + filters.tick_size, qty=Decimal("1000"))],
            )
        )
        await loop.handle(
            Event(
                kind=EventKind.BOOK_TICKER,
                symbol=symbol,
                payload={
                    "bid": str(price - filters.tick_size),
                    "ask": str(price + filters.tick_size),
                    "price": str(price),
                },
                source="public",
            )
        )

        stop = (price * Decimal("0.97")).quantize(filters.tick_size)
        plan = loop.arm_plan(
            {
                "plan_id": "plan_rt1",
                "decision_id": "dec_rt1",
                "symbol": symbol,
                "direction": "LONG",
                "setup": "AGENT",
                "trigger": {"type": "MARKET", "timeframe": "15m", "price": str(price)},
                "entry_zone": [str(price - filters.tick_size), str(price + filters.tick_size)],
                "stop_loss": str(stop),
                "take_profits": [{"r": 1, "price": None, "close_pct": 100}],
                "trail": {"mode": "NONE"},
                "margin_pct": "50",
                "leverage": 5,
                "valid_until": (datetime.now(tz=UTC) + timedelta(minutes=10)).isoformat(),
                "time_stop_bars": 0,
            },
            {"meeting_id": "mtg_rt1"},
        )
        assert plan is not None
        await loop.handle(
            Event(
                kind=EventKind.BOOK_TICKER,
                symbol=symbol,
                payload={
                    "bid": str(price - filters.tick_size),
                    "ask": str(price + filters.tick_size),
                    "price": str(price),
                },
                source="public",
            )
        )

        # Either the trade was taken and protected, or it was rejected with a
        # recorded reason.  What must never happen is a silent no-op.
        if loop.stats.entries_placed:
            assert runtime.protection.allows_new_entry(Book.PAPER) is True
            position = await paper.position_for(symbol)
            assert position is not None and not position.is_flat
            algos = await paper.open_algo_orders()
            assert any(a.order_type == "STOP_MARKET" for a in algos), (
                "a stop must be live on the exchange immediately after the fill"
            )
        else:
            assert loop.stats.entries_rejected >= 1, "a rejection must be counted and explained"
    finally:
        await runtime.stop()
