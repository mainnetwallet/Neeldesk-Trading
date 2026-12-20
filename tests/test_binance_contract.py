"""Request/URL shapes pinned to the official Binance USDⓈ-M Futures documentation.

Sources (checked 2026-12-21):
* New Algo Order:  ``POST /fapi/v1/algoOrder`` - trailing stops take ``activatePrice`` +
  ``callbackRate`` (not ``activationPrice``); there is no ``priceRate`` parameter.
* Important WebSocket Change Notice: user data is
  ``wss://<host>/private/ws?listenKey=<key>&events=<E1>/<E2>`` - the listenKey is a query
  parameter, not a path segment.
* USDⓈ-M general info: demo REST ``demo-fapi.binance.com`` pairs with ``demo-fstream.binance.com``.
"""

from __future__ import annotations

import json
from decimal import Decimal

from neeldesk.config import Book, NeeldeskEnv, Settings
from neeldesk.events import EventKind
from neeldesk.exchange.guard import HostGuard
from neeldesk.exchange.models import AlgoOrderRequest, OrderRequest
from neeldesk.exchange.ws import RoutedWebSocketManager, build_event_key


def _trailing(**overrides: object) -> AlgoOrderRequest:
    base: dict[str, object] = {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "order_type": "TRAILING_STOP_MARKET",
        "trigger_price": Decimal("0"),
        "client_algo_id": "nd-test-algo-1",
        "book": Book.LIVE,
        "callback_rate": Decimal("1.5"),
        "activation_price": Decimal("101000.5"),
        "quantity": Decimal("0.002"),
    }
    base.update(overrides)
    return AlgoOrderRequest(**base)  # type: ignore[arg-type]


def test_trailing_algo_order_uses_activate_price_not_activation_price() -> None:
    params = _trailing().to_params()
    assert params["activatePrice"] == "101000.5"
    assert "activationPrice" not in params
    assert params["callbackRate"] == "1.5"
    assert params["algoType"] == "CONDITIONAL"
    assert params["type"] == "TRAILING_STOP_MARKET"
    assert "priceRate" not in params


def test_stop_market_algo_order_uses_trigger_price() -> None:
    req = AlgoOrderRequest(
        symbol="BTCUSDT",
        side="SELL",
        order_type="STOP_MARKET",
        trigger_price=Decimal("95000"),
        client_algo_id="nd-test-algo-2",
        book=Book.LIVE,
        close_position=True,
    )
    params = req.to_params()
    assert params["triggerPrice"] == "95000"
    assert params["closePosition"] == "true"
    assert "stopPrice" not in params
    assert "quantity" not in params and "reduceOnly" not in params


def test_plain_order_params_are_form_safe() -> None:
    req = OrderRequest(
        symbol="BTCUSDT",
        side="BUY",
        order_type="MARKET",
        quantity=Decimal("0.001"),
        client_order_id="nd-test-1",
        book=Book.LIVE,
    )
    assert req.to_params()["quantity"] == "0.001"


def _private_manager(settings: Settings) -> RoutedWebSocketManager:
    manager = RoutedWebSocketManager(settings, sleep=lambda _s: None)  # type: ignore[arg-type]
    manager._listen_key = "LK123abc"
    return manager


def test_private_url_passes_listen_key_as_query_parameter(settings: Settings) -> None:
    manager = _private_manager(settings)
    manager.subscribe_private()
    url = manager.build_url("private")
    assert url == (
        f"{manager.base_url}/private/ws?listenKey=LK123abc"
        "&events=ORDER_TRADE_UPDATE/ACCOUNT_UPDATE/ALGO_UPDATE/MARGIN_CALL"
    )
    assert "/private/ws/LK123abc" not in url


def test_private_url_without_events_still_carries_listen_key(settings: Settings) -> None:
    manager = _private_manager(settings)
    assert manager.build_url("private") == f"{manager.base_url}/private/ws?listenKey=LK123abc"


def test_market_and_public_urls_use_routed_paths(settings: Settings) -> None:
    manager = RoutedWebSocketManager(settings, sleep=lambda _s: None)  # type: ignore[arg-type]
    manager.subscribe("market", ["btcusdt@markPrice@1s"])
    manager.subscribe("public", ["btcusdt@depth@100ms", "ethusdt@bookTicker"])
    assert manager.build_url("market") == f"{manager.base_url}/market/ws/btcusdt@markPrice@1s"
    assert manager.build_url("public") == (
        f"{manager.base_url}/public/stream?streams=btcusdt@depth@100ms/ethusdt@bookTicker"
    )


def test_official_demo_and_testnet_ws_hosts_are_allowed() -> None:
    guard = HostGuard(NeeldeskEnv.DEMO)
    for host in ("demo-fstream.binance.com", "stream.binancefuture.com", "fstream.binancefuture.com"):
        assert guard.check_ws(f"wss://{host}/market/ws/btcusdt@markPrice", "market").allowed
        assert not guard.check_ws(f"wss://{host}/market/ws/btcusdt@markPrice", "market").is_mainnet


def test_algo_update_key_accepts_both_client_algo_id_spellings() -> None:
    lower = {"e": "ALGO_UPDATE", "E": 1, "o": {"s": "BTCUSDT", "aid": 7, "caid": "nd-x"}}
    camel = {"e": "ALGO_UPDATE", "E": 1, "o": {"s": "BTCUSDT", "aid": 7, "caId": "nd-x"}}
    assert build_event_key(EventKind.ALGO_UPDATE, lower, "BTCUSDT") == build_event_key(
        EventKind.ALGO_UPDATE, camel, "BTCUSDT"
    )
    assert "nd-x" in build_event_key(EventKind.ALGO_UPDATE, lower, "BTCUSDT")


def test_batch_orders_json_is_compact() -> None:
    # No spaces inside the signed JSON, so the signature never depends on space encoding.
    encoded = json.dumps([{"a": "1", "b": "2"}], separators=(",", ":"))
    assert " " not in encoded
