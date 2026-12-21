"""Binance USDⓈ-M Futures REST client (USDT-M perpetuals).

Every call in this module funnels through :meth:`BinanceFuturesRest._request`,
which invokes :meth:`neeldesk.exchange.guard.HostGuard.check_rest` **before any
network I/O happens**.  There is deliberately no ``_skip_guard`` escape hatch and
no code path that talks to ``httpx`` directly: a caller can only supply a *path*
such as ``"/fapi/v1/time"``, never an absolute URL, so the base host always comes
from :attr:`neeldesk.config.Settings.binance_rest_url` and is therefore always
subject to the per-environment allowlist (spec section 0, DECISIONS.md D-05).

Safety properties
-----------------
* **Guard is unbypassable.**  ``check_rest`` is re-evaluated on *every* attempt of
  *every* request, immediately before the socket write.  A retry cannot skip it.
* **No secret leakage.**  The API secret and the computed signature are never
  logged and never placed in a URL for mutating calls (signed ``POST``/``PUT``/
  ``DELETE`` parameters travel in an ``application/x-www-form-urlencoded`` body).
* **Deterministic signing.**  :func:`build_signed_query` is a pure function, so the
  signature can be reproduced byte-for-byte in a unit test against the worked
  example published by Binance.
* **Fail-closed errors.**  HTTP 451 raises :class:`RegionBlockedError`; any other
  Binance error payload raises :class:`BinanceAPIError` carrying ``code`` and
  ``msg``.  Errors are never silently converted into empty results.

VERIFIED ENDPOINTS
------------------
Verified against the official Binance USDⓈ-M Futures documentation on
**2026-12-20** (``developers.binance.com/en/docs`` machine-readable index
``llms.txt`` / ``llms-full.txt`` plus the official
``binance-futures-connector-python`` reference client).  Paths below are the
*verified* paths; deviations found during verification are called out explicitly.

Public market data (no signature)
  ``GET /fapi/v1/time``                              Check Server Time
  ``GET /fapi/v1/exchangeInfo``                      Exchange Information
  ``GET /fapi/v1/klines``                            Kline/Candlestick Data
  ``GET /fapi/v1/continuousKlines``                  Continuous Contract Klines
  ``GET /fapi/v1/indexPriceKlines``                  Index Price Klines
  ``GET /fapi/v1/premiumIndex``                      Mark Price + funding rate
  ``GET /fapi/v1/fundingRate``                       Funding Rate History
  ``GET /fapi/v1/ticker/24hr``                       24hr Ticker Statistics
  ``GET /fapi/v1/depth``                             Order Book
  ``GET /fapi/v1/openInterest``                      Open Interest
  ``GET /futures/data/openInterestHist``             Open Interest Statistics
  ``GET /futures/data/topLongShortAccountRatio``     Top Trader L/S Account Ratio
  ``GET /futures/data/topLongShortPositionRatio``    Top Trader L/S Position Ratio
  ``GET /futures/data/globalLongShortAccountRatio``  Long/Short Ratio
  ``GET /futures/data/takerlongshortRatio``          Taker Buy/Sell Volume
  ``GET /fapi/v1/leverageBracket``                   Notional & Leverage Brackets

Private / account (HMAC-SHA256 signed)
  ``GET /fapi/v2/account``                           Account Information V2
  ``GET /fapi/v2/balance``                           Futures Account Balance V2
  ``GET /fapi/v2/positionRisk``                      Position Information V2
  ``GET /fapi/v1/openOrders``                        Current All Open Orders
  ``GET /fapi/v1/allOrders``                         All Orders
  ``GET /fapi/v1/userTrades``                        Account Trade List
  ``GET /fapi/v1/commissionRate``                    User Commission Rate
  ``GET /fapi/v1/income``                            Get Income History
  ``POST /fapi/v1/listenKey``                        Start User Data Stream
  ``PUT /fapi/v1/listenKey``                         Keepalive User Data Stream
  ``DELETE /fapi/v1/listenKey``                      Close User Data Stream

Order lifecycle
  ``POST   /fapi/v1/order``                          New Order
  ``GET    /fapi/v1/order``                          Query Order
  ``DELETE /fapi/v1/order``                          Cancel Order
  ``DELETE /fapi/v1/allOpenOrders``                  Cancel All Open Orders
  ``POST   /fapi/v1/batchOrders``                    Place Multiple Orders
  ``DELETE /fapi/v1/batchOrders``                    Cancel Multiple Orders

Conditional / algo orders (the Algo Order API)
  ``POST   /fapi/v1/algoOrder``                      New Algo Order
  ``GET    /fapi/v1/algoOrder``                      Query Algo Order
  ``DELETE /fapi/v1/algoOrder``                      Cancel Algo Order
  ``GET    /fapi/v1/openAlgoOrders``                 Current All Algo Open Orders
  ``GET    /fapi/v1/allAlgoOrders``                  Query All Algo Orders
  ``DELETE /fapi/v1/algoOpenOrders``                 Cancel All Algo Open Orders

Configuration
  ``POST /fapi/v1/leverage``                         Change Initial Leverage
  ``POST /fapi/v1/marginType``                       Change Margin Type
  ``POST /fapi/v1/positionMargin``                   Modify Isolated Position Margin
  ``GET  /fapi/v1/positionMargin/history``           Position Margin Change History
  ``GET  /fapi/v1/multiAssetsMargin``                Get Current Multi-Assets Mode
  ``POST /fapi/v1/multiAssetsMargin``                Change Multi-Assets Mode
  ``GET  /fapi/v1/positionSide/dual``                Get Current Position Mode
  ``POST /fapi/v1/positionSide/dual``                Change Position Mode

Key management
  ``GET /sapi/v1/account/apiRestrictions``           Get API Key Permission

DOCUMENTED DEVIATIONS FOUND DURING VERIFICATION
------------------------------------------------
1. **``GET /sapi/v1/account/apiRestrictions`` is a Spot (``/sapi``) endpoint.**
   It is not part of ``/fapi``; it works with a Futures-enabled key but is
   **unavailable on Binance Futures Demo/Testnet** (``demo-fapi.binance.com`` and
   ``testnet.binancefuture.com``), where it answers HTTP 404/``-2011`` or a
   permission error.  :meth:`BinanceFuturesRest.get_api_restrictions` therefore
   raises :class:`BinanceAPIError` there, and ``preflight`` must treat that as
   "permissions not verifiable on this environment" rather than as a hard failure.
2. **Signed-request percent-encoding (effective 2026-01-15).**  Binance now
   requires the payload to be percent-encoded *before* the signature is computed;
   clients that sign raw bytes receive ``-1022 INVALID_SIGNATURE``.  This module
   signs the exact form-encoded byte string that it transmits (see
   :func:`build_signed_query`), which satisfies the new rule.
3. **``GET /fapi/v1/klines`` accepts ``limit`` up to 1500** (the connector's
   docstring still says 1000).  Confirmed live against
   ``demo-fapi.binance.com`` returning 1500 bars.  :data:`MAX_KLINES_LIMIT` is
   therefore 1500.
4. **``GET /fapi/v1/openAlgoOrders`` / ``GET /fapi/v1/allAlgoOrders`` return the
   payload wrapped in an ``{"orders": [...]}`` object**, not a bare array.  The
   parsers accept both shapes.
5. **Conditional orders moved to the Algo Service.**  ``CONDITIONAL_ORDER_TRIGGER_REJECT``
   was deprecated on 2025-12-15; rejection reasons now arrive inside
   ``ALGO_UPDATE``.  Algo status values are ``NEW``, ``CANCELED``, ``TRIGGERING``,
   ``TRIGGERED``, ``FINISHED``, ``REJECTED``, ``EXPIRED``.
6. **Algo trigger parameter name.**  ``POST /fapi/v1/algoOrder`` takes
   ``triggerPrice`` (not ``stopPrice``) for ``STOP``/``STOP_MARKET``/
   ``TAKE_PROFIT``/``TAKE_PROFIT_MARKET``, and ``activatePrice`` +
   ``callbackRate`` for ``TRAILING_STOP_MARKET``.  ``callbackRate`` maximum rose
   from 10 to 20 on 2026-10-23.
7. **``GET /fapi/v1/multiAssetsMargin`` remains a GET/POST pair** (it was *not*
   removed despite being reported as legacy elsewhere); the current index lists
   both verbs.
8. **V3 account/position endpoints exist** (``/fapi/v3/account``,
   ``/fapi/v3/balance``, ``/fapi/v3/positionRisk``) and are what the current
   reference connector calls.  This module keeps V2 as the default because V2 is
   still fully documented and returns *all* symbols from ``positionRisk`` (V3 only
   returns symbols with a position or open orders), which reconciliation needs.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import time
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final
from urllib.parse import urlencode

import httpx

from neeldesk.config import Settings
from neeldesk.db.models import Candle
from neeldesk.exchange.guard import HostGuard, get_guard
from neeldesk.exchange.models import (
    AccountSnapshot,
    AlgoOrderRequest,
    ExchangeAlgoOrder,
    ExchangeOrder,
    ExchangePosition,
    LeverageBracket,
    OrderRequest,
    SymbolFilters,
)
from neeldesk.money import ZERO, to_decimal

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

#: Binance USDⓈ-M REST paths are rooted here.
FAPI_PREFIX: Final[str] = "/fapi"
SAPI_PREFIX: Final[str] = "/sapi"

#: Verified maximum ``limit`` for ``GET /fapi/v1/klines`` (see deviations #3).
MAX_KLINES_LIMIT: Final[int] = 1500

#: Maximum look-back window accepted by ``/fapi/v1/userTrades`` and
#: ``/fapi/v1/income`` in one request (Binance: "cannot be longer than 7 days").
MAX_HISTORY_WINDOW_MS: Final[int] = 7 * 24 * 60 * 60 * 1000

#: Default number of attempts for one logical request (first try + retries).
DEFAULT_MAX_ATTEMPTS: Final[int] = 4

#: Binance error code meaning "timestamp outside recvWindow" -> resync + retry.
ERR_INVALID_TIMESTAMP: Final[int] = -1021

#: Binance error code meaning "this listenKey does not exist" -> recreate.
ERR_INVALID_LISTEN_KEY: Final[int] = -1125

#: HTTP status returned when the caller's region is restricted.
HTTP_REGION_BLOCKED: Final[int] = 451
#: After this many transport failures in a row, log one hint on how to test the route.
TRANSPORT_HINT_AFTER: Final[int] = 8

#: Statuses that mean "the request never reached the matching engine cleanly".
RETRYABLE_STATUS: Final[frozenset[int]] = frozenset({500, 502, 503, 504, 520, 522, 524})

#: Backoff parameters (seconds).
BACKOFF_BASE_SECONDS: Final[float] = 0.5
BACKOFF_CAP_SECONDS: Final[float] = 30.0

#: Hard ceiling on a server-supplied ``Retry-After`` so a hostile/buggy header
#: cannot stall the fast loop for hours.
MAX_RETRY_AFTER_SECONDS: Final[float] = 120.0


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class BinanceError(RuntimeError):
    """Base class for every transport/API failure raised by this module."""


class BinanceCredentialsError(BinanceError):
    """A signed endpoint was called without an API key/secret configured."""


class BinanceNetworkError(BinanceError):
    """The request never produced an HTTP response (timeout, DNS, reset...)."""


class BinanceProtocolError(BinanceError):
    """The server answered with a body that is not the documented JSON shape."""


class RegionBlockedError(BinanceError):
    """HTTP 451: the request was refused because of the caller's region.

    Raised *before* any Binance error code is parsed, because a 451 body is an
    HTML/plain-text WAF page rather than the usual ``{"code","msg"}`` payload.
    """

    def __init__(self, url: str, method: str, body: str = "") -> None:
        self.url = url
        self.method = method
        self.body = body[:500]
        super().__init__(
            f"HTTP 451 region block for {method} {url}: the exchange refuses this "
            "jurisdiction. Check the host/IP the process egresses from."
        )


class BinanceRateLimitError(BinanceError):
    """HTTP 429/418 (rate limit or IP ban).  Carries ``retry_after`` when known."""

    def __init__(self, status_code: int, retry_after: float | None, url: str) -> None:
        self.status_code = status_code
        self.retry_after = retry_after
        self.url = url
        kind = "IP ban (418)" if status_code == 418 else "rate limit (429)"
        super().__init__(
            f"Binance {kind} for {url}; retry_after={retry_after!r}s. "
            "Back off — repeatedly ignoring this escalates to a longer ban."
        )


class BinanceAPIError(BinanceError):
    """A Binance error payload (``{"code": ..., "msg": ...}``)."""

    def __init__(
        self,
        code: int | None,
        msg: str,
        *,
        status_code: int | None = None,
        method: str = "",
        path: str = "",
        payload: Any = None,
    ) -> None:
        self.code = code
        self.msg = msg
        self.status_code = status_code
        self.method = method
        self.path = path
        self.payload = payload
        super().__init__(f"Binance API error code={code} status={status_code} msg={msg!r} ({method} {path})")

    @property
    def is_invalid_timestamp(self) -> bool:
        return self.code == ERR_INVALID_TIMESTAMP


# --------------------------------------------------------------------------
# Signing
# --------------------------------------------------------------------------


def _build_payload(
    params: Mapping[str, Any], *, timestamp_ms: int, recv_window: int | None
) -> str:
    """Form-encode ``params`` plus the signed ``recvWindow``/``timestamp`` tail.

    ``recvWindow`` precedes ``timestamp`` to match the ordering used in Binance's
    own published signed-endpoint examples, which lets the worked example in the
    documentation double as a regression vector.  Binance re-signs the query string
    it receives, so the ordering is free to choose; matching the docs is worth the
    predictability.
    """
    ordered: dict[str, Any] = {k: v for k, v in params.items() if v is not None}
    if recv_window is not None:
        ordered["recvWindow"] = int(recv_window)
    ordered["timestamp"] = int(timestamp_ms)
    return urlencode(ordered)


def build_signed_query(
    secret: str,
    params: Mapping[str, Any],
    *,
    timestamp_ms: int,
    recv_window: int | None = None,
) -> str:
    """Return the exact form-encoded query string, including ``signature``.

    Pure and deterministic: the same inputs always produce the same string, which
    is what makes the signature reproducible in a test.

    Binance's rule (effective 2026-01-15, deviation #2) is that the signature is
    computed over the *percent-encoded* payload, so this function signs the very
    bytes it returns.
    """
    if not secret:
        raise BinanceCredentialsError(
            "BINANCE_API_SECRET is empty; a signed endpoint cannot be called."
        )
    payload = _build_payload(params, timestamp_ms=timestamp_ms, recv_window=recv_window)
    signature = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}&signature={signature}"


def _signature_payload(params: Mapping[str, Any], *, timestamp_ms: int, recv_window: int | None) -> str:
    """The unsigned payload half of :func:`build_signed_query` (for tests/logging)."""
    return _build_payload(params, timestamp_ms=timestamp_ms, recv_window=recv_window)


# --------------------------------------------------------------------------
# Kline bars
# --------------------------------------------------------------------------


@dataclass(slots=True)
class KlineBar:
    """One kline/candlestick, shaped like :class:`neeldesk.db.models.Candle`.

    ``closed`` is derived from the exchange's ``closeTime`` versus the current
    clock (adjusted by the REST time offset), because ``/fapi/v1/klines`` does not
    publish the ``x`` flag that the WebSocket stream carries.
    """

    symbol: str
    timeframe: str
    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal
    trades: int
    taker_buy_volume: Decimal
    taker_buy_quote_volume: Decimal
    closed: bool = False
    raw: list[Any] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "open_time": self.open_time.isoformat(),
            "close_time": self.close_time.isoformat(),
            "open": str(self.open),
            "high": str(self.high),
            "low": str(self.low),
            "close": str(self.close),
            "volume": str(self.volume),
            "quote_volume": str(self.quote_volume),
            "trades": self.trades,
            "taker_buy_volume": str(self.taker_buy_volume),
            "taker_buy_quote_volume": str(self.taker_buy_quote_volume),
            "closed": self.closed,
        }

    def to_candle(self) -> Candle:
        """Convert to the ORM row so it can be upserted without further mapping."""
        return Candle(
            symbol=self.symbol,
            timeframe=self.timeframe,
            open_time=self.open_time,
            close_time=self.close_time,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
            quote_volume=self.quote_volume,
            trades=self.trades,
            taker_buy_volume=self.taker_buy_volume,
            taker_buy_quote_volume=self.taker_buy_quote_volume,
            closed=self.closed,
        )


def _ms_to_dt(value: Any) -> datetime:
    return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)


def _dec(value: Any, default: Decimal = ZERO) -> Decimal:
    """Decimal conversion that never raises on exchange payload oddities."""
    if value is None or value == "":
        return default
    try:
        return to_decimal(value, default)
    except (ValueError, InvalidOperation):  # pragma: no cover - defensive
        return default


def parse_kline(symbol: str, timeframe: str, row: Sequence[Any], *, now_ms: int) -> KlineBar:
    """Parse one ``/fapi/v1/klines`` row (a 12-element array) into a :class:`KlineBar`.

    Field order is fixed by Binance:
    ``[openTime, open, high, low, close, volume, closeTime, quoteVolume,
    trades, takerBuyBaseVolume, takerBuyQuoteVolume, ignore]``.
    """
    if len(row) < 11:
        raise BinanceProtocolError(f"kline row for {symbol} has {len(row)} fields, expected 12")
    close_time_ms = int(row[6])
    return KlineBar(
        symbol=str(row[0]) if isinstance(row[0], str) else symbol,
        timeframe=timeframe,
        open_time=_ms_to_dt(row[0]),
        close_time=_ms_to_dt(close_time_ms),
        open=_dec(row[1]),
        high=_dec(row[2]),
        low=_dec(row[3]),
        close=_dec(row[4]),
        volume=_dec(row[5]),
        quote_volume=_dec(row[7]),
        trades=int(row[8]) if row[8] is not None else 0,
        taker_buy_volume=_dec(row[9]),
        taker_buy_quote_volume=_dec(row[10]),
        closed=now_ms > close_time_ms,
        raw=list(row),
    )


# --------------------------------------------------------------------------
# REST client
# --------------------------------------------------------------------------


class BinanceFuturesRest:
    """Async REST client for Binance USDⓈ-M Futures.

    Parameters
    ----------
    settings:
        Supplies ``binance_rest_url``, the API key/secret and ``recvWindow``.
    guard:
        The host allowlist enforcer.  Defaults to the process-wide
        :func:`neeldesk.exchange.guard.get_guard`.
    client:
        An ``httpx.AsyncClient`` to reuse.  When omitted the client creates and
        owns one, and :meth:`aclose` closes it.
    """

    def __init__(
        self,
        settings: Settings,
        guard: HostGuard | None = None,
        client: httpx.AsyncClient | None = None,
        *,
        max_attempts: int | None = None,
        timeout: float = 10.0,
        sleep: Any = None,
        rng: random.Random | None = None,
    ) -> None:
        self.settings = settings
        self.guard = guard if guard is not None else get_guard()
        if max_attempts is None:
            max_attempts = int(getattr(settings, "binance_rest_max_attempts", DEFAULT_MAX_ATTEMPTS))
        self.max_attempts = max(1, int(max_attempts))
        self.timeout = float(timeout)
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._rng = rng if rng is not None else random.Random()

        self._owns_client = client is None
        self._client = client if client is not None else self._build_client(settings)

        #: Base URL is captured once, from settings, and never overridden by a caller.
        self._base_url = str(settings.binance_rest_url).rstrip("/")
        self._api_key = settings.binance_api_key
        self._secret = settings.binance_api_secret
        self._recv_window = int(settings.binance_recv_window)
        #: Transport failures in a row (reset by any HTTP answer); drives the one-off hint below.
        self._consecutive_transport_failures = 0

        self._time_offset_ms = 0
        self._closed = False

        # Rate-limit telemetry, refreshed from response headers.
        self._used_weight_1m = 0
        self._order_count_10s = 0
        self._order_count_1m = 0
        self._last_response_at: datetime | None = None
        self._last_used_weight_at: datetime | None = None

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def _build_client(self, settings: Settings) -> httpx.AsyncClient:
        """HTTP client with the optional IPv4-only / proxy / connect-timeout network settings."""
        ipv4_only = bool(getattr(settings, "binance_rest_ipv4_only", True))
        proxy = (
            str(getattr(settings, "binance_rest_proxy", "") or "")
            or os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("ALL_PROXY")
            or os.environ.get("all_proxy")
            or None
        )
        connect = float(getattr(settings, "binance_rest_connect_timeout", 20.0) or self.timeout)
        # A custom transport turns off httpx's own env-proxy handling, so the proxy is passed explicitly.
        transport = httpx.AsyncHTTPTransport(
            local_address="0.0.0.0" if ipv4_only else None,  # noqa: S104 - bind choice, not a listener
            proxy=proxy,
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=10,
                keepalive_expiry=float(getattr(settings, "binance_rest_keepalive_seconds", 30.0)),
            ),
        )
        return httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(self.timeout, connect=connect),
            headers={"User-Agent": "neeldesk/1.0 (+binance-usdm)"},
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def time_offset_ms(self) -> int:
        """``server_time - local_time`` in milliseconds (applied to every signature)."""
        return self._time_offset_ms

    @property
    def used_weight_1m(self) -> int:
        """``X-MBX-USED-WEIGHT-1M`` from the most recent response."""
        return self._used_weight_1m

    @property
    def order_count_10s(self) -> int:
        """``X-MBX-ORDER-COUNT-10S`` from the most recent order response."""
        return self._order_count_10s

    @property
    def order_count_1m(self) -> int:
        """``X-MBX-ORDER-COUNT-1M`` from the most recent order response."""
        return self._order_count_1m

    @property
    def last_response_at(self) -> datetime | None:
        return self._last_response_at

    @property
    def is_closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------------
    # URL / guard plumbing
    # ------------------------------------------------------------------

    def _resolve_url(self, path: str) -> str:
        """Join a caller-supplied *path* onto the configured base URL.

        An absolute URL is refused outright: accepting one would let a caller
        sidestep the configured host (and therefore the allowlist).
        """
        if not isinstance(path, str) or not path:
            raise ValueError("path must be a non-empty string such as '/fapi/v1/time'")
        if "://" in path:
            raise ValueError(
                f"refusing absolute URL {path!r}: pass a path such as '/fapi/v1/time'. "
                "The host always comes from BINANCE_REST_URL so the host guard applies."
            )
        if not path.startswith("/"):
            raise ValueError(f"path must start with '/', got {path!r}")
        return f"{self._base_url}{path}"

    def _timestamp_ms(self) -> int:
        return int(time.time() * 1000) + self._time_offset_ms

    def _headers(self, signed: bool, *, form: bool) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if form:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if signed:
            if not self._api_key:
                raise BinanceCredentialsError(
                    "BINANCE_API_KEY is empty; a signed endpoint cannot be called."
                )
            headers["X-MBX-APIKEY"] = self._api_key
        return headers

    def _track_headers(self, headers: Mapping[str, str]) -> None:
        self._last_response_at = datetime.now(tz=UTC)
        used = headers.get("x-mbx-used-weight-1m") or headers.get("X-MBX-USED-WEIGHT-1M")
        if used is not None:
            try:
                self._used_weight_1m = int(used)
                self._last_used_weight_at = self._last_response_at
            except (TypeError, ValueError):  # pragma: no cover - defensive
                pass
        for header, attr in (
            ("x-mbx-order-count-10s", "_order_count_10s"),
            ("x-mbx-order-count-1m", "_order_count_1m"),
        ):
            raw = headers.get(header) or headers.get(header.upper())
            if raw is not None:
                try:
                    setattr(self, attr, int(raw))
                except (TypeError, ValueError):  # pragma: no cover - defensive
                    pass

    # ------------------------------------------------------------------
    # Core request machinery
    # ------------------------------------------------------------------

    def _backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with full jitter, capped."""
        ceiling = min(BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)), BACKOFF_CAP_SECONDS)
        return max(0.0, self._rng.uniform(ceiling / 2.0, ceiling))

    @staticmethod
    def _parse_retry_after(headers: Mapping[str, str]) -> float | None:
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw is None:
            return None
        try:
            value = float(str(raw).strip())
        except (TypeError, ValueError):
            return None
        if value < 0:
            return None
        return min(value, MAX_RETRY_AFTER_SECONDS)

    async def _request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        signed: bool = False,
    ) -> Any:
        """Perform one logical REST call with guard enforcement and retries.

        The guard is consulted on *every* attempt, immediately before the network
        call, so a retry can never bypass it.
        """
        if self._closed:
            raise BinanceError("BinanceFuturesRest is closed; create a new client.")
        method = method.upper()
        url_base = self._resolve_url(path)
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}

        resynced_for_timestamp = False
        last_error: Exception | None = None

        for attempt in range(1, self.max_attempts + 1):
            query, body = self._prepare(method, clean_params, signed)
            url = f"{url_base}?{query}" if (query and method in {"GET", "HEAD"}) else url_base

            # ---- SAFETY LAYER: consulted before every single network write ----
            self.guard.check_rest(url, method)

            headers = self._headers(signed, form=body is not None)
            try:
                response = await self._client.request(
                    method,
                    url,
                    headers=headers,
                    content=body,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = BinanceNetworkError(
                    f"{method} {path} failed at the transport layer: {exc!r}"
                )
                logger.warning(
                    "rest transport error attempt=%s/%s %s %s: %r",
                    attempt,
                    self.max_attempts,
                    method,
                    path,
                    exc,
                )
                self._consecutive_transport_failures += 1
                if (
                    self._consecutive_transport_failures == TRANSPORT_HINT_AFTER
                    or self._consecutive_transport_failures % (TRANSPORT_HINT_AFTER * 10) == 0
                ):
                    logger.warning(
                        "%s has not answered %d requests in a row (%s). If the WebSocket data is "
                        "flowing but REST is not, the path to this host is the problem, not "
                        "NEELDESK: from this same machine run `curl -m 10 -v %s/fapi/v1/time`. "
                        "If that also hangs, check VPN/proxy, DNS, an IPv6 route that does not "
                        "work, the firewall, or whether your network blocks the host.",
                        self._base_url,
                        self._consecutive_transport_failures,
                        type(exc).__name__,
                        self._base_url,
                    )
                if attempt >= self.max_attempts:
                    raise last_error from exc
                await self._sleep(self._backoff_delay(attempt))
                continue

            self._consecutive_transport_failures = 0
            self._track_headers(dict(response.headers))
            status = response.status_code

            if status == HTTP_REGION_BLOCKED:
                raise RegionBlockedError(url_base, method, response.text)

            if status in (429, 418):
                retry_after = self._parse_retry_after(dict(response.headers))
                if attempt >= self.max_attempts:
                    raise BinanceRateLimitError(status, retry_after, url_base)
                delay = retry_after if retry_after is not None else self._backoff_delay(attempt)
                logger.warning(
                    "rest rate limited status=%s %s %s; sleeping %.2fs (attempt %s/%s)",
                    status,
                    method,
                    path,
                    delay,
                    attempt,
                    self.max_attempts,
                )
                await self._sleep(delay)
                continue

            if status in RETRYABLE_STATUS:
                last_error = BinanceAPIError(
                    None,
                    f"HTTP {status} from {method} {path}",
                    status_code=status,
                    method=method,
                    path=path,
                )
                if attempt >= self.max_attempts:
                    raise last_error
                await self._sleep(self._backoff_delay(attempt))
                continue

            if status >= 400:
                error = self._error_from_response(response, method=method, path=path)
                if (
                    isinstance(error, BinanceAPIError)
                    and error.is_invalid_timestamp
                    and not resynced_for_timestamp
                ):
                    # One automatic clock resync, then re-sign and retry.
                    resynced_for_timestamp = True
                    logger.warning("clock skew detected (-1021); resyncing server time")
                    await self.sync_time()
                    continue
                raise error

            if not response.content:
                return None
            try:
                return response.json()
            except (json.JSONDecodeError, ValueError) as exc:
                raise BinanceProtocolError(
                    f"{method} {path} returned a non-JSON body ({status})"
                ) from exc

        # Only reachable if the loop was exhausted without raising.
        raise last_error or BinanceNetworkError(f"{method} {path} exhausted retries")

    def _prepare(
        self, method: str, params: Mapping[str, Any], signed: bool
    ) -> tuple[str, str | None]:
        """Return ``(query_string, body)`` for one attempt.

        Unsigned GETs put everything in the query string.  Signed **writes** put the
        signed form body in the request body so neither the signature nor the API
        secret appears in a URL (Binance requires signed GETs to carry the signature
        in the query string, and a GET cannot hide it in a body).  In both cases the
        ``X-MBX-APIKEY`` header carries the key and the secret itself is only ever
        used as the HMAC key — it is never transmitted in any form.
        """
        if not signed:
            return (urlencode(params) if params else ""), None
        query = build_signed_query(
            self._secret,
            params,
            timestamp_ms=self._timestamp_ms(),
            recv_window=self._recv_window,
        )
        if method in {"GET", "HEAD"}:
            return query, None
        return "", query

    @staticmethod
    def _error_from_response(response: httpx.Response, *, method: str, path: str) -> BinanceError:
        try:
            payload = response.json()
        except Exception:
            payload = None
        if isinstance(payload, dict) and ("code" in payload or "msg" in payload):
            return BinanceAPIError(
                payload.get("code"),
                str(payload.get("msg", "")),
                status_code=response.status_code,
                method=method,
                path=path,
                payload=payload,
            )
        return BinanceAPIError(
            None,
            f"HTTP {response.status_code}: {response.text[:300]}",
            status_code=response.status_code,
            method=method,
            path=path,
            payload=payload,
        )

    # ------------------------------------------------------------------
    # Clock
    # ------------------------------------------------------------------

    async def sync_time(self) -> int:
        """Sync the local clock against ``GET /fapi/v1/time``.

        Returns the new offset in milliseconds.  The round-trip time is halved so
        that the estimate is not systematically biased by network latency.
        """
        t0 = int(time.time() * 1000)
        data = await self._request("GET", "/fapi/v1/time")
        t1 = int(time.time() * 1000)
        if not isinstance(data, dict) or "serverTime" not in data:
            raise BinanceProtocolError(f"/fapi/v1/time returned an unexpected payload: {data!r}")
        server_time = int(data["serverTime"])
        self._time_offset_ms = server_time - (t0 + (t1 - t0) // 2)
        logger.debug("clock synced offset_ms=%s rtt_ms=%s", self._time_offset_ms, t1 - t0)
        return self._time_offset_ms

    async def ping(self) -> Any:
        return await self._request("GET", "/fapi/v1/ping")

    # ------------------------------------------------------------------
    # Public market data
    # ------------------------------------------------------------------

    async def get_server_time(self) -> int:
        data = await self._request("GET", "/fapi/v1/time")
        if not isinstance(data, dict) or "serverTime" not in data:
            raise BinanceProtocolError(f"/fapi/v1/time returned an unexpected payload: {data!r}")
        return int(data["serverTime"])

    async def get_exchange_info_raw(self) -> dict[str, Any]:
        data = await self._request("GET", "/fapi/v1/exchangeInfo")
        if not isinstance(data, dict):
            raise BinanceProtocolError("/fapi/v1/exchangeInfo did not return an object")
        return data

    async def get_exchange_info(self) -> dict[str, SymbolFilters]:
        """Parsed ``symbol -> SymbolFilters`` map (authority for min-order maths)."""
        raw = await self.get_exchange_info_raw()
        result: dict[str, SymbolFilters] = {}
        for entry in raw.get("symbols", []):
            try:
                filters = SymbolFilters.from_exchange_info(entry)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("skipping unparsable exchangeInfo entry: %r", exc)
                continue
            if filters.symbol:
                result[filters.symbol] = filters
        if not result:
            raise BinanceProtocolError("/fapi/v1/exchangeInfo contained no parsable symbols")
        return result

    async def get_symbol_filters(self, symbol: str) -> SymbolFilters:
        filters = await self.get_exchange_info()
        key = symbol.upper()
        if key not in filters:
            raise BinanceAPIError(None, f"symbol {symbol!r} is not present in exchangeInfo")
        return filters[key]

    async def get_klines(
        self,
        symbol: str,
        interval: str,
        *,
        limit: int = MAX_KLINES_LIMIT,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[KlineBar]:
        """One page of ``GET /fapi/v1/klines`` (max :data:`MAX_KLINES_LIMIT`)."""
        if limit < 1 or limit > MAX_KLINES_LIMIT:
            raise ValueError(f"limit must be 1..{MAX_KLINES_LIMIT}, got {limit}")
        params: dict[str, Any] = {"symbol": symbol.upper(), "interval": interval, "limit": limit}
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        rows = await self._request("GET", "/fapi/v1/klines", params)
        if not isinstance(rows, list):
            raise BinanceProtocolError(f"/fapi/v1/klines returned {type(rows).__name__}, expected list")
        now_ms = int(time.time() * 1000) + self._time_offset_ms
        return [parse_kline(symbol.upper(), interval, row, now_ms=now_ms) for row in rows]

    async def iter_klines(
        self,
        symbol: str,
        interval: str,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = MAX_KLINES_LIMIT,
        max_bars: int | None = None,
    ) -> AsyncIterator[list[KlineBar]]:
        """Yield kline pages, walking forward from ``start_time``.

        Pages are 1500 bars by default; each page is emitted as soon as it
        arrives so a caller can stream them into the database.
        """
        cursor = int(start_time) if start_time is not None else None
        emitted = 0
        while True:
            page_limit = limit
            if max_bars is not None:
                remaining = max_bars - emitted
                if remaining <= 0:
                    return
                page_limit = min(page_limit, remaining)
            page = await self.get_klines(
                symbol,
                interval,
                limit=page_limit,
                start_time=cursor,
                end_time=end_time,
            )
            if not page:
                return
            yield page
            emitted += len(page)
            if max_bars is not None and emitted >= max_bars:
                return
            if len(page) < page_limit:
                return
            next_cursor = int(page[-1].open_time.timestamp() * 1000) + 1
            if cursor is not None and next_cursor <= cursor:  # pragma: no cover - defensive
                return
            cursor = next_cursor
            if end_time is not None and cursor > int(end_time):
                return

    async def get_klines_range(
        self,
        symbol: str,
        interval: str,
        start_time: int,
        end_time: int,
        *,
        limit: int = MAX_KLINES_LIMIT,
        max_bars: int | None = None,
    ) -> list[KlineBar]:
        """Every kline in ``[start_time, end_time]`` (ms), paginated at 1500."""
        bars: list[KlineBar] = []
        async for page in self.iter_klines(
            symbol,
            interval,
            start_time=start_time,
            end_time=end_time,
            limit=limit,
            max_bars=max_bars,
        ):
            bars.extend(page)
        return bars

    async def get_continuous_klines(
        self,
        pair: str,
        contract_type: str,
        interval: str,
        *,
        limit: int = MAX_KLINES_LIMIT,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[KlineBar]:
        if limit < 1 or limit > MAX_KLINES_LIMIT:
            raise ValueError(f"limit must be 1..{MAX_KLINES_LIMIT}, got {limit}")
        params: dict[str, Any] = {
            "pair": pair.upper(),
            "contractType": contract_type,
            "interval": interval,
            "limit": limit,
        }
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        rows = await self._request("GET", "/fapi/v1/continuousKlines", params)
        if not isinstance(rows, list):
            raise BinanceProtocolError("/fapi/v1/continuousKlines did not return a list")
        now_ms = int(time.time() * 1000) + self._time_offset_ms
        return [parse_kline(pair.upper(), interval, row, now_ms=now_ms) for row in rows]

    async def get_index_price_klines(
        self,
        pair: str,
        interval: str,
        *,
        limit: int = MAX_KLINES_LIMIT,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[KlineBar]:
        if limit < 1 or limit > MAX_KLINES_LIMIT:
            raise ValueError(f"limit must be 1..{MAX_KLINES_LIMIT}, got {limit}")
        params: dict[str, Any] = {"pair": pair.upper(), "interval": interval, "limit": limit}
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        rows = await self._request("GET", "/fapi/v1/indexPriceKlines", params)
        if not isinstance(rows, list):
            raise BinanceProtocolError("/fapi/v1/indexPriceKlines did not return a list")
        now_ms = int(time.time() * 1000) + self._time_offset_ms
        return [parse_kline(pair.upper(), interval, row, now_ms=now_ms) for row in rows]

    async def get_premium_index(self, symbol: str | None = None) -> Any:
        """``GET /fapi/v1/premiumIndex`` — mark price, index price, funding rate."""
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol.upper()
        return await self._request("GET", "/fapi/v1/premiumIndex", params)

    async def get_funding_rate(
        self,
        symbol: str,
        *,
        limit: int = 500,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"symbol": symbol.upper(), "limit": int(limit)}
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = await self._request("GET", "/fapi/v1/fundingRate", params)
        return data if isinstance(data, list) else []

    async def get_ticker_24hr(self, symbol: str | None = None) -> Any:
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol.upper()
        return await self._request("GET", "/fapi/v1/ticker/24hr", params)

    async def get_depth(self, symbol: str, *, limit: int = 500) -> dict[str, Any]:
        data = await self._request(
            "GET", "/fapi/v1/depth", {"symbol": symbol.upper(), "limit": int(limit)}
        )
        if not isinstance(data, dict):
            raise BinanceProtocolError("/fapi/v1/depth did not return an object")
        return data

    async def get_open_interest(self, symbol: str) -> dict[str, Any]:
        data = await self._request("GET", "/fapi/v1/openInterest", {"symbol": symbol.upper()})
        if not isinstance(data, dict):
            raise BinanceProtocolError("/fapi/v1/openInterest did not return an object")
        return data

    async def get_open_interest_hist(
        self,
        symbol: str,
        period: str,
        *,
        limit: int = 30,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"symbol": symbol.upper(), "period": period, "limit": int(limit)}
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = await self._request("GET", "/futures/data/openInterestHist", params)
        return data if isinstance(data, list) else []

    async def _long_short(self, path: str, symbol: str, period: str, limit: int) -> list[dict[str, Any]]:
        data = await self._request(
            "GET", path, {"symbol": symbol.upper(), "period": period, "limit": int(limit)}
        )
        return data if isinstance(data, list) else []

    async def get_top_long_short_account_ratio(
        self, symbol: str, period: str = "5m", *, limit: int = 30
    ) -> list[dict[str, Any]]:
        return await self._long_short(
            "/futures/data/topLongShortAccountRatio", symbol, period, limit
        )

    async def get_top_long_short_position_ratio(
        self, symbol: str, period: str = "5m", *, limit: int = 30
    ) -> list[dict[str, Any]]:
        return await self._long_short(
            "/futures/data/topLongShortPositionRatio", symbol, period, limit
        )

    async def get_global_long_short_account_ratio(
        self, symbol: str, period: str = "5m", *, limit: int = 30
    ) -> list[dict[str, Any]]:
        return await self._long_short(
            "/futures/data/globalLongShortAccountRatio", symbol, period, limit
        )

    async def get_taker_long_short_ratio(
        self, symbol: str, period: str = "5m", *, limit: int = 30
    ) -> list[dict[str, Any]]:
        return await self._long_short("/futures/data/takerlongshortRatio", symbol, period, limit)

    async def get_leverage_brackets(self, symbol: str | None = None) -> list[LeverageBracket]:
        """``GET /fapi/v1/leverageBracket`` flattened to one row per bracket."""
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol.upper()
        data = await self._request("GET", "/fapi/v1/leverageBracket", params, signed=True)
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise BinanceProtocolError("/fapi/v1/leverageBracket did not return a list")
        brackets: list[LeverageBracket] = []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            sym = str(entry.get("symbol", "")).upper()
            for raw in entry.get("brackets", []) or []:
                if not isinstance(raw, dict):
                    continue
                brackets.append(
                    LeverageBracket(
                        symbol=sym,
                        bracket=int(raw.get("bracket", 0) or 0),
                        initial_leverage=int(raw.get("initialLeverage", 0) or 0),
                        notional_cap=_dec(raw.get("notionalCap")),
                        notional_floor=_dec(raw.get("notionalFloor")),
                        maint_margin_ratio=_dec(raw.get("maintMarginRatio")),
                        cum=_dec(raw.get("cum")),
                    )
                )
        return brackets

    # ------------------------------------------------------------------
    # Account / positions
    # ------------------------------------------------------------------

    async def get_account(self) -> AccountSnapshot:
        data = await self._request("GET", "/fapi/v2/account", signed=True)
        if not isinstance(data, dict):
            raise BinanceProtocolError("/fapi/v2/account did not return an object")
        return AccountSnapshot(
            total_wallet_balance=_dec(data.get("totalWalletBalance")),
            total_unrealized_profit=_dec(data.get("totalUnrealizedProfit")),
            total_margin_balance=_dec(data.get("totalMarginBalance")),
            available_balance=_dec(data.get("availableBalance")),
            total_initial_margin=_dec(data.get("totalInitialMargin")),
            total_maint_margin=_dec(data.get("totalMaintMargin")),
            total_position_initial_margin=_dec(data.get("totalPositionInitialMargin")),
            total_open_order_initial_margin=_dec(data.get("totalOpenOrderInitialMargin")),
            raw=data,
        )

    async def get_balance(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/fapi/v2/balance", signed=True)
        return data if isinstance(data, list) else []

    async def get_positions(self, symbol: str | None = None) -> list[ExchangePosition]:
        """``GET /fapi/v2/positionRisk``.

        V2 (not V3) is used deliberately: V2 returns every symbol including flat
        ones, which reconciliation needs in order to detect a position that has
        vanished since the last snapshot.
        """
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol.upper()
        data = await self._request("GET", "/fapi/v2/positionRisk", params, signed=True)
        if not isinstance(data, list):
            raise BinanceProtocolError("/fapi/v2/positionRisk did not return a list")
        positions: list[ExchangePosition] = []
        for raw in data:
            if not isinstance(raw, dict):
                continue
            positions.append(
                ExchangePosition(
                    symbol=str(raw.get("symbol", "")).upper(),
                    position_side=str(raw.get("positionSide", "BOTH")),
                    quantity=_dec(raw.get("positionAmt")),
                    entry_price=_dec(raw.get("entryPrice")),
                    mark_price=_dec(raw.get("markPrice")),
                    unrealized_pnl=_dec(raw.get("unRealizedProfit")),
                    liquidation_price=_dec(raw.get("liquidationPrice")),
                    leverage=int(float(raw.get("leverage", 0) or 0)),
                    isolated_margin=_dec(raw.get("isolatedMargin")),
                    margin_type=str(raw.get("marginType", "")),
                    raw=raw,
                )
            )
        return positions

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_order(raw: Mapping[str, Any]) -> ExchangeOrder:
        updated: datetime | None = None
        raw_time = raw.get("updateTime") or raw.get("time")
        if isinstance(raw_time, (int, float)) and raw_time:
            updated = _ms_to_dt(raw_time)
        return ExchangeOrder(
            symbol=str(raw.get("symbol", "")).upper(),
            order_id=str(raw.get("orderId", "")),
            client_order_id=str(raw.get("clientOrderId", "")),
            side=str(raw.get("side", "")),
            order_type=str(raw.get("type", "")),
            status=str(raw.get("status", "")),
            quantity=_dec(raw.get("origQty")),
            executed_qty=_dec(raw.get("executedQty")),
            price=_dec(raw.get("price")),
            avg_price=_dec(raw.get("avgPrice")),
            stop_price=_dec(raw.get("stopPrice")),
            reduce_only=bool(raw.get("reduceOnly", False)),
            position_side=str(raw.get("positionSide", "BOTH")),
            updated_at=updated,
            raw=dict(raw),
        )

    @staticmethod
    def _parse_algo_order(raw: Mapping[str, Any]) -> ExchangeAlgoOrder:
        book_time: datetime | None = None
        raw_time = raw.get("bookTime") or raw.get("time")
        if isinstance(raw_time, (int, float)) and raw_time:
            book_time = _ms_to_dt(raw_time)
        quantity = raw.get("quantity", raw.get("origQty"))
        return ExchangeAlgoOrder(
            symbol=str(raw.get("symbol", "")).upper(),
            algo_id=str(raw.get("algoId", "")),
            client_algo_id=str(raw.get("clientAlgoId", "")),
            algo_type=str(raw.get("algoType", "")),
            order_type=str(raw.get("orderType", raw.get("type", ""))),
            side=str(raw.get("side", "")),
            status=str(raw.get("algoStatus", raw.get("status", ""))),
            trigger_price=_dec(raw.get("triggerPrice", raw.get("stopPrice"))),
            working_type=str(raw.get("workingType", "")),
            quantity=_dec(quantity) if quantity not in (None, "") else None,
            close_position=bool(raw.get("closePosition", False)),
            reduce_only=bool(raw.get("reduceOnly", False)),
            position_side=str(raw.get("positionSide", "BOTH")),
            book_time=book_time,
            raw=dict(raw),
        )

    async def get_open_orders(self, symbol: str | None = None) -> list[ExchangeOrder]:
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol.upper()
        data = await self._request("GET", "/fapi/v1/openOrders", params, signed=True)
        if not isinstance(data, list):
            raise BinanceProtocolError("/fapi/v1/openOrders did not return a list")
        return [self._parse_order(raw) for raw in data if isinstance(raw, dict)]

    async def get_all_orders(
        self,
        symbol: str,
        *,
        limit: int = 500,
        start_time: int | None = None,
        end_time: int | None = None,
        order_id: int | None = None,
    ) -> list[ExchangeOrder]:
        params: dict[str, Any] = {"symbol": symbol.upper(), "limit": int(limit)}
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        if order_id is not None:
            params["orderId"] = int(order_id)
        data = await self._request("GET", "/fapi/v1/allOrders", params, signed=True)
        if not isinstance(data, list):
            raise BinanceProtocolError("/fapi/v1/allOrders did not return a list")
        return [self._parse_order(raw) for raw in data if isinstance(raw, dict)]

    async def get_order(
        self,
        symbol: str,
        *,
        order_id: int | str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder:
        if order_id is None and client_order_id is None:
            raise ValueError("get_order requires order_id or client_order_id")
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if order_id is not None:
            params["orderId"] = order_id
        else:
            params["origClientOrderId"] = client_order_id
        data = await self._request("GET", "/fapi/v1/order", params, signed=True)
        if not isinstance(data, dict):
            raise BinanceProtocolError("/fapi/v1/order did not return an object")
        return self._parse_order(data)

    async def get_open_order(
        self,
        symbol: str,
        *,
        order_id: int | str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder:
        """``GET /fapi/v1/openOrder`` — errors with -2013 when the order is gone."""
        if order_id is None and client_order_id is None:
            raise ValueError("get_open_order requires order_id or client_order_id")
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if order_id is not None:
            params["orderId"] = order_id
        else:
            params["origClientOrderId"] = client_order_id
        data = await self._request("GET", "/fapi/v1/openOrder", params, signed=True)
        if not isinstance(data, dict):
            raise BinanceProtocolError("/fapi/v1/openOrder did not return an object")
        return self._parse_order(data)

    async def place_order(self, request: OrderRequest) -> dict[str, Any]:
        """``POST /fapi/v1/order``.  Returns the raw Binance acknowledgement."""
        params = request.to_params()
        logger.info(
            "place_order symbol=%s type=%s side=%s client_id=%s role=%s book=%s",
            request.symbol,
            request.order_type,
            request.side,
            request.client_order_id,
            request.role,
            request.book.value,
        )
        data = await self._request("POST", "/fapi/v1/order", params, signed=True)
        return data if isinstance(data, dict) else {"raw": data}

    async def place_batch_orders(self, requests: Sequence[OrderRequest]) -> list[dict[str, Any]]:
        """``POST /fapi/v1/batchOrders`` (Binance caps a batch at 5 orders)."""
        if not requests:
            raise ValueError("place_batch_orders requires at least one OrderRequest")
        if len(requests) > 5:
            raise ValueError(f"Binance accepts at most 5 orders per batch, got {len(requests)}")
        batch = [req.to_params() for req in requests]
        # Compact JSON: no spaces, so the signed query never depends on how a space is encoded.
        data = await self._request(
            "POST",
            "/fapi/v1/batchOrders",
            {"batchOrders": json.dumps(batch, separators=(",", ":"))},
            signed=True,
        )
        if isinstance(data, list):
            return [item if isinstance(item, dict) else {"raw": item} for item in data]
        return [{"raw": data}]

    async def cancel_order(
        self,
        symbol: str,
        *,
        client_order_id: str | None = None,
        order_id: int | str | None = None,
    ) -> dict[str, Any]:
        if client_order_id is None and order_id is None:
            raise ValueError("cancel_order requires client_order_id or order_id")
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if order_id is not None:
            params["orderId"] = order_id
        else:
            params["origClientOrderId"] = client_order_id
        logger.info("cancel_order symbol=%s client_id=%s order_id=%s", symbol, client_order_id, order_id)
        data = await self._request("DELETE", "/fapi/v1/order", params, signed=True)
        return data if isinstance(data, dict) else {"raw": data}

    async def cancel_batch_orders(
        self,
        symbol: str,
        *,
        order_ids: Iterable[int | str] | None = None,
        client_order_ids: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        if order_ids is None and client_order_ids is None:
            raise ValueError("cancel_batch_orders requires order_ids or client_order_ids")
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if order_ids is not None:
            params["orderIdList"] = json.dumps([int(i) for i in order_ids])
        else:
            params["origClientOrderIdList"] = json.dumps([str(i) for i in client_order_ids or []])
        data = await self._request("DELETE", "/fapi/v1/batchOrders", params, signed=True)
        if isinstance(data, list):
            return [item if isinstance(item, dict) else {"raw": item} for item in data]
        return [{"raw": data}]

    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        data = await self._request(
            "DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol.upper()}, signed=True
        )
        return data if isinstance(data, dict) else {"raw": data}

    # ------------------------------------------------------------------
    # Conditional / algo orders
    # ------------------------------------------------------------------

    async def place_algo_order(self, request: AlgoOrderRequest) -> dict[str, Any]:
        """``POST /fapi/v1/algoOrder`` with ``algoType=CONDITIONAL``."""
        params = request.to_params()
        logger.info(
            "place_algo_order symbol=%s type=%s side=%s client_algo_id=%s role=%s book=%s",
            request.symbol,
            request.order_type,
            request.side,
            request.client_algo_id,
            request.role,
            request.book.value,
        )
        data = await self._request("POST", "/fapi/v1/algoOrder", params, signed=True)
        return data if isinstance(data, dict) else {"raw": data}

    async def get_algo_order(
        self,
        *,
        algo_id: int | str | None = None,
        client_algo_id: str | None = None,
    ) -> ExchangeAlgoOrder:
        if algo_id is None and client_algo_id is None:
            raise ValueError("get_algo_order requires algo_id or client_algo_id")
        params: dict[str, Any] = {}
        if algo_id is not None:
            params["algoId"] = algo_id
        else:
            params["clientAlgoId"] = client_algo_id
        data = await self._request("GET", "/fapi/v1/algoOrder", params, signed=True)
        if not isinstance(data, dict):
            raise BinanceProtocolError("/fapi/v1/algoOrder did not return an object")
        return self._parse_algo_order(data)

    async def get_open_algo_orders(self, symbol: str | None = None) -> list[ExchangeAlgoOrder]:
        """``GET /fapi/v1/openAlgoOrders``.

        The live response wraps the array in ``{"orders": [...]}`` (deviation #4);
        a bare array is also accepted.
        """
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol.upper()
        data = await self._request("GET", "/fapi/v1/openAlgoOrders", params, signed=True)
        items = data.get("orders") if isinstance(data, dict) else data
        if items is None:
            items = []
        if not isinstance(items, list):
            raise BinanceProtocolError("/fapi/v1/openAlgoOrders did not return a list of orders")
        return [self._parse_algo_order(raw) for raw in items if isinstance(raw, dict)]

    async def get_all_algo_orders(
        self,
        *,
        symbol: str | None = None,
        algo_id: int | str | None = None,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 100,
    ) -> list[ExchangeAlgoOrder]:
        params: dict[str, Any] = {"limit": int(limit)}
        if symbol:
            params["symbol"] = symbol.upper()
        if algo_id is not None:
            params["algoId"] = algo_id
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = await self._request("GET", "/fapi/v1/allAlgoOrders", params, signed=True)
        items = data.get("orders") if isinstance(data, dict) else data
        if items is None:
            items = []
        if not isinstance(items, list):
            raise BinanceProtocolError("/fapi/v1/allAlgoOrders did not return a list of orders")
        return [self._parse_algo_order(raw) for raw in items if isinstance(raw, dict)]

    async def cancel_algo_order(
        self,
        symbol: str | None = None,
        *,
        client_algo_id: str | None = None,
        algo_id: int | str | None = None,
    ) -> dict[str, Any]:
        if client_algo_id is None and algo_id is None:
            raise ValueError("cancel_algo_order requires client_algo_id or algo_id")
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol.upper()
        if algo_id is not None:
            params["algoId"] = algo_id
        else:
            params["clientAlgoId"] = client_algo_id
        logger.info("cancel_algo_order symbol=%s client_algo_id=%s algo_id=%s", symbol, client_algo_id, algo_id)
        data = await self._request("DELETE", "/fapi/v1/algoOrder", params, signed=True)
        return data if isinstance(data, dict) else {"raw": data}

    async def cancel_all_algo_orders(self, symbol: str) -> dict[str, Any]:
        data = await self._request(
            "DELETE", "/fapi/v1/algoOpenOrders", {"symbol": symbol.upper()}, signed=True
        )
        return data if isinstance(data, dict) else {"raw": data}

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int) -> dict[str, Any]:
        lev = int(leverage)
        if lev < 1:
            raise ValueError(f"leverage must be >= 1, got {leverage}")
        data = await self._request(
            "POST", "/fapi/v1/leverage", {"symbol": symbol.upper(), "leverage": lev}, signed=True
        )
        return data if isinstance(data, dict) else {"raw": data}

    async def set_margin_type(self, symbol: str, margin_type: str) -> dict[str, Any]:
        normalised = margin_type.strip().upper()
        if normalised not in {"ISOLATED", "CROSSED"}:
            raise ValueError(f"margin_type must be ISOLATED or CROSSED, got {margin_type!r}")
        data = await self._request(
            "POST",
            "/fapi/v1/marginType",
            {"symbol": symbol.upper(), "marginType": normalised},
            signed=True,
        )
        return data if isinstance(data, dict) else {"raw": data}

    async def set_position_mode(self, dual: bool = False) -> dict[str, Any]:
        """``POST /fapi/v1/positionSide/dual``.  NEELDESK runs one-way (``dual=False``)."""
        data = await self._request(
            "POST",
            "/fapi/v1/positionSide/dual",
            {"dualSidePosition": "true" if dual else "false"},
            signed=True,
        )
        return data if isinstance(data, dict) else {"raw": data}

    async def get_position_mode(self) -> dict[str, Any]:
        data = await self._request("GET", "/fapi/v1/positionSide/dual", signed=True)
        return data if isinstance(data, dict) else {"raw": data}

    async def set_position_margin(
        self, symbol: str, amount: Decimal | str, *, add: bool = True, position_side: str | None = None
    ) -> dict[str, Any]:
        """``POST /fapi/v1/positionMargin`` (type 1 = add, 2 = reduce)."""
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "amount": format(to_decimal(amount), "f"),
            "type": 1 if add else 2,
        }
        if position_side:
            params["positionSide"] = position_side
        data = await self._request("POST", "/fapi/v1/positionMargin", params, signed=True)
        return data if isinstance(data, dict) else {"raw": data}

    async def get_position_margin_history(
        self,
        symbol: str,
        *,
        margin_type: int | None = None,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"symbol": symbol.upper(), "limit": int(limit)}
        if margin_type is not None:
            params["type"] = int(margin_type)
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = await self._request("GET", "/fapi/v1/positionMargin/history", params, signed=True)
        return data if isinstance(data, list) else []

    async def get_multi_assets_margin(self) -> dict[str, Any]:
        data = await self._request("GET", "/fapi/v1/multiAssetsMargin", signed=True)
        return data if isinstance(data, dict) else {"raw": data}

    async def set_multi_assets_margin(self, enabled: bool) -> dict[str, Any]:
        data = await self._request(
            "POST",
            "/fapi/v1/multiAssetsMargin",
            {"multiAssetsMargin": "true" if enabled else "false"},
            signed=True,
        )
        return data if isinstance(data, dict) else {"raw": data}

    async def get_commission_rate(self, symbol: str) -> dict[str, Any]:
        data = await self._request(
            "GET", "/fapi/v1/commissionRate", {"symbol": symbol.upper()}, signed=True
        )
        return data if isinstance(data, dict) else {"raw": data}

    # ------------------------------------------------------------------
    # History with pagination
    # ------------------------------------------------------------------

    async def iter_user_trades(
        self,
        symbol: str,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 1000,
        max_items: int | None = None,
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Page ``/fapi/v1/userTrades`` with ``fromId`` (max 1000 per call)."""
        page_limit = max(1, min(int(limit), 1000))
        from_id: int | None = None
        emitted = 0
        while True:
            params: dict[str, Any] = {"symbol": symbol.upper(), "limit": page_limit}
            if from_id is not None:
                params["fromId"] = from_id
            else:
                if start_time is not None:
                    params["startTime"] = int(start_time)
                if end_time is not None:
                    params["endTime"] = int(end_time)
            batch = await self._request("GET", "/fapi/v1/userTrades", params, signed=True)
            if not isinstance(batch, list) or not batch:
                return
            yield batch
            emitted += len(batch)
            if max_items is not None and emitted >= max_items:
                return
            if len(batch) < page_limit:
                return
            try:
                from_id = int(batch[-1]["id"]) + 1
            except (KeyError, TypeError, ValueError):  # pragma: no cover - defensive
                return

    async def get_user_trades_range(
        self,
        symbol: str,
        *,
        start_time: int,
        end_time: int,
        limit: int = 1000,
        max_items: int | None = None,
    ) -> list[dict[str, Any]]:
        trades: list[dict[str, Any]] = []
        async for batch in self.iter_user_trades(
            symbol, start_time=start_time, end_time=end_time, limit=limit, max_items=max_items
        ):
            trades.extend(batch)
        return trades

    async def iter_income(
        self,
        *,
        symbol: str | None = None,
        income_type: str | None = None,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 1000,
        max_items: int | None = None,
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Page ``/fapi/v1/income`` by advancing ``startTime``.

        Binance returns income rows in ascending time order; the cursor moves to
        ``last_time + 1``.  If a full page shares a single timestamp the walk
        stops rather than looping forever on the same window.
        """
        page_limit = max(1, min(int(limit), 1000))
        cursor = int(start_time) if start_time is not None else None
        emitted = 0
        while True:
            params: dict[str, Any] = {"limit": page_limit}
            if symbol:
                params["symbol"] = symbol.upper()
            if income_type:
                params["incomeType"] = income_type
            if cursor is not None:
                params["startTime"] = cursor
            if end_time is not None:
                params["endTime"] = int(end_time)
            batch = await self._request("GET", "/fapi/v1/income", params, signed=True)
            if not isinstance(batch, list) or not batch:
                return
            yield batch
            emitted += len(batch)
            if max_items is not None and emitted >= max_items:
                return
            if len(batch) < page_limit:
                return
            try:
                last_time = int(batch[-1]["time"])
            except (KeyError, TypeError, ValueError):  # pragma: no cover - defensive
                return
            if cursor is not None and last_time < cursor:
                return
            if cursor is not None and last_time == cursor:
                return
            cursor = last_time + 1
            if end_time is not None and cursor > int(end_time):
                return

    async def get_income_range(
        self,
        *,
        symbol: str | None = None,
        income_type: str | None = None,
        start_time: int,
        end_time: int,
        limit: int = 1000,
        max_items: int | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        async for batch in self.iter_income(
            symbol=symbol,
            income_type=income_type,
            start_time=start_time,
            end_time=end_time,
            limit=limit,
            max_items=max_items,
        ):
            rows.extend(batch)
        return rows

    # ------------------------------------------------------------------
    # User data stream (listenKey)
    # ------------------------------------------------------------------

    async def create_listen_key(self) -> str:
        data = await self._request("POST", "/fapi/v1/listenKey", signed=True)
        key = (data or {}).get("listenKey") if isinstance(data, dict) else None
        if not key:
            raise BinanceProtocolError(f"/fapi/v1/listenKey returned no listenKey: {data!r}")
        return str(key)

    async def renew_listen_key(self, listen_key: str) -> dict[str, Any]:
        data = await self._request(
            "PUT", "/fapi/v1/listenKey", {"listenKey": listen_key}, signed=True
        )
        return data if isinstance(data, dict) else {"raw": data}

    async def close_listen_key(self, listen_key: str) -> dict[str, Any]:
        data = await self._request(
            "DELETE", "/fapi/v1/listenKey", {"listenKey": listen_key}, signed=True
        )
        return data if isinstance(data, dict) else {"raw": data}

    # ------------------------------------------------------------------
    # API key permissions
    # ------------------------------------------------------------------

    async def get_api_restrictions(self) -> dict[str, Any]:
        """``GET /sapi/v1/account/apiRestrictions`` — used by ``preflight``.

        **Not available on Binance Futures Demo/Testnet** (see deviation #1): it is
        a Spot (``/sapi``) endpoint, so ``demo-fapi.binance.com`` and
        ``testnet.binancefuture.com`` answer 404/``-2011``.  Callers must treat a
        failure here as "permissions not verifiable on this environment" instead of
        concluding that the key lacks Futures permission.
        """
        data = await self._request("GET", "/sapi/v1/account/apiRestrictions", signed=True)
        return data if isinstance(data, dict) else {"raw": data}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def aclose(self) -> None:
        """Close the underlying HTTP client when this instance owns it."""
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "BinanceFuturesRest":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "BACKOFF_CAP_SECONDS",
    "BinanceAPIError",
    "BinanceCredentialsError",
    "BinanceError",
    "BinanceFuturesRest",
    "BinanceNetworkError",
    "BinanceProtocolError",
    "BinanceRateLimitError",
    "DEFAULT_MAX_ATTEMPTS",
    "ERR_INVALID_LISTEN_KEY",
    "ERR_INVALID_TIMESTAMP",
    "HTTP_REGION_BLOCKED",
    "KlineBar",
    "MAX_HISTORY_WINDOW_MS",
    "MAX_KLINES_LIMIT",
    "RegionBlockedError",
    "build_signed_query",
    "parse_kline",
]
