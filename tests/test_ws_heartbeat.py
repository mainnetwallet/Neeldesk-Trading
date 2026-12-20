"""The WebSocket heartbeat must be a protocol ping, never a JSON ``PING`` message."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from neeldesk.config import Settings
from neeldesk.exchange.ws import RoutedWebSocketManager


class FakeConnection:
    def __init__(self) -> None:
        self.sent: list[Any] = []
        self.pings = 0

    async def send(self, message: Any) -> None:
        self.sent.append(message)

    async def ping(self) -> "asyncio.Future[float]":
        self.pings += 1
        waiter: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        waiter.set_result(0.0)
        return waiter


async def test_heartbeat_sends_protocol_pings_and_no_json_ping(settings: Settings) -> None:
    ticks = {"n": 0}

    async def fake_sleep(_seconds: float) -> None:
        ticks["n"] += 1
        if ticks["n"] > 3:
            raise asyncio.CancelledError
        await asyncio.sleep(0)

    manager = RoutedWebSocketManager(settings, sleep=fake_sleep)
    connection = FakeConnection()
    with pytest.raises(asyncio.CancelledError):
        await manager._heartbeat("market", connection)
    assert connection.pings == 3
    # Binance answers a {"method": "PING"} text frame with an error and closes the socket.
    assert connection.sent == []


async def test_heartbeat_stops_quietly_when_the_socket_is_gone(settings: Settings) -> None:
    class Closed(FakeConnection):
        async def ping(self) -> Any:
            raise ConnectionError("closed")

    async def fake_sleep(_seconds: float) -> None:
        await asyncio.sleep(0)

    manager = RoutedWebSocketManager(settings, sleep=fake_sleep)
    await manager._heartbeat("market", Closed())  # returns instead of raising
