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
