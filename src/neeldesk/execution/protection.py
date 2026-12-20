"""Position protection: guarantee every position has a live exchange stop.

Spec section 10: *"Position protection state machine: ``UNPROTECTED →
PROTECTION_PENDING → PROTECTED → EXITING``.  The stop quantity follows the filled
quantity.  If placing the stop fails, retry a bounded number of times, then close
with a reduce-only order, reconcile and raise a critical alert.  Duplicate stops
are prevented with ``clientAlgoId``.  No new entry while any position is not
PROTECTED."*

This controller is the only code allowed to move a position into ``PROTECTED``,
and it does so **only after the exchange confirms the stop exists**.  It is
invoked from the fast loop immediately after a fill and on every reconciliation,
so a fill can never be left unprotected for longer than one tick.

Failure ladder (each step is a real attempt, logged and audited):

1. place the stop with a deterministic ``clientAlgoId``;
2. retry up to ``stop_retry_attempts`` times with backoff;
3. on exhaustion, close the position with a reduce-only market order;
4. if the close also fails, raise a CRITICAL alert and leave the state at
   ``FAILED`` so reconciliation retries on the next tick;
5. if the close succeeded, verify flat, then alert.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Awaitable, Callable

from neeldesk.config import Book, Direction
from neeldesk.exchange.models import AlgoOrderRequest, ExchangeAlgoOrder, ExchangePosition, SymbolFilters
from neeldesk.execution.state_machine import ProtectionState
from neeldesk.money import ZERO, round_tick, to_decimal

logger = logging.getLogger("neeldesk.execution.protection")


class ProtectionOutcome(str, Enum):
    PROTECTED = "PROTECTED"
    CLOSED_AFTER_FAILURE = "CLOSED_AFTER_FAILURE"
    FAILED_UNPROTECTED = "FAILED_UNPROTECTED"
    ALREADY_PROTECTED = "ALREADY_PROTECTED"
    NO_POSITION = "NO_POSITION"


@dataclass(slots=True)
class ProtectionAttempt:
    attempt_no: int
    action: str
    ok: bool
    detail: str
    at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_no": self.attempt_no,
            "action": self.action,
            "ok": self.ok,
            "detail": self.detail,
            "at": self.at.isoformat(),
        }


@dataclass(slots=True)
class ProtectionResult:
    outcome: ProtectionOutcome
    symbol: str
    book: Book
    state: ProtectionState
    stop_client_algo_id: str | None = None
    stop_price: Decimal = ZERO
    attempts: list[ProtectionAttempt] = field(default_factory=list)
    alert_level: str | None = None
    alert_message: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome in {
            ProtectionOutcome.PROTECTED,
            ProtectionOutcome.ALREADY_PROTECTED,
            ProtectionOutcome.CLOSED_AFTER_FAILURE,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "symbol": self.symbol,
            "book": self.book.value,
            "state": self.state.value,
            "stop_client_algo_id": self.stop_client_algo_id,
            "stop_price": str(self.stop_price),
            "attempts": [a.to_dict() for a in self.attempts],
            "alert_level": self.alert_level,
            "alert_message": self.alert_message,
        }


#: ``async def alert(level, code, message, detail) -> None``
AlertHook = Callable[[str, str, str, dict[str, Any]], Awaitable[None]]
#: ``async def persist(book, symbol, state, result) -> None``
PersistHook = Callable[[Book, str, ProtectionState, ProtectionResult], Awaitable[None]]


class ProtectionController:
    """Ensures every NEELDESK position carries a confirmed exchange-side stop."""

    def __init__(
        self,
        *,
        instance_id: str,
        stop_retry_attempts: int = 5,
        retry_delay_seconds: float = 0.5,
        alert: AlertHook | None = None,
        persist: PersistHook | None = None,
    ) -> None:
        self.instance_id = instance_id
        self.stop_retry_attempts = max(1, stop_retry_attempts)
        self.retry_delay_seconds = retry_delay_seconds
        self._alert = alert
        self._persist = persist
        #: symbol -> state, mirrored from the database by the engine.
        self.states: dict[tuple[Book, str], ProtectionState] = {}
        #: symbol -> the clientAlgoId of the live stop.
        self.stop_ids: dict[tuple[Book, str], str] = {}
        self.history: list[ProtectionResult] = []

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def state_for(self, book: Book, symbol: str) -> ProtectionState:
        return self.states.get((book, symbol), ProtectionState.UNPROTECTED)

    def allows_new_entry(self, book: Book) -> bool:
        """No new entry while any position in this book is not PROTECTED."""
        return all(
            state is ProtectionState.PROTECTED
            for (b, _symbol), state in self.states.items()
            if b is book
        )

    async def protect(
        self,
        *,
        executor: Any,
        book: Book,
        symbol: str,
        filters: SymbolFilters,
        stop_price: Decimal,
        direction: Direction,
        plan_id: str | None,
        quantity: Decimal | None = None,
        working_type: str = "MARK_PRICE",
        reference_price: Decimal | None = None,
    ) -> ProtectionResult:
        """Place the stop, retrying, then close if the stop cannot be placed."""
        attempts: list[ProtectionAttempt] = []
        key = (book, symbol)
        existing = self.states.get(key, ProtectionState.UNPROTECTED)

        position = await _maybe_await(executor.position_for(symbol))
        if position is None or position.is_flat:
            self.states[key] = ProtectionState.UNPROTECTED
            result = ProtectionResult(
                outcome=ProtectionOutcome.NO_POSITION,
                symbol=symbol,
                book=book,
                state=ProtectionState.UNPROTECTED,
            )
            await self._finish(book, symbol, result)
            return result

        if existing is ProtectionState.PROTECTED and await self._stop_exists(executor, symbol):
            open_algos = await _maybe_await(executor.open_algo_orders())
            stop = next(
                (
                    a
                    for a in open_algos
                    if a.symbol == symbol and _is_stop(a) and a.client_algo_id == self.stop_ids.get(key)
                ),
                None,
            )
            result = ProtectionResult(
                outcome=ProtectionOutcome.ALREADY_PROTECTED,
                symbol=symbol,
                book=book,
                state=ProtectionState.PROTECTED,
                stop_client_algo_id=stop.client_algo_id if stop else self.stop_ids.get(key),
                stop_price=to_decimal(stop.trigger_price) if stop else stop_price,
            )
            return result

        # Enter PROTECTION_PENDING.
        self.states[key] = ProtectionState.PROTECTION_PENDING
        if self._persist is not None:
            await self._persist(book, symbol, ProtectionState.PROTECTION_PENDING, ProtectionResult(
                outcome=ProtectionOutcome.FAILED_UNPROTECTED,
                symbol=symbol,
                book=book,
                state=ProtectionState.PROTECTION_PENDING,
            ))

        trigger = round_tick(to_decimal(stop_price), filters.tick_size)
        ref = to_decimal(reference_price) if reference_price is not None else position.mark_price
        side = "SELL" if direction is Direction.LONG else "BUY"
        client_algo_id = _stop_client_id(self.instance_id, book, plan_id, symbol)

        # If the exchange already has our stop (duplicate detection), reuse it.
        open_algos = await _maybe_await(executor.open_algo_orders())
        for algo in open_algos:
            if (
                algo.symbol == symbol
                and _is_stop(algo)
                and algo.client_algo_id == client_algo_id
            ):
                self.states[key] = ProtectionState.PROTECTED
                self.stop_ids[key] = client_algo_id
                attempts.append(
                    ProtectionAttempt(1, "reuse_existing_stop", True, "stop already on the exchange")
                )
                result = ProtectionResult(
                    outcome=ProtectionOutcome.ALREADY_PROTECTED,
                    symbol=symbol,
                    book=book,
                    state=ProtectionState.PROTECTED,
                    stop_client_algo_id=client_algo_id,
                    stop_price=to_decimal(algo.trigger_price),
                    attempts=attempts,
                )
                await self._finish(book, symbol, result)
                return result

        # Attempt to place the stop, bounded.
        last_error = ""
        for attempt_no in range(1, self.stop_retry_attempts + 1):
            request = AlgoOrderRequest(
                symbol=symbol,
                side=side,
                order_type="STOP_MARKET",
                trigger_price=trigger,
                client_algo_id=client_algo_id,
                book=book,
                plan_id=plan_id,
                role="STOP",
                quantity=None,
                close_position=True,
                reduce_only=True,
                working_type=working_type,  # MARK_PRICE for stops (D-06)
            )
            try:
                outcome = await executor.place_algo_order(request, reference_price=ref)
                ok = bool(getattr(outcome, "ok", False))
                detail = (
                    "stop accepted"
                    if ok
                    else str(getattr(outcome, "error_message", "unknown error"))
                )
                attempts.append(
                    ProtectionAttempt(attempt_no, "place_stop", ok, detail)
                )
                if ok:
                    self.states[key] = ProtectionState.PROTECTED
                    self.stop_ids[key] = client_algo_id
                    result = ProtectionResult(
                        outcome=ProtectionOutcome.PROTECTED,
                        symbol=symbol,
                        book=book,
                        state=ProtectionState.PROTECTED,
                        stop_client_algo_id=client_algo_id,
                        stop_price=trigger,
                        attempts=attempts,
                    )
                    await self._finish(book, symbol, result)
                    return result
                last_error = detail
            except Exception as exc:  # pragma: no cover - network
                last_error = str(exc)
                attempts.append(
                    ProtectionAttempt(attempt_no, "place_stop", False, last_error)
                )
            if attempt_no < self.stop_retry_attempts:
                await asyncio.sleep(self.retry_delay_seconds * attempt_no)

        # Stop could not be placed: close the position with a reduce-only order.
        logger.critical(
            "Could not protect %s on %s after %d attempts (%s); closing the position",
            symbol,
            book.value,
            self.stop_retry_attempts,
            last_error,
        )
        self.states[key] = ProtectionState.EXITING
        outcome = await _maybe_await(
            executor.close_position(
                symbol,
                direction=direction,
                quantity=abs(position.quantity),
                reason="stop_placement_failed",
            )
        )
        closed = bool(getattr(outcome, "ok", False))
        attempts.append(
            ProtectionAttempt(
                self.stop_retry_attempts + 1,
                "close_position",
                closed,
                "reduce-only close after stop failure" if closed else str(
                    getattr(outcome, "error_message", "close failed")
                ),
            )
        )

        if closed:
            # Verify flat before claiming success.
            await asyncio.sleep(self.retry_delay_seconds)
            after = await _maybe_await(executor.position_for(symbol))
            flat = after is None or after.is_flat
            self.states[key] = ProtectionState.UNPROTECTED
            self.stop_ids.pop(key, None)
            if flat:
                result = ProtectionResult(
                    outcome=ProtectionOutcome.CLOSED_AFTER_FAILURE,
                    symbol=symbol,
                    book=book,
                    state=ProtectionState.UNPROTECTED,
                    attempts=attempts,
                    alert_level="CRITICAL",
                    alert_message=(
                        f"Stop placement failed for {symbol} ({last_error}); the position was "
                        "closed with a reduce-only order and verified flat."
                    ),
                )
                await self._finish(book, symbol, result)
                if self._alert is not None:
                    await self._alert(
                        "CRITICAL", "STOP_FAILED_CLOSED", result.alert_message or "", result.to_dict()
                    )
                return result
            result = ProtectionResult(
                outcome=ProtectionOutcome.FAILED_UNPROTECTED,
                symbol=symbol,
                book=book,
                state=ProtectionState.EXITING,
                attempts=attempts,
                alert_level="CRITICAL",
                alert_message=(
                    f"Stop placement failed for {symbol} and the close is not yet verified flat."
                ),
            )
            await self._finish(book, symbol, result)
            if self._alert is not None:
                await self._alert(
                    "CRITICAL", "FAILED_CLOSING", result.alert_message or "", result.to_dict()
                )
            return result

        # Nothing worked: the position is unprotected.  This is the emergency.
        self.states[key] = ProtectionState.EXITING
        result = ProtectionResult(
            outcome=ProtectionOutcome.FAILED_UNPROTECTED,
            symbol=symbol,
            book=book,
            state=ProtectionState.EXITING,
            attempts=attempts,
            alert_level="CRITICAL",
            alert_message=(
                f"EMERGENCY: {symbol} on {book.value} has NO stop and the close failed. "
                f"Position {position.quantity} @ {position.entry_price}. Manual action required."
            ),
        )
        await self._finish(book, symbol, result)
        if self._alert is not None:
            await self._alert(
                "CRITICAL", "FAILED_UNPROTECTED", result.alert_message or "", result.to_dict()
            )
        return result

    async def on_position_closed(self, book: Book, symbol: str) -> None:
        key = (book, symbol)
        self.states[key] = ProtectionState.UNPROTECTED
        self.stop_ids.pop(key, None)

    async def move_stop(
        self,
        *,
        executor: Any,
        book: Book,
        symbol: str,
        filters: SymbolFilters,
        new_stop: Decimal,
        direction: Direction,
        plan_id: str | None,
    ) -> ProtectionResult:
        """Tighten a stop: cancel the old algo order and place the new one.

        A tighten is the only permitted stop change.  Widening is refused by the
        caller (Position Manager) and would be caught here by comparing prices.
        """
        key = (book, symbol)
        position = await _maybe_await(executor.position_for(symbol))
        if position is None or position.is_flat:
            return ProtectionResult(
                outcome=ProtectionOutcome.NO_POSITION,
                symbol=symbol,
                book=book,
                state=ProtectionState.UNPROTECTED,
            )
        trigger = round_tick(to_decimal(new_stop), filters.tick_size)
        # Refuse a widening move.
        if position.entry_price > 0:
            current = to_decimal(position.raw.get("neeldesk_stop_price", "0"))
            if current > 0:
                if direction is Direction.LONG and trigger < current:
                    return ProtectionResult(
                        outcome=ProtectionOutcome.FAILED_UNPROTECTED,
                        symbol=symbol,
                        book=book,
                        state=self.state_for(book, symbol),
                        alert_message=(
                            f"Refusing to widen a LONG stop from {current} to {trigger}."
                        ),
                    )
                if direction is Direction.SHORT and trigger > current:
                    return ProtectionResult(
                        outcome=ProtectionOutcome.FAILED_UNPROTECTED,
                        symbol=symbol,
                        book=book,
                        state=self.state_for(book, symbol),
                        alert_message=(
                            f"Refusing to widen a SHORT stop from {current} to {trigger}."
                        ),
                    )

        existing = self.stop_ids.get(key)
        if existing:
            await _maybe_await(executor.cancel_algo_order(symbol, client_algo_id=existing))
        return await self.protect(
            executor=executor,
            book=book,
            symbol=symbol,
            filters=filters,
            stop_price=trigger,
            direction=direction,
            plan_id=plan_id,
            reference_price=position.mark_price,
        )

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    async def _stop_exists(self, executor: Any, symbol: str) -> bool:
        try:
            algos = await _maybe_await(executor.open_algo_orders())
        except Exception:  # pragma: no cover - network
            return False
        return any(a.symbol == symbol and _is_stop(a) for a in algos)

    async def _finish(self, book: Book, symbol: str, result: ProtectionResult) -> None:
        self.history.append(result)
        if len(self.history) > 500:
            del self.history[:250]
        if self._persist is not None:
            try:
                await self._persist(book, symbol, result.state, result)
            except Exception:  # pragma: no cover - persistence must not break protection
                logger.exception("Failed to persist protection result")


def _is_stop(algo: ExchangeAlgoOrder) -> bool:
    return str(algo.order_type).upper() in {"STOP", "STOP_MARKET", "TRAILING_STOP_MARKET"}


def _stop_client_id(instance_id: str, book: Book, plan_id: str | None, symbol: str) -> str:
    """Deterministic stop ID so a retry can never duplicate the stop.

    The shape is exactly :func:`neeldesk.exchange.models.make_client_id`'s
    ``ND_<tag8>_<P|L>_<plan6>_<role6>_<seq5>``, which matters for two reasons:

    * :func:`neeldesk.exchange.models.parse_client_id` must recognise it as ours,
      otherwise reconciliation classifies our own stop as FOREIGN and refuses to
      touch it (which would leave the position unprotected);
    * it stays inside Binance's 36-character ``clientAlgoId`` limit.

    Determinism comes from using the symbol rather than a counter, so a retry
    after a timeout produces the same ID and the exchange rejects the duplicate
    instead of stacking a second stop.
    """
    from neeldesk.exchange.models import make_client_id

    return make_client_id(instance_id, book, plan_id, "stop", _symbol_seq(symbol))


def _symbol_seq(symbol: str) -> int:
    """Stable small integer derived from a symbol, used as the client-ID seq."""
    return int(hashlib.sha256(symbol.upper().encode("utf-8")).hexdigest()[:6], 16) % 100000


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        return await value
    return value


__all__ = [
    "AlertHook",
    "PersistHook",
    "ProtectionAttempt",
    "ProtectionController",
    "ProtectionOutcome",
    "ProtectionResult",
]
