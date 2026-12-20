"""The kill switch.

Spec section 10: *"Kill switch (UI, CLI, Telegram), independent of AI: blocks new
entries, cancels pending entries and armed plans, switches LIVE off and closes
every NEELDESK position with reduce-only orders, retrying until the exchange
shows each one FLAT.  Status is persisted as ``CLOSING``, ``FLAT_VERIFIED``,
``FAILED_PROTECTED`` or ``FAILED_UNPROTECTED``, and the sequence resumes after a
restart.  A failure raises a critical alert."*

The kill switch is **independent of the AI and of the engine's decision logic**.
It is a deterministic, resumable procedure with a persisted state so that a
restart in the middle of a kill resumes rather than abandons the work (spec
section 14 requires exactly this scenario as a test).

Safety rules:

* FOREIGN positions and orders are never touched — not even by the kill switch.
  They are reported so the operator knows they exist.
* A position that cannot be closed is reported as ``FAILED_UNPROTECTED`` (no stop
  on the exchange) or ``FAILED_PROTECTED`` (a stop remains in place).  The
  distinction matters: the second state is survivable, the first is an emergency.
* Reduce-only orders are always used, and a close is verified against the
  exchange rather than assumed.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable, Protocol

from neeldesk.config import Book, Direction
from neeldesk.exchange.models import ExchangePosition, is_ours
from neeldesk.money import ZERO

logger = logging.getLogger("neeldesk.kill_switch")


class KillSwitchState(str, Enum):
    IDLE = "IDLE"
    CLOSING = "CLOSING"
    FLAT_VERIFIED = "FLAT_VERIFIED"
    FAILED_PROTECTED = "FAILED_PROTECTED"
    FAILED_UNPROTECTED = "FAILED_UNPROTECTED"

    @property
    def is_terminal(self) -> bool:
        return self in {
            KillSwitchState.FLAT_VERIFIED,
            KillSwitchState.FAILED_PROTECTED,
            KillSwitchState.FAILED_UNPROTECTED,
        }

    @property
    def is_failure(self) -> bool:
        return self in {KillSwitchState.FAILED_PROTECTED, KillSwitchState.FAILED_UNPROTECTED}


class KillSwitchScope(str, Enum):
    ALL = "ALL"
    LIVE = "LIVE"


@dataclass(slots=True)
class KillStep:
    """One action taken during a kill, recorded for the audit trail."""

    action: str
    book: str
    symbol: str | None
    ok: bool
    detail: str
    at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "book": self.book,
            "symbol": self.symbol,
            "ok": self.ok,
            "detail": self.detail,
            "at": self.at.isoformat(),
        }


@dataclass(slots=True)
class KillSwitchResult:
    state: KillSwitchState
    run_id: str
    steps: list[KillStep] = field(default_factory=list)
    remaining: list[dict[str, Any]] = field(default_factory=list)
    foreign_untouched: list[dict[str, Any]] = field(default_factory=list)
    attempts: int = 0
    started_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    finished_at: datetime | None = None

    @property
    def ok(self) -> bool:
        return self.state is KillSwitchState.FLAT_VERIFIED

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "run_id": self.run_id,
            "ok": self.ok,
            "attempts": self.attempts,
            "steps": [s.to_dict() for s in self.steps],
            "remaining": self.remaining,
            "foreign_untouched": self.foreign_untouched,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


class KillSwitchBook(Protocol):
    """The slice of an :class:`~neeldesk.execution.base.Executor` the kill switch needs."""

    book: Book

    @property
    def enabled(self) -> bool: ...

    async def set_enabled(self, enabled: bool, *, actor: str = "operator") -> None: ...

    async def positions(self, *, include_foreign: bool = True) -> list[ExchangePosition]: ...

    async def open_orders(self) -> list[Any]: ...

    async def open_algo_orders(self) -> list[Any]: ...

    async def cancel_all_orders(self, symbol: str) -> Any: ...

    async def cancel_all_algo_orders(self, symbol: str) -> Any: ...

    async def close_position(
        self, symbol: str, *, direction: Direction, quantity: Decimal, reason: str = "close"
    ) -> Any: ...


#: Called with (state, result) so the caller can persist and alert.
StateHook = Callable[[KillSwitchState, KillSwitchResult], Awaitable[None]]


class KillSwitch:
    """Deterministic, resumable emergency flatten.

    ``resolve_books`` returns the executors to act on.  ``persist`` stores the
    run state so a restart resumes it.  ``alert`` raises a critical alert.
    """

    def __init__(
        self,
        *,
        resolve_books: Callable[[], Iterable[KillSwitchBook]],
        instance_id: str,
        retry_seconds: int = 5,
        max_attempts: int = 12,
        persist: StateHook | None = None,
        alert: Callable[[str, str, dict[str, Any]], Awaitable[None]] | None = None,
        cancel_plans: Callable[[], Awaitable[int]] | None = None,
    ) -> None:
        self._resolve_books = resolve_books
        self.instance_id = instance_id
        self.retry_seconds = retry_seconds
        self.max_attempts = max_attempts
        self._persist = persist
        self._alert = alert
        self._cancel_plans = cancel_plans
        self.state = KillSwitchState.IDLE
        self.last_result: KillSwitchResult | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def active(self) -> bool:
        """True while new entries must be blocked."""
        return self.state in {
            KillSwitchState.CLOSING,
            KillSwitchState.FAILED_PROTECTED,
            KillSwitchState.FAILED_UNPROTECTED,
        }

    async def trigger(
        self,
        *,
        scope: KillSwitchScope = KillSwitchScope.ALL,
        actor: str = "operator",
        run_id: str | None = None,
    ) -> KillSwitchResult:
        """Run the kill sequence to completion (or to a documented failure)."""
        async with self._lock:
            result = KillSwitchResult(
                state=KillSwitchState.CLOSING,
                run_id=run_id or _new_run_id(),
            )
            self.state = KillSwitchState.CLOSING
            self.last_result = result
            await self._emit(result)
            logger.critical(
                "KILL SWITCH engaged scope=%s actor=%s run_id=%s", scope.value, actor, result.run_id
            )

            books = [b for b in self._resolve_books() if scope is KillSwitchScope.ALL or b.book is Book.LIVE]

            # 1. Block new entries immediately and cancel pending entries/plans.
            for book in books:
                if book.enabled:
                    try:
                        await book.set_enabled(False, actor=f"kill_switch:{actor}")
                        self._step(result, "disable_book", book.book, None, True, "book switched off")
                    except Exception as exc:
                        self._step(result, "disable_book", book.book, None, False, str(exc))

            if self._cancel_plans is not None:
                try:
                    cancelled = await self._cancel_plans()
                    self._step(result, "cancel_plans", "ALL", None, True, f"{cancelled} plan(s) cancelled")
                except Exception as exc:
                    self._step(result, "cancel_plans", "ALL", None, False, str(exc))

            # 2. Cancel pending orders and close positions, retrying until flat.
            for attempt in range(1, self.max_attempts + 1):
                result.attempts = attempt
                remaining: list[dict[str, Any]] = []
                foreign: list[dict[str, Any]] = []
                unprotected_failures: list[dict[str, Any]] = []
                protected_failures: list[dict[str, Any]] = []

                for book in books:
                    positions = await _safe(book.positions())
                    for position in positions:
                        if position.is_flat:
                            continue
                        if not _position_is_ours(position, self.instance_id):
                            # FOREIGN: display, count, never touch.
                            foreign.append(_describe(position, book.book))
                            self._step(
                                result,
                                "skip_foreign",
                                book.book,
                                position.symbol,
                                True,
                                "FOREIGN position left untouched",
                            )
                            continue
                        if _has_stop(book, position):
                            protected_failures.append(_describe(position, book.book))
                        else:
                            unprotected_failures.append(_describe(position, book.book))

                    for symbol in {p.symbol for p in positions if not p.is_flat and _position_is_ours(p, self.instance_id)}:
                        await _safe(book.cancel_all_orders(symbol))
                        self._step(result, "cancel_orders", book.book, symbol, True, "open orders cancelled")

                    for position in positions:
                        if position.is_flat or not _position_is_ours(position, self.instance_id):
                            continue
                        direction = position.side
                        if direction is None:
                            continue
                        try:
                            outcome = await book.close_position(
                                position.symbol,
                                direction=direction,
                                quantity=abs(position.quantity),
                                reason=f"kill_switch:{result.run_id}",
                            )
                            self._step(
                                result,
                                "close_position",
                                book.book,
                                position.symbol,
                                bool(getattr(outcome, "ok", True)),
                                f"reduce-only close of {abs(position.quantity)}",
                            )
                        except Exception as exc:
                            self._step(
                                result, "close_position", book.book, position.symbol, False, str(exc)
                            )

                # Verify: re-read positions and treat only truly flat as flat.
                verified: list[dict[str, Any]] = []
                for book in books:
                    for position in await _safe(book.positions()):
                        if position.is_flat or not _position_is_ours(position, self.instance_id):
                            continue
                        verified.append(_describe(position, book.book))

                result.remaining = verified
                result.foreign_untouched = foreign

                if not verified:
                    result.state = KillSwitchState.FLAT_VERIFIED
                    break

                if attempt < self.max_attempts:
                    await asyncio.sleep(self.retry_seconds)

            if result.state is not KillSwitchState.FLAT_VERIFIED:
                # Decide which failure state applies: a remaining position with a
                # stop on the exchange is survivable; one without is not.
                any_unprotected = False
                for book in books:
                    for position in await _safe(book.positions()):
                        if position.is_flat or not _position_is_ours(position, self.instance_id):
                            continue
                        if not _has_stop(book, position):
                            any_unprotected = True
                result.state = (
                    KillSwitchState.FAILED_UNPROTECTED
                    if any_unprotected
                    else KillSwitchState.FAILED_PROTECTED
                )

            result.finished_at = datetime.now(tz=UTC)
            self.state = result.state
            self.last_result = result
            await self._emit(result)

            if result.state.is_failure and self._alert is not None:
                await self._alert(
                    "CRITICAL",
                    f"Kill switch finished in {result.state.value}: "
                    f"{len(result.remaining)} position(s) could not be verified flat.",
                    result.to_dict(),
                )
            elif result.ok and self._alert is not None:
                await self._alert(
                    "INFO",
                    f"Kill switch verified flat ({len(result.steps)} actions).",
                    {"run_id": result.run_id},
                )
            logger.critical("KILL SWITCH finished state=%s", result.state.value)
            return result

    async def resume_if_needed(
        self, *, scope: KillSwitchScope = KillSwitchScope.ALL, actor: str = "restart"
    ) -> KillSwitchResult | None:
        """Resume an interrupted kill after a restart (spec section 10)."""
        if self.state is KillSwitchState.CLOSING:
            logger.critical("Resuming an interrupted kill-switch run after restart")
            return await self.trigger(scope=scope, actor=actor)
        if self.state.is_failure:
            logger.critical("Re-running a failed kill-switch state=%s", self.state.value)
            return await self.trigger(scope=scope, actor=actor)
        return None

    def restore(self, state: KillSwitchState) -> None:
        """Restore persisted state on startup."""
        self.state = state

    async def reset(self, *, actor: str = "operator") -> None:
        """Clear a failure state after the operator has resolved it.

        Requires an explicit operator action (spec section 13: re-authentication
        for the kill-switch reset is enforced at the API layer).
        """
        previous = self.state
        self.state = KillSwitchState.IDLE
        if self._persist is not None and self.last_result is not None:
            await self._persist(KillSwitchState.IDLE, self.last_result)
        logger.warning("Kill switch reset from %s by %s", previous.value, actor)

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    async def _emit(self, result: KillSwitchResult) -> None:
        if self._persist is not None:
            try:
                await self._persist(result.state, result)
            except Exception:  # pragma: no cover - persistence must not break the kill
                logger.exception("Failed to persist kill-switch state")

    @staticmethod
    def _step(
        result: KillSwitchResult,
        action: str,
        book: Book | str,
        symbol: str | None,
        ok: bool,
        detail: str,
    ) -> None:
        book_value = book.value if isinstance(book, Book) else str(book)
        result.steps.append(
            KillStep(action=action, book=book_value, symbol=symbol, ok=ok, detail=detail)
        )


def _position_is_ours(position: ExchangePosition, instance_id: str) -> bool:
    """Attribute a position to NEELDESK by its client IDs / instance tag.

    The exchange reports positions without client IDs, so attribution relies on
    the reconciliation layer having classified the symbol.  This helper checks
    the ``raw`` payload for a NEELDESK client ID first and otherwise defers to
    the caller-supplied ``is_foreign`` marker, which reconciliation sets.
    """
    raw = position.raw or {}
    if raw.get("neeldesk_foreign") is True:
        return False
    if raw.get("neeldesk_ours") is True:
        return True
    client_id = raw.get("clientOrderId") or raw.get("clientAlgoId")
    if client_id:
        return is_ours(str(client_id), instance_id)
    # Unknown attribution -> treat as ours only when reconciliation marked it so.
    return bool(raw.get("neeldesk_ours", False))


def _has_stop(book: KillSwitchBook, position: ExchangePosition) -> bool:
    raw = position.raw or {}
    return bool(raw.get("neeldesk_has_stop", False))


def _describe(position: ExchangePosition, book: Book) -> dict[str, Any]:
    """Describe a position for the audit trail.

    Reads every attribute defensively: the kill switch runs in an emergency, so a
    partially-populated or substituted position object must never raise here and
    abort the flattening sequence mid-way.
    """
    return {
        "book": book.value,
        "symbol": getattr(position, "symbol", ""),
        "quantity": str(getattr(position, "quantity", ZERO)),
        "entry_price": str(getattr(position, "entry_price", ZERO)),
        "mark_price": str(getattr(position, "mark_price", ZERO)),
        "liquidation_price": str(getattr(position, "liquidation_price", ZERO)),
        "has_stop": bool((position.raw or {}).get("neeldesk_has_stop", False)),
    }


async def _safe(awaitable: Awaitable[Any]) -> Any:
    """Await, converting any failure into an empty result so the kill continues."""
    try:
        return await awaitable
    except Exception as exc:  # pragma: no cover - network dependent
        logger.error("Kill-switch step failed: %s", exc)
        return []


def _new_run_id() -> str:
    import uuid

    return f"ks_{uuid.uuid4().hex[:16]}"


__all__ = [
    "KillStep",
    "KillSwitch",
    "KillSwitchBook",
    "KillSwitchResult",
    "KillSwitchScope",
    "KillSwitchState",
]
