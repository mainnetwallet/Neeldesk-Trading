"""Decimal-safe money, price and quantity arithmetic.

Every monetary value in NEELDESK is a :class:`decimal.Decimal`.  Floats are only
ever accepted at the edge (JSON payloads from exchanges, chart values for the
browser) and are converted immediately.  The helpers here centralise the
rounding rules so that order validation, PnL and the backtester can never
disagree about a tick or a step.

Rounding rules (spec section 10 — "Rounding to tick and step size is allowed
(quantity rounds down)"):

* ``round_step_down`` — quantity always floors to the step size.  Never rounds a
  size up, because that would silently increase risk beyond the agent's plan.
* ``round_tick`` — price rounds to the nearest tick for entry/exit levels, and
  ``round_tick_down``/``round_tick_up`` are provided where direction matters
  (for example a stop that must stay on the safe side).
"""

from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation, localcontext
from typing import Any

#: Decimal context precision used for intermediate math.  Large enough for
#: notional values in the billions with 10 decimal places of a satoshi.
PRECISION = 40

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
BPS = Decimal("10000")


def to_decimal(value: Any, default: Decimal | None = None) -> Decimal:
    """Convert ``value`` to :class:`Decimal` without float artefacts.

    ``float`` inputs go through ``str`` so that ``0.1`` becomes ``Decimal("0.1")``
    rather than ``Decimal("0.1000000000000000055511151231257827")``.
    """
    if isinstance(value, Decimal):
        return value
    if value is None:
        if default is not None:
            return default
        raise ValueError("Cannot convert None to Decimal")
    if isinstance(value, bool):
        raise ValueError("Refusing to interpret a bool as a Decimal")
    if isinstance(value, float):
        value = repr(value)
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        if default is not None:
            return default
        raise ValueError(f"Cannot convert {value!r} to Decimal") from exc


def to_float(value: Decimal | None) -> float | None:
    """Lossy conversion for JSON/UI transport only."""
    return None if value is None else float(value)


def as_str(value: Decimal | None, *, places: int | None = None) -> str | None:
    """Canonical string form used by the HTTP API contract."""
    if value is None:
        return None
    if places is not None:
        value = value.quantize(Decimal(1).scaleb(-places))
    return format(value, "f")


def quantize(value: Decimal, step: Decimal, rounding: str = ROUND_DOWN) -> Decimal:
    """Round ``value`` to the nearest multiple of ``step``.

    A non-positive or missing step means "no rounding", which is what the
    exchange reports for a few exotic symbols.
    """
    if step is None or step <= 0:
        return value
    with localcontext() as ctx:
        ctx.prec = PRECISION
        return (value / step).to_integral_value(rounding=rounding) * step


def round_step_down(qty: Decimal, step: Decimal) -> Decimal:
    """Floor a quantity to the exchange's step size (never rounds up)."""
    return quantize(qty, step, ROUND_DOWN)


def round_tick(price: Decimal, tick: Decimal) -> Decimal:
    """Round a price to the nearest tick."""
    return quantize(price, tick, ROUND_HALF_UP)


def round_tick_down(price: Decimal, tick: Decimal) -> Decimal:
    return quantize(price, tick, ROUND_DOWN)


def round_tick_up(price: Decimal, tick: Decimal) -> Decimal:
    return quantize(price, tick, ROUND_UP)


def floor_to_precision(value: Decimal, precision: int) -> Decimal:
    """Truncate ``value`` to ``precision`` decimal places (used for display)."""
    exp = Decimal(1).scaleb(-precision)
    return value.quantize(exp, rounding=ROUND_DOWN)


def is_multiple_of(value: Decimal, step: Decimal) -> bool:
    if step is None or step <= 0:
        return True
    with localcontext() as ctx:
        ctx.prec = PRECISION
        return (value / step) == (value / step).to_integral_value()


def bps_between(a: Decimal, b: Decimal) -> Decimal:
    """Spread in basis points between two positive prices."""
    if a <= 0 or b <= 0:
        return ZERO
    mid = (a + b) / 2
    if mid <= 0:
        return ZERO
    return (abs(a - b) / mid) * BPS


def pct_change(new: Decimal, old: Decimal) -> Decimal:
    if old == 0:
        return ZERO
    return ((new - old) / old) * HUNDRED


def safe_div(numerator: Decimal, denominator: Decimal, default: Decimal = ZERO) -> Decimal:
    if denominator == 0:
        return default
    return numerator / denominator


def mean(values: list[Decimal]) -> Decimal:
    if not values:
        return ZERO
    return sum(values, ZERO) / Decimal(len(values))


def stdev(values: list[Decimal]) -> Decimal:
    """Sample standard deviation (n-1).  Returns 0 for fewer than 2 values."""
    n = len(values)
    if n < 2:
        return ZERO
    mu = mean(values)
    variance = sum(((v - mu) ** 2 for v in values), ZERO) / Decimal(n - 1)
    return variance.sqrt()


__all__ = [
    "BPS",
    "HUNDRED",
    "ONE",
    "PRECISION",
    "ZERO",
    "as_str",
    "bps_between",
    "floor_to_precision",
    "is_multiple_of",
    "mean",
    "pct_change",
    "quantize",
    "round_step_down",
    "round_tick",
    "round_tick_down",
    "round_tick_up",
    "safe_div",
    "stdev",
    "to_decimal",
    "to_float",
]
