"""The four AI-book setups and the S0 code-only benchmark.

Spec section 6 defines S0–S4.  In the AI books they produce **ideas only**: the
detector says "this pattern is forming on this symbol", and the agent decides
whether to trade, in which direction, and how.  The same functions also drive the
code-only shadow book, where the rules are applied literally with a fixed risk
percentage and the benchmark exits.

The detectors are pure: they take bars and indicator values and return a
:class:`SetupSignal` or ``None``.  There is no I/O, no randomness and no
look-ahead — every value used at bar ``i`` is computed from bars ``<= i``, and a
trigger is only reported once the triggering candle has **closed** (spec section
5: "Candle-close triggers fire on the closed candle, not on a tick").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Sequence

from neeldesk.config import Direction, Regime, SetupId
from neeldesk.money import ZERO, to_decimal


# --------------------------------------------------------------------------
# Bar
# --------------------------------------------------------------------------
#
# ``Bar`` is *re-exported* from :mod:`neeldesk.data.indicators` rather than
# redefined here.  An earlier version declared a second, structurally similar
# ``Bar`` in this module; the two drifted (the indicator version carries
# ``range``, ``typical_price``, ``is_bullish`` and ISO/millisecond coercion) and
# the backtester crashed with ``AttributeError: 'Bar' object has no attribute
# 'range'`` as soon as it handed setup bars to an indicator.
#
# One canonical type removes that whole class of bug: the setup detectors, the
# indicators, the backtester and the chart renderer all share it.
from neeldesk.data.indicators import Bar


@dataclass(slots=True)
class SetupSignal:
    """A detected setup.

    ``direction`` is the signal's own direction.  The AI book may trade against
    it (that becomes ``setup: AGENT``); the benchmark book follows it.
    """

    setup: SetupId
    symbol: str
    direction: Direction
    regime: Regime
    trigger_price: Decimal
    trigger_timeframe: str
    candle_open_time: datetime
    suggested_stop: Decimal
    suggested_targets: list[tuple[float, Decimal]] = field(default_factory=list)
    atr: Decimal = ZERO
    reasons: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    confidence_hint: float = 0.5

    @property
    def key(self) -> str:
        """Idempotency key: one signal per symbol, setup and candle."""
        return f"{self.setup.value}|{self.symbol}|{self.candle_open_time.isoformat()}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "setup": self.setup.value,
            "symbol": self.symbol,
            "direction": self.direction.value,
            "regime": self.regime.value,
            "trigger_price": str(self.trigger_price),
            "trigger_timeframe": self.trigger_timeframe,
            "candle_open_time": self.candle_open_time.isoformat(),
            "suggested_stop": str(self.suggested_stop),
            "suggested_targets": [[r, str(p)] for r, p in self.suggested_targets],
            "atr": str(self.atr),
            "reasons": self.reasons,
            "evidence": {k: (str(v) if isinstance(v, Decimal) else v) for k, v in self.evidence.items()},
            "confidence_hint": self.confidence_hint,
        }


# --------------------------------------------------------------------------
# S0 — Core slow trend (long only), multi-lookback Donchian
# --------------------------------------------------------------------------


@dataclass(slots=True)
class S0State:
    """Per-lookback S0 trend state, persisted between daily closes."""

    in_trend: dict[int, bool] = field(default_factory=dict)
    stop_price: Decimal = ZERO

    def to_dict(self) -> dict[str, Any]:
        return {
            "in_trend": {str(k): v for k, v in self.in_trend.items()},
            "stop_price": str(self.stop_price),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "S0State":
        in_trend = {int(k): bool(v) for k, v in (data.get("in_trend") or {}).items()}
        return cls(in_trend=in_trend, stop_price=to_decimal(data.get("stop_price", "0"), ZERO))


@dataclass(slots=True)
class S0Signal:
    """One S0 evaluation: the active share, the channel stop and any transition."""

    symbol: str
    trend_share: Decimal
    stop_price: Decimal
    upper_channels: dict[int, Decimal]
    exit_channels: dict[int, Decimal]
    entered: bool
    exited: bool
    reasons: list[str] = field(default_factory=list)

    @property
    def is_long(self) -> bool:
        return self.trend_share > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "trend_share": str(self.trend_share),
            "stop_price": str(self.stop_price),
            "upper_channels": {str(k): str(v) for k, v in self.upper_channels.items()},
            "exit_channels": {str(k): str(v) for k, v in self.exit_channels.items()},
            "entered": self.entered,
            "exited": self.exited,
            "reasons": self.reasons,
        }


def donchian_channels(
    bars: Sequence[Bar], lookbacks: Sequence[int], *, last_index: int | None = None
) -> tuple[dict[int, Decimal], dict[int, Decimal]]:
    """Upper (entry) and exit channels for every lookback.

    Spec section 6: *"Upper channel: highest high of the previous N completed
    candles.  Exit channel: lowest low of the previous M = N/2 rounded."*

    "Previous N completed candles" means bars strictly before the evaluation bar,
    which is what removes the look-ahead.  ``last_index`` selects the evaluation
    bar (default: the final bar).
    """
    if not bars:
        return {}, {}
    index = len(bars) - 1 if last_index is None else last_index
    if index < 0:
        return {}, {}
    upper: dict[int, Decimal] = {}
    exit_channel: dict[int, Decimal] = {}
    for lookback in lookbacks:
        n = int(lookback)
        if n <= 0:
            continue
        start = index - n
        if start < 0:
            continue
        window = bars[start:index]
        if len(window) < n:
            continue
        upper[n] = max((bar.high for bar in window), default=ZERO)
        m = max(1, round(n / 2))
        exit_start = index - m
        if exit_start >= 0:
            exit_window = bars[exit_start:index]
            exit_channel[n] = min((bar.low for bar in exit_window), default=ZERO)
    return upper, exit_channel


def evaluate_s0(
    bars: Sequence[Bar],
    *,
    symbol: str,
    lookbacks: Sequence[int],
    state: S0State | None = None,
    last_index: int | None = None,
) -> S0Signal:
    """Evaluate the S0 multi-lookback Donchian trend.

    A lookback is *in trend* after a daily close **strictly above** its upper
    channel and stays in trend until a close **strictly below** its exit channel
    (spec section 6).  The share of lookbacks in trend is the target position
    size fraction, and the stop is the highest active exit channel, ratcheted so
    it never moves down.
    """
    state = state or S0State()
    index = len(bars) - 1 if last_index is None else last_index
    upper, exits = donchian_channels(bars, lookbacks, last_index=index)
    if index < 0 or index >= len(bars) or not upper:
        return S0Signal(
            symbol=symbol,
            trend_share=ZERO,
            stop_price=state.stop_price,
            upper_channels=upper,
            exit_channels=exits,
            entered=False,
            exited=False,
            reasons=["insufficient daily history for any lookback"],
        )

    close = bars[index].close
    entered = False
    exited = False
    reasons: list[str] = []
    active_exits: list[Decimal] = []

    for n, upper_price in upper.items():
        was_in = state.in_trend.get(n, False)
        exit_price = exits.get(n)
        now_in = was_in
        if not was_in and close > upper_price:
            now_in = True
            entered = True
            reasons.append(f"close {close} broke the {n}-day upper channel {upper_price}")
        elif was_in and exit_price is not None and close < exit_price:
            now_in = False
            exited = True
            reasons.append(f"close {close} broke the {n}-day exit channel {exit_price}")
        state.in_trend[n] = now_in
        if now_in and exit_price is not None:
            active_exits.append(exit_price)

    trend_share = (
        Decimal(sum(1 for v in state.in_trend.values() if v)) / Decimal(len(upper))
        if upper
        else ZERO
    )
    # The stop never moves down: ratchet against the previous value.
    if active_exits:
        candidate = max(active_exits)
        state.stop_price = max(state.stop_price, candidate)
    return S0Signal(
        symbol=symbol,
        trend_share=trend_share,
        stop_price=state.stop_price,
        upper_channels=upper,
        exit_channels=exits,
        entered=entered,
        exited=exited,
        reasons=reasons,
    )


# --------------------------------------------------------------------------
# S1 — Trend pullback
# --------------------------------------------------------------------------


def detect_s1(
    *,
    symbol: str,
    bars_15m: Sequence[Bar],
    bars_1h: Sequence[Bar],
    bars_4h: Sequence[Bar],
    ema20_15m: Sequence[Decimal | None],
    atr_15m: Decimal,
    regime_4h: Regime,
    regime_1h: Regime,
    vwap_15m: Decimal | None = None,
    swing_low: Decimal | None = None,
    swing_high: Decimal | None = None,
) -> SetupSignal | None:
    """S1: 4h and 1h agree, 15m pulls back to EMA20/VWAP and closes back with trend.

    The signal fires on the **closed** 15m candle.  Stop: beyond the swing or
    1.5 ATR (spec section 6 benchmark column).
    """
    if regime_4h is not Regime.TREND_UP and regime_4h is not Regime.TREND_DOWN:
        return None
    if regime_4h is not regime_1h:
        return None  # 4h and 1h must agree
    if len(bars_15m) < 3 or len(ema20_15m) < 2:
        return None
    last = bars_15m[-1]
    if not last.closed:
        return None
    ema = ema20_15m[-1]
    prev = bars_15m[-2]
    if ema is None:
        return None
    atr = to_decimal(atr_15m)
    if atr <= 0:
        return None

    direction = Direction.LONG if regime_4h is Regime.TREND_UP else Direction.SHORT
    pullback_levels = [ema]
    if vwap_15m is not None and vwap_15m > 0:
        pullback_levels.append(to_decimal(vwap_15m))

    if direction is Direction.LONG:
        touched = any(prev.low <= level <= max(prev.open, prev.close) or prev.low <= level for level in pullback_levels)
        reclaimed = last.close > last.open and last.close > ema
        if not (touched and reclaimed):
            return None
        stop_anchor = swing_low if swing_low is not None else min(prev.low, last.low) - atr * Decimal("1.5")
        stop = min(stop_anchor, last.close - atr * Decimal("1.5"))
        risk = last.close - stop
        if risk <= 0:
            return None
        targets = [(1.0, last.close + risk), (2.0, last.close + risk * 2)]
    else:
        touched = any(prev.high >= level for level in pullback_levels)
        reclaimed = last.close < last.open and last.close < ema
        if not (touched and reclaimed):
            return None
        stop_anchor = swing_high if swing_high is not None else max(prev.high, last.high) + atr * Decimal("1.5")
        stop = max(stop_anchor, last.close + atr * Decimal("1.5"))
        risk = stop - last.close
        if risk <= 0:
            return None
        targets = [(1.0, last.close - risk), (2.0, last.close - risk * 2)]

    return SetupSignal(
        setup=SetupId.S1,
        symbol=symbol,
        direction=direction,
        regime=regime_4h,
        trigger_price=last.close,
        trigger_timeframe="15m",
        candle_open_time=last.time,
        suggested_stop=stop,
        suggested_targets=targets,
        atr=atr,
        reasons=[
            f"4h and 1h both {regime_4h.value}",
            f"15m pulled back to EMA20 {ema} and closed back with the trend",
        ],
        evidence={
            "ema20_15m": str(ema),
            "vwap_15m": str(vwap_15m) if vwap_15m is not None else None,
            "atr_15m": str(atr),
            "close_15m": str(last.close),
        },
        confidence_hint=0.6,
    )


# --------------------------------------------------------------------------
# S2 — Volatility breakout
# --------------------------------------------------------------------------


def detect_s2(
    *,
    symbol: str,
    bars_15m: Sequence[Bar],
    range_high: Decimal,
    range_low: Decimal,
    atr_15m: Decimal,
    volume_ratio: Decimal,
    open_interest_rising: bool,
    regime: Regime,
) -> SetupSignal | None:
    """S2: in a SQUEEZE, a close outside the range on >= 1.5x volume with OI rising."""
    if regime is not Regime.SQUEEZE:
        return None
    if len(bars_15m) < 2:
        return None
    last = bars_15m[-1]
    if not last.closed:
        return None
    if volume_ratio < Decimal("1.5"):
        return None
    if not open_interest_rising:
        return None
    atr = to_decimal(atr_15m)

    if last.close > range_high:
        direction = Direction.LONG
        stop = range_high - max(atr, (range_high - range_low) * Decimal("0.1"))
        if stop >= last.close:
            stop = last.close - atr
        risk = last.close - stop
        targets = [(1.0, last.close + risk), (2.0, last.close + risk * 2)]
    elif last.close < range_low:
        direction = Direction.SHORT
        stop = range_low + max(atr, (range_high - range_low) * Decimal("0.1"))
        if stop <= last.close:
            stop = last.close + atr
        risk = stop - last.close
        targets = [(1.0, last.close - risk), (2.0, last.close - risk * 2)]
    else:
        return None
    if risk <= 0:
        return None

    return SetupSignal(
        setup=SetupId.S2,
        symbol=symbol,
        direction=direction,
        regime=regime,
        trigger_price=last.close,
        trigger_timeframe="15m",
        candle_open_time=last.time,
        suggested_stop=stop,
        suggested_targets=targets,
        atr=atr,
        reasons=[
            f"squeeze breakout: close {last.close} outside [{range_low}, {range_high}]",
            f"volume {volume_ratio}x and open interest rising",
        ],
        evidence={
            "range_high": str(range_high),
            "range_low": str(range_low),
            "volume_ratio": str(volume_ratio),
            "atr_15m": str(atr),
        },
        confidence_hint=0.6,
    )


# --------------------------------------------------------------------------
# S3 — Range reversion
# --------------------------------------------------------------------------


def detect_s3(
    *,
    symbol: str,
    bars_15m: Sequence[Bar],
    range_high: Decimal,
    range_low: Decimal,
    rsi_15m: Decimal | None,
    absorption: bool,
    regime: Regime,
    rsi_high: Decimal = Decimal("70"),
    rsi_low: Decimal = Decimal("30"),
) -> SetupSignal | None:
    """S3: at a range edge with an extreme RSI and order-flow absorption."""
    if regime is not Regime.RANGE:
        return None
    if len(bars_15m) < 2 or rsi_15m is None:
        return None
    last = bars_15m[-1]
    if not last.closed:
        return None
    if not absorption:
        return None
    midpoint = (range_high + range_low) / 2
    span = range_high - range_low
    if span <= 0:
        return None
    edge_tolerance = span * Decimal("0.1")

    if last.high >= range_high - edge_tolerance and rsi_15m >= rsi_high:
        direction = Direction.SHORT
        stop = range_high + span * Decimal("0.1")
        risk = stop - last.close
        if risk <= 0:
            return None
        targets = [(1.0, midpoint), (2.0, range_low + edge_tolerance)]
    elif last.low <= range_low + edge_tolerance and rsi_15m <= rsi_low:
        direction = Direction.LONG
        stop = range_low - span * Decimal("0.1")
        risk = last.close - stop
        if risk <= 0:
            return None
        targets = [(1.0, midpoint), (2.0, range_high - edge_tolerance)]
    else:
        return None

    return SetupSignal(
        setup=SetupId.S3,
        symbol=symbol,
        direction=direction,
        regime=regime,
        trigger_price=last.close,
        trigger_timeframe="15m",
        candle_open_time=last.time,
        suggested_stop=stop,
        suggested_targets=targets,
        atr=ZERO,
        reasons=[
            f"price at the {'upper' if direction is Direction.SHORT else 'lower'} range edge",
            f"RSI {rsi_15m} is extreme and order flow shows absorption",
        ],
        evidence={
            "range_high": str(range_high),
            "range_low": str(range_low),
            "rsi_15m": str(rsi_15m),
            "midpoint": str(midpoint),
        },
        confidence_hint=0.55,
    )


# --------------------------------------------------------------------------
# S4 — Crowding reversal
# --------------------------------------------------------------------------


def detect_s4(
    *,
    symbol: str,
    bars_1h: Sequence[Bar],
    funding_rate: Decimal,
    funding_percentile: Decimal,
    oi_change_pct: Decimal,
    structure_break: str,
    regime: Regime,
    funding_extreme: Decimal = Decimal("0.0005"),
    oi_extreme_pct: Decimal = Decimal("5"),
) -> SetupSignal | None:
    """S4: extreme funding + OI, then a 1h structure break against the crowd."""
    if len(bars_1h) < 3:
        return None
    last = bars_1h[-1]
    if not last.closed:
        return None
    crowded_long = funding_rate >= funding_extreme and oi_change_pct >= oi_extreme_pct
    crowded_short = funding_rate <= -funding_extreme and oi_change_pct >= oi_extreme_pct
    if not (crowded_long or crowded_short):
        return None

    if crowded_long and structure_break == "BEARISH":
        direction = Direction.SHORT
        extreme = max(bar.high for bar in bars_1h[-5:])
        stop = extreme
        risk = stop - last.close
        if risk <= 0:
            return None
        targets = [(1.0, last.close - risk), (2.0, last.close - risk * 2)]
    elif crowded_short and structure_break == "BULLISH":
        direction = Direction.LONG
        extreme = min(bar.low for bar in bars_1h[-5:])
        stop = extreme
        risk = last.close - stop
        if risk <= 0:
            return None
        targets = [(1.0, last.close + risk), (2.0, last.close + risk * 2)]
    else:
        return None

    return SetupSignal(
        setup=SetupId.S4,
        symbol=symbol,
        direction=direction,
        regime=regime,
        trigger_price=last.close,
        trigger_timeframe="1h",
        candle_open_time=last.time,
        suggested_stop=stop,
        suggested_targets=targets,
        atr=ZERO,
        reasons=[
            f"crowded {'longs' if crowded_long else 'shorts'}: funding {funding_rate}, "
            f"OI change {oi_change_pct}%",
            f"1h structure broke {structure_break}",
        ],
        evidence={
            "funding_rate": str(funding_rate),
            "funding_percentile": str(funding_percentile),
            "oi_change_pct": str(oi_change_pct),
            "structure_break": structure_break,
        },
        confidence_hint=0.55,
    )


# --------------------------------------------------------------------------
# Benchmark exit rules (spec section 6)
# --------------------------------------------------------------------------


@dataclass(slots=True)
class BenchmarkExitPlan:
    """The literal benchmark exit ladder used by the shadow book and backtester.

    S1, S2 and S4: close 30% at +1R and move the stop to entry plus costs, close
    30% at +2R, trail the rest by ATR.

    S3: 50% at the range midpoint, 50% just inside the far edge.

    S0: trailing channel, no fixed targets.
    """

    setup: SetupId
    partials: list[tuple[float, float]] = field(default_factory=list)  # (r, pct)
    move_stop_to_breakeven_at_r: float | None = None
    trail_mode: str = "ATR"
    atr_mult: float = 2.5
    single_exit: bool = False

    @classmethod
    def for_setup(cls, setup: SetupId) -> "BenchmarkExitPlan":
        if setup is SetupId.S0:
            return cls(setup=setup, partials=[], trail_mode="CHANNEL", atr_mult=0.0, single_exit=True)
        if setup is SetupId.S3:
            return cls(
                setup=setup,
                partials=[(1.0, 50.0), (2.0, 50.0)],
                trail_mode="NONE",
                atr_mult=0.0,
            )
        return cls(
            setup=setup,
            partials=[(1.0, 30.0), (2.0, 30.0)],
            move_stop_to_breakeven_at_r=1.0,
            trail_mode="ATR",
            atr_mult=2.5,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "setup": self.setup.value,
            "partials": self.partials,
            "move_stop_to_breakeven_at_r": self.move_stop_to_breakeven_at_r,
            "trail_mode": self.trail_mode,
            "atr_mult": self.atr_mult,
            "single_exit": self.single_exit,
        }


def benchmark_risk_pct(setup: SetupId, *, s0_pct: Decimal, other_pct: Decimal) -> Decimal:
    """Fixed benchmark risk per trade: 0.2% for S0, 0.5% for S1–S4."""
    return to_decimal(s0_pct) if setup is SetupId.S0 else to_decimal(other_pct)


def benchmark_position_size(
    *,
    balance: Decimal,
    risk_pct: Decimal,
    entry_price: Decimal,
    stop_price: Decimal,
    step_size: Decimal,
    min_qty: Decimal,
    min_notional: Decimal,
) -> Decimal:
    """Size a benchmark trade so that a stop-out costs exactly ``risk_pct``.

    Returns ``0`` when the resulting size would be below the exchange minimum —
    the benchmark then simply skips the trade rather than rounding up (the same
    rule the AI book obeys, spec section 8.1).
    """
    risk_usdt = to_decimal(balance) * (to_decimal(risk_pct) / Decimal("100"))
    risk_per_unit = abs(to_decimal(entry_price) - to_decimal(stop_price))
    if risk_per_unit <= 0:
        return ZERO
    raw_qty = risk_usdt / risk_per_unit
    from neeldesk.money import round_step_down

    qty = round_step_down(raw_qty, step_size)
    if qty <= 0 or qty < to_decimal(min_qty):
        return ZERO
    if qty * to_decimal(entry_price) < to_decimal(min_notional):
        return ZERO
    return qty


__all__ = [
    "Bar",
    "BenchmarkExitPlan",
    "S0Signal",
    "S0State",
    "SetupSignal",
    "benchmark_position_size",
    "benchmark_risk_pct",
    "detect_s1",
    "detect_s2",
    "detect_s3",
    "detect_s4",
    "donchian_channels",
    "evaluate_s0",
]