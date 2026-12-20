"""Routed Binance USDⓈ-M Futures WebSocket manager.

Binance splits the USDⓈ-M WebSocket surface into three *routed* endpoints and
silently drops traffic that is sent to the wrong one (spec section 11,
DECISIONS.md D-07).  ``fstream.binance.com/ws/btcusdt@depth`` keeps working while
``fstream.binance.com/ws/btcusdt@markPrice`` never delivers — a failure that looks
exactly like a quiet market.  This module therefore maintains **three strictly
isolated connections** and refuses to mix them:

===========  =================================================  ==========================
Category     Streams                                            Endpoint
===========  =================================================  ==========================
``public``   ``bookTicker``, ``depth@100ms``, ``depth20@100ms``  ``{ws}/public/ws`` · ``/stream?streams=``
``market``   ``aggTrade``, ``markPrice@1s``, ``kline_<tf>``,     ``{ws}/market/ws`` · ``/stream?streams=``
             ``ticker``, ``forceOrder``
``private``  user data (``listenKey``)                           ``{ws}/private/ws?listenKey=<key>&events=A/B``
===========  =================================================  ==========================

Every subscription is validated twice before a socket opens:
:meth:`neeldesk.exchange.guard.HostGuard.assert_stream_category` proves the stream
belongs to the declared category, and
:meth:`neeldesk.exchange.guard.HostGuard.check_ws` proves the URL host is in the
active environment's allowlist *and* that the URL's routed path agrees with the
declared category.  A mismatch raises
:class:`neeldesk.exchange.guard.WebSocketCategoryError`.

Resilience
----------
* Exponential backoff **with jitter** between reconnects.
* Proactive reconnect before the 24-hour server-side disconnect.
* Protocol-level ping/pong is handled by ``websockets``; a protocol-level ping
  frame is additionally sent every three minutes.  (Binance does **not** accept a
  JSON ``{"method":"PING"}`` message: it replies with a control error and closes
  the socket with code 1008, so none is ever sent.)
* A silence watchdog (default 10 minutes) treats a quiet socket as dead and forces
  a reconnect, so a half-open TCP connection cannot masquerade as a live feed.
* No exception ever escapes into the caller: everything is logged and retried.

VERIFIED STREAM/EVENT CONTRACTS (verified 2026-12-20)
-----------------------------------------------------
* Routed paths ``/public``, ``/market``, ``/private``; ``ws`` mode
  (``/ws/<streamName>``) and ``stream`` mode (``/stream?streams=a/b``) are both
  supported; combined mode wraps payloads as ``{"stream":..., "data":{...}}``.
* ``/private`` user data is ``/private/ws?listenKey=<listenKey>&events=<E1>/<E2>``
  (listenKey is a *query parameter*; events are ``/``-separated).
* ``listenKey`` is valid 60 minutes; ``PUT`` extends it by 60; a dead key answers
  ``-1125``; ``DELETE`` closes the stream.
* Event names: ``bookTicker``, ``depthUpdate``, ``aggTrade``, ``markPriceUpdate``,
  ``kline``, ``24hrTicker``, ``forceOrder``, ``ACCOUNT_UPDATE``,
  ``ORDER_TRADE_UPDATE``, ``ALGO_UPDATE``, ``MARGIN_CALL``, ``listenKeyExpired``.
* ``ALGO_UPDATE`` statuses: ``NEW``, ``CANCELED``, ``TRIGGERING``, ``TRIGGERED``,
  ``FINISHED``, ``REJECTED``, ``EXPIRED``.
* ``CONDITIONAL_ORDER_TRIGGER_REJECT`` was deprecated 2025-12-15; rejections now
  arrive inside ``ALGO_UPDATE``.  It is still parsed defensively if it appears.
* A single connection is limited to 1024 streams and 10 inbound messages/second.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from neeldesk.config import Settings
from neeldesk.events import Event, EventBus, EventKind, event_key
from neeldesk.exchange.guard import HostGuard, WebSocketCategoryError, get_guard
from neeldesk.exchange.models import is_ours, parse_client_id

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

CATEGORIES: Final[tuple[str, ...]] = ("public", "market", "private")

#: Streams this manager knows how to route.  Kept explicit so that a typo in a
#: symbol or stream name fails loudly instead of silently subscribing to nothing.
KNOWN_STREAM_PREFIXES: Final[frozenset[str]] = frozenset(
    {
        "bookTicker",
        "depth",
        "depth20",
        "depth50",
        "aggTrade",
        "markPrice",
        "kline",
        "ticker",
        "miniTicker",
        "forceOrder",
        "contractInfo",
        "compositeIndex",
    }
)

#: User-data event names accepted on the private connection.
PRIVATE_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "ACCOUNT_UPDATE",
        "ORDER_TRADE_UPDATE",
        "ALGO_UPDATE",
        "MARGIN_CALL",
        "ACCOUNT_CONFIG_UPDATE",
        "STRATEGY_UPDATE",
        "GRID_UPDATE",
        "CONDITIONAL_ORDER_TRIGGER_REJECT",
        "TRADE_LITE",
        "listenKeyExpired",
    }
)

#: Binance event name -> NEELDESK :class:`~neeldesk.events.EventKind`.
EVENT_KIND_MAP: Final[dict[str, EventKind]] = {
    "bookTicker": EventKind.BOOK_TICKER,
    "depthUpdate": EventKind.DEPTH,
    "depth": EventKind.DEPTH,
    "aggTrade": EventKind.AGG_TRADE,
    "markPriceUpdate": EventKind.MARK_PRICE,
    "markPrice": EventKind.MARK_PRICE,
    "kline": EventKind.KLINE,
    "24hrTicker": EventKind.TICKER,
    "24hrMiniTicker": EventKind.TICKER,
    "forceOrder": EventKind.FORCE_ORDER,
    "ORDER_TRADE_UPDATE": EventKind.ORDER_TRADE_UPDATE,
    "ALGO_UPDATE": EventKind.ALGO_UPDATE,
    "ACCOUNT_UPDATE": EventKind.ACCOUNT_UPDATE,
    "MARGIN_CALL": EventKind.MARGIN_CALL,
}

#: Application-level ping cadence (the server pings every 3 minutes).
DEFAULT_PING_INTERVAL_SECONDS: Final[float] = 180.0
#: ``listenKey`` renewal cadence; the key itself lives 60 minutes.
DEFAULT_LISTEN_KEY_RENEW_SECONDS: Final[float] = 30 * 60.0
#: A socket that has produced no frame for this long is considered dead.
DEFAULT_MAX_SILENCE_SECONDS: Final[float] = 10 * 60.0
#: Binance disconnects every connection at the 24-hour mark; reconnect before it.
DEFAULT_CONNECTION_TTL_SECONDS: Final[float] = 23.5 * 60 * 60.0

#: Reconnect backoff.
RECONNECT_BASE_SECONDS: Final[float] = 1.0
RECONNECT_CAP_SECONDS: Final[float] = 60.0

#: Binance allows at most 1024 streams per connection.
MAX_STREAMS_PER_CONNECTION: Final[int] = 1024


class WebSocketFeedError(RuntimeError):
    """A feed-level failure that forces a reconnect (never surfaced to callers)."""


class ListenKeyExpiredError(WebSocketFeedError):
    """The server told us the ``listenKey`` expired; the key must be recreated."""


# --------------------------------------------------------------------------
# Feed health
# --------------------------------------------------------------------------


@dataclass(slots=True)
class FeedStatus:
    """Per-category feed health, exposed to the API and the fast loop."""

    category: str
    connected: bool = False
    last_message_at: datetime | None = None
    latency_ms: int | None = None
    messages: int = 0
    reconnects: int = 0
    age_seconds: float = 0.0
    stale: bool = True
    #: Diagnostics that are useful in the UI/logs but not part of the API shape.
    errors: int = 0
    last_error: str | None = None
    connected_since: datetime | None = None
    streams: int = 0

    def refresh(self, *, max_age_seconds: float, now: datetime | None = None) -> "FeedStatus":
        """Recompute ``age_seconds``/``stale`` against the configured max age."""
        now = now or datetime.now(tz=UTC)
        if self.last_message_at is None:
            self.age_seconds = float("inf") if self.connected else 0.0
            self.stale = True
            return self
        self.age_seconds = max(0.0, (now - self.last_message_at).total_seconds())
        self.stale = self.age_seconds > max_age_seconds
        return self

    def as_dict(self, *, max_age_seconds: float, now: datetime | None = None) -> dict[str, Any]:
        """Shape required by ``GET /api/status`` → ``feeds``."""
        self.refresh(max_age_seconds=max_age_seconds, now=now)
        return {
            "connected": self.connected,
            "latency_ms": self.latency_ms,
            "age_seconds": round(self.age_seconds, 3) if self.age_seconds != float("inf") else None,
            "stale": self.stale,
            "messages": self.messages,
            "reconnects": self.reconnects,
        }

    def as_snapshot(self, *, max_age_seconds: float, now: datetime | None = None) -> dict[str, Any]:
        """Fuller shape for the settings/diagnostics panel."""
        data = self.as_dict(max_age_seconds=max_age_seconds, now=now)
        data.update(
            {
                "category": self.category,
                "errors": self.errors,
                "last_error": self.last_error,
                "streams": self.streams,
                "last_message_at": self.last_message_at.isoformat() if self.last_message_at else None,
                "connected_since": self.connected_since.isoformat() if self.connected_since else None,
            }
        )
        return data


# --------------------------------------------------------------------------
# Payload helpers
# --------------------------------------------------------------------------


def unwrap_payload(message: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(payload, stream_name)`` from a raw or combined frame.

    Combined mode wraps the payload as ``{"stream": "...", "data": {...}}``; raw
    mode sends the payload directly.  Control replies (``{"result": null}``) yield
    ``(None, None)``.
    """
    if not isinstance(message, dict):
        return None, None
    if "data" in message and isinstance(message["data"], dict):
        return message["data"], message.get("stream")
    if "e" in message or "k" in message:
        return message, None
    return None, None


def event_kind_for(payload: Mapping[str, Any]) -> EventKind | None:
    """Map a Binance payload to a NEELDESK :class:`EventKind`."""
    name = payload.get("e")
    if not isinstance(name, str):
        return None
    return EVENT_KIND_MAP.get(name)


def _ms_to_datetime(value: Any) -> datetime | None:
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError):  # pragma: no cover - defensive
        return None


def build_event_key(kind: EventKind, payload: Mapping[str, Any], symbol: str | None) -> str:
    """Build an idempotency key that is unique per logical exchange event.

    Uses the exchange's own monotonic identifier for each stream family so that a
    reconnect replay or an at-least-once redelivery is recognised as a duplicate
    by :class:`neeldesk.events.EventDeduplicator`.
    """
    if kind is EventKind.BOOK_TICKER:
        return event_key("bookTicker", symbol, payload.get("u"))
    if kind is EventKind.DEPTH:
        return event_key("depth", symbol, payload.get("u"))
    if kind is EventKind.AGG_TRADE:
        return event_key("aggTrade", symbol, payload.get("a"))
    if kind is EventKind.MARK_PRICE:
        return event_key("markPrice", symbol, payload.get("E"), payload.get("p"))
    if kind is EventKind.TICKER:
        return event_key("ticker", symbol, payload.get("E"), payload.get("c"))
    if kind is EventKind.FORCE_ORDER:
        order = payload.get("o") if isinstance(payload.get("o"), dict) else {}
        return event_key("forceOrder", order.get("s", symbol), order.get("T"), order.get("q"))
    if kind is EventKind.KLINE:
        kline = payload.get("k") if isinstance(payload.get("k"), dict) else {}
        return event_key("kline", kline.get("s", symbol), kline.get("t"), kline.get("x"))
    if kind is EventKind.CANDLE_CLOSED:
        kline = payload.get("k") if isinstance(payload.get("k"), dict) else {}
        return event_key(kline.get("s", symbol), kline.get("i"), kline.get("t"), "closed")
    if kind is EventKind.ORDER_TRADE_UPDATE:
        order = payload.get("o") if isinstance(payload.get("o"), dict) else {}
        return event_key("ORDER_TRADE_UPDATE", order.get("s", symbol), order.get("t"), payload.get("T"), payload.get("E"))
    if kind is EventKind.ALGO_UPDATE:
        algo = payload.get("o") if isinstance(payload.get("o"), dict) else payload
        client_algo = algo.get("caid", algo.get("caId"))
        return event_key("ALGO_UPDATE", algo.get("s", symbol), algo.get("aid"), client_algo, payload.get("E"))
    if kind is EventKind.ACCOUNT_UPDATE:
        return event_key("ACCOUNT_UPDATE", payload.get("T"), payload.get("E"))
    if kind is EventKind.MARGIN_CALL:
        return event_key("MARGIN_CALL", payload.get("T"), payload.get("E"))
    return event_key(kind.value, symbol, payload.get("E"))


def _symbol_from_payload(payload: Mapping[str, Any], stream: str | None) -> str | None:
    symbol = payload.get("s")
    if isinstance(symbol, str) and symbol:
        return symbol.upper()
    kline = payload.get("k")
    if isinstance(kline, dict) and isinstance(kline.get("s"), str):
        return str(kline["s"]).upper()
    order = payload.get("o")
    if isinstance(order, dict) and isinstance(order.get("s"), str):
        return str(order["s"]).upper()
    if stream:
        head = stream.split("@", 1)[0]
        if head and not head.startswith("!"):
            return head.upper()
    return None


# --------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------


def stream_type_token(stream: str) -> str:
    """Reduce a full stream name to its bare stream type.

    ``btcusdt@bookTicker`` -> ``bookTicker``; ``btcusdt@depth@100ms`` -> ``depth``;
    ``btcusdt@kline_15m`` -> ``kline``; ``!bookTicker`` -> ``bookTicker``.
    """
    name = stream.strip()
    if "@" in name:
        name = name.split("@", 1)[1]
    else:
        name = name.lstrip("!")
    return name.split("@", 1)[0].split("_", 1)[0]


def guard_category_token(stream: str) -> str:
    """Reduce a full stream name to the token the host guard classifies on.

    Binance names streams ``<symbol>@<streamType>`` (``btcusdt@bookTicker``),
    ``<symbol>@<streamType>@<speed>`` (``btcusdt@markPrice@1s``) or
    ``<symbol>@<streamType>_<interval>`` (``btcusdt@kline_15m``), while
    :data:`neeldesk.exchange.guard.STREAM_CATEGORY` is keyed on the *stream type*
    alone.  The guard's ``required_category`` splits on the **first** ``@``, so
    handing it a full name would reduce ``btcusdt@bookTicker`` to ``btcusdt``, miss
    the lookup table and fall back to the ``market`` default — misrouting every
    public stream.  Handing it ``bookTicker`` instead makes the guard's own split
    land on the key it expects.

    The interval suffix is stripped for the kline families so they classify
    explicitly rather than by falling through to the default.  User-data event
    names (``ACCOUNT_UPDATE``, ...) contain no ``@`` and are returned unchanged.
    """
    name = stream.strip()
    if not name:
        return name
    if "@" in name:
        token = name.split("@", 1)[1]
    else:
        token = name.lstrip("!")
    if token.startswith("kline_"):
        return "kline"
    if token.startswith("continuousKline_"):
        return "continuousKline"
    return token


def normalise_stream_name(stream: str) -> str:
    """Canonicalise a stream name for the wire.

    Only the **symbol** may be lowercased.  Binance's stream *type* is
    case-sensitive and a lowercased type is accepted at subscribe time but silently
    delivers **no data** — verified live on 2026-12-20::

        wss://fstream.binancefuture.com/market/ws/btcusdt@markprice@1s  -> 0 frames
        wss://fstream.binancefuture.com/market/ws/btcusdt@markPrice@1s  -> markPriceUpdate

    So ``BTCUSDT@markPrice@1s`` becomes ``btcusdt@markPrice@1s`` while the type
    suffix passes through untouched.  All-market streams (``!bookTicker``,
    ``!markPrice@arr@1s``) have no symbol to normalise and are returned verbatim —
    their type casing matters just as much and was verified live on the same date.
    """
    name = stream.strip()
    if not name or name.startswith("!"):
        return name
    if "@" not in name:
        return name.lower()
    symbol, _, rest = name.partition("@")
    return f"{symbol.lower()}@{rest}"


class RoutedWebSocketManager:
    """Three strictly isolated WebSocket connections with automatic recovery.

    Parameters
    ----------
    settings:
        Supplies ``binance_ws_url``, ``max_data_age_seconds`` and ``instance_id``.
    guard:
        Host/category enforcer; defaults to the process-wide guard.
    bus:
        :class:`~neeldesk.events.EventBus` to publish onto.  When omitted, events
        go to ``queue`` instead (or are counted only, if neither is given).
    queue:
        An ``asyncio.Queue[Event]`` alternative to ``bus``.
    rest:
        A :class:`~neeldesk.exchange.rest.BinanceFuturesRest` used for the
        ``listenKey`` lifecycle and for the clock offset that calibrates
        ``latency_ms``.  Required only for the ``private`` category.
    """

    def __init__(
        self,
        settings: Settings,
        guard: HostGuard | None = None,
        *,
        bus: EventBus | None = None,
        queue: "asyncio.Queue[Event] | None" = None,
        rest: Any = None,
        ping_interval_seconds: float = DEFAULT_PING_INTERVAL_SECONDS,
        listen_key_renew_seconds: float = DEFAULT_LISTEN_KEY_RENEW_SECONDS,
        max_silence_seconds: float = DEFAULT_MAX_SILENCE_SECONDS,
        connection_ttl_seconds: float = DEFAULT_CONNECTION_TTL_SECONDS,
        connect: Callable[..., Any] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.settings = settings
        self.guard = guard if guard is not None else get_guard()
        self.bus = bus
        self.queue = queue
        self.rest = rest

        self.ping_interval_seconds = float(ping_interval_seconds)
        self.listen_key_renew_seconds = float(listen_key_renew_seconds)
        self.max_silence_seconds = float(max_silence_seconds)
        self.connection_ttl_seconds = float(connection_ttl_seconds)
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._rng = rng if rng is not None else random.Random()

        if connect is None:
            from websockets.asyncio.client import connect as _connect

            self._connect_factory: Callable[..., Any] = _connect
        else:
            self._connect_factory = connect

        self._base_url = str(settings.binance_ws_url).rstrip("/")
        self._max_data_age = float(settings.max_data_age_seconds)

        self._streams: dict[str, list[str]] = {category: [] for category in CATEGORIES}
        self._status: dict[str, FeedStatus] = {
            category: FeedStatus(category=category) for category in CATEGORIES
        }
        self._connections: dict[str, Any] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._listen_key: str | None = None
        self._running = False
        self._stopping = False
        self._request_id = 0
        self._lock = asyncio.Lock()
        #: Fire-and-forget control frames (live SUBSCRIBE/UNSUBSCRIBE).
        self._aux_tasks: set[asyncio.Task[Any]] = set()
        #: ``time.monotonic()`` of the most recent frame, per category.
        self._last_frame_monotonic: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def listen_key(self) -> str | None:
        return self._listen_key

    @property
    def is_running(self) -> bool:
        return self._running

    def streams(self, category: str) -> list[str]:
        return list(self._streams[self._normalise_category(category)])

    def is_connected(self, category: str) -> bool:
        return self._status[self._normalise_category(category)].connected

    def feed_status(self) -> dict[str, FeedStatus]:
        """Live :class:`FeedStatus` per category, refreshed against the clock."""
        now = datetime.now(tz=UTC)
        for status in self._status.values():
            status.refresh(max_age_seconds=self._max_data_age, now=now)
        return dict(self._status)

    def snapshot(self) -> dict[str, Any]:
        """API-ready feed snapshot (``GET /api/status`` → ``feeds``)."""
        now = datetime.now(tz=UTC)
        feeds = {
            category: status.as_snapshot(max_age_seconds=self._max_data_age, now=now)
            for category, status in self._status.items()
        }
        return {
            "as_of": now.isoformat(),
            "feeds": feeds,
            "listen_key_present": self._listen_key is not None,
            "running": self._running,
            "streams": {category: list(items) for category, items in self._streams.items()},
        }

    # ------------------------------------------------------------------
    # Subscription bookkeeping (synchronous validation)
    # ------------------------------------------------------------------

    @staticmethod
    def _normalise_category(category: str) -> str:
        normalised = (category or "").strip().lower()
        if normalised not in CATEGORIES:
            raise WebSocketCategoryError(
                f"unknown WebSocket category {category!r}; expected one of {CATEGORIES}"
            )
        return normalised

    def validate_subscription(self, category: str, streams: Iterable[str]) -> list[str]:
        """Validate and normalise a subscription; raises before any network use.

        Two independent checks per stream:

        1. the category name itself must be one of the three routed categories;
        2. the stream must belong to that category according to
           :data:`neeldesk.exchange.guard.STREAM_CATEGORY`.

        Mixing a ``market`` stream into the ``public`` connection therefore raises
        :class:`WebSocketCategoryError` here, long before a socket exists.
        """
        normalised = self._normalise_category(category)
        validated: list[str] = []
        for raw in streams:
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError(f"stream names must be non-empty strings, got {raw!r}")
            name = raw.strip()
            # Category check first: it is the safety-critical one.  The guard is
            # handed the stream *type* token because that is what its lookup table
            # is keyed on (see guard_category_token).
            self.guard.assert_stream_category(guard_category_token(name), normalised)
            self._assert_stream_known(name, normalised)
            # Only the symbol is lowercased; the stream type is case-sensitive and
            # a lowercased type silently delivers nothing (see normalise_stream_name).
            validated.append(name if normalised == "private" else normalise_stream_name(name))
        return validated

    @staticmethod
    def _assert_stream_known(stream: str, category: str) -> None:
        """Reject stream names this manager cannot route.

        Failing loudly matters here: a mistyped stream subscribes successfully but
        never delivers data, which is indistinguishable from a dead feed.
        """
        if category == "private":
            if stream in PRIVATE_EVENTS:
                return
            # Private connections are driven by the listenKey; allow the
            # documented event filter names only.
            raise WebSocketCategoryError(
                f"{stream!r} is not a user-data event; the private connection carries "
                f"{sorted(PRIVATE_EVENTS)}"
            )
        if "@" not in stream:
            # All-market streams such as ``!bookTicker`` carry no ``@``.
            if stream.startswith("!") and stream.lstrip("!").split("_", 1)[0] in KNOWN_STREAM_PREFIXES:
                return
            raise ValueError(
                f"unknown stream {stream!r}: expected '<symbol>@{sorted(KNOWN_STREAM_PREFIXES)}'"
            )
        base = stream_type_token(stream)
        if base in KNOWN_STREAM_PREFIXES:
            return
        raise ValueError(
            f"unknown stream {stream!r}: expected '<symbol>@{sorted(KNOWN_STREAM_PREFIXES)}'"
        )

    def subscribe(self, category: str, streams: Iterable[str]) -> list[str]:
        """Add streams to a category.  Returns the newly added names.

        Raises :class:`WebSocketCategoryError` when a stream belongs to another
        category, and :class:`ValueError` for an unknown stream name.
        """
        normalised = self._normalise_category(category)
        validated = self.validate_subscription(normalised, streams)
        added: list[str] = []
        for name in validated:
            if name not in self._streams[normalised]:
                self._streams[normalised].append(name)
                added.append(name)
        if len(self._streams[normalised]) > MAX_STREAMS_PER_CONNECTION:
            raise ValueError(
                f"category {normalised!r} would exceed Binance's "
                f"{MAX_STREAMS_PER_CONNECTION}-stream connection limit"
            )
        self._status[normalised].streams = len(self._streams[normalised])
        if added and self.is_connected(normalised):
            # Push the addition onto the live socket without dropping it.
            self._schedule_live_subscribe(normalised, added)
        return added

    def unsubscribe(self, category: str, streams: Iterable[str]) -> list[str]:
        """Remove streams from a category.  Returns the names actually removed."""
        normalised = self._normalise_category(category)
        targets = [s.strip() for s in streams if isinstance(s, str) and s.strip()]
        removed: list[str] = []
        for name in targets:
            for candidate in list(self._streams[normalised]):
                if candidate.lower() == name.lower():
                    self._streams[normalised].remove(candidate)
                    removed.append(candidate)
                    break
        self._status[normalised].streams = len(self._streams[normalised])
        if removed and self.is_connected(normalised):
            self._schedule_live_unsubscribe(normalised, removed)
        return removed

    def _schedule_live_subscribe(self, category: str, streams: Sequence[str]) -> None:
        task = asyncio.create_task(self._send_control(category, "SUBSCRIBE", list(streams)))
        self._track_aux(task)

    def _schedule_live_unsubscribe(self, category: str, streams: Sequence[str]) -> None:
        task = asyncio.create_task(self._send_control(category, "UNSUBSCRIBE", list(streams)))
        self._track_aux(task)

    def _track_aux(self, task: "asyncio.Task[Any]") -> None:
        self._aux_tasks.add(task)
        task.add_done_callback(self._aux_tasks.discard)

    async def _send_control(self, category: str, method: str, streams: Sequence[str]) -> None:
        connection = self._connections.get(category)
        if connection is None:
            return
        self._request_id += 1
        frame = {"method": method, "params": list(streams), "id": self._request_id}
        try:
            await connection.send(json.dumps(frame))
        except Exception as exc:  # pragma: no cover - socket churn
            logger.warning("live %s failed on %s: %r", method, category, exc)

    # ------------------------------------------------------------------
    # URL construction (always guard-checked before use)
    # ------------------------------------------------------------------

    def build_url(self, category: str) -> str:
        """Build the routed URL for a category and validate it with the guard."""
        normalised = self._normalise_category(category)
        if normalised == "private":
            if not self._listen_key:
                raise WebSocketFeedError("no listenKey available for the private connection")
            # Official routed format (Important WebSocket Change Notice):
            # ``/private/ws?listenKey=<key>&events=<E1>/<E2>`` - the listenKey is a
            # query parameter, not a path segment.
            url = f"{self._base_url}/private/ws?listenKey={self._listen_key}"
            events = "/".join(self._streams["private"])
            if events:
                url += f"&events={events}"
        else:
            active = self._streams[normalised]
            if not active:
                raise WebSocketFeedError(f"no streams subscribed for category {normalised!r}")
            if len(active) == 1:
                url = f"{self._base_url}/{normalised}/ws/{active[0]}"
            else:
                url = f"{self._base_url}/{normalised}/stream?streams={'/'.join(active)}"
        # Guard first, always: host allowlist AND routed-path agreement.
        self.guard.check_ws(url, normalised)
        return url

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start one supervised task per category that has subscriptions."""
        if self._running:
            return
        self._stopping = False
        self._running = True
        for category in CATEGORIES:
            if category == "private" and not self._private_requested():
                continue
            if category != "private" and not self._streams[category]:
                continue
            self._tasks[category] = asyncio.create_task(
                self._supervise(category), name=f"neeldesk-ws-{category}"
            )
        logger.info(
            "websocket manager started categories=%s",
            sorted(self._tasks),
        )

    def _private_requested(self) -> bool:
        return bool(self._streams["private"]) or self._listen_key is not None

    async def stop(self) -> None:
        """Graceful shutdown: cancel tasks, close sockets, delete the listenKey."""
        self._stopping = True
        self._running = False
        for task in list(self._tasks.values()):
            task.cancel()
        for task in list(self._tasks.values()):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        for task in list(self._aux_tasks):
            task.cancel()
        self._aux_tasks.clear()

        for category, connection in list(self._connections.items()):
            with contextlib.suppress(Exception):
                await connection.close()
            self._status[category].connected = False
        self._connections.clear()

        await self._release_listen_key()
        logger.info("websocket manager stopped")

    async def __aenter__(self) -> "RoutedWebSocketManager":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.stop()

    # ------------------------------------------------------------------
    # Supervision / reconnection
    # ------------------------------------------------------------------

    def _backoff_delay(self, attempt: int) -> float:
        ceiling = min(RECONNECT_BASE_SECONDS * (2 ** max(0, attempt - 1)), RECONNECT_CAP_SECONDS)
        return max(0.0, self._rng.uniform(ceiling / 2.0, ceiling))

    async def _supervise(self, category: str) -> None:
        """Keep one category connected forever.  Never raises to the caller."""
        attempt = 0
        status = self._status[category]
        while not self._stopping:
            try:
                await self._run_connection(category)
                attempt = 0
            except asyncio.CancelledError:
                raise
            except ListenKeyExpiredError:
                attempt = 0
                logger.warning("listenKey expired on %s; recreating", category)
                self._listen_key = None
                await self._release_listen_key(skip_errors=True)
            except Exception as exc:
                status.errors += 1
                status.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("ws %s connection ended: %r", category, exc)
            finally:
                status.connected = False
                self._connections.pop(category, None)

            if self._stopping:
                break
            attempt += 1
            status.reconnects += 1
            delay = self._backoff_delay(attempt)
            logger.info(
                "ws %s reconnecting in %.2fs (attempt %s, total reconnects %s)",
                category,
                delay,
                attempt,
                status.reconnects,
            )
            try:
                await self._sleep(delay)
            except asyncio.CancelledError:
                raise

    async def _run_connection(self, category: str) -> None:
        """Open one connection and pump it until it fails or the TTL expires."""
        if category == "private":
            await self._ensure_listen_key()
        url = self.build_url(category)
        logger.info("ws %s connecting", category)
        connection = await self._connect_factory(
            url,
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
            max_queue=1024,
        )
        self._connections[category] = connection
        status = self._status[category]
        status.connected = True
        status.connected_since = datetime.now(tz=UTC)
        status.last_error = None
        logger.info("ws %s connected", category)

        aux: list[asyncio.Task[None]] = [
            asyncio.create_task(self._heartbeat(category, connection)),
            asyncio.create_task(self._watchdog(category, connection)),
        ]
        if category == "private":
            aux.append(asyncio.create_task(self._renew_listen_key(connection)))
        try:
            await self._pump(category, connection)
        finally:
            for task in aux:
                task.cancel()
            for task in aux:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _pump(self, category: str, connection: Any) -> None:
        """Consume frames until the socket closes or a fatal condition appears."""
        async for raw in connection:
            self._on_frame(category, raw)

    def _on_frame(self, category: str, raw: Any) -> None:
        """Decode one frame, update health, and publish any resulting events."""
        status = self._status[category]
        self._last_frame_monotonic[category] = time.monotonic()

        try:
            message = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        except (json.JSONDecodeError, UnicodeDecodeError):
            logger.warning("ws %s received undecodable frame", category)
            return

        if not isinstance(message, dict):
            return

        # Control replies: {"result": null, "id": N} from PING/SUBSCRIBE.
        if "result" in message and "e" not in message and "data" not in message:
            return
        if "error" in message and "e" not in message:
            logger.warning("ws %s control error: %s", category, message.get("error"))
            return

        payload, stream = unwrap_payload(message)
        if payload is None:
            return

        event_name = payload.get("e")
        if event_name == "listenKeyExpired":
            raise ListenKeyExpiredError("server reported listenKeyExpired")

        kind = event_kind_for(payload)
        if kind is None:
            logger.debug("ws %s ignoring unhandled event %r", category, event_name)
            return

        symbol = _symbol_from_payload(payload, stream)
        event_time = _ms_to_datetime(payload.get("E"))
        now = datetime.now(tz=UTC)
        at = event_time or now

        # Health: latency from the exchange's own event time, corrected by the
        # REST clock offset when one is available.
        offset_ms = int(getattr(self.rest, "time_offset_ms", 0) or 0)
        if event_time is not None:
            server_now_ms = int(now.timestamp() * 1000) + offset_ms
            status.latency_ms = max(0, server_now_ms - int(event_time.timestamp() * 1000))
        status.last_message_at = now
        status.messages += 1
        status.streams = len(self._streams[category]) or status.streams

        book = self._book_from_client_id(payload)
        self._emit(
            Event(
                kind=kind,
                payload=payload,
                symbol=symbol,
                book=book,
                at=at,
                key=build_event_key(kind, payload, symbol),
                source=category,
            )
        )

        # A closed kline additionally synthesises CANDLE_CLOSED, which is what the
        # setup detectors and the slow loop trigger on (spec section 5).
        if kind is EventKind.KLINE:
            kline = payload.get("k")
            if isinstance(kline, dict) and kline.get("x") is True:
                closed_symbol = str(kline.get("s") or symbol or "").upper() or None
                timeframe = kline.get("i")
                start_time = kline.get("t")
                self._emit(
                    Event(
                        kind=EventKind.CANDLE_CLOSED,
                        payload=payload,
                        symbol=closed_symbol,
                        book=None,
                        at=at,
                        key=event_key(closed_symbol, timeframe, start_time, "closed"),
                        source=category,
                    )
                )

    def _book_from_client_id(self, payload: Mapping[str, Any]) -> str | None:
        """Derive the NEELDESK book from a recognisable client order/algo ID."""
        order = payload.get("o")
        candidate: str | None = None
        if isinstance(order, dict):
            for field_name in ("c", "caid", "caId", "clientAlgoId", "C"):
                value = order.get(field_name)
                if isinstance(value, str) and value:
                    candidate = value
                    break
        if candidate is None:
            return None
        if not is_ours(candidate, self.settings.instance_id):
            return None
        parsed = parse_client_id(candidate)
        if parsed is None:
            return None
        return "PAPER" if parsed["book"] == "P" else "LIVE"

    def _emit(self, event: Event) -> None:
        """Publish onto the bus or queue.  Never raises into the feed loop."""
        try:
            if self.bus is not None:
                self.bus.publish(event)
                return
            if self.queue is not None:
                try:
                    self.queue.put_nowait(event)
                except asyncio.QueueFull:  # pragma: no cover - backpressure
                    logger.warning("event queue full; dropping %s", event.kind.value)
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("failed to publish %s: %r", event.kind.value, exc)

    # ------------------------------------------------------------------
    # Auxiliary tasks
    # ------------------------------------------------------------------

    async def _heartbeat(self, category: str, connection: Any) -> None:
        """Send a protocol-level ping every ``ping_interval_seconds``.

        ``websockets`` already answers the server's pings and pings on its own; this
        extra frame keeps intermediaries from idling the socket out.  It is a real
        WebSocket ping frame, *not* a JSON message: Binance rejects a
        ``{"method": "PING"}`` text frame with "unknown variant `PING`" and then
        closes the connection (1008 Invalid request), which made every feed
        reconnect after the first interval.
        """
        while True:
            await self._sleep(self.ping_interval_seconds)
            try:
                waiter = await connection.ping()
            except Exception as exc:
                logger.debug("ws %s ping failed: %r", category, exc)
                return
            # Nobody awaits the pong; consume its result so a socket that closes
            # first does not log "exception was never retrieved".
            add_done_callback = getattr(waiter, "add_done_callback", None)
            if add_done_callback is not None:
                add_done_callback(lambda fut: fut.cancelled() or fut.exception())

    async def _watchdog(self, category: str, connection: Any) -> None:
        """Force a reconnect when the socket has been silent too long, or hits TTL."""
        started = time.monotonic()
        self._last_frame_monotonic.setdefault(category, started)
        while True:
            await self._sleep(min(30.0, max(1.0, self.max_silence_seconds / 10.0)))
            now = time.monotonic()
            silence = now - self._last_frame_monotonic.get(category, started)
            if silence > self.max_silence_seconds:
                logger.warning(
                    "ws %s silent for %.1fs (> %.1fs); forcing reconnect",
                    category,
                    silence,
                    self.max_silence_seconds,
                )
                with contextlib.suppress(Exception):
                    await connection.close()
                return
            if now - started > self.connection_ttl_seconds:
                logger.info(
                    "ws %s reached the proactive reconnect TTL (%.0fs); reconnecting",
                    category,
                    self.connection_ttl_seconds,
                )
                with contextlib.suppress(Exception):
                    await connection.close()
                return

    # ------------------------------------------------------------------
    # listenKey lifecycle
    # ------------------------------------------------------------------

    async def _ensure_listen_key(self) -> str:
        if self._listen_key:
            return self._listen_key
        if self.rest is None:
            raise WebSocketFeedError(
                "the private category needs a BinanceFuturesRest client to create a listenKey"
            )
        self._listen_key = await self.rest.create_listen_key()
        logger.info("listenKey created")
        return self._listen_key

    async def _renew_listen_key(self, connection: Any) -> None:
        """``PUT /fapi/v1/listenKey`` every ``listen_key_renew_seconds``.

        A ``-1125`` reply means the key is gone, which is treated exactly like an
        expiry: drop the key and let the supervisor reconnect with a fresh one.
        """
        while True:
            await self._sleep(self.listen_key_renew_seconds)
            key = self._listen_key
            if not key or self.rest is None:
                return
            try:
                await self.rest.renew_listen_key(key)
                logger.debug("listenKey renewed")
            except Exception as exc:
                code = getattr(exc, "code", None)
                if code == -1125:
                    logger.warning("listenKey renewal returned -1125; recreating")
                    raise ListenKeyExpiredError("listenKey does not exist (-1125)") from exc
                logger.warning("listenKey renewal failed: %r", exc)

    async def _release_listen_key(self, *, skip_errors: bool = False) -> None:
        key, self._listen_key = self._listen_key, None
        if not key or self.rest is None:
            return
        try:
            await self.rest.close_listen_key(key)
            logger.info("listenKey closed")
        except Exception as exc:
            if skip_errors:
                logger.debug("listenKey close failed (ignored): %r", exc)
            else:
                logger.warning("listenKey close failed: %r", exc)

    # ------------------------------------------------------------------
    # Convenience subscriptions
    # ------------------------------------------------------------------

    def subscribe_public(self, symbols: Sequence[str], *, depth: str = "depth@100ms") -> list[str]:
        """Subscribe ``bookTicker`` + ``depth`` for ``symbols`` on ``public``."""
        streams = [f"{s.lower()}@bookTicker" for s in symbols]
        streams += [f"{s.lower()}@{depth}" for s in symbols]
        return self.subscribe("public", streams)

    def subscribe_market(
        self, symbols: Sequence[str], *, timeframes: Sequence[str] = ("1m", "15m", "1h")
    ) -> list[str]:
        """Subscribe ``aggTrade``, ``markPrice@1s``, ``kline_<tf>`` and ``ticker``."""
        streams = [f"{s.lower()}@aggTrade" for s in symbols]
        streams += [f"{s.lower()}@markPrice@1s" for s in symbols]
        streams += [f"{s.lower()}@ticker" for s in symbols]
        streams += [f"{s.lower()}@kline_{tf}" for s in symbols for tf in timeframes]
        return self.subscribe("market", streams)

    def subscribe_private(
        self, events: Sequence[str] = ("ORDER_TRADE_UPDATE", "ACCOUNT_UPDATE", "ALGO_UPDATE", "MARGIN_CALL")
    ) -> list[str]:
        """Register the private user-data events (the connection uses the listenKey)."""
        return self.subscribe("private", events)


__all__ = [
    "CATEGORIES",
    "DEFAULT_CONNECTION_TTL_SECONDS",
    "DEFAULT_LISTEN_KEY_RENEW_SECONDS",
    "DEFAULT_MAX_SILENCE_SECONDS",
    "DEFAULT_PING_INTERVAL_SECONDS",
    "EVENT_KIND_MAP",
    "FeedStatus",
    "KNOWN_STREAM_PREFIXES",
    "ListenKeyExpiredError",
    "MAX_STREAMS_PER_CONNECTION",
    "PRIVATE_EVENTS",
    "RoutedWebSocketManager",
    "WebSocketFeedError",
    "build_event_key",
    "event_kind_for",
    "guard_category_token",
    "normalise_stream_name",
    "stream_type_token",
    "unwrap_payload",
]
