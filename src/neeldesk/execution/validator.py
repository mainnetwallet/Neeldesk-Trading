"""Central order and plan validation.

Spec section 16: *"Order validation lives in one central module.  It never
changes the agent's size, leverage, stop or targets."*

Spec section 10: *"Code rejects only orders that cannot work or are unsafe to
execute: exchange filters, insufficient margin, stale data, a wrong-side stop, or
a stop at or beyond the liquidation price.  Rejections are logged and returned to
the agent.  Rounding to tick and step size is allowed (quantity rounds down)."*

This module is therefore the **only** place that decides whether a plan or an
order may proceed, and it is deliberately strict about what it will *not* do:

* It never increases a quantity, margin percentage or leverage.
* It never widens a stop.
* It never rounds a quantity **up** to reach the exchange minimum; a size below
  ``min_order_notional`` is a rejection, never a silent resize (spec 8.1).
* It fails closed: anything unclear, contradictory or stale is a rejection.

The single permitted transformation is rounding **down** to the exchange step
size and rounding a price to the tick size, which can only reduce risk.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from neeldesk.agents.schemas import TakeProfit, TradePlan
from neeldesk.config import Book, Direction
from neeldesk.exchange.models import AlgoOrderRequest, OrderRequest, SymbolFilters
from neeldesk.money import ZERO, round_step_down, round_tick, to_decimal
from neeldesk.version import CODE_VERSION


class RejectCode(str, Enum):
    """Machine-readable rejection reasons, returned to the agent verbatim."""

    # Plan-level
    PLAN_EXPIRED = "PLAN_EXPIRED"
    PLAN_STALE_TRIGGER = "PLAN_STALE_TRIGGER"
    SYMBOL_NOT_TRADABLE = "SYMBOL_NOT_TRADABLE"
    SYMBOL_UNKNOWN = "SYMBOL_UNKNOWN"
    SYMBOL_FOREIGN = "SYMBOL_FOREIGN"
    DATA_STALE = "DATA_STALE"
    DATA_MISSING = "DATA_MISSING"
    PRICE_OUTSIDE_ENTRY_ZONE = "PRICE_OUTSIDE_ENTRY_ZONE"
    SPREAD_TOO_WIDE = "SPREAD_TOO_WIDE"
    WRONG_SIDE_STOP = "WRONG_SIDE_STOP"
    STOP_BEYOND_LIQUIDATION = "STOP_BEYOND_LIQUIDATION"
    INVALID_GEOMETRY = "INVALID_GEOMETRY"
    LEVERAGE_ABOVE_BRACKET = "LEVERAGE_ABOVE_BRACKET"
    INSUFFICIENT_MIN_NOTIONAL = "INSUFFICIENT_MIN_NOTIONAL"
    INSUFFICIENT_MARGIN = "INSUFFICIENT_MARGIN"
    POSITION_ALREADY_OPEN = "POSITION_ALREADY_OPEN"
    POSITION_NOT_PROTECTED = "POSITION_NOT_PROTECTED"
    FOREIGN_INSTANCE_DETECTED = "FOREIGN_INSTANCE_DETECTED"
    KILL_SWITCH_ACTIVE = "KILL_SWITCH_ACTIVE"
    BOOK_DISABLED = "BOOK_DISABLED"
    LIVE_NOT_ALLOWED = "LIVE_NOT_ALLOWED"
    PREFLIGHT_INVALID = "PREFLIGHT_INVALID"
    # Order-level
    FILTER_VIOLATION = "FILTER_VIOLATION"
    QUANTITY_BELOW_MIN = "QUANTITY_BELOW_MIN"
    NOTIONAL_BELOW_MIN = "NOTIONAL_BELOW_MIN"
    PRICE_NOT_ON_TICK = "PRICE_NOT_ON_TICK"
    QUANTITY_NOT_ON_STEP = "QUANTITY_NOT_ON_STEP"
    REDUCE_ONLY_VIOLATION = "REDUCE_ONLY_VIOLATION"
    EXCEEDS_POSITION = "EXCEEDS_POSITION"
    UNSUPPORTED_ORDER_TYPE = "UNSUPPORTED_ORDER_TYPE"


@dataclass(slots=True)
class Rejection:
    """One refusal, with everything the agent needs to understand it."""

    code: RejectCode
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code.value, "message": self.message, "detail": _jsonable(self.detail)}


@dataclass(slots=True)
class ValidationResult:
    """Outcome of validating a plan or order."""

    ok: bool
    rejections: list[Rejection] = field(default_factory=list)
    #: The plan/order with ONLY risk-reducing normalisation applied (tick/step).
    normalized_qty: Decimal | None = None
    normalized_stop: Decimal | None = None
    normalized_entry: Decimal | None = None
    normalized_targets: list[tuple[TakeProfit, Decimal]] = field(default_factory=list)
    liquidation_price: Decimal | None = None
    required_margin: Decimal | None = None
    notional: Decimal | None = None
    warnings: list[str] = field(default_factory=list)
    checked_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    @property
    def reason(self) -> str:
        if self.ok:
            return "ok"
        return "; ".join(f"{r.code.value}: {r.message}" for r in self.rejections)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "rejections": [r.to_dict() for r in self.rejections],
            "warnings": self.warnings,
            "normalized_qty": _s(self.normalized_qty),
            "normalized_stop": _s(self.normalized_stop),
            "normalized_entry": _s(self.normalized_entry),
            "liquidation_price": _s(self.liquidation_price),
            "required_margin": _s(self.required_margin),
            "notional": _s(self.notional),
        }


def _s(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    return value


# --------------------------------------------------------------------------
# Liquidation maths (isolated margin, one-way mode)
# --------------------------------------------------------------------------


def liquidation_price(
    direction: Direction,
    entry_price: Decimal,
    leverage: int,
    *,
    maint_margin_rate: Decimal = Decimal("0.005"),
) -> Decimal:
    """Approximate isolated-margin liquidation price.

    Binance's exact formula also accounts for the maintenance-amount bracket
    table; for validation purposes the conservative approximation

        LONG:  liq = entry * (1 - 1/leverage + mmr)
        SHORT: liq = entry * (1 + 1/leverage - mmr)

    is used, which is *slightly* pessimistic for the stop-distance check (it
    places liquidation a touch closer to entry than reality).  That is the safe
    direction: a stop that passes this check is also safe under the exact
    formula.  ``mmr`` is the symbol's maintenance-margin rate from the leverage
    bracket table (default 0.5%).
    """
    lev = Decimal(max(1, leverage))
    if direction is Direction.LONG:
        factor = Decimal(1) - (Decimal(1) / lev) + maint_margin_rate
    else:
        factor = Decimal(1) + (Decimal(1) / lev) - maint_margin_rate
    price = entry_price * factor
    return price if price > 0 else Decimal("0")


# --------------------------------------------------------------------------
# Validator
# --------------------------------------------------------------------------


class OrderValidator:
    """The single authority on whether a plan or order may proceed."""

    def __init__(
        self,
        *,
        max_data_age_seconds: int = 15,
        max_spread_bps: Decimal = Decimal("25"),
        margin_buffer_pct: Decimal = Decimal("0.5"),
        stop_retry_attempts: int = 5,
    ) -> None:
        self.max_data_age_seconds = max_data_age_seconds
        self.max_spread_bps = max_spread_bps
        self.margin_buffer_pct = margin_buffer_pct
        self.stop_retry_attempts = stop_retry_attempts
        self.code_version = CODE_VERSION

    # ------------------------------------------------------------------
    # Plan validation
    # ------------------------------------------------------------------

    def validate_plan(
        self,
        plan: TradePlan,
        *,
        filters: SymbolFilters,
        book: Book,
        equity: Decimal,
        available_margin: Decimal,
        reference_price: Decimal,
        now: datetime | None = None,
        data_age_seconds: float | None = None,
        spread_bps: Decimal | None = None,
        leverage_bracket_max: int | None = None,
        maintenance_margin_rate: Decimal = Decimal("0.005"),
        has_open_position: bool = False,
        has_open_plan: bool = False,
        symbol_is_foreign: bool = False,
        kill_switch_active: bool = False,
        foreign_instance_detected: bool = False,
        book_enabled: bool = True,
        live_allowed: bool = True,
        preflight_valid: bool = True,
        protection_ok: bool = True,
    ) -> ValidationResult:
        """Validate a Trade Plan before it is armed or executed.

        Applies **only** risk-reducing normalisation: quantity floors to the step
        size and prices round to the tick.  Everything else is a rejection.
        """
        now = now or datetime.now(tz=UTC)
        result = ValidationResult(ok=True)

        # -- environment / safety gates ------------------------------------
        if kill_switch_active:
            self._reject(
                result,
                RejectCode.KILL_SWITCH_ACTIVE,
                "The kill switch is active; no new entries are permitted.",
            )
        if foreign_instance_detected:
            self._reject(
                result,
                RejectCode.FOREIGN_INSTANCE_DETECTED,
                "Another NEELDESK installation's orders were found on this account; "
                "new entries are blocked.",
            )
        if not book_enabled:
            self._reject(
                result, RejectCode.BOOK_DISABLED, f"The {book.value} book is switched off."
            )
        if book is Book.LIVE and not live_allowed:
            self._reject(
                result,
                RejectCode.LIVE_NOT_ALLOWED,
                "LIVE trading is not allowed (ALLOW_LIVE is false).",
            )
        if book is Book.LIVE and not preflight_valid:
            self._reject(
                result,
                RejectCode.PREFLIGHT_INVALID,
                "A passing preflight from the last 24 hours with an unchanged "
                "configuration is required before LIVE can take new entries.",
            )
        if not protection_ok:
            self._reject(
                result,
                RejectCode.POSITION_NOT_PROTECTED,
                "An existing position is not PROTECTED; no new entry may be placed.",
            )
        if symbol_is_foreign:
            self._reject(
                result,
                RejectCode.SYMBOL_FOREIGN,
                f"{plan.symbol} has a position or open orders NEELDESK did not create; "
                "the symbol is marked FOREIGN and is never touched.",
            )
        if has_open_position:
            self._reject(
                result,
                RejectCode.POSITION_ALREADY_OPEN,
                f"{plan.symbol} already has an open position in the {book.value} book.",
            )
        if has_open_plan:
            self._reject(
                result,
                RejectCode.POSITION_ALREADY_OPEN,
                f"{plan.symbol} already has an active plan in the {book.value} book.",
            )

        # -- symbol / data quality -----------------------------------------
        if filters.symbol != plan.symbol:
            self._reject(
                result,
                RejectCode.SYMBOL_UNKNOWN,
                f"Filters are for {filters.symbol} but the plan is for {plan.symbol}.",
            )
        if not filters.is_tradable:
            self._reject(
                result,
                RejectCode.SYMBOL_NOT_TRADABLE,
                f"{plan.symbol} status is {filters.status}, not TRADING.",
            )
        if data_age_seconds is None:
            self._reject(
                result,
                RejectCode.DATA_MISSING,
                "No market-data timestamp was supplied; refusing to act on unknown data.",
            )
        elif data_age_seconds > self.max_data_age_seconds:
            self._reject(
                result,
                RejectCode.DATA_STALE,
                f"Market data is {data_age_seconds:.1f}s old, which exceeds the "
                f"{self.max_data_age_seconds}s limit.",
                {"data_age_seconds": data_age_seconds},
            )
        if spread_bps is not None and spread_bps > self.max_spread_bps:
            self._reject(
                result,
                RejectCode.SPREAD_TOO_WIDE,
                f"Spread is {spread_bps} bps, above the {self.max_spread_bps} bps limit.",
                {"spread_bps": str(spread_bps)},
            )

        # -- plan lifetime -------------------------------------------------
        valid_until = plan.valid_until if plan.valid_until.tzinfo else plan.valid_until.replace(tzinfo=UTC)
        if valid_until <= now:
            self._reject(
                result,
                RejectCode.PLAN_EXPIRED,
                f"The plan expired at {valid_until.isoformat()}.",
            )

        # -- price geometry ------------------------------------------------
        price = to_decimal(reference_price)
        if price <= 0:
            self._reject(result, RejectCode.DATA_MISSING, "Reference price is not positive.")
            return self._finalize(result)

        low, high = plan.entry_zone
        normalized_low = round_tick(low, filters.tick_size)
        normalized_high = round_tick(high, filters.tick_size)
        if normalized_low > normalized_high:
            self._reject(
                result,
                RejectCode.INVALID_GEOMETRY,
                f"Entry zone is inverted after tick rounding: [{normalized_low}, {normalized_high}].",
            )
            return self._finalize(result)

        # The current price must be inside (or on) the entry zone for a market
        # entry, and within a tolerance for a pending trigger.
        entry_reference = plan.entry_reference
        if plan.trigger.type.value == "MARKET":
            if not (normalized_low <= price <= normalized_high):
                self._reject(
                    result,
                    RejectCode.PRICE_OUTSIDE_ENTRY_ZONE,
                    f"Price {price} is outside the entry zone "
                    f"[{normalized_low}, {normalized_high}] for a MARKET entry.",
                )

        normalized_stop = round_tick(plan.stop_loss, filters.tick_size)
        if plan.direction is Direction.LONG:
            if normalized_stop >= entry_reference:
                self._reject(
                    result,
                    RejectCode.WRONG_SIDE_STOP,
                    f"LONG stop {normalized_stop} must be below the entry reference "
                    f"{entry_reference}.",
                )
        else:
            if normalized_stop <= entry_reference:
                self._reject(
                    result,
                    RejectCode.WRONG_SIDE_STOP,
                    f"SHORT stop {normalized_stop} must be above the entry reference "
                    f"{entry_reference}.",
                )

        # -- leverage bracket ----------------------------------------------
        if leverage_bracket_max is not None and plan.leverage > leverage_bracket_max:
            self._reject(
                result,
                RejectCode.LEVERAGE_ABOVE_BRACKET,
                f"Leverage {plan.leverage}x exceeds the exchange bracket maximum "
                f"{leverage_bracket_max}x for {plan.symbol}.",
            )

        # -- liquidation distance ------------------------------------------
        liq = liquidation_price(
            plan.direction, entry_reference, plan.leverage, maint_margin_rate=maintenance_margin_rate
        )
        result.liquidation_price = liq
        if plan.direction is Direction.LONG:
            if normalized_stop <= liq:
                self._reject(
                    result,
                    RejectCode.STOP_BEYOND_LIQUIDATION,
                    f"LONG stop {normalized_stop} is at or beyond the liquidation price "
                    f"{liq}; the position could be liquidated before the stop triggers.",
                    {"stop": str(normalized_stop), "liquidation": str(liq)},
                )
        else:
            if normalized_stop >= liq:
                self._reject(
                    result,
                    RejectCode.STOP_BEYOND_LIQUIDATION,
                    f"SHORT stop {normalized_stop} is at or beyond the liquidation price "
                    f"{liq}; the position could be liquidated before the stop triggers.",
                    {"stop": str(normalized_stop), "liquidation": str(liq)},
                )

        # -- sizing --------------------------------------------------------
        equity = to_decimal(equity)
        if equity <= 0:
            self._reject(
                result,
                RejectCode.INSUFFICIENT_MARGIN,
                "Book equity is not positive; there is no capital to size against.",
            )
            return self._finalize(result)

        margin_target = equity * (plan.margin_pct / Decimal("100"))
        notional_target = margin_target * Decimal(plan.leverage)
        raw_qty = notional_target / price
        qty = round_step_down(raw_qty, filters.effective_step)
        result.normalized_qty = qty
        result.notional = qty * price
        result.required_margin = (qty * price) / Decimal(plan.leverage)

        if qty <= 0:
            min_qty_zero = filters.min_order_quantity(price)
            min_notional_zero = filters.min_order_notional(price)
            self._reject(
                result,
                RejectCode.INSUFFICIENT_MIN_NOTIONAL,
                f"A margin of {margin_target} at {plan.leverage}x cannot buy one step "
                f"({filters.effective_step}) of {plan.symbol} at {price}. The exchange "
                f"requires at least {min_qty_zero} "
                f"({min_notional_zero} USDT) = {filters.min_margin(price, plan.leverage)} "
                "USDT of margin at this leverage. The size is NOT rounded up.",
                {
                    "margin_target": str(margin_target),
                    "step_size": str(filters.effective_step),
                    "price": str(price),
                    "min_order_quantity": str(min_qty_zero),
                    "min_order_notional": str(min_notional_zero),
                    "min_margin": str(filters.min_margin(price, plan.leverage)),
                    "leverage": plan.leverage,
                },
            )
            return self._finalize(result)

        min_qty = filters.min_order_quantity(price)
        min_notional = filters.min_order_notional(price)
        if qty < min_qty or qty * price < filters.effective_min_notional:
            # NEVER round up: a larger size than the agent asked for is a risk
            # increase the agent did not authorise (spec section 8.1 and 16).
            self._reject(
                result,
                RejectCode.INSUFFICIENT_MIN_NOTIONAL,
                f"Computed size {qty} ({qty * price} USDT) is below the exchange "
                f"minimum {min_qty} ({min_notional} USDT) for {plan.symbol}. "
                "The size is NOT rounded up. Choose a larger margin_pct, a higher "
                "leverage, or another symbol, or answer NO_TRADE.",
                {
                    "computed_qty": str(qty),
                    "computed_notional": str(qty * price),
                    "min_order_quantity": str(min_qty),
                    "min_order_notional": str(min_notional),
                    "min_margin": str(filters.min_margin(price, plan.leverage)),
                    "leverage": plan.leverage,
                },
            )
            return self._finalize(result)

        # -- margin availability -------------------------------------------
        buffer_factor = Decimal(1) + (self.margin_buffer_pct / Decimal("100"))
        needed = result.required_margin * buffer_factor
        if needed > to_decimal(available_margin):
            self._reject(
                result,
                RejectCode.INSUFFICIENT_MARGIN,
                f"Required margin {result.required_margin} plus a "
                f"{self.margin_buffer_pct}% fee buffer ({needed}) exceeds the available "
                f"margin {available_margin}. The size is NOT reduced; answer NO_TRADE "
                "or choose a smaller margin_pct.",
                {
                    "required_margin": str(result.required_margin),
                    "required_with_buffer": str(needed),
                    "available_margin": str(available_margin),
                },
            )

        # -- targets -------------------------------------------------------
        normalized_targets: list[tuple[TakeProfit, Decimal]] = []
        for tp in plan.take_profits:
            explicit = tp.price
            if explicit is not None:
                tp_price = round_tick(explicit, filters.tick_size)
                if plan.direction is Direction.LONG and tp_price <= entry_reference:
                    self._reject(
                        result,
                        RejectCode.INVALID_GEOMETRY,
                        f"LONG take-profit {tp_price} is not above the entry reference "
                        f"{entry_reference}.",
                    )
                if plan.direction is Direction.SHORT and tp_price >= entry_reference:
                    self._reject(
                        result,
                        RejectCode.INVALID_GEOMETRY,
                        f"SHORT take-profit {tp_price} is not below the entry reference "
                        f"{entry_reference}.",
                    )
            else:
                tp_price = round_tick(plan.r_price(tp.r), filters.tick_size)
            normalized_targets.append((tp, tp_price))

        # -- partial-exit viability (spec section 8.1) ---------------------
        if len(normalized_targets) > 1:
            step = filters.effective_step
            total_pct = sum(tp.close_pct for tp, _ in normalized_targets)
            legs: list[Decimal] = []
            allocated = ZERO
            for tp, _ in normalized_targets:
                leg = round_step_down(qty * to_decimal(str(tp.close_pct)) / Decimal("100"), step)
                legs.append(leg)
                allocated += leg
            remainder = qty - allocated
            too_small = [leg for leg in legs if leg < min_qty]
            if total_pct < 100.0 and remainder > 0 and remainder < min_qty:
                too_small.append(remainder)
            if too_small:
                result.warnings.append(
                    "Partial take-profits cannot each meet the exchange minimum "
                    f"({min_qty}); the executor will collapse the exit into a single "
                    "target/trail exit without changing the total size."
                )

        result.normalized_stop = normalized_stop
        result.normalized_entry = entry_reference
        result.normalized_targets = normalized_targets
        return self._finalize(result)

    # ------------------------------------------------------------------
    # Order validation
    # ------------------------------------------------------------------

    def validate_order(
        self,
        request: OrderRequest,
        *,
        filters: SymbolFilters,
        reference_price: Decimal,
        position_qty: Decimal = ZERO,
        available_margin: Decimal = ZERO,
        is_entry: bool = True,
    ) -> ValidationResult:
        """Validate one order request against the exchange filters."""
        result = ValidationResult(ok=True)
        price = to_decimal(reference_price)
        qty = to_decimal(request.quantity)

        if filters.symbol != request.symbol:
            self._reject(
                result,
                RejectCode.SYMBOL_UNKNOWN,
                f"Filters are for {filters.symbol} but the order is for {request.symbol}.",
            )
        if not filters.is_tradable:
            self._reject(
                result,
                RejectCode.SYMBOL_NOT_TRADABLE,
                f"{request.symbol} status is {filters.status}, not TRADING.",
            )

        allowed_types = {
            "MARKET",
            "LIMIT",
            "STOP",
            "STOP_MARKET",
            "TAKE_PROFIT",
            "TAKE_PROFIT_MARKET",
            "TRAILING_STOP_MARKET",
        }
        if request.order_type not in allowed_types:
            self._reject(
                result,
                RejectCode.UNSUPPORTED_ORDER_TYPE,
                f"Order type {request.order_type} is not supported by NEELDESK.",
            )

        if not request.close_position:
            if qty <= 0:
                self._reject(
                    result, RejectCode.QUANTITY_BELOW_MIN, "Order quantity must be positive."
                )
                return self._finalize(result)
            step = filters.effective_step
            if step > 0 and (qty / step) != (qty / step).to_integral_value():
                self._reject(
                    result,
                    RejectCode.QUANTITY_NOT_ON_STEP,
                    f"Quantity {qty} is not a multiple of stepSize {step}.",
                )
            if qty < filters.effective_min_qty:
                self._reject(
                    result,
                    RejectCode.QUANTITY_BELOW_MIN,
                    f"Quantity {qty} is below minQty {filters.effective_min_qty}.",
                )
            notional = qty * price
            result.notional = notional
            if notional < filters.effective_min_notional:
                self._reject(
                    result,
                    RejectCode.NOTIONAL_BELOW_MIN,
                    f"Notional {notional} is below MIN_NOTIONAL "
                    f"{filters.effective_min_notional}.",
                )

        if request.price is not None:
            order_price = to_decimal(request.price)
            rounded = round_tick(order_price, filters.tick_size)
            if rounded != order_price:
                self._reject(
                    result,
                    RejectCode.PRICE_NOT_ON_TICK,
                    f"Price {order_price} is not a multiple of tickSize {filters.tick_size}.",
                )

        if request.stop_price is not None:
            stop = to_decimal(request.stop_price)
            rounded_stop = round_tick(stop, filters.tick_size)
            if rounded_stop != stop:
                self._reject(
                    result,
                    RejectCode.PRICE_NOT_ON_TICK,
                    f"Stop price {stop} is not a multiple of tickSize {filters.tick_size}.",
                )
            if request.side == "BUY" and stop >= price:
                # A protective BUY stop (closing a SHORT) must be above the market.
                if not is_entry:
                    self._reject(
                        result,
                        RejectCode.WRONG_SIDE_STOP,
                        f"A protective BUY stop {stop} must be above the market price "
                        f"{price} to close a SHORT.",
                    )
            if request.side == "SELL" and stop <= price:
                if not is_entry:
                    self._reject(
                        result,
                        RejectCode.WRONG_SIDE_STOP,
                        f"A protective SELL stop {stop} must be below the market price "
                        f"{price} to close a LONG.",
                    )

        # reduce-only orders may never exceed the position they reduce.
        if request.reduce_only and position_qty != 0:
            if request.side == "SELL" and position_qty < 0:
                self._reject(
                    result,
                    RejectCode.REDUCE_ONLY_VIOLATION,
                    "A reduce-only SELL cannot reduce a SHORT position.",
                )
            elif request.side == "BUY" and position_qty > 0:
                self._reject(
                    result,
                    RejectCode.REDUCE_ONLY_VIOLATION,
                    "A reduce-only BUY cannot reduce a LONG position.",
                )
            elif not request.close_position and qty > abs(position_qty):
                self._reject(
                    result,
                    RejectCode.EXCEEDS_POSITION,
                    f"Reduce-only quantity {qty} exceeds the position size "
                    f"{abs(position_qty)}.",
                )

        if is_entry and request.order_type == "MARKET":
            required = (qty * price) / Decimal(max(1, 1))
            result.required_margin = required
            if available_margin > 0 and required > available_margin:
                self._reject(
                    result,
                    RejectCode.INSUFFICIENT_MARGIN,
                    f"Order notional {required} exceeds the available margin "
                    f"{available_margin}.",
                )
        return self._finalize(result)

    def validate_algo_order(
        self,
        request: AlgoOrderRequest,
        *,
        filters: SymbolFilters,
        reference_price: Decimal,
        position_qty: Decimal = ZERO,
        position_direction: Direction | None = None,
        liquidation: Decimal | None = None,
    ) -> ValidationResult:
        """Validate a protective conditional order.

        This is the check that guarantees spec section 16's self-test:
        *"a stop is always on the correct side and before liquidation"*.
        """
        result = ValidationResult(ok=True)
        price = to_decimal(reference_price)
        trigger = to_decimal(request.trigger_price)

        if not filters.is_tradable:
            self._reject(
                result,
                RejectCode.SYMBOL_NOT_TRADABLE,
                f"{request.symbol} status is {filters.status}, not TRADING.",
            )

        rounded = round_tick(trigger, filters.tick_size)
        if rounded != trigger:
            self._reject(
                result,
                RejectCode.PRICE_NOT_ON_TICK,
                f"Trigger price {trigger} is not a multiple of tickSize {filters.tick_size}.",
            )

        if position_direction is Direction.LONG:
            if request.side != "SELL":
                self._reject(
                    result,
                    RejectCode.WRONG_SIDE_STOP,
                    "A LONG position's protective order must be a SELL.",
                )
            if request.order_type in {"STOP", "STOP_MARKET"} and trigger >= price:
                self._reject(
                    result,
                    RejectCode.WRONG_SIDE_STOP,
                    f"A LONG stop must trigger below the market: {trigger} >= {price}.",
                )
            if request.order_type in {"TAKE_PROFIT", "TAKE_PROFIT_MARKET"} and trigger <= price:
                self._reject(
                    result,
                    RejectCode.WRONG_SIDE_STOP,
                    f"A LONG take-profit must trigger above the market: {trigger} <= {price}.",
                )
        elif position_direction is Direction.SHORT:
            if request.side != "BUY":
                self._reject(
                    result,
                    RejectCode.WRONG_SIDE_STOP,
                    "A SHORT position's protective order must be a BUY.",
                )
            if request.order_type in {"STOP", "STOP_MARKET"} and trigger <= price:
                self._reject(
                    result,
                    RejectCode.WRONG_SIDE_STOP,
                    f"A SHORT stop must trigger above the market: {trigger} <= {price}.",
                )
            if request.order_type in {"TAKE_PROFIT", "TAKE_PROFIT_MARKET"} and trigger >= price:
                self._reject(
                    result,
                    RejectCode.WRONG_SIDE_STOP,
                    f"A SHORT take-profit must trigger below the market: {trigger} >= {price}.",
                )

        # The stop must sit strictly before liquidation.
        if liquidation is not None and liquidation > 0 and position_direction is not None:
            if position_direction is Direction.LONG and trigger <= liquidation:
                self._reject(
                    result,
                    RejectCode.STOP_BEYOND_LIQUIDATION,
                    f"LONG stop {trigger} is at or beyond liquidation {liquidation}.",
                )
            if position_direction is Direction.SHORT and trigger >= liquidation:
                self._reject(
                    result,
                    RejectCode.STOP_BEYOND_LIQUIDATION,
                    f"SHORT stop {trigger} is at or beyond liquidation {liquidation}.",
                )

        if not request.close_position and request.quantity is not None:
            qty = to_decimal(request.quantity)
            if qty <= 0:
                self._reject(
                    result, RejectCode.QUANTITY_BELOW_MIN, "Algo order quantity must be positive."
                )
            elif position_qty != 0 and qty > abs(position_qty):
                self._reject(
                    result,
                    RejectCode.EXCEEDS_POSITION,
                    f"Stop quantity {qty} exceeds the position size {abs(position_qty)}. "
                    "The stop quantity must follow the filled quantity.",
                )
            elif qty < filters.effective_min_qty and not request.close_position:
                self._reject(
                    result,
                    RejectCode.QUANTITY_BELOW_MIN,
                    f"Stop quantity {qty} is below minQty {filters.effective_min_qty}; "
                    "use closePosition instead of a partial quantity.",
                )

        if request.order_type == "TRAILING_STOP_MARKET" and request.callback_rate is not None:
            rate = to_decimal(request.callback_rate)
            if rate < Decimal("0.1") or rate > Decimal("5"):
                self._reject(
                    result,
                    RejectCode.FILTER_VIOLATION,
                    f"Trailing callbackRate {rate} must be between 0.1 and 5.",
                )
        return self._finalize(result)

    # ------------------------------------------------------------------
    # Self-test used by preflight
    # ------------------------------------------------------------------

    def self_test(self) -> dict[str, Any]:
        """Deterministic safety self-test required by spec section 16.

        Proves, with no network access, that:

        * a stop is always on the correct side,
        * a stop is always before liquidation,
        * no entry can leave without a stop plan,
        * the host guard is active,
        * the kill-switch path is reachable.
        """
        from neeldesk.config import NeeldeskEnv
        from neeldesk.exchange.guard import (
            HostGuard,
            HostGuardError,
            MainnetWriteBlockedError,
        )

        checks: list[dict[str, Any]] = []

        def record(name: str, ok: bool, detail: str) -> None:
            checks.append({"check": name, "ok": ok, "detail": detail})

        # 1. Stop side.
        filters = SymbolFilters(
            symbol="TESTUSDT",
            tick_size=Decimal("0.01"),
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("5"),
        )
        long_stop_ok = self.validate_algo_order(
            AlgoOrderRequest(
                symbol="TESTUSDT",
                side="SELL",
                order_type="STOP_MARKET",
                trigger_price=Decimal("99.00"),
                client_algo_id="ND_test_P_000000_stop_00001",
                book=Book.PAPER,
            ),
            filters=filters,
            reference_price=Decimal("100.00"),
            position_qty=Decimal("1"),
            position_direction=Direction.LONG,
        ).ok
        long_stop_bad = not self.validate_algo_order(
            AlgoOrderRequest(
                symbol="TESTUSDT",
                side="SELL",
                order_type="STOP_MARKET",
                trigger_price=Decimal("101.00"),
                client_algo_id="ND_test_P_000000_stop_00002",
                book=Book.PAPER,
            ),
            filters=filters,
            reference_price=Decimal("100.00"),
            position_qty=Decimal("1"),
            position_direction=Direction.LONG,
        ).ok
        record(
            "stop_correct_side",
            long_stop_ok and long_stop_bad,
            "A LONG stop below the market passes; above the market is refused.",
        )

        # 2. Stop before liquidation.
        liq = liquidation_price(Direction.LONG, Decimal("100"), 10)
        before_ok = self.validate_algo_order(
            AlgoOrderRequest(
                symbol="TESTUSDT",
                side="SELL",
                order_type="STOP_MARKET",
                trigger_price=Decimal("95.00"),
                client_algo_id="ND_test_P_000000_stop_00003",
                book=Book.PAPER,
            ),
            filters=filters,
            reference_price=Decimal("100.00"),
            position_qty=Decimal("1"),
            position_direction=Direction.LONG,
            liquidation=liq,
        ).ok
        beyond_bad = not self.validate_algo_order(
            AlgoOrderRequest(
                symbol="TESTUSDT",
                side="SELL",
                order_type="STOP_MARKET",
                trigger_price=liq - Decimal("0.01"),
                client_algo_id="ND_test_P_000000_stop_00004",
                book=Book.PAPER,
            ),
            filters=filters,
            reference_price=Decimal("100.00"),
            position_qty=Decimal("1"),
            position_direction=Direction.LONG,
            liquidation=liq,
        ).ok
        record(
            "stop_before_liquidation",
            before_ok and beyond_bad,
            f"Stop at 95 passes; stop at/below liquidation {liq} is refused.",
        )

        # 3. No entry without a stop plan.
        plan = TradePlan(
            symbol="TESTUSDT",
            direction=Direction.LONG,
            trigger={"type": "MARKET", "timeframe": "15m", "price": Decimal("100")},
            entry_zone=[Decimal("99.50"), Decimal("100.50")],
            stop_loss=Decimal("99.00"),
            take_profits=[TakeProfit(r=1, price=None, close_pct=100)],
            margin_pct=Decimal("50"),
            leverage=5,
            valid_until=datetime.now(tz=UTC),
        )
        no_stop_rejected = False
        try:
            TradePlan(
                symbol="TESTUSDT",
                direction=Direction.LONG,
                trigger={"type": "MARKET", "timeframe": "15m", "price": Decimal("100")},
                entry_zone=[Decimal("99.50"), Decimal("100.50")],
                stop_loss=Decimal("100.60"),  # wrong side -> schema refuses
                take_profits=[],
                margin_pct=Decimal("50"),
                leverage=5,
                valid_until=datetime.now(tz=UTC),
            )
        except Exception:
            no_stop_rejected = True
        record(
            "no_entry_without_valid_stop",
            no_stop_rejected and plan.stop_loss < plan.entry_zone[0],
            "A plan whose stop is on the wrong side cannot even be constructed.",
        )

        # 4. Host guard active.
        guard = HostGuard(NeeldeskEnv.DEMO)
        guard_blocks = False
        try:
            guard.check_rest("https://fapi.binance.com/fapi/v1/order", "POST")
        except (MainnetWriteBlockedError, HostGuardError):
            guard_blocks = True
        unknown_blocks = False
        try:
            guard.check_rest("https://example.invalid/fapi/v1/time", "GET")
        except HostGuardError:
            unknown_blocks = True
        record(
            "host_guard_active",
            guard_blocks and unknown_blocks,
            "A non-prod environment cannot write to mainnet and unknown hosts are refused.",
        )

        # 5. Kill-switch path.
        kill_ok = False
        try:
            from neeldesk.execution.kill_switch import KillSwitchState  # noqa: F401

            kill_ok = True
        except Exception as exc:  # pragma: no cover - import guard
            kill_ok = False
            checks.append(
                {
                    "check": "kill_switch_importable",
                    "ok": False,
                    "detail": f"Kill-switch module failed to import: {exc}",
                }
            )
        record("kill_switch_path", kill_ok, "The kill-switch module imports and is reachable.")

        # 6. Sizing never rounds up.
        small = TradePlan(
            symbol="TESTUSDT",
            direction=Direction.LONG,
            trigger={"type": "MARKET", "timeframe": "15m", "price": Decimal("100")},
            entry_zone=[Decimal("99.50"), Decimal("100.50")],
            stop_loss=Decimal("98.00"),
            take_profits=[],
            margin_pct=Decimal("0.001"),
            leverage=1,
            valid_until=datetime.now(tz=UTC),
        )
        result = self.validate_plan(
            small,
            filters=SymbolFilters(
                symbol="TESTUSDT",
                tick_size=Decimal("0.01"),
                step_size=Decimal("0.001"),
                min_qty=Decimal("0.001"),
                min_notional=Decimal("50"),
            ),
            book=Book.PAPER,
            equity=Decimal("20"),
            available_margin=Decimal("20"),
            reference_price=Decimal("100"),
            data_age_seconds=0.1,
        )
        record(
            "sizing_never_rounds_up",
            (not result.ok) and result.normalized_qty is not None and result.normalized_qty <= 0,
            "A too-small size is rejected with the computed size, never rounded up.",
        )

        return {
            "passed": all(c["ok"] for c in checks),
            "checks": checks,
            "code_version": self.code_version,
        }

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    @staticmethod
    def _reject(result: ValidationResult, code: RejectCode, message: str, detail: dict | None = None) -> None:
        result.ok = False
        result.rejections.append(Rejection(code=code, message=message, detail=detail or {}))

    @staticmethod
    def _finalize(result: ValidationResult) -> ValidationResult:
        return result


__all__ = [
    "OrderValidator",
    "RejectCode",
    "Rejection",
    "ValidationResult",
    "liquidation_price",
]
