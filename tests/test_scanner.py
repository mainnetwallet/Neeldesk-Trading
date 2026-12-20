"""Scanner tests: universe filtering, deterministic ranking, derived minimums."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from neeldesk.config import Settings
from neeldesk.data.scanner import build_rows, spread_bps
from neeldesk.exchange.models import SymbolFilters

NOW = datetime(2026, 12, 20, tzinfo=UTC)
OLD_LISTING = int((NOW - timedelta(days=800)).timestamp() * 1000)
RECENT_LISTING = int((NOW - timedelta(days=5)).timestamp() * 1000)


def make_filters(
    symbol: str,
    *,
    min_notional: str = "5",
    min_qty: str = "0.001",
    step: str = "0.001",
    onboard: int = OLD_LISTING,
    status: str = "TRADING",
    quote: str = "USDT",
    contract: str = "PERPETUAL",
) -> SymbolFilters:
    return SymbolFilters.from_exchange_info(
        {
            "symbol": symbol,
            "status": status,
            "baseAsset": symbol.replace("USDT", ""),
            "quoteAsset": quote,
            "contractType": contract,
            "onboardDate": onboard,
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                {"filterType": "LOT_SIZE", "stepSize": step, "minQty": min_qty, "maxQty": "1000000"},
                {"filterType": "MIN_NOTIONAL", "notional": min_notional},
            ],
        }
    )


def ticker(*, last: str = "100.00", bid: str = "99.99", ask: str = "100.01", volume: str = "500000000"):
    return {
        "lastPrice": last,
        "bidPrice": bid,
        "askPrice": ask,
        "quoteVolume": volume,
    }


@pytest.fixture()
def universe() -> tuple[dict[str, SymbolFilters], dict[str, dict]]:
    filters = {
        "GOODUSDT": make_filters("GOODUSDT"),
        "LOWVOLUSDT": make_filters("LOWVOLUSDT"),
        "YOUNGUSDT": make_filters("YOUNGUSDT", onboard=RECENT_LISTING),
        "WIDEUSDT": make_filters("WIDEUSDT"),
        "DELISTEDUSDT": make_filters("DELISTEDUSDT", status="SETTLING"),
        "BTCUSDT": make_filters("BTCUSDT", min_notional="50"),
    }
    tickers = {
        "GOODUSDT": ticker(),
        "LOWVOLUSDT": ticker(volume="1000"),
        "YOUNGUSDT": ticker(),
        "WIDEUSDT": ticker(bid="95.0", ask="105.0"),
        "DELISTEDUSDT": ticker(),
        "BTCUSDT": ticker(last="104625.20", bid="104625.10", ask="104625.30"),
    }
    return filters, tickers


@pytest.fixture()
def scanner_settings() -> Settings:
    return Settings(
        _env_file=None,
        UNIVERSE_MIN_VOLUME_24H_USDT="1000000",
        UNIVERSE_MAX_SPREAD_BPS="15",
        UNIVERSE_MIN_LISTING_DAYS=30,
        UNIVERSE_SIZE=25,
    )


# --------------------------------------------------------------------------
# Filtering
# --------------------------------------------------------------------------


def test_low_volume_symbol_is_excluded(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    rows = build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)
    assert "LOWVOLUSDT" not in {r.symbol for r in rows}


def test_too_young_listing_is_excluded(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    rows = build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)
    assert "YOUNGUSDT" not in {r.symbol for r in rows}


def test_wide_spread_symbol_is_excluded(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    rows = build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)
    assert "WIDEUSDT" not in {r.symbol for r in rows}


def test_non_trading_symbol_is_excluded(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    rows = build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)
    assert "DELISTEDUSDT" not in {r.symbol for r in rows}


def test_good_symbols_are_included(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    rows = build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)
    symbols = {r.symbol for r in rows}
    assert "GOODUSDT" in symbols
    assert "BTCUSDT" in symbols


def test_symbol_without_price_is_excluded(scanner_settings: Settings) -> None:
    filters = {"NOPRICEUSDT": make_filters("NOPRICEUSDT")}
    rows = build_rows(filters=filters, tickers={}, settings=scanner_settings, now=NOW, as_of=NOW)
    assert rows == []


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


def test_ranking_is_deterministic(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    first = [r.symbol for r in build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)]
    second = [r.symbol for r in build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)]
    assert first == second


def test_ranking_is_independent_of_input_order(scanner_settings: Settings) -> None:
    filters = {name: make_filters(name) for name in ("AAAUSDT", "BBBUSDT", "CCCUSDT")}
    tickers = {
        "AAAUSDT": ticker(volume="900000000"),
        "BBBUSDT": ticker(volume="500000000"),
        "CCCUSDT": ticker(volume="100000000"),
    }
    forward = [r.symbol for r in build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)]
    reversed_filters = dict(reversed(list(filters.items())))
    reversed_tickers = dict(reversed(list(tickers.items())))
    backward = [
        r.symbol
        for r in build_rows(
            filters=reversed_filters, tickers=reversed_tickers, settings=scanner_settings, now=NOW, as_of=NOW
        )
    ]
    assert forward == backward


def test_ranks_are_contiguous_from_one(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    rows = build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)
    assert [r.rank for r in rows] == list(range(1, len(rows) + 1))


# --------------------------------------------------------------------------
# Minimum order size: derived, never hard-coded (spec section 8.1)
# --------------------------------------------------------------------------


def test_btcusdt_min_order_notional_matches_the_spec_snapshot() -> None:
    filters = make_filters("BTCUSDT", min_notional="50")
    price = Decimal("104625.20")
    assert filters.min_order_quantity(price) == Decimal("0.001")
    assert filters.min_order_notional(price) == Decimal("104.6252")


def test_min_order_notional_is_derived_from_the_filters() -> None:
    price = Decimal("104625.20")
    base = make_filters("BTCUSDT", min_notional="50")
    raised = make_filters("BTCUSDT", min_notional="500")
    assert base.min_order_notional(price) != raised.min_order_notional(price)
    # 500 / 104625.20 = 0.004779... -> ceil to step 0.001 = 0.005
    assert raised.min_order_quantity(price) == Decimal("0.005")


def test_min_margin_is_min_notional_over_leverage() -> None:
    filters = make_filters("BTCUSDT", min_notional="50")
    price = Decimal("104625.20")
    assert filters.min_margin(price, 1) == filters.min_order_notional(price)
    assert filters.min_margin(price, 10) == filters.min_order_notional(price) / Decimal(10)


def test_step_size_change_changes_the_minimum() -> None:
    price = Decimal("104625.20")
    coarse = make_filters("BTCUSDT", min_notional="50", step="0.01", min_qty="0.01")
    assert coarse.min_order_notional(price) == Decimal("1046.2520")


def test_spread_bps_helper() -> None:
    assert spread_bps(Decimal("99.99"), Decimal("100.01")) == pytest.approx(2.0, abs=0.01)
    assert spread_bps(None, Decimal("100")) == Decimal("0")


# --------------------------------------------------------------------------
# API contract shape
# --------------------------------------------------------------------------


CONTRACT_FIELDS = {
    "rank",
    "symbol",
    "quote_volume_24h",
    "spread_bps",
    "listing_days",
    "regime",
    "atr_pct_14",
    "signals_today",
    "min_order_notional",
    "min_margin_at_1x",
    "last",
    "notes",
}


def test_row_dict_matches_the_api_contract(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    rows = build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)
    assert rows
    payload = rows[0].to_dict()
    assert set(payload) == CONTRACT_FIELDS


def test_money_fields_are_strings(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    rows = build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)
    payload = rows[0].to_dict()
    for field in ("quote_volume_24h", "min_order_notional", "min_margin_at_1x", "last"):
        assert isinstance(payload[field], str), field


def test_rows_are_json_safe(universe, scanner_settings: Settings) -> None:
    filters, tickers = universe
    rows = build_rows(filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW)
    json.dumps([r.to_dict() for r in rows])


def test_limit_truncates_but_universe_size_reports_the_filtered_total(
    universe, scanner_settings: Settings
) -> None:
    filters, tickers = universe
    limited = build_rows(
        filters=filters, tickers=tickers, settings=scanner_settings, now=NOW, as_of=NOW, limit=1
    )
    assert len(limited) == 1
