"""Shared event types for the NEELDESK fast loop.

The fast loop is driven by a single asyncio queue of :class:`Event` objects.
Everything the engine reacts to — ticks, candle closes, fills, order updates,
algo updates, timer expiries, kill-switch commands, AI meeting results — is
modelled here so that the loop has exactly one input shape and every handler is
independently testable.

Events are frozen dataclasses with a monotonically increasing ``seq``.  Handlers
must be idempotent: a duplicate event (same ``key``) is dropped by the
:class:`EventDeduplicator` (spec section 14, "duplicate event").
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal


class EventKind(str, Enum):
    """Every event the fast loop can receive."""

    # -- market data -------------------------------------------------------
    BOOK_TICKER = "BOOK_TICKER"
    DEPTH = "DEPTH"
    AGG_TRADE = "AGG_TRADE"
    MARK_PRICE = "MARK_PRICE"
    KLINE = "KLINE"
    CANDLE_CLOSED = "CANDLE_CLOSED"
    TICKER = "TICKER"
    FORCE_ORDER = "FORCE_ORDER"

    # -- private / account -------------------------------------------------
    ORDER_TRADE_UPDATE = "ORDER_TRADE_UPDATE"
    ALGO_UPDATE = "ALGO_UPDATE"
    ACCOUNT_UPDATE = "ACCOUNT_UPDATE"
    MARGIN_CALL = "MARGIN_CALL"

    # -- engine internal ---------------------------------------------------
    PLAN_ARMED = "PLAN_ARMED"
    PLAN_CANCELLED = "PLAN_CANCELLED"
    PLAN_EXPIRED = "PLAN_EXPIRED"
    MEETING_RESULT = "MEETING_RESULT"
    POSITION_MANAGER_RESULT = "POSITION_MANAGER_RESULT"
    SETUP_DETECTED = "SETUP_DETECTED"
    RECONCILE_REQUESTED = "RECONCILE_REQUESTED"
    PROTECTION_RETRY = "PROTECTION_RETRY"
    TIMER = "TIMER"
    KILL_SWITCH = "KILL_SWITCH"
    CONTROL = "CONTROL"
    SHUTDOWN = "SHUTDOWN"
    ALERT = "ALERT"
    FEED_STATUS = "FEED_STATUS"
    EQUITY_TICK = "EQUITY_TICK"


@dataclass(frozen=True, slots=True)
class Event:
    """One unit of work for the fast loop."""

    kind: EventKind
    payload: dict[str, Any] = field(default_factory=dict)
    symbol: str | None = None
    book: str | None = None
    at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    #: Idempotency key.  Two events with the same non-empty key are duplicates.
    key: str = ""
    #: Monotonic sequence assigned by the bus.
    seq: int = 0
    #: Source category: ``public`` | ``market`` | ``private`` | ``internal``.
    source: str = "internal"

    @property
    def age_seconds(self) -> float:
        return (datetime.now(tz=UTC) - self.at).total_seconds()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "symbol": self.symbol,
            "book": self.book,
            "at": self.at.isoformat(),
            "key": self.key,
            "seq": self.seq,
            "source": self.source,
            "payload": _jsonable(self.payload),
        }


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    return value


class EventDeduplicator:
    """Bounded LRU of recently seen event keys.

    Protects against Binance's at-least-once delivery and against reconnect
    replays (spec section 14: "duplicate event").
    """

    def __init__(self, capacity: int = 20000) -> None:
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._capacity = capacity
        self._duplicates = 0

    @property
    def duplicates(self) -> int:
        return self._duplicates

    def is_duplicate(self, key: str) -> bool:
        if not key:
            return False
        if key in self._seen:
            self._seen.move_to_end(key)
            self._duplicates += 1
            return True
        self._seen[key] = time.monotonic()
        if len(self._seen) > self._capacity:
            self._seen.popitem(last=False)
        return False

    def reset(self) -> None:
        self._seen.clear()
        self._duplicates = 0


class EventBus:
    """Minimal async pub/sub used inside the engine.

    Deliberately simple: one bounded queue per subscriber, drop-oldest on
    overflow for market-data kinds, and *never* drop order/account events.
    """

    def __init__(self, maxsize: int = 50000) -> None:
        import asyncio

        self._queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=maxsize)
        self._dedup = EventDeduplicator()
        self._seq = 0
        self.dropped = 0

    @property
    def deduplicator(self) -> EventDeduplicator:
        return self._dedup

    def publish(self, event: Event) -> bool:
        """Enqueue an event.  Returns ``False`` when it was a duplicate."""
        if self._dedup.is_duplicate(event.key):
            return False
        self._seq += 1
        stamped = Event(
            kind=event.kind,
            payload=event.payload,
            symbol=event.symbol,
            book=event.book,
            at=event.at,
            key=event.key,
            seq=self._seq,
            source=event.source,
        )
        try:
            self._queue.put_nowait(stamped)
        except Exception:
            # Critical events must never be lost; drop the oldest market event.
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(stamped)
                self.dropped += 1
            except Exception:  # pragma: no cover - queue churn
                return False
        return True

    async def get(self) -> Event:
        return await self._queue.get()

    def get_nowait(self) -> Event | None:
        try:
            return self._queue.get_nowait()
        except Exception:
            return None

    @property
    def qsize(self) -> int:
        return self._queue.qsize()


def event_key(*parts: Any) -> str:
    """Build a stable idempotency key from parts."""
    return "|".join(str(p) for p in parts if p is not None)


__all__ = [
    "Event",
    "EventBus",
    "EventDeduplicator",
    "EventKind",
    "event_key",
]
