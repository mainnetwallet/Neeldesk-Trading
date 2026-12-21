"""Read-only access to real (mainnet) Binance market data for demo PAPER trading.

The demo exchange has a thin, unrepresentative book and serves no ``/futures/data/*``, so
analysts reading it mostly answer NO_TRADE.  With ``ALLOW_LIVE=false`` the engine can read
the real market instead while PAPER fills stay simulated.

This does not loosen :mod:`neeldesk.exchange.guard`.  The clients built here get their own,
much narrower guard: unsigned ``GET`` on a fixed list of public paths, and the public and
market WebSocket routes, on the two mainnet hosts.  They are given no API key, and no
order, account or user-data request can pass the guard.
"""

from __future__ import annotations

from typing import Final
from urllib.parse import urlparse

from neeldesk.config import NeeldeskEnv, Settings
from neeldesk.exchange.guard import (
    GuardDecision,
    HostGuard,
    HostGuardError,
    WebSocketCategoryError,
)

PUBLIC_REST_URL: Final = "https://fapi.binance.com"
PUBLIC_WS_URL: Final = "wss://fstream.binance.com"

PUBLIC_GET_PATHS: Final[frozenset[str]] = frozenset(
    {
        "/fapi/v1/ping",
        "/fapi/v1/time",
        "/fapi/v1/exchangeInfo",
        "/fapi/v1/klines",
        "/fapi/v1/premiumIndex",
        "/fapi/v1/fundingRate",
        "/fapi/v1/openInterest",
        "/fapi/v1/depth",
        "/fapi/v1/ticker/24hr",
        "/futures/data/openInterestHist",
        "/futures/data/globalLongShortAccountRatio",
        "/futures/data/topLongShortAccountRatio",
        "/futures/data/topLongShortPositionRatio",
        "/futures/data/takerlongshortRatio",
    }
)


class PublicDataGuard:
    """Allows public market-data reads from mainnet and refuses everything else."""

    def __init__(self) -> None:
        # Used only for the WebSocket routing rules, after the checks below have passed.
        self._routes = HostGuard(NeeldeskEnv.PROD)

    def check_rest(self, url: str, method: str = "GET", *, body: object | None = None) -> GuardDecision:
        parsed = urlparse(url)
        if (
            method.upper() != "GET"
            or body is not None
            or parsed.scheme != "https"
            or parsed.netloc.lower() != urlparse(PUBLIC_REST_URL).netloc
            or parsed.path not in PUBLIC_GET_PATHS
            or "signature=" in parsed.query
        ):
            raise HostGuardError(
                f"The market-data client is read-only and public: refusing {method} {parsed.path!r} "
                f"on {parsed.netloc!r}"
            )
        return GuardDecision(True, parsed.netloc.lower(), "public market data", is_mainnet=True)

    def check_ws(self, url: str, category: str | None = None) -> GuardDecision:
        parsed = urlparse(url)
        if (
            category not in {"public", "market"}
            or parsed.scheme != "wss"
            or parsed.netloc.lower() != urlparse(PUBLIC_WS_URL).netloc
            or "listenkey" in url.lower()
        ):
            raise WebSocketCategoryError(
                f"The market-data feed carries public streams only: refusing {category!r} {url!r}"
            )
        return self._routes.check_ws(url, category)

    def assert_stream_category(self, stream_name: str, category: str) -> None:
        if category.strip().lower() not in {"public", "market"}:
            raise WebSocketCategoryError(f"Private streams are not allowed here: {stream_name!r}")
        self._routes.assert_stream_category(stream_name, category)


def public_data_settings(settings: Settings) -> Settings:
    """A copy of ``settings`` pointed at the public hosts and stripped of every credential."""
    return settings.model_copy(
        update={
            "binance_rest_url": PUBLIC_REST_URL,
            "binance_ws_url": PUBLIC_WS_URL,
            "binance_api_key": "",
            "binance_api_secret": "",
            "binance_demo_api_key": "",
            "binance_demo_api_secret": "",
            "binance_live_api_key": "",
            "binance_live_api_secret": "",
        }
    )


__all__ = [
    "PUBLIC_GET_PATHS",
    "PUBLIC_REST_URL",
    "PUBLIC_WS_URL",
    "PublicDataGuard",
    "public_data_settings",
]
