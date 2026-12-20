"""The scanner pass must start agent meetings without waiting for an S1 setup.

Regression: meetings only started when ``detect_s1`` fired on a closed 15m candle (and needed
30 bars of history), so with no setup — or no REST backfill — no agent ever made an API call.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from neeldesk.config import Book
from neeldesk.data.indicators import Bar
from tests.test_runtime_integration import build_runtime, runtime_settings  # noqa: F401


class FakeMeetings:
    def __init__(self) -> None:
        self.requests = []

    async def run(self, request):
        self.requests.append(request)
        return SimpleNamespace(plan=None, reason="test", status=SimpleNamespace(value="NO_TRADE"))


async def _prime(runtime, symbol: str) -> None:
    runtime.loop.marks[symbol] = Decimal("100")
    runtime.loop.data_age[symbol] = 0.1
    now = datetime.now(tz=UTC)
    for i in range(5):
        runtime.ingest_candle(
            symbol, "15m",
            Bar(time=now.replace(microsecond=0, second=0, minute=i), open=100, high=101, low=99, close=100 + i, volume=1),
        )


@pytest.mark.asyncio
async def test_scanner_pass_starts_a_meeting_with_candles_in_context(runtime_settings):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    runtime.meetings = FakeMeetings()
    symbol = next(iter(runtime.filters))
    await _prime(runtime, symbol)

    assert await runtime._scanner_pass() >= 1
    await asyncio.gather(*runtime._meeting_tasks)

    request = next(r for r in runtime.meetings.requests if r.symbol == symbol)
    assert request.setup == "AGENT"
    assert request.context["bars_15m_available"] == 5
    assert request.context["candles_15m"] and "data_note" in request.context


@pytest.mark.asyncio
async def test_scanner_respects_cooldown_stopped_book_and_kill_switch(runtime_settings):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    runtime.meetings = FakeMeetings()
    symbol = next(iter(runtime.filters))
    await _prime(runtime, symbol)

    assert await runtime._scanner_pass() >= 1
    await asyncio.gather(*runtime._meeting_tasks)
    # Same symbols are in cooldown, so a second pass picks other ones or none.
    started = {r.symbol for r in runtime.meetings.requests}
    assert symbol in started
    assert symbol not in {s for _, s in runtime._scan_candidates()}

    paper = runtime.executors[Book.PAPER]
    await paper.set_enabled(False)
    assert await runtime._scanner_pass() == 0


@pytest.mark.asyncio
async def test_scanner_skips_without_meeting_layer(runtime_settings):  # noqa: F811
    runtime = await build_runtime(runtime_settings)
    runtime.meetings = None
    assert await runtime._scanner_pass() == 0
