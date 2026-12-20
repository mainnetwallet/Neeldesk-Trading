"""Scanner meetings need a finished candle; "book unavailable" warnings must not repeat."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from neeldesk.config import Book
from neeldesk.data.indicators import Bar
from neeldesk.exchange import rest as rest_module
from neeldesk.exchange.rest import BinanceFuturesRest, BinanceNetworkError
from tests.test_runtime_integration import build_runtime, runtime_settings  # noqa: F401


class FakeMeetings:
    def __init__(self) -> None:
        self.requests = []

    async def run(self, request):
        self.requests.append(request)
        return SimpleNamespace(plan=None, reason="test", status=SimpleNamespace(value="NO_TRADE"))


def _forming_bar() -> Bar:
    return Bar(
        time=datetime.now(tz=UTC).replace(microsecond=0, second=0),
        open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
        close=Decimal("100"), volume=Decimal("1"), closed=False,
    )


@pytest.mark.asyncio
async def test_scanner_meeting_is_skipped_when_only_the_forming_bar_exists(runtime_settings):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    try:
        runtime.meetings = FakeMeetings()
        symbol = next(iter(runtime.filters))
        runtime.loop.marks[symbol] = Decimal("100")
        runtime.loop.data_age[symbol] = 0.1
        runtime.ingest_candle(symbol, "15m", _forming_bar())  # REST backfill is unavailable
        assert runtime._closed_bar_count(symbol, "15m") == 0

        assert await runtime._scanner_pass() >= 1
        await asyncio.gather(*runtime._meeting_tasks)

        assert not [r for r in runtime.meetings.requests if r.symbol == symbol]
        # No 30-minute cooldown for a meeting that never ran: the next pass retries.
        assert symbol not in runtime._last_scan_meeting
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_book_unavailable_warning_is_logged_once_per_interval(runtime_settings, caplog):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    try:
        err = BinanceNetworkError("GET /fapi/v2/account failed: ConnectTimeout('')")
        with caplog.at_level(logging.DEBUG, logger="neeldesk.engine.runtime"):
            for _ in range(5):
                runtime._log_book_unavailable("Performance", Book.LIVE, err)
        def skips():
            return [
                r for r in caplog.records
                if r.levelno == logging.WARNING and "skipping the" in r.getMessage()
            ]

        assert len(skips()) == 1
        # A different error is a different problem and is reported at once.
        runtime._log_book_unavailable("Performance", Book.LIVE, BinanceNetworkError("other"))
        assert len(skips()) == 2
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_rest_logs_one_actionable_hint_after_repeated_connect_timeouts(settings, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("", request=request)

    async def no_sleep(_: float) -> None:
        return None

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rest = BinanceFuturesRest(settings, client=client, max_attempts=4, sleep=no_sleep)
    with caplog.at_level(logging.WARNING, logger=rest_module.logger.name):
        for _ in range(rest_module.TRANSPORT_HINT_AFTER // 4 + 1):
            with pytest.raises(BinanceNetworkError):
                await rest.get_server_time()
    hints = [r for r in caplog.records if "curl -m 10" in r.getMessage()]
    assert len(hints) == 1
    assert "demo-fapi.binance.com" in hints[0].getMessage()
    await client.aclose()
