"""Shared pytest fixtures and helpers for the NEELDESK test-suite.

Design goals:

* **Unit tests need no database and no network.**  Everything is driven by
  fixtures and stub transports, so the suite runs identically on Windows and
  Linux (spec section 3.1).
* Tests that genuinely need PostgreSQL read ``TEST_DATABASE_URL``; when it points
  at SQLite (the default) the same schema and migrations run against SQLite.
* No test ever contacts a real exchange, and no test can place a real order: the
  host guard is exercised *as the subject under test*, never bypassed.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

from neeldesk.config import Book, Direction, ExecutionMode, NeeldeskEnv, Regime, Settings, SetupId
from neeldesk.exchange.models import SymbolFilters
from neeldesk.execution.fills import BookLevel, OrderBookSnapshot, TradePrint
from neeldesk.execution.paper import PaperExecutor
from neeldesk.execution.validator import OrderValidator

REPO_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    """A fully-specified Settings object with no dependence on the environment."""
    return Settings(
        _env_file=None,
        NEELDESK_ENV="demo",
        INSTANCE_ID="nd-test-0001",
        DASHBOARD_ADMIN_USER="admin",
        DASHBOARD_ADMIN_PASSWORD="test-password-123",
        SESSION_SECRET_KEY="t" * 64,
        BINANCE_API_KEY="test-api-key",
        BINANCE_API_SECRET="test-api-secret",
        OPENAI_API_KEY="sk-test-" + "x" * 20,
        PAPER_START_BALANCE="100",
        BENCHMARK_BALANCE="10000",
        LOG_DIR=tmp_path / "logs",
        BACKUP_DIR=tmp_path / "backups",
    )


@pytest.fixture()
def prod_settings(settings: Settings) -> Settings:
    return Settings(
        _env_file=None,
        NEELDESK_ENV="prod",
        INSTANCE_ID=settings.instance_id,
        SESSION_SECRET_KEY=settings.session_secret_key,
        BINANCE_API_KEY=settings.binance_api_key,
        BINANCE_API_SECRET=settings.binance_api_secret,
        BINANCE_REST_URL="https://fapi.binance.com",
        BINANCE_WS_URL="wss://fstream.binance.com",
        ALLOW_LIVE=True,
    )


# --------------------------------------------------------------------------
# Exchange fixtures
# --------------------------------------------------------------------------


@pytest.fixture()
def btc_filters() -> SymbolFilters:
    """BTCUSDT filters matching the spec's reference snapshot."""
    return SymbolFilters.from_exchange_info(
        {
            "symbol": "BTCUSDT",
            "status": "TRADING",
            "baseAsset": "BTC",
            "quoteAsset": "USDT",
            "contractType": "PERPETUAL",
            "pricePrecision": 2,
            "quantityPrecision": 3,
            "onboardDate": 1569398400000,
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "1000"},
                {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                {"filterType": "MIN_NOTIONAL", "notional": "50"},
            ],
        }
    )


@pytest.fixture()
def test_filters() -> SymbolFilters:
    """A symbol whose minimums are reachable on a small book."""
    return SymbolFilters.from_exchange_info(
        {
            "symbol": "TESTUSDT",
            "status": "TRADING",
            "baseAsset": "TEST",
            "quoteAsset": "USDT",
            "contractType": "PERPETUAL",
            "onboardDate": 1600000000000,
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "100000"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        }
    )


@pytest.fixture()
def order_book() -> OrderBookSnapshot:
    return OrderBookSnapshot(
        symbol="TESTUSDT",
        bids=[
            BookLevel(price=Decimal("99.99"), qty=Decimal("50")),
            BookLevel(price=Decimal("99.98"), qty=Decimal("200")),
        ],
        asks=[
            BookLevel(price=Decimal("100.01"), qty=Decimal("50")),
            BookLevel(price=Decimal("100.02"), qty=Decimal("200")),
        ],
    )


@pytest.fixture()
def validator() -> OrderValidator:
    return OrderValidator(
        max_data_age_seconds=15, max_spread_bps=Decimal("25"), margin_buffer_pct=Decimal("0.5")
    )


@pytest.fixture()
def paper_executor(test_filters: SymbolFilters) -> PaperExecutor:
    executor = PaperExecutor(
        start_balance=Decimal("100"),
        filters={test_filters.symbol: test_filters},
        latency_ms=150,
    )
    executor.update_book(
        OrderBookSnapshot(
            symbol="TESTUSDT",
            bids=[BookLevel(price=Decimal("99.99"), qty=Decimal("1000"))],
            asks=[BookLevel(price=Decimal("100.01"), qty=Decimal("1000"))],
        )
    )
    return executor


# --------------------------------------------------------------------------
# Model stubs
# --------------------------------------------------------------------------


def json_response(payload: dict[str, Any], status: int = 200) -> httpx.Response:
    """An OpenAI Responses-API-shaped response carrying ``payload`` as JSON text."""
    return httpx.Response(
        status_code=status,
        json={
            "output": [{"content": [{"type": "output_text", "text": json.dumps(payload)}]}],
            "usage": {"input_tokens": 100, "output_tokens": 50},
        },
    )


class ScriptedModel:
    """A deterministic stand-in for the OpenAI client.

    ``payloads`` maps a schema name (``technical``, ``critic``, ...) to either a
    payload dict or a callable taking the user prompt.  A missing name raises, so
    an unexpected call is a test failure rather than a silent pass.
    """

    def __init__(
        self,
        payloads: dict[str, Any],
        *,
        probe_payload: dict[str, Any] | None = None,
        fail_on: set[str] | None = None,
    ) -> None:
        self.payloads = payloads
        self.probe_payload = probe_payload or {"ok": True}
        self.fail_on = fail_on or set()
        self.calls: list[tuple[str, str]] = []
        self.histories: list[tuple[str, list[Any]]] = []
        self.cost_total = Decimal("0")

        class _Capabilities:
            model = "gpt-6.3-astra"
            reasoning_effort = "high"
            max_output_tokens = 64000
            surface = type("S", (), {"value": "responses"})()
            supports_strict_schema = True
            notes: list[str] = []

            def to_dict(self) -> dict[str, Any]:
                return {
                    "model": self.model,
                    "reasoning_effort": self.reasoning_effort,
                    "max_output_tokens": self.max_output_tokens,
                    "surface": self.surface.value,
                    "supports_strict_schema": True,
                    "notes": [],
                }

        self.capabilities = _Capabilities()

    async def probe(self) -> Any:
        return self.capabilities

    async def call(
        self,
        *,
        role: str,
        meeting_id: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        schema_name: str,
        priority: float = 0.0,
        images: list[str] | None = None,
        dedupe_key: str | None = None,
        timeout_seconds: float | None = None,
        history: Any = None,
    ) -> Any:
        from neeldesk.agents.llm import ApiSurface, LLMResult

        key = schema_name.replace("_", ":", 1) if ":" in schema_name else schema_name
        lookup = schema_name if schema_name in self.payloads else key
        self.calls.append((lookup, user))
        #: The conversation each call was given (the agent's earlier turns).
        self.histories.append((role, list(history or [])))
        if lookup in self.fail_on:
            raise RuntimeError(f"scripted failure for {lookup}")
        if lookup not in self.payloads:
            raise AssertionError(
                f"ScriptedModel has no payload for {lookup!r}. "
                f"Known: {sorted(self.payloads)}"
            )
        value = self.payloads[lookup]
        payload = value(user) if callable(value) else value
        return LLMResult(
            text=json.dumps(payload),
            parsed=payload,
            surface=ApiSurface.RESPONSES,
            model="gpt-6.3-astra",
            tokens_in=100,
            tokens_out=50,
            cost_usd=Decimal("0.001"),
        )

    def stats(self) -> dict[str, Any]:
        return {"model": "gpt-6.3-astra", "calls": len(self.calls)}


# --------------------------------------------------------------------------
# Event loop helpers
# --------------------------------------------------------------------------


def run(coro: Any) -> Any:
    """Run a coroutine to completion in a fresh loop (helper for scripts)."""
    return asyncio.run(coro)


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


__all__ = [
    "json_response",
    "REPO_ROOT",
    "run",
    "ScriptedModel",
]
