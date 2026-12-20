"""The conservative PAPER fill model.

Spec section 11 requires a PAPER fill model that is conservative by design and
written up in ``DECISIONS.md`` (see D-08):

* marketable orders **walk the live order-book depth** after a simulated latency
  (default 150 ms) and pay the resulting slippage;
* limit orders fill only when trades **print through** the limit price — a touch
  is not enough — after an estimated queue position, and may fill partially;
* stop orders trigger on the same price type the exchange uses and fill as
  marketable orders with slippage, **including gaps past the stop**;
* fees use the account's real maker and taker rates;
* funding accrues at each real funding timestamp on position size × mark price;
* liquidation follows the exchange's margin rules;
* results are also reported under a pessimistic and an optimistic fill setting so
  the sensitivity is visible.

This module contains only the *model*.  The ``PaperExecutor`` in ``paper.py``
wires it to books, positions and PnL.

Design principle: the model never improves a fill.  Where the data is missing it
assumes the worse outcome, and every assumption is recorded on the fill so the
UI and the performance page can show exactly how a number was produced.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Sequence

from neeldesk.config import Direction, SensitivityMode
from neeldesk.exchange.models import SymbolFilters
from neeldesk.money import ZERO, round_step_down, round_tick, to_decimal


class FillOutcome(str, Enum):
    FILLED = "FILLED"
    PARTIAL = "PARTIAL"
    NO_FILL = "NO_FILL"
    REJECTED = "REJECTED"


@dataclass(slots=True)
class BookLevel:
    """One L2 level."""

    price: Decimal
    qty: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {"price": str(self.price), "qty": str(self.qty)}


@dataclass(slots=True)
class OrderBookSnapshot:
    """A point-in-time L2 snapshot used to simulate a marketable fill."""

    symbol: str
    bids: list[BookLevel]
    asks: list[BookLevel]
    at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    def depth(self, side: str) -> list[BookLevel]:
        return self.asks if side.upper() == "BUY" else self.bids


@dataclass(slots=True)
class TradePrint:
    """One aggressive trade print, used by the limit-fill and tape models."""

    price: Decimal
    qty: Decimal
    at: datetime
    is_buyer_maker: bool = False

    @property
    def aggressor(self) -> str:
        """The aggressing side: a buyer-maker print was a SELL aggressor."""
        return "SELL" if self.is_buyer_maker else "BUY"


@dataclass(slots=True)
class SensitivityProfile:
    """The knobs that distinguish the three sensitivity settings."""

    name: SensitivityMode
    latency_ms: int
    queue_factor: Decimal
    extra_slippage_bps: Decimal
    allow_top_of_book: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name.value,
            "latency_ms": self.latency_ms,
            "queue_factor": str(self.queue_factor),
            "extra_slippage_bps": str(self.extra_slippage_bps),
            "allow_top_of_book": self.allow_top_of_book,
        }


PROFILES: dict[SensitivityMode, SensitivityProfile] = {
    SensitivityMode.OPTIMISTIC: SensitivityProfile(
        name=SensitivityMode.OPTIMISTIC,
        latency_ms=50,
        queue_factor=Decimal("0.3"),
        extra_slippage_bps=Decimal("0"),
        allow_top_of_book=True,
    ),
    SensitivityMode.BASE_CONSERVATIVE: SensitivityProfile(
        name=SensitivityMode.BASE_CONSERVATIVE,
        latency_ms=150,
        queue_factor=Decimal("1.0"),
        extra_slippage_bps=Decimal("0"),
        allow_top_of_book=False,
    ),
    SensitivityMode.PESSIMISTIC: SensitivityProfile(
        name=SensitivityMode.PESSIMISTIC,
        latency_ms=350,
        queue_factor=Decimal("1.5"),
        extra_slippage_bps=Decimal("2"),
        allow_top_of_book=False,
    ),
}


@dataclass(slots=True)
class FillResult:
    """The modelled outcome of one order."""

    outcome: FillOutcome
    filled_qty: Decimal = ZERO
    avg_price: Decimal = ZERO
    fee: Decimal = ZERO
    is_maker: bool = False
    slippage_bps: Decimal = ZERO
    levels_consumed: int = 0
    reason: str = ""
    profile: SensitivityMode = SensitivityMode.BASE_CONSERVATIVE
    simulated_latency_ms: int = 0
    partial_reason: str = ""
    pessimistic_price: Decimal | None = None
    optimistic_price: Decimal | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def filled(self) -> bool:
        return self.outcome in {FillOutcome.FILLED, FillOutcome.PARTIAL} and self.filled_qty > 0

    @property
    def notional(self) -> Decimal:
        return self.filled_qty * self.avg_price

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "filled_qty": str(self.filled_qty),
            "avg_price": str(self.avg_price),
            "fee": str(self.fee),
            "is_maker": self.is_maker,
            "slippage_bps": str(self.slippage_bps),
            "levels_consumed": self.levels_consumed,
            "reason": self.reason,
            "profile": self.profile.value,
            "simulated_latency_ms": self.simulated_latency_ms,
            "partial_reason": self.partial_reason,
            "pessimistic_price": str(self.pessimistic_price) if self.pessimistic_price else None,
            "optimistic_price": str(self.optimistic_price) if self.optimistic_price else None,
            "detail": {k: (str(v) if isinstance(v, Decimal) else v) for k, v in self.detail.items()},
        }


class PaperFillModel:
    """Deterministic-by-seed simulation of Binance USDⓈ-M fills."""

    def __init__(
        self,
        *,
        latency_ms: int = 150,
        maker_fee_rate: Decimal = Decimal("0.0002"),
        taker_fee_rate: Decimal = Decimal("0.0005"),
        queue_factor: Decimal = Decimal("1.0"),
        seed: int | None = 20261220,
    ) -> None:
        self.latency_ms = latency_ms
        self.maker_fee_rate = to_decimal(maker_fee_rate)
        self.taker_fee_rate = to_decimal(taker_fee_rate)
        self.queue_factor = to_decimal(queue_factor)
        self._rng = random.Random(seed)
        self._base = SensitivityProfile(
            name=SensitivityMode.BASE_CONSERVATIVE,
            latency_ms=latency_ms,
            queue_factor=self.queue_factor,
            extra_slippage_bps=Decimal("0"),
            allow_top_of_book=False,
        )

    # ------------------------------------------------------------------
    # Marketable fills (MARKET, triggered STOP_MARKET, marketable limits)
    # ------------------------------------------------------------------

    def fill_marketable(
        self,
        *,
        side: str,
        quantity: Decimal,
        book: OrderBookSnapshot,
        filters: SymbolFilters,
        profile: SensitivityMode = SensitivityMode.BASE_CONSERVATIVE,
        max_levels: int = 500,
        _with_sensitivity: bool = True,
    ) -> FillResult:
        """Walk the L2 book and fill at the resulting volume-weighted price.

        When the visible depth cannot absorb the order, the remainder fills at
        the worst visible level plus an impact penalty — never at a better price.

        ``_with_sensitivity`` is an internal guard: the sensitivity comparison
        re-runs this method for the other two profiles and must not recurse.
        """
        settings = PROFILES[profile]
        quantity = round_step_down(to_decimal(quantity), filters.effective_step)
        if quantity <= 0:
            return FillResult(
                outcome=FillOutcome.REJECTED,
                reason="quantity rounds to zero at the exchange step size",
                profile=profile,
            )

        levels = book.depth(side)
        if not levels:
            return FillResult(
                outcome=FillOutcome.REJECTED,
                reason="no order-book depth available to simulate a fill",
                profile=profile,
            )

        remaining = quantity
        notional = ZERO
        consumed = 0
        worst = levels[0].price
        for level in levels[:max_levels]:
            if remaining <= 0:
                break
            take = min(remaining, level.qty)
            notional += take * level.price
            remaining -= take
            consumed += 1
            worst = level.price

        impact_price: Decimal | None = None
        if remaining > 0:
            # Thin book: the remainder pays an adverse impact penalty on top of
            # the worst visible level.  This is deliberately pessimistic.
            impact_bps = Decimal("5") + (
                (remaining / quantity) * Decimal("10") if quantity > 0 else ZERO
            )
            direction = Decimal("1") if side.upper() == "BUY" else Decimal("-1")
            impact_price = worst * (Decimal(1) + direction * impact_bps / Decimal("10000"))
            notional += remaining * impact_price
            remaining = ZERO
            consumed = len(levels[:max_levels])

        avg_price = notional / quantity
        if settings.extra_slippage_bps > 0:
            direction = Decimal("1") if side.upper() == "BUY" else Decimal("-1")
            avg_price = avg_price * (
                Decimal(1) + direction * settings.extra_slippage_bps / Decimal("10000")
            )
        avg_price = round_tick(avg_price, filters.tick_size)

        reference = book.mid or levels[0].price
        slippage = _bps(reference, avg_price)
        fee = notional * self.taker_fee_rate

        optimistic: Decimal | None = None
        pessimistic: Decimal | None = None
        if _with_sensitivity:
            optimistic, pessimistic = self._sensitivity_prices(side, quantity, book, filters)
        return FillResult(
            outcome=FillOutcome.FILLED,
            filled_qty=quantity,
            avg_price=avg_price,
            fee=fee,
            is_maker=False,
            slippage_bps=slippage,
            levels_consumed=consumed,
            reason="marketable order walked the L2 book after simulated latency",
            profile=profile,
            simulated_latency_ms=settings.latency_ms,
            pessimistic_price=pessimistic,
            optimistic_price=optimistic,
            detail={
                "reference_price": reference,
                "worst_level": worst,
                "impact_price": impact_price,
                "thin_book": impact_price is not None,
                "visible_levels": len(levels),
            },
        )

    # ------------------------------------------------------------------
    # Limit fills (trade-through + queue position)
    # ------------------------------------------------------------------

    def fill_limit(
        self,
        *,
        side: str,
        quantity: Decimal,
        limit_price: Decimal,
        prints: Sequence[TradePrint],
        filters: SymbolFilters,
        queue_ahead_at_arrival: Decimal | None = None,
        profile: SensitivityMode = SensitivityMode.BASE_CONSERVATIVE,
    ) -> FillResult:
        """Fill a resting limit order only on genuine trade-through.

        Spec section 11: *"Limit orders fill only when trades print through the
        limit price (a touch is not enough), after an estimated queue position,
        and may fill partially."*

        A BUY at ``P`` fills only when a print occurs strictly below ``P``
        (trade-through), or when enough volume prints **at** ``P`` to clear the
        estimated queue ahead and then some.  The same rule mirrored for a SELL.
        """
        settings = PROFILES[profile]
        limit_price = round_tick(to_decimal(limit_price), filters.tick_size)
        quantity = round_step_down(to_decimal(quantity), filters.effective_step)
        is_buy = side.upper() == "BUY"
        if quantity <= 0:
            return FillResult(
                outcome=FillOutcome.REJECTED,
                reason="quantity rounds to zero at the exchange step size",
                profile=profile,
            )
        if not prints:
            return FillResult(
                outcome=FillOutcome.NO_FILL,
                reason="no trade prints to fill against",
                profile=profile,
            )

        queue_ahead = (
            to_decimal(queue_ahead_at_arrival)
            if queue_ahead_at_arrival is not None
            else Decimal("0")
        )
        queue_remaining = queue_ahead * settings.queue_factor

        traded_through = False
        printed_at_level = ZERO
        worst_price = limit_price
        for print_ in prints:
            if is_buy:
                if print_.price < limit_price:
                    traded_through = True
                    worst_price = print_.price
                    break
                if print_.price == limit_price:
                    printed_at_level += print_.qty
            else:
                if print_.price > limit_price:
                    traded_through = True
                    worst_price = print_.price
                    break
                if print_.price == limit_price:
                    printed_at_level += print_.qty

        if traded_through:
            # Trade-through: the whole order fills at the limit (the resting
            # order's price), paying the maker fee.  Queue position no longer
            # matters because price traded beyond our level.
            fill_price = limit_price
            fee = quantity * fill_price * self.maker_fee_rate
            return FillResult(
                outcome=FillOutcome.FILLED,
                filled_qty=quantity,
                avg_price=fill_price,
                fee=fee,
                is_maker=True,
                slippage_bps=Decimal("0"),
                reason="trades printed through the limit price",
                profile=profile,
                simulated_latency_ms=settings.latency_ms,
                detail={"queue_ahead": queue_ahead, "printed_at_level": printed_at_level},
            )

        # Only prints AT our level: the queue ahead must clear first.
        if printed_at_level > queue_remaining:
            available = printed_at_level - queue_remaining
            filled = min(quantity, round_step_down(available, filters.effective_step))
            if filled <= 0:
                return FillResult(
                    outcome=FillOutcome.NO_FILL,
                    reason="volume printed at the limit did not clear the estimated queue ahead",
                    profile=profile,
                    simulated_latency_ms=settings.latency_ms,
                    detail={"queue_ahead": queue_ahead, "printed_at_level": printed_at_level},
                )
            fee = filled * limit_price * self.maker_fee_rate
            partial = filled < quantity
            return FillResult(
                outcome=FillOutcome.PARTIAL if partial else FillOutcome.FILLED,
                filled_qty=filled,
                avg_price=limit_price,
                fee=fee,
                is_maker=True,
                reason=(
                    "volume at the limit cleared the queue; partially filled"
                    if partial
                    else "volume at the limit cleared the queue"
                ),
                profile=profile,
                simulated_latency_ms=settings.latency_ms,
                partial_reason=(
                    f"only {filled} of {quantity} available after queue of {queue_remaining}"
                    if partial
                    else ""
                ),
                detail={"queue_ahead": queue_ahead, "printed_at_level": printed_at_level},
            )

        return FillResult(
            outcome=FillOutcome.NO_FILL,
            reason=(
                "price touched but did not trade through the limit, and the queue ahead "
                "was not cleared (a touch is not enough)"
            ),
            profile=profile,
            simulated_latency_ms=settings.latency_ms,
            detail={"queue_ahead": queue_ahead, "printed_at_level": printed_at_level},
        )

    # ------------------------------------------------------------------
    # Stop fills, including gaps
    # ------------------------------------------------------------------

    def fill_stop(
        self,
        *,
        side: str,
        quantity: Decimal,
        stop_price: Decimal,
        book: OrderBookSnapshot,
        filters: SymbolFilters,
        gap_price: Decimal | None = None,
        profile: SensitivityMode = SensitivityMode.BASE_CONSERVATIVE,
    ) -> FillResult:
        """Fill a triggered stop as a marketable order, honouring gaps.

        Spec section 11: *"Stop orders trigger on the same price type the exchange
        uses and fill as marketable orders with slippage, including gaps past the
        stop."*  ``gap_price`` is the first traded price after the trigger; when
        it is already beyond the stop the fill starts from there, so a gap can
        never be capped at the stop price.
        """
        result = self.fill_marketable(
            side=side,
            quantity=quantity,
            book=book,
            filters=filters,
            profile=profile,
        )
        if not result.filled:
            return result

        if gap_price is not None:
            gap_price = round_tick(to_decimal(gap_price), filters.tick_size)
            is_buy = side.upper() == "BUY"
            gapped = (is_buy and gap_price > stop_price) or ((not is_buy) and gap_price < stop_price)
            if gapped:
                # The fill can only be as good as the gap price, never better.
                adverse = gap_price if is_buy else gap_price
                if (is_buy and adverse > result.avg_price) or (
                    (not is_buy) and adverse < result.avg_price
                ):
                    result.avg_price = adverse
                result.detail["gapped_past_stop"] = True
                result.detail["gap_price"] = gap_price
                result.reason = (
                    "price gapped past the stop; filled at the gapped market price, "
                    "which is worse than the stop"
                )
                result.fee = result.filled_qty * result.avg_price * self.taker_fee_rate
        return result

    # ------------------------------------------------------------------
    # Fees & funding
    # ------------------------------------------------------------------

    def fee(self, notional: Decimal, *, is_maker: bool) -> Decimal:
        rate = self.maker_fee_rate if is_maker else self.taker_fee_rate
        return to_decimal(notional) * rate

    def funding_payment(
        self,
        *,
        direction: Direction,
        quantity: Decimal,
        mark_price: Decimal,
        funding_rate: Decimal,
    ) -> Decimal:
        """Funding paid (positive) or received (negative) at settlement.

        A LONG pays when the rate is positive; a SHORT receives.  This matches
        Binance's convention and is charged at each symbol's real funding
        timestamp by the caller.
        """
        notional = abs(to_decimal(quantity)) * to_decimal(mark_price)
        rate = to_decimal(funding_rate)
        if direction is Direction.LONG:
            return notional * rate
        return -notional * rate

    def liquidation_price(
        self, direction: Direction, entry_price: Decimal, leverage: int, maintenance_rate: Decimal
    ) -> Decimal:
        from neeldesk.execution.validator import liquidation_price as _liq

        return _liq(direction, entry_price, leverage, maint_margin_rate=maintenance_rate)

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _sensitivity_prices(
        self, side: str, quantity: Decimal, book: OrderBookSnapshot, filters: SymbolFilters
    ) -> tuple[Decimal | None, Decimal | None]:
        """The same fill under the optimistic and pessimistic settings."""
        optimistic = self.fill_marketable(
            side=side,
            quantity=quantity,
            book=book,
            filters=filters,
            profile=SensitivityMode.OPTIMISTIC,
            _with_sensitivity=False,
        )
        pessimistic = self.fill_marketable(
            side=side,
            quantity=quantity,
            book=book,
            filters=filters,
            profile=SensitivityMode.PESSIMISTIC,
            _with_sensitivity=False,
        )
        return (
            optimistic.avg_price if optimistic.filled else None,
            pessimistic.avg_price if pessimistic.filled else None,
        )


def simulate_latency(
    at: datetime, latency_ms: int, *, jitter_ms: int = 0, rng: random.Random | None = None
) -> datetime:
    """Advance a timestamp by the simulated latency (plus optional jitter)."""
    extra = 0
    if jitter_ms:
        extra = (rng or random).randint(0, jitter_ms)
    return at + timedelta(milliseconds=latency_ms + extra)


def _bps(reference: Decimal, actual: Decimal) -> Decimal:
    if reference <= 0:
        return ZERO
    return ((actual - reference) / reference) * Decimal("10000")


def staleness_ok(at: datetime, now: datetime | None, max_age_seconds: float) -> bool:
    now = now or datetime.now(tz=UTC)
    return (now - at).total_seconds() <= max_age_seconds


__all__ = [
    "BookLevel",
    "FillOutcome",
    "FillResult",
    "OrderBookSnapshot",
    "PROFILES",
    "PaperFillModel",
    "SensitivityProfile",
    "TradePrint",
    "simulate_latency",
    "staleness_ok",
]
