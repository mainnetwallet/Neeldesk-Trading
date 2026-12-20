"""Serialized per-book margin reservation.

Spec section 10: *"order submission is serialized.  A reservation for margin plus
estimated fees is persisted before an order is sent and released on fill, cancel
or expiry.  Available margin is the exchange's (or PAPER book's) available
balance minus reservations it has not yet deducted and a small configurable
buffer for fees and price movement.  No order goes out without a reservation; if
margin is short, reject and tell the agent (never resize)."*

Design
------
* One :class:`asyncio.Lock` per book.  Every entry order path acquires the lock,
  computes available margin, reserves, then releases the lock.  The reservation
  itself outlives the lock and is persisted, so a crash cannot leak or lose it.
* Reservations are held in memory for the hot path and mirrored to the database
  by the caller (the executor passes a persist callback).  On restart the
  reconciler reloads them, and any reservation whose order is gone is released.
* The available-margin calculation subtracts both outstanding reservations and a
  configurable fee/price buffer, so the agent can never be told it has more room
  than it really does.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Awaitable, Callable

from neeldesk.config import Book
from neeldesk.money import ZERO, to_decimal

#: Persistence hook: ``async def persist(reservation) -> None``.
PersistHook = Callable[["Reservation"], Awaitable[None]]
#: Release hook: ``async def release(reservation_id, reason) -> None``.
ReleaseHook = Callable[[str, str], Awaitable[None]]


@dataclass(slots=True)
class Reservation:
    """A held margin reservation."""

    reservation_id: str
    book: Book
    symbol: str
    amount: Decimal
    fee_estimate: Decimal
    plan_id: str | None = None
    client_order_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    expires_at: datetime | None = None
    status: str = "HELD"
    released_at: datetime | None = None
    release_reason: str | None = None

    @property
    def total(self) -> Decimal:
        return self.amount + self.fee_estimate

    @property
    def is_held(self) -> bool:
        return self.status == "HELD"

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        now = now or datetime.now(tz=UTC)
        return now >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "book": self.book.value,
            "symbol": self.symbol,
            "plan_id": self.plan_id,
            "client_order_id": self.client_order_id,
            "amount": str(self.amount),
            "fee_estimate": str(self.fee_estimate),
            "total": str(self.total),
            "status": self.status,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "released_at": self.released_at.isoformat() if self.released_at else None,
            "release_reason": self.release_reason,
        }


class InsufficientMarginError(RuntimeError):
    """Raised when a reservation cannot be satisfied.  Never triggers a resize."""

    def __init__(
        self,
        book: Book,
        symbol: str,
        requested: Decimal,
        available: Decimal,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            f"Insufficient available margin in the {book.value} book for {symbol}: "
            f"requested {requested} (including fees), available {available}. "
            "The order was NOT resized — the agent must choose a smaller size or NO_TRADE."
        )
        self.book = book
        self.symbol = symbol
        self.requested = requested
        self.available = available
        self.detail = detail or {}


class MarginManager:
    """Serialized, persisted margin reservations for both books."""

    def __init__(
        self,
        *,
        fee_buffer_pct: Decimal = Decimal("0.5"),
        default_ttl_seconds: int = 300,
        persist: PersistHook | None = None,
        release: ReleaseHook | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.fee_buffer_pct = to_decimal(fee_buffer_pct)
        self.default_ttl_seconds = default_ttl_seconds
        self._persist = persist
        self._release_hook = release
        self._id_factory = id_factory or _default_id
        self._locks: dict[Book, asyncio.Lock] = {Book.PAPER: asyncio.Lock(), Book.LIVE: asyncio.Lock()}
        self._held: dict[Book, dict[str, Reservation]] = {Book.PAPER: {}, Book.LIVE: {}}
        self._history: dict[Book, list[Reservation]] = {Book.PAPER: [], Book.LIVE: []}
        self._counter = 0

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def held(self, book: Book) -> list[Reservation]:
        return list(self._held[book].values())

    def held_total(self, book: Book) -> Decimal:
        return sum((r.total for r in self._held[book].values()), ZERO)

    def held_for_symbol(self, book: Book, symbol: str) -> Decimal:
        return sum(
            (r.total for r in self._held[book].values() if r.symbol == symbol), ZERO
        )

    def get(self, book: Book, reservation_id: str) -> Reservation | None:
        return self._held[book].get(reservation_id)

    def find_by_client_order_id(self, book: Book, client_order_id: str) -> Reservation | None:
        for reservation in self._held[book].values():
            if reservation.client_order_id == client_order_id:
                return reservation
        return None

    def available(
        self, book: Book, exchange_available: Decimal, *, apply_buffer: bool = True
    ) -> Decimal:
        """Available margin = exchange/book available minus held reservations.

        An extra fee-and-price-movement buffer is subtracted so the agent is
        never told it has more room than it does.
        """
        exchange_available = to_decimal(exchange_available)
        reserved = self.held_total(book)
        gross = exchange_available - reserved
        if not apply_buffer:
            return gross
        buffer = exchange_available * (self.fee_buffer_pct / Decimal("100"))
        return gross - buffer

    # ------------------------------------------------------------------
    # Reservation lifecycle
    # ------------------------------------------------------------------

    async def reserve(
        self,
        book: Book,
        symbol: str,
        amount: Decimal,
        *,
        fee_estimate: Decimal | None = None,
        exchange_available: Decimal,
        plan_id: str | None = None,
        client_order_id: str | None = None,
        ttl_seconds: int | None = None,
        allow_buffer_override: bool = False,
    ) -> Reservation:
        """Reserve margin + estimated fees, or raise :class:`InsufficientMarginError`.

        The whole check-and-insert runs under the book's lock, so two concurrent
        entries can never both see the same free margin.
        """
        amount = to_decimal(amount)
        if amount <= 0:
            raise ValueError("Reservation amount must be positive")

        if fee_estimate is None:
            fee_estimate = amount * Decimal("0.001")  # conservative default
        fee_estimate = to_decimal(fee_estimate)

        async with self._locks[book]:
            available = self.available(
                book, exchange_available, apply_buffer=not allow_buffer_override
            )
            requested = amount + fee_estimate
            if requested > available:
                raise InsufficientMarginError(
                    book,
                    symbol,
                    requested,
                    available,
                    {
                        "exchange_available": str(to_decimal(exchange_available)),
                        "held_total": str(self.held_total(book)),
                        "fee_buffer_pct": str(self.fee_buffer_pct),
                        "margin_amount": str(amount),
                        "fee_estimate": str(fee_estimate),
                    },
                )
            self._counter += 1
            reservation = Reservation(
                reservation_id=self._id_factory(),
                book=book,
                symbol=symbol,
                amount=amount,
                fee_estimate=fee_estimate,
                plan_id=plan_id,
                client_order_id=client_order_id,
                expires_at=datetime.now(tz=UTC)
                + timedelta(seconds=ttl_seconds or self.default_ttl_seconds),
            )
            self._held[book][reservation.reservation_id] = reservation
            self._history[book].append(reservation)

        if self._persist is not None:
            await self._persist(reservation)
        return reservation

    async def release(
        self, book: Book, reservation_id: str, *, reason: str = "released"
    ) -> Reservation | None:
        """Release a reservation on fill, cancel or expiry."""
        async with self._locks[book]:
            reservation = self._held[book].pop(reservation_id, None)
            if reservation is None:
                return None
            reservation.status = "RELEASED"
            reservation.released_at = datetime.now(tz=UTC)
            reservation.release_reason = reason
        if self._release_hook is not None:
            await self._release_hook(reservation_id, reason)
        return reservation

    async def release_for_client_order_id(
        self, book: Book, client_order_id: str, *, reason: str = "released"
    ) -> Reservation | None:
        reservation = self.find_by_client_order_id(book, client_order_id)
        if reservation is None:
            return None
        return await self.release(book, reservation.reservation_id, reason=reason)

    async def release_plan(self, book: Book, plan_id: str, *, reason: str = "plan_closed") -> int:
        """Release every reservation belonging to a plan."""
        ids = [r.reservation_id for r in self._held[book].values() if r.plan_id == plan_id]
        for reservation_id in ids:
            await self.release(book, reservation_id, reason=reason)
        return len(ids)

    async def release_all(self, book: Book, *, reason: str = "kill_switch") -> int:
        ids = list(self._held[book].keys())
        for reservation_id in ids:
            await self.release(book, reservation_id, reason=reason)
        return len(ids)

    async def expire_stale(self, *, now: datetime | None = None) -> list[Reservation]:
        """Release reservations past their TTL (called on every slow-loop tick)."""
        now = now or datetime.now(tz=UTC)
        expired: list[Reservation] = []
        for book in (Book.PAPER, Book.LIVE):
            for reservation in self.held(book):
                if reservation.is_expired(now):
                    released = await self.release(book, reservation.reservation_id, reason="expired")
                    if released is not None:
                        expired.append(released)
        return expired

    def load(self, reservations: list[Reservation]) -> None:
        """Restore held reservations after a restart (before new entries)."""
        for reservation in reservations:
            if reservation.status == "HELD":
                self._held[reservation.book][reservation.reservation_id] = reservation
                self._history[reservation.book].append(reservation)

    def snapshot(self) -> dict[str, Any]:
        return {
            book.value: {
                "held": [r.to_dict() for r in self._held[book].values()],
                "held_total": str(self.held_total(book)),
                "count": len(self._held[book]),
            }
            for book in (Book.PAPER, Book.LIVE)
        }


def _default_id() -> str:
    import uuid

    return f"res_{uuid.uuid4().hex[:20]}"


__all__ = [
    "InsufficientMarginError",
    "MarginManager",
    "PersistHook",
    "ReleaseHook",
    "Reservation",
]
