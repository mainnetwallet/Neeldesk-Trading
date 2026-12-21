"""Raw Binance WebSocket frames must reach the marks, PAPER book, tape and chart.

Regression: the WS manager publishes raw frames (``p``, ``b``/``a``, ``k``) but the
fast loop read ``price``/``bid``/``ask``/``close`` and nothing ever called
``update_book``, ``add_print`` or ``ingest_candle``, so the dashboard showed
"No candles", "No watched symbols configured" and empty depth/tape.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from neeldesk.config import Book
from neeldesk.events import Event, EventKind
from tests.test_runtime_integration import build_runtime, runtime_settings  # noqa: F401


def _event(kind: EventKind, symbol: str, payload: dict) -> Event:
    return Event(kind=kind, symbol=symbol, payload=payload, at=datetime.now(tz=UTC), key=f"{kind.value}-{id(payload)}")


@pytest.mark.asyncio
async def test_raw_ws_frames_populate_marks_book_tape_and_chart(runtime_settings):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    loop = runtime.loop
    symbol = next(iter(runtime.filters))
    now_ms = int(datetime.now(tz=UTC).timestamp() * 1000)

    await loop.handle(_event(EventKind.MARK_PRICE, symbol, {"e": "markPriceUpdate", "s": symbol, "p": "100.50"}))
    assert str(loop.marks[symbol]) == "100.50"

    await loop.handle(_event(EventKind.BOOK_TICKER, symbol, {"e": "bookTicker", "s": symbol, "b": "100.0", "B": "3", "a": "101.0", "A": "4"}))
    paper = runtime.executors[Book.PAPER]
    assert paper.books[symbol].best_bid == 100 and paper.books[symbol].best_ask == 101
    assert float(loop.spreads[symbol]) > 0
    depth = await runtime.depth_payload(symbol, 20)
    assert depth["bids"] and depth["asks"]

    await loop.handle(_event(EventKind.AGG_TRADE, symbol, {"e": "aggTrade", "s": symbol, "p": "100.4", "q": "0.5", "T": now_ms, "m": True}))
    tape = await runtime.tape_payload(symbol, 50)
    assert tape["prints"] and tape["prints"][-1]["side"] == "SELL"

    kline = {"t": now_ms - now_ms % 900000, "T": 0, "s": symbol, "i": "15m", "o": "100", "c": "101", "h": "102", "l": "99", "v": "10", "q": "1000", "n": 5, "x": False}
    await loop.handle(_event(EventKind.KLINE, symbol, {"e": "kline", "s": symbol, "k": kline}))
    chart = await runtime.chart_payload(symbol, "15m", 300)
    assert chart is not None and len(chart["candles"]) == 1

    strip = await runtime.market_strip()
    assert any(item["symbol"] == symbol for item in strip["items"])


@pytest.mark.asyncio
async def test_chart_backfills_over_rest_when_history_is_empty(runtime_settings):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    symbol = next(iter(runtime.filters))
    t0 = datetime(2026, 12, 21, 0, 0, tzinfo=UTC)

    def row(i: int):
        from datetime import timedelta
        from decimal import Decimal

        return SimpleNamespace(
            open_time=t0 + timedelta(minutes=15 * i), open=Decimal(100 + i), high=Decimal(102 + i),
            low=Decimal(99 + i), close=Decimal(101 + i), volume=Decimal(1), quote_volume=Decimal(100),
            trades=3, closed=True,
        )

    class FakeRest:
        calls = 0

        async def get_klines(self, symbol, interval, *, limit=300, **_):
            FakeRest.calls += 1
            return [row(i) for i in range(5)]

    runtime.rest = FakeRest()
    chart = await runtime.chart_payload(symbol, "15m", 300)
    assert chart is not None and len(chart["candles"]) == 5
    assert str(runtime.loop.marks[symbol]) == "105"
    # A second 15m request must not hit REST again (WS keeps it live).
    await runtime.chart_payload(symbol, "15m", 300)
    assert FakeRest.calls == 1


@pytest.mark.asyncio
async def test_chart_returns_none_when_rest_fails(runtime_settings):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    symbol = next(iter(runtime.filters))

    class BrokenRest:
        async def get_klines(self, *a, **k):
            raise RuntimeError("ConnectTimeout")

    runtime.rest = BrokenRest()
    assert await runtime.chart_payload(symbol, "15m", 300) is None


@pytest.mark.asyncio
async def test_paper_meeting_context_does_not_advertise_live_gates(runtime_settings):  # noqa: F811
    """The agents must not read 'live_allowed=false / preflight_valid=false' on a PAPER book.

    Regression: the Head Trader cited those LIVE-only flags as a reason to vote NO_TRADE
    on PAPER meetings, so a paper book with LIVE switched off could never trade.
    """
    runtime = await build_runtime(runtime_settings)
    symbol = next(iter(runtime.filters))
    runtime.loop.marks[symbol] = __import__("decimal").Decimal("100")
    context = await runtime._build_context(symbol, {"symbol": symbol, "direction": "LONG"})
    assert context is not None
    assert context["book"] == "PAPER"
    assert "live_allowed" not in context and "preflight_valid" not in context


@pytest.mark.asyncio
async def test_failed_backfill_logs_the_error_type_even_when_its_message_is_empty(
    runtime_settings, caplog  # noqa: F811
):
    import httpx

    runtime = await build_runtime(runtime_settings)
    symbol = next(iter(runtime.filters))

    class TimingOutRest:
        async def get_klines(self, *a, **k):
            raise httpx.ConnectTimeout("")

    runtime.rest = TimingOutRest()
    with caplog.at_level("WARNING", logger="neeldesk.engine.runtime"):
        assert await runtime.chart_payload(symbol, "15m", 300) is None
    assert any("ConnectTimeout" in record.getMessage() for record in caplog.records)


class _DerivativesRest:
    """Stub public REST client with the Binance futures derivatives payload shapes."""

    async def get_premium_index(self, symbol=None):
        return {
            "symbol": symbol, "markPrice": "100.10", "indexPrice": "100.00",
            "lastFundingRate": "0.00010000", "nextFundingTime": 1_800_000_000_000,
        }

    async def get_funding_rate(self, symbol, **kwargs):
        return [
            {"symbol": symbol, "fundingRate": r, "fundingTime": 1_700_000_000_000 + i}
            for i, r in enumerate(["-0.0001", "0.0000", "0.0001", "0.0002"])
        ]

    async def get_open_interest(self, symbol):
        return {"symbol": symbol, "openInterest": "5000", "time": 1}

    async def get_open_interest_hist(self, symbol, period, **kwargs):
        return [
            {"sumOpenInterest": "4000", "timestamp": 1},
            {"sumOpenInterest": "5000", "timestamp": 2},
        ]

    async def get_global_long_short_account_ratio(self, symbol, period="5m", **kwargs):
        return [{"longShortRatio": "1.50", "longAccount": "0.60", "shortAccount": "0.40", "timestamp": 1}]

    async def get_top_long_short_position_ratio(self, symbol, period="5m", **kwargs):
        return [{"longShortRatio": "0.80", "longAccount": "0.44", "shortAccount": "0.56", "timestamp": 1}]

    async def get_taker_long_short_ratio(self, symbol, period="5m", **kwargs):
        return [{"buySellRatio": "1.10", "buyVol": "11", "sellVol": "10", "timestamp": 1}]


@pytest.mark.asyncio
async def test_meeting_context_carries_derivatives_data(runtime_settings, monkeypatch):  # noqa: F811
    """Regression: the Derivatives Analyst saw no funding/OI/ratios and always voted NO_TRADE."""
    runtime = await build_runtime(runtime_settings)
    monkeypatch.setattr(runtime, "_futures_data_supported", lambda: True)
    symbol = next(iter(runtime.filters))
    runtime.loop.marks[symbol] = __import__("decimal").Decimal("100")
    runtime.rest = _DerivativesRest()
    context = await runtime._build_context(symbol, {"symbol": symbol, "direction": "LONG"})
    d = context["derivatives"]
    assert d["status"] == "OK"
    assert d["funding_rate"] == "0.00010000" and d["funding_percentile"] == 75.0
    assert d["open_interest"] == "5000" and d["open_interest_change_pct"] == 25.0
    assert d["basis_bps"] == 10.0
    assert d["global_long_short_account_ratio"] == "1.50"
    assert d["top_trader_long_short_position_ratio"] == "0.80"
    assert d["taker_buy_sell_ratio"] == "1.10"


@pytest.mark.asyncio
async def test_derivatives_context_survives_partial_and_total_outages(runtime_settings, monkeypatch):  # noqa: F811
    import httpx

    runtime = await build_runtime(runtime_settings)
    monkeypatch.setattr(runtime, "_futures_data_supported", lambda: True)
    symbol = next(iter(runtime.filters))
    runtime.loop.marks[symbol] = __import__("decimal").Decimal("100")

    class NoStatsRest(_DerivativesRest):
        async def get_open_interest_hist(self, *a, **k):
            raise RuntimeError("404 on demo host")

    runtime.rest = NoStatsRest()
    partial = (await runtime._build_context(symbol, {"symbol": symbol}))["derivatives"]
    assert partial["status"] == "PARTIAL" and partial["missing"] == ["open_interest_hist"]
    assert partial["funding_rate"] == "0.00010000"

    class DeadRest:
        def __getattr__(self, name):
            async def fail(*a, **k):
                raise httpx.ConnectTimeout("")
            return fail

    runtime._derivatives_cache.clear()
    runtime.rest = DeadRest()
    dead = (await runtime._build_context(symbol, {"symbol": symbol}))["derivatives"]
    assert dead["status"] == "NO_DATA" and "data outage" in dead["note"]


@pytest.mark.asyncio
async def test_meeting_context_carries_order_flow_and_says_what_is_missing(runtime_settings):  # noqa: F811
    """Regression: the Order-Flow Analyst reported no book, no tape and no delta in its context."""
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from neeldesk.config import Book
    from neeldesk.execution.fills import BookLevel, OrderBookSnapshot, TradePrint

    runtime = await build_runtime(runtime_settings)
    symbol = next(iter(runtime.filters))
    runtime.loop.marks[symbol] = Decimal("100")
    paper = runtime.executors[Book.PAPER]
    paper.update_book(OrderBookSnapshot(
        symbol=symbol, bids=[BookLevel(price=Decimal("99.9"), qty=Decimal("30"))],
        asks=[BookLevel(price=Decimal("100.1"), qty=Decimal("10"))],
    ))
    now = datetime.now(tz=UTC)
    for age, qty, buyer_maker in ((90, "1", True), (30, "4", False), (10, "2", False)):
        paper.add_print(symbol, TradePrint(
            price=Decimal("100"), qty=Decimal(qty), at=now - timedelta(seconds=age), is_buyer_maker=buyer_maker,
        ))
    runtime.rest = _DerivativesRest()
    flow = (await runtime._build_context(symbol, {"symbol": symbol, "direction": "LONG"}))["orderflow"]
    assert flow["status"] == "OK"
    assert flow["book"]["top_of_book_imbalance"] == 0.5
    one_minute = flow["tape"]["windows"]["1m"]
    assert one_minute["trades"] == 2 and one_minute["delta_qty"] == "6"
    assert flow["tape"]["windows"]["all_buffered"]["delta_qty"] == "5"
    assert any("L2" in note for note in flow["limits"])


@pytest.mark.asyncio
async def test_order_flow_reports_no_data_without_a_feed_and_scanner_meetings_say_no_direction(runtime_settings):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    symbol = next(iter(runtime.filters))
    runtime.loop.marks[symbol] = __import__("decimal").Decimal("100")
    runtime.rest = _DerivativesRest()
    context = await runtime._build_context(symbol, {"symbol": symbol, "setup": "AGENT", "direction": ""})
    assert context["orderflow"]["status"] in {"NO_DATA", "PARTIAL"}
    assert "not by itself a reason" in context["signal_direction_note"]
    with_direction = await runtime._build_context(symbol, {"symbol": symbol, "direction": "LONG"})
    assert "signal_direction_note" not in with_direction


@pytest.mark.asyncio
async def test_demo_host_skips_futures_data_endpoints_and_says_why(runtime_settings, monkeypatch):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    symbol = next(iter(runtime.filters))
    runtime.loop.marks[symbol] = __import__("decimal").Decimal("100")
    monkeypatch.setattr(runtime, "_futures_data_supported", lambda: False)

    class Rest(_DerivativesRest):
        async def get_open_interest_hist(self, *a, **k):
            raise AssertionError("/futures/data/* must not be called on the demo host")

        get_global_long_short_account_ratio = get_top_long_short_position_ratio = (
            get_taker_long_short_ratio
        ) = get_open_interest_hist

    runtime.rest = Rest()
    d = (await runtime._build_context(symbol, {"symbol": symbol}))["derivatives"]
    assert d["status"] == "OK" and "missing" not in d
    assert set(d["unsupported_on_this_host"]) == {
        "open_interest_hist", "global_long_short_accounts", "top_long_short_positions", "taker_buy_sell",
    }
    assert "not a market signal" in d["note"] and d["funding_rate"] == "0.00010000"


@pytest.mark.asyncio
async def test_concurrent_chart_requests_share_one_backfill(runtime_settings):  # noqa: F811
    """A second request during an in-flight backfill must wait for it, not return 'no candles'."""
    import asyncio
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal
    from types import SimpleNamespace

    runtime = await build_runtime(runtime_settings)
    symbol = next(iter(runtime.filters))
    t0 = datetime(2026, 1, 1, tzinfo=UTC)

    class SlowRest:
        calls = 0

        async def get_klines(self, symbol, interval, *, limit=300, **_):
            SlowRest.calls += 1
            await asyncio.sleep(0.2)
            return [
                SimpleNamespace(open_time=t0 + timedelta(minutes=15 * i), open=Decimal(100), high=Decimal(101),
                                low=Decimal(99), close=Decimal(100), volume=Decimal(1), quote_volume=Decimal(1),
                                trades=1, closed=True)
                for i in range(5)
            ]

    runtime.rest = SlowRest()
    first, second = await asyncio.gather(
        runtime.chart_payload(symbol, "1h", 300), runtime.chart_payload(symbol, "1h", 300)
    )
    assert first is not None and second is not None
    assert SlowRest.calls == 1


@pytest.mark.asyncio
async def test_filters_recover_in_place_after_a_failed_startup_load(runtime_settings):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    held = runtime.filters  # the fast loop / LIVE executor keep a reference to this dict
    saved = dict(held)
    held.clear()

    class Rest:
        async def sync_time(self):
            return None

        async def get_exchange_info(self):
            return saved

    runtime.rest = Rest()
    await runtime._load_symbol_filters()
    assert runtime.filters is held and set(held) == set(saved)


@pytest.mark.asyncio
async def test_meeting_context_carries_1h_and_4h_candles(runtime_settings):  # noqa: F811
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal
    from types import SimpleNamespace

    runtime = await build_runtime(runtime_settings)
    symbol = next(iter(runtime.filters))
    runtime.loop.marks[symbol] = Decimal("100")
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    seen: list[str] = []

    class Rest:
        async def get_klines(self, symbol, interval, *, limit=300, **_):
            seen.append(interval)
            step = {"1h": 60, "4h": 240}.get(interval, 15)
            return [
                SimpleNamespace(open_time=t0 + timedelta(minutes=step * i), open=Decimal(100 + i), high=Decimal(102 + i),
                                low=Decimal(99 + i), close=Decimal(101 + i), volume=Decimal(1), quote_volume=Decimal(1),
                                trades=1, closed=True)
                for i in range(40)
            ]

    runtime.rest = Rest()
    context = await runtime._build_context(symbol, {"symbol": symbol, "direction": "LONG"})
    assert context is not None
    assert len(context["candles_1h"]) == 24 and len(context["candles_4h"]) == 20
    assert "ema20_1h" in context and "atr14_4h" in context
    assert sorted(seen) == ["1h", "4h"]
