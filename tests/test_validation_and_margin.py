"""Order validation, minimum-order size and margin reservation tests.

Spec sections 8.1, 10 and 16: the validator is the single authority, it never
resizes the agent's numbers, and a size below the exchange minimum is a
rejection rather than a silent round-up.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from neeldesk.agents.schemas import TakeProfit, TradePlan, Trail, Trigger
from neeldesk.config import Book, Direction
from neeldesk.exchange.models import AlgoOrderRequest, OrderRequest, SymbolFilters
from neeldesk.execution.margin import (
    InsufficientMarginError,
    MarginManager,
    Reservation,
)
from neeldesk.execution.validator import OrderValidator, RejectCode, liquidation_price

NOW = datetime.now(tz=UTC)


def make_plan(
    *,
    symbol: str = "TESTUSDT",
    direction: Direction = Direction.LONG,
    entry_zone: tuple[str, str] = ("99.5", "100.5"),
    stop_loss: str = "98",
    margin_pct: str = "20",
    leverage: int = 10,
    take_profits: list[TakeProfit] | None = None,
    trigger_type: str = "MARKET",
    valid_until: datetime | None = None,
) -> TradePlan:
    return TradePlan(
        symbol=symbol,
        direction=direction,
        trigger=Trigger(type=trigger_type, timeframe="15m", price=Decimal("100")),
        entry_zone=[Decimal(entry_zone[0]), Decimal(entry_zone[1])],
        stop_loss=Decimal(stop_loss),
        take_profits=take_profits or [TakeProfit(r=1, price=None, close_pct=100)],
        trail=Trail(mode="NONE"),
        margin_pct=Decimal(margin_pct),
        leverage=leverage,
        valid_until=valid_until or NOW + timedelta(minutes=10),
    )


def validate(plan: TradePlan, filters: SymbolFilters, validator: OrderValidator, **overrides):
    kwargs = {
        "filters": filters,
        "book": Book.PAPER,
        "equity": Decimal("100"),
        "available_margin": Decimal("100"),
        "reference_price": Decimal("100"),
        "data_age_seconds": 0.5,
        "spread_bps": Decimal("2"),
    }
    kwargs.update(overrides)
    return validator.validate_plan(plan, **kwargs)


# --------------------------------------------------------------------------
# Happy path and normalisation
# --------------------------------------------------------------------------


def test_valid_plan_is_accepted_and_sized(validator, test_filters) -> None:
    result = validate(make_plan(), test_filters, validator)
    assert result.ok, result.reason
    # 20% of 100 equity = 20 margin, at 10x = 200 notional, /100 = 2.0 qty
    assert result.normalized_qty == Decimal("2.000")
    assert result.required_margin == pytest.approx(Decimal("20"), abs=Decimal("0.01"))


def test_quantity_floors_to_the_step_size(validator, test_filters) -> None:
    plan = make_plan(margin_pct="33.333", leverage=7)
    result = validate(plan, test_filters, validator)
    assert result.ok, result.reason
    qty = result.normalized_qty
    step = test_filters.effective_step
    assert (qty / step) == (qty / step).to_integral_value()


# --------------------------------------------------------------------------
# Sizing: never round up (spec section 8.1)
# --------------------------------------------------------------------------


def test_size_below_minimum_is_rejected_not_rounded_up(validator, btc_filters) -> None:
    """A small book cannot reach BTCUSDT's 0.001 BTC minimum.

    4% of a 20 USDT book at 10x is 8 USDT of notional, which buys 0.000076 BTC
    and floors to zero at the 0.001 step. The validator must reject and report
    the exchange minimum, never round the size up to 0.001 BTC (~104.6 USDT).
    """
    plan = make_plan(
        symbol="BTCUSDT", entry_zone=("104550", "104700"), stop_loss="100000", margin_pct="4"
    )
    result = validate(
        plan,
        btc_filters,
        validator,
        reference_price=Decimal("104600"),
        equity=Decimal("20"),
        available_margin=Decimal("20"),
    )
    assert not result.ok
    assert result.normalized_qty == Decimal("0.000"), "quantity must floor to zero, not round up"
    codes = {r.code for r in result.rejections}
    assert RejectCode.INSUFFICIENT_MIN_NOTIONAL in codes
    # The computed size is reported so the agent can reason about it...
    rejection = result.rejections[0]
    assert rejection.code is RejectCode.INSUFFICIENT_MIN_NOTIONAL
    # min_qty 0.001 * the reference price 104600 (the spec's 104.6252 figure is
    # at a price of 104625.20, asserted separately in tests/test_scanner.py).
    assert Decimal(rejection.detail["min_order_quantity"]) == Decimal("0.001")
    assert Decimal(rejection.detail["min_order_notional"]) == Decimal("104.600")
    assert "NOT rounded up" in rejection.message


def test_validator_never_increases_the_agent_quantity(validator, test_filters) -> None:
    plan = make_plan(margin_pct="10", leverage=5)
    result = validate(plan, test_filters, validator)
    if result.ok:
        assert result.normalized_qty <= Decimal("0.5")


# --------------------------------------------------------------------------
# Geometry rejections
# --------------------------------------------------------------------------


def test_wrong_side_stop_cannot_even_be_constructed() -> None:
    with pytest.raises(Exception):
        make_plan(stop_loss="101")  # LONG stop above the entry zone


def test_stop_beyond_liquidation_is_rejected(validator, test_filters) -> None:
    """At 100x a LONG stop 2% away is beyond the ~0.5% liquidation distance."""
    plan = make_plan(stop_loss="98", leverage=100, margin_pct="1")
    result = validate(plan, test_filters, validator, reference_price=Decimal("100"))
    assert not result.ok
    assert RejectCode.STOP_BEYOND_LIQUIDATION in {r.code for r in result.rejections}


def test_liquidation_price_math() -> None:
    """Isolated-margin approximation: entry * (1 -+ 1/L + mmr).

    At 10x with a 0.5% maintenance rate a LONG liquidates 9.5% below entry and a
    SHORT 9.5% above, which pins the sign and the magnitude of the formula.
    """
    assert liquidation_price(Direction.LONG, Decimal("100"), 10) == Decimal("90.500")
    assert liquidation_price(Direction.SHORT, Decimal("100"), 10) == Decimal("109.500")
    assert liquidation_price(Direction.LONG, Decimal("100"), 20) == Decimal("95.500")
    # Liquidation is always strictly closer than the full notional: a LONG
    # liquidation price is below entry and a SHORT one is above.
    for leverage in (2, 5, 10, 25, 50, 100, 125):
        long_liq = liquidation_price(Direction.LONG, Decimal("100"), leverage)
        short_liq = liquidation_price(Direction.SHORT, Decimal("100"), leverage)
        assert Decimal("0") < long_liq < Decimal("100") < short_liq
        # Tighter margin means liquidation closer to entry.
        assert liquidation_price(Direction.LONG, Decimal("100"), leverage * 2) > long_liq


def test_market_trigger_outside_entry_zone_is_rejected(validator, test_filters) -> None:
    plan = make_plan()
    result = validate(plan, test_filters, validator, reference_price=Decimal("110"))
    assert not result.ok
    assert RejectCode.PRICE_OUTSIDE_ENTRY_ZONE in {r.code for r in result.rejections}


def test_expired_plan_is_rejected(validator, test_filters) -> None:
    plan = make_plan(valid_until=NOW - timedelta(minutes=1))
    result = validate(plan, test_filters, validator)
    assert not result.ok
    assert RejectCode.PLAN_EXPIRED in {r.code for r in result.rejections}


# --------------------------------------------------------------------------
# Data quality and safety gates
# --------------------------------------------------------------------------


def test_stale_data_is_rejected(validator, test_filters) -> None:
    result = validate(make_plan(), test_filters, validator, data_age_seconds=99.0)
    assert not result.ok
    assert RejectCode.DATA_STALE in {r.code for r in result.rejections}


def test_missing_data_age_is_rejected(validator, test_filters) -> None:
    result = validate(make_plan(), test_filters, validator, data_age_seconds=None)
    assert not result.ok
    assert RejectCode.DATA_MISSING in {r.code for r in result.rejections}


def test_wide_spread_is_rejected(validator, test_filters) -> None:
    result = validate(make_plan(), test_filters, validator, spread_bps=Decimal("100"))
    assert not result.ok
    assert RejectCode.SPREAD_TOO_WIDE in {r.code for r in result.rejections}


@pytest.mark.parametrize(
    "override,code",
    [
        ({"kill_switch_active": True}, RejectCode.KILL_SWITCH_ACTIVE),
        ({"foreign_instance_detected": True}, RejectCode.FOREIGN_INSTANCE_DETECTED),
        ({"has_open_position": True}, RejectCode.POSITION_ALREADY_OPEN),
        ({"has_open_plan": True}, RejectCode.POSITION_ALREADY_OPEN),
        ({"symbol_is_foreign": True}, RejectCode.SYMBOL_FOREIGN),
        ({"protection_ok": False}, RejectCode.POSITION_NOT_PROTECTED),
        ({"book_enabled": False}, RejectCode.BOOK_DISABLED),
    ],
)
def test_safety_gates_reject(validator, test_filters, override, code) -> None:
    result = validate(make_plan(), test_filters, validator, **override)
    assert not result.ok
    assert code in {r.code for r in result.rejections}


def test_live_requires_allow_live_and_preflight(validator, test_filters) -> None:
    denied = validate(make_plan(), test_filters, validator, book=Book.LIVE, live_allowed=False)
    assert RejectCode.LIVE_NOT_ALLOWED in {r.code for r in denied.rejections}
    stale = validate(make_plan(), test_filters, validator, book=Book.LIVE, preflight_valid=False)
    assert RejectCode.PREFLIGHT_INVALID in {r.code for r in stale.rejections}


def test_tradability_is_enforced(validator) -> None:
    halted = SymbolFilters(symbol="TESTUSDT", status="SETTLING")
    result = validate(make_plan(), halted, validator)
    assert not result.ok
    assert RejectCode.SYMBOL_NOT_TRADABLE in {r.code for r in result.rejections}


def test_leverage_above_bracket_is_rejected(validator, test_filters) -> None:
    result = validate(
        make_plan(leverage=50), test_filters, validator, leverage_bracket_max=20
    )
    assert not result.ok
    assert RejectCode.LEVERAGE_ABOVE_BRACKET in {r.code for r in result.rejections}


# --------------------------------------------------------------------------
# Order-level validation
# --------------------------------------------------------------------------


def test_order_off_the_step_grid_is_rejected(validator, test_filters) -> None:
    request = OrderRequest(
        symbol="TESTUSDT", side="BUY", order_type="MARKET",
        quantity=Decimal("0.0005"), client_order_id="ND_x", book=Book.PAPER,
    )
    result = validator.validate_order(request, filters=test_filters, reference_price=Decimal("100"))
    assert not result.ok
    assert RejectCode.QUANTITY_NOT_ON_STEP in {r.code for r in result.rejections}


def test_order_below_min_notional_is_rejected(validator) -> None:
    filters = SymbolFilters(
        symbol="TESTUSDT", tick_size=Decimal("0.01"), step_size=Decimal("0.001"),
        min_qty=Decimal("0.001"), min_notional=Decimal("1000"),
    )
    request = OrderRequest(
        symbol="TESTUSDT", side="BUY", order_type="MARKET",
        quantity=Decimal("1"), client_order_id="ND_x", book=Book.PAPER,
    )
    result = validator.validate_order(request, filters=filters, reference_price=Decimal("100"))
    assert not result.ok
    assert RejectCode.NOTIONAL_BELOW_MIN in {r.code for r in result.rejections}


def test_reduce_only_cannot_exceed_the_position(validator, test_filters) -> None:
    request = OrderRequest(
        symbol="TESTUSDT", side="SELL", order_type="MARKET", quantity=Decimal("5"),
        client_order_id="ND_x", book=Book.PAPER, reduce_only=True,
    )
    result = validator.validate_order(
        request, filters=test_filters, reference_price=Decimal("100"),
        position_qty=Decimal("1"), is_entry=False,
    )
    assert not result.ok
    assert RejectCode.EXCEEDS_POSITION in {r.code for r in result.rejections}


# --------------------------------------------------------------------------
# Algo-order validation: the stop is the last line of defence
# --------------------------------------------------------------------------


def _algo(side: str, order_type: str, trigger: str) -> AlgoOrderRequest:
    return AlgoOrderRequest(
        symbol="TESTUSDT", side=side, order_type=order_type,
        trigger_price=Decimal(trigger), client_algo_id="ND_x", book=Book.PAPER,
    )


def test_stop_must_be_on_the_correct_side_for_long(validator, test_filters) -> None:
    good = validator.validate_algo_order(
        _algo("SELL", "STOP_MARKET", "98"), filters=test_filters,
        reference_price=Decimal("100"), position_qty=Decimal("1"),
        position_direction=Direction.LONG,
    )
    assert good.ok
    bad = validator.validate_algo_order(
        _algo("SELL", "STOP_MARKET", "102"), filters=test_filters,
        reference_price=Decimal("100"), position_qty=Decimal("1"),
        position_direction=Direction.LONG,
    )
    assert not bad.ok
    assert RejectCode.WRONG_SIDE_STOP in {r.code for r in bad.rejections}


def test_stop_must_before_liquidation(validator, test_filters) -> None:
    liq = liquidation_price(Direction.LONG, Decimal("100"), 10)
    safe = validator.validate_algo_order(
        _algo("SELL", "STOP_MARKET", "95"), filters=test_filters,
        reference_price=Decimal("100"), position_qty=Decimal("1"),
        position_direction=Direction.LONG, liquidation=liq,
    )
    assert safe.ok
    unsafe = validator.validate_algo_order(
        _algo("SELL", "STOP_MARKET", str(liq)), filters=test_filters,
        reference_price=Decimal("100"), position_qty=Decimal("1"),
        position_direction=Direction.LONG, liquidation=liq,
    )
    assert not unsafe.ok
    assert RejectCode.STOP_BEYOND_LIQUIDATION in {r.code for r in unsafe.rejections}


def test_stop_quantity_must_follow_the_filled_quantity(validator, test_filters) -> None:
    request = AlgoOrderRequest(
        symbol="TESTUSDT", side="SELL", order_type="STOP_MARKET",
        trigger_price=Decimal("98"), client_algo_id="ND_x", book=Book.PAPER,
        quantity=Decimal("5"),
    )
    result = validator.validate_algo_order(
        request, filters=test_filters, reference_price=Decimal("100"),
        position_qty=Decimal("1"), position_direction=Direction.LONG,
    )
    assert not result.ok
    assert RejectCode.EXCEEDS_POSITION in {r.code for r in result.rejections}


def test_trailing_callback_rate_bounds(validator, test_filters) -> None:
    bad = AlgoOrderRequest(
        symbol="TESTUSDT", side="SELL", order_type="TRAILING_STOP_MARKET",
        trigger_price=Decimal("0"), client_algo_id="ND_x", book=Book.PAPER,
        callback_rate=Decimal("9"),
    )
    result = validator.validate_algo_order(
        bad, filters=test_filters, reference_price=Decimal("100"),
        position_qty=Decimal("1"), position_direction=Direction.LONG,
    )
    assert not result.ok


# --------------------------------------------------------------------------
# Deterministic self-test (the preflight gate)
# --------------------------------------------------------------------------


def test_self_test_passes() -> None:
    result = OrderValidator().self_test()
    assert result["passed"] is True, result["checks"]
    names = {c["check"] for c in result["checks"]}
    assert {
        "stop_correct_side",
        "stop_before_liquidation",
        "no_entry_without_valid_stop",
        "host_guard_active",
        "kill_switch_path",
        "sizing_never_rounds_up",
    } <= names


# --------------------------------------------------------------------------
# Margin reservation
# --------------------------------------------------------------------------


async def test_margin_reservation_succeeds_and_releases() -> None:
    manager = MarginManager(fee_buffer_pct=Decimal("0"))
    reservation = await manager.reserve(
        Book.PAPER, "TESTUSDT", Decimal("20"), fee_estimate=Decimal("0.1"),
        exchange_available=Decimal("100"),
    )
    assert reservation.is_held
    assert manager.held_total(Book.PAPER) == Decimal("20.1")
    released = await manager.release(Book.PAPER, reservation.reservation_id, reason="filled")
    assert released is not None and released.status == "RELEASED"
    assert manager.held_total(Book.PAPER) == 0


async def test_margin_reservation_refuses_and_never_resizes() -> None:
    manager = MarginManager(fee_buffer_pct=Decimal("0"))
    with pytest.raises(InsufficientMarginError) as exc:
        await manager.reserve(
            Book.PAPER, "TESTUSDT", Decimal("50"), fee_estimate=Decimal("1"),
            exchange_available=Decimal("20"),
        )
    assert "NOT resized" in str(exc.value)
    assert manager.held_total(Book.PAPER) == 0


async def test_margin_available_subtracts_held_and_buffer() -> None:
    manager = MarginManager(fee_buffer_pct=Decimal("1"))
    await manager.reserve(
        Book.PAPER, "TESTUSDT", Decimal("10"), fee_estimate=Decimal("0"),
        exchange_available=Decimal("100"),
    )
    # 100 - 10 held - 1% buffer = 89
    assert manager.available(Book.PAPER, Decimal("100")) == Decimal("89")
    assert manager.available(Book.PAPER, Decimal("100"), apply_buffer=False) == Decimal("90")


async def test_margin_reservations_are_serialized() -> None:
    """Two concurrent reservations must not both see the same free margin."""
    manager = MarginManager(fee_buffer_pct=Decimal("0"))
    outcomes = await _race(
        manager.reserve(Book.PAPER, "A", Decimal("15"), fee_estimate=Decimal("0"), exchange_available=Decimal("20")),
        manager.reserve(Book.PAPER, "B", Decimal("15"), fee_estimate=Decimal("0"), exchange_available=Decimal("20")),
    )
    successes = [o for o in outcomes if isinstance(o, Reservation)]
    assert len(successes) == 1
    assert len(manager.held(Book.PAPER)) == 1


async def _race(*coroutines):
    import asyncio

    return await asyncio.gather(*coroutines, return_exceptions=True)


async def test_expired_reservation_is_released() -> None:
    manager = MarginManager(fee_buffer_pct=Decimal("0"), default_ttl_seconds=0)
    await manager.reserve(
        Book.PAPER, "TESTUSDT", Decimal("5"), fee_estimate=Decimal("0"),
        exchange_available=Decimal("100"),
    )
    expired = await manager.expire_stale()
    assert len(expired) == 1
    assert manager.held_total(Book.PAPER) == 0


async def test_books_are_reserved_independently() -> None:
    manager = MarginManager(fee_buffer_pct=Decimal("0"))
    await manager.reserve(
        Book.PAPER, "TESTUSDT", Decimal("10"), fee_estimate=Decimal("0"),
        exchange_available=Decimal("100"),
    )
    assert manager.held_total(Book.PAPER) == Decimal("10")
    assert manager.held_total(Book.LIVE) == 0
