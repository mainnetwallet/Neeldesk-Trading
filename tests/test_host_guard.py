"""Host-guard safety tests.

Spec section 0 requires that the guard be enforced in code and that the tests
"prove each case, including attempts to bypass the guard with URL overrides".
These tests are the evidence for that claim.
"""

from __future__ import annotations

import pytest

from neeldesk.config import NeeldeskEnv
from neeldesk.exchange.guard import (
    MAINNET_REST_HOSTS,
    MAINNET_WS_HOSTS,
    EnvironmentHostMismatchError,
    HostGuard,
    HostGuardError,
    MainnetWriteBlockedError,
    SchemeMismatchError,
    UnknownHostError,
    WebSocketCategoryError,
)

MUTATING_CALLS = [
    ("/fapi/v1/order", "POST"),
    ("/fapi/v1/order", "DELETE"),
    ("/fapi/v1/batchOrders", "POST"),
    ("/fapi/v1/allOpenOrders", "DELETE"),
    ("/fapi/v1/algoOrder", "POST"),
    ("/fapi/v1/algoOrder", "DELETE"),
    ("/fapi/v1/algoOpenOrders", "DELETE"),
    ("/fapi/v1/leverage", "POST"),
    ("/fapi/v1/marginType", "POST"),
    ("/fapi/v1/positionMargin", "POST"),
    ("/fapi/v1/positionSide/dual", "POST"),
    ("/fapi/v1/countdownCancelAll", "POST"),
]


# --------------------------------------------------------------------------
# Layer 1: environment / host agreement
# --------------------------------------------------------------------------


@pytest.mark.parametrize("env", [NeeldeskEnv.DEMO, NeeldeskEnv.TESTNET, NeeldeskEnv.TEST])
def test_non_prod_refuses_a_mainnet_rest_host(env: NeeldeskEnv) -> None:
    guard = HostGuard(env)
    with pytest.raises(HostGuardError):
        guard.check_rest("https://fapi.binance.com/fapi/v1/time", "GET")


@pytest.mark.parametrize("env", [NeeldeskEnv.DEMO, NeeldeskEnv.TESTNET, NeeldeskEnv.TEST])
def test_non_prod_refuses_a_mainnet_ws_host(env: NeeldeskEnv) -> None:
    guard = HostGuard(env)
    with pytest.raises(HostGuardError):
        guard.check_ws("wss://fstream.binance.com/ws", None)


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/fapi/v1/time",
        "https://fapi.binance.com.evil.example.com/fapi/v1/time",
        "https://binance.com/fapi/v1/time",
        "https://127.0.0.1.nip.io/fapi/v1/time",
    ],
)
def test_unknown_hosts_are_refused_by_default(url: str) -> None:
    guard = HostGuard(NeeldeskEnv.DEMO)
    with pytest.raises(UnknownHostError):
        guard.check_rest(url, "GET")


def test_url_override_cannot_bypass_the_guard() -> None:
    """The exact bypass the spec calls out: a .env URL pointing at mainnet.

    In a non-prod environment this must be refused, and any *write* must be
    refused by the dedicated mainnet-write error so the reason is unambiguous.
    """
    guard = HostGuard(NeeldeskEnv.DEMO)
    with pytest.raises(MainnetWriteBlockedError):
        guard.check_rest("https://fapi.binance.com/fapi/v1/order", "POST")
    with pytest.raises(EnvironmentHostMismatchError):
        guard.check_rest("https://fapi.binance.com/fapi/v1/klines", "GET")
    with pytest.raises(HostGuardError):
        guard.check_ws("wss://fstream.binance.com/market/ws", "market")


def test_prod_allows_mainnet_reads_and_writes() -> None:
    guard = HostGuard(NeeldeskEnv.PROD)
    assert guard.check_rest("https://fapi.binance.com/fapi/v1/time", "GET").allowed
    decision = guard.check_rest("https://fapi.binance.com/fapi/v1/order", "POST")
    assert decision.allowed and decision.mutating and decision.is_mainnet


# --------------------------------------------------------------------------
# Layer 2: no mainnet writes outside prod
# --------------------------------------------------------------------------


@pytest.mark.parametrize("env", [NeeldeskEnv.DEMO, NeeldeskEnv.TESTNET, NeeldeskEnv.TEST])
@pytest.mark.parametrize("path,method", MUTATING_CALLS)
def test_every_mutating_mainnet_call_is_blocked_outside_prod(
    env: NeeldeskEnv, path: str, method: str
) -> None:
    guard = HostGuard(env)
    with pytest.raises(MainnetWriteBlockedError):
        guard.check_rest(f"https://fapi.binance.com{path}", method)


@pytest.mark.parametrize("env", [NeeldeskEnv.DEMO, NeeldeskEnv.TESTNET])
@pytest.mark.parametrize("path,method", MUTATING_CALLS)
def test_readonly_permission_still_blocks_writes(
    env: NeeldeskEnv, path: str, method: str
) -> None:
    """Even with read-only mainnet access granted, writes must stay blocked."""
    guard = HostGuard(env, permit_mainnet_readonly=True)
    with pytest.raises(MainnetWriteBlockedError):
        guard.check_rest(f"https://fapi.binance.com{path}", method)


@pytest.mark.parametrize("env", [NeeldeskEnv.DEMO, NeeldeskEnv.TESTNET])
def test_readonly_permission_allows_gets_only(env: NeeldeskEnv) -> None:
    guard = HostGuard(env, permit_mainnet_readonly=True)
    assert guard.check_rest("https://fapi.binance.com/fapi/v1/time", "GET").allowed
    for path, method in MUTATING_CALLS:
        with pytest.raises(MainnetWriteBlockedError):
            guard.check_rest(f"https://fapi.binance.com{path}", method)


@pytest.mark.parametrize("env", [NeeldeskEnv.DEMO, NeeldeskEnv.TESTNET])
def test_readonly_permission_still_blocks_writes_via_query_string(env: NeeldeskEnv) -> None:
    """A mutating path must not be hidden behind a query string."""
    guard = HostGuard(env, permit_mainnet_readonly=True)
    with pytest.raises(MainnetWriteBlockedError):
        guard.check_rest("https://fapi.binance.com/fapi/v1/order?symbol=BTCUSDT", "POST")


# --------------------------------------------------------------------------
# Scheme handling
# --------------------------------------------------------------------------


def test_rest_rejects_a_websocket_scheme() -> None:
    guard = HostGuard(NeeldeskEnv.DEMO)
    with pytest.raises(SchemeMismatchError):
        guard.check_rest("wss://fstream.binancefuture.com/fapi/v1/time", "GET")


def test_ws_rejects_an_http_scheme() -> None:
    guard = HostGuard(NeeldeskEnv.DEMO)
    with pytest.raises(SchemeMismatchError):
        guard.check_ws("https://fstream.binancefuture.com/ws", None)


def test_missing_host_is_refused() -> None:
    guard = HostGuard(NeeldeskEnv.DEMO)
    with pytest.raises(UnknownHostError):
        guard.check_rest("https:///fapi/v1/time", "GET")


# --------------------------------------------------------------------------
# WebSocket category routing
# --------------------------------------------------------------------------


def test_ws_category_must_match_the_routed_path() -> None:
    guard = HostGuard(NeeldeskEnv.DEMO)
    with pytest.raises(WebSocketCategoryError):
        guard.check_ws("wss://fstream.binancefuture.com/public/ws", "private")
    with pytest.raises(WebSocketCategoryError):
        guard.check_ws("wss://fstream.binancefuture.com/market/ws", "public")


def test_unrouted_ws_path_can_only_carry_public() -> None:
    guard = HostGuard(NeeldeskEnv.DEMO)
    assert guard.check_ws("wss://fstream.binancefuture.com/ws", "public").allowed
    with pytest.raises(WebSocketCategoryError):
        guard.check_ws("wss://fstream.binancefuture.com/ws", "market")
    with pytest.raises(WebSocketCategoryError):
        guard.check_ws("wss://fstream.binancefuture.com/ws", "private")


def test_unknown_ws_category_is_refused() -> None:
    guard = HostGuard(NeeldeskEnv.DEMO)
    with pytest.raises(WebSocketCategoryError):
        guard.check_ws("wss://fstream.binancefuture.com/public/ws", "admin")


@pytest.mark.parametrize(
    "stream,category",
    [
        ("bookTicker", "public"),
        ("depth@100ms", "public"),
        ("depth20@100ms", "public"),
        ("aggTrade", "market"),
        ("markPrice@1s", "market"),
        ("kline_15m", "market"),
        ("forceOrder", "market"),
        ("ACCOUNT_UPDATE", "private"),
        ("ORDER_TRADE_UPDATE", "private"),
        ("ALGO_UPDATE", "private"),
        ("listenKeyExpired", "private"),
    ],
)
def test_stream_to_category_map(stream: str, category: str) -> None:
    guard = HostGuard(NeeldeskEnv.DEMO)
    assert guard.required_category(stream) == category
    guard.assert_stream_category(stream, category)
    for other in ("public", "market", "private"):
        if other == category:
            continue
        with pytest.raises(WebSocketCategoryError):
            guard.assert_stream_category(stream, other)


def test_mixed_category_subscription_is_refused() -> None:
    """Streams from different categories cannot share one connection."""
    guard = HostGuard(NeeldeskEnv.DEMO)
    with pytest.raises(WebSocketCategoryError):
        guard.assert_stream_category("aggTrade", "public")
    with pytest.raises(WebSocketCategoryError):
        guard.assert_stream_category("ACCOUNT_UPDATE", "market")


# --------------------------------------------------------------------------
# Mainnet host sets are exactly what we expect
# --------------------------------------------------------------------------


def test_mainnet_host_sets_are_exact() -> None:
    assert MAINNET_REST_HOSTS == frozenset({"fapi.binance.com"})
    assert MAINNET_WS_HOSTS == frozenset({"fstream.binance.com"})


def test_is_mainnet_host_helper() -> None:
    assert HostGuard.is_mainnet_host("fapi.binance.com")
    assert HostGuard.is_mainnet_host("FSTREAM.BINANCE.COM")
    assert not HostGuard.is_mainnet_host("demo-fapi.binance.com")


@pytest.mark.parametrize(
    "method,path,expected",
    [
        ("POST", "/fapi/v1/order", True),
        ("DELETE", "/fapi/v1/order", True),
        ("PUT", "/fapi/v1/order", True),
        ("GET", "/fapi/v1/order", False),
        ("GET", "/fapi/v1/klines", False),
        ("GET", "/fapi/v1/exchangeInfo", False),
        ("POST", "/fapi/v1/leverage", True),
        ("DELETE", "/fapi/v1/algoOrder", True),
    ],
)
def test_is_mutating_rest(method: str, path: str, expected: bool) -> None:
    assert HostGuard.is_mutating_rest(method, path) is expected
