"""A disabled, unreachable LIVE book must not be re-polled (and re-timed-out) on every read."""

from __future__ import annotations

import pytest

from neeldesk.exchange.rest import BinanceNetworkError
from neeldesk.execution import live as live_module
from neeldesk.execution.live import LiveExecutor


class _DeadRest:
    def __init__(self) -> None:
        self.calls = 0

    async def get_account(self):
        self.calls += 1
        raise BinanceNetworkError("GET /fapi/v2/account failed at the transport layer: ConnectTimeout('')")


def _executor(rest, *, enabled=False) -> LiveExecutor:
    return LiveExecutor(rest=rest, instance_id="t", enabled=enabled)


@pytest.mark.asyncio
async def test_disabled_live_book_backs_off_after_a_failed_read():
    rest = _DeadRest()
    live = _executor(rest)
    with pytest.raises(BinanceNetworkError):
        await live.snapshot()
    assert rest.calls == 1 and live.reads_paused
    for _ in range(5):  # no further network traffic during the cooldown
        with pytest.raises(BinanceNetworkError):
            await live.snapshot()
    assert rest.calls == 1


@pytest.mark.asyncio
async def test_cooldown_expires_and_enabling_the_book_rechecks_immediately(monkeypatch):
    rest = _DeadRest()
    live = _executor(rest)
    with pytest.raises(BinanceNetworkError):
        await live.snapshot()
    live._read_paused_until = 0.0  # cooldown over
    with pytest.raises(BinanceNetworkError):
        await live.snapshot()
    assert rest.calls == 2
    assert live.reads_paused
    await live.set_enabled(True)
    assert not live.reads_paused  # an enabled book is never paused
    with pytest.raises(BinanceNetworkError):
        await live.snapshot()
    assert rest.calls == 3


def test_an_enabled_book_never_enters_the_cooldown():
    live = _executor(_DeadRest(), enabled=True)
    live.note_read_failure(BinanceNetworkError("x"))
    assert not live.reads_paused
    assert live_module.LIVE_READ_COOLDOWN_SECONDS > 0


@pytest.mark.asyncio
async def test_concurrent_pollers_share_one_probe():
    import asyncio

    class SlowDeadRest(_DeadRest):
        async def get_account(self):
            self.calls += 1
            await asyncio.sleep(0.05)
            raise BinanceNetworkError("GET /fapi/v2/account failed at the transport layer: ConnectTimeout('')")

    rest = SlowDeadRest()
    live = _executor(rest)
    results = await asyncio.gather(*(live.snapshot() for _ in range(6)), return_exceptions=True)
    assert all(isinstance(r, BinanceNetworkError) for r in results)
    assert rest.calls == 1  # not six retrying requests
    assert live.reads_paused


@pytest.mark.asyncio
async def test_a_rejected_key_backs_off_far_longer_than_a_network_blip():
    """-2014/-2015/-1022 cannot fix themselves: do not re-ask Binance every minute."""
    from neeldesk.exchange.rest import BinanceAPIError

    network = _executor(_DeadRest())
    network.note_read_failure(BinanceNetworkError("ConnectTimeout"))
    bad_key = _executor(_DeadRest())
    bad_key.note_read_failure(BinanceAPIError(-2014, "API-key format invalid.", status_code=401))

    import time

    now = time.monotonic()
    assert network._read_paused_until - now <= live_module.LIVE_READ_COOLDOWN_SECONDS + 1
    assert bad_key._read_paused_until - now > live_module.LIVE_READ_COOLDOWN_SECONDS * 5
    assert live_module.LIVE_CREDENTIAL_COOLDOWN_SECONDS == 600.0
    # An unrelated API error (bad parameter) is not a credential problem.
    assert not live_module.is_credential_error(BinanceAPIError(-1121, "Invalid symbol."))
    for code in (-2014, -2015, -1022):
        assert live_module.is_credential_error(BinanceAPIError(code, "x"))

    await bad_key.set_enabled(True)  # switching the book always re-checks at once
    assert not bad_key.reads_paused
