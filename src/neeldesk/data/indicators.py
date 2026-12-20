"""Deterministic technical indicators over Decimal OHLCV bars.

Everything in this module is a *pure function* of the bars it is handed.  There
is no I/O, no clock, no global state and no random behaviour, so a chart, a
backtest and a live decision that are given the same bars always compute the
same numbers.

Conventions that hold for every function here
---------------------------------------------

1. **Alignment.** Every function returns ``len(bars)`` elements (or a tuple of
   such lists).  Index ``i`` of the output describes bar ``i`` of the input.
   Positions that are mathematically undefined are :data:`None` — never ``0``
   and never silently shifted.
2. **Warm-up.** A value is only produced once its full window is available.  An
   EMA seeded with an SMA therefore has ``period - 1`` leading ``None`` values.
   Fewer bars than the window means *all* values are ``None``.
3. **No look-ahead.** No output at index ``i`` may depend on bars ``i + 1 ...``.
   This is what makes the module safe to call on a live, still-forming candle
   (spec section 6).  ``donchian`` is additionally exclusive of the current bar
   by construction, which is asserted by the test suite.
4. **Decimals only.** Intermediate arithmetic runs inside a
   :class:`decimal.localcontext` with :data:`neeldesk.money.PRECISION` digits.
   ``float`` appears only where a *ratio* is the natural output (percentiles,
   ADX, slopes, correlations, histogram shares) — those are JSON/UI scalars, not
   money, and are still computed deterministically from the Decimal inputs.
5. **Flat series.** A constant price series has zero variance.  RSI is defined
   as ``50.0`` in that case (documented per function), Bollinger width is ``0``,
   ADX falls back to ``0`` and the regime layer sees a non-trending market.

Bar completeness
----------------

:class:`Bar` carries ``closed``.  Indicators here consume whatever they are
given: the caller decides whether to pass the still-forming bar.  Chart overlays
do include it (so the right edge of the chart is live), while every
decision-quality bundle reports ``bar_closed`` and ``bars_closed`` so an agent
can tell the difference.  ``market_structure`` refuses to confirm a swing that
sits on an unclosed bar, because such a "swing" can still be invalidated by the
next tick.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Any, Literal

from neeldesk.money import HUNDRED, ONE, PRECISION, ZERO, safe_div, to_decimal

__all__ = [
    "Bar",
    "DEFAULT_SWING_LOOKBACK",
    "DEFAULT_TRAILING_WINDOW",
    "MIN_BARS_FOR_BUNDLE",
    "MarketStructure",
    "adx",
    "atr",
    "bollinger",
    "bollinger_width_percentile",
    "compute_indicator_bundle",
    "correlation",
    "donchian",
    "ema",
    "ema_slope",
    "macd",
    "market_structure",
    "percentile_rank",
    "rsi",
    "sma",
    "swing_points",
    "true_range",
    "volume_profile",
    "vwap",
    "wilder_rma",
]

#: Everything below this many bars is treated as "not enough data" by the
#: bundle builder, which then emits ``None`` for the affected timeframes.
MIN_BARS_FOR_BUNDLE = 30

#: Window used for the trailing ATR%/BB-width distributions and the volume
#: profile lookback in the bundle.
DEFAULT_TRAILING_WINDOW = 200

#: Bars on each side of a bar that must be smaller/larger for it to count as a
#: fractal swing in :func:`swing_points` and :func:`market_structure`.
DEFAULT_SWING_LOOKBACK = 5


# --------------------------------------------------------------------------
# Bar
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Bar:
    """One OHLCV candle.

    ``quote_volume`` and ``trades`` come straight from Binance klines
    (``quoteAssetVolume`` and ``numberOfTrades``).  ``closed`` is ``False`` for
    the still-forming candle of a live stream.  A missing ``quote_volume`` is
    reconstructed as ``close * volume`` when it is exactly zero, which is only
    ever true for degenerate input.
    """

    time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal = ZERO
    trades: int = 0
    closed: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "open", to_decimal(self.open))
        object.__setattr__(self, "high", to_decimal(self.high))
        object.__setattr__(self, "low", to_decimal(self.low))
        object.__setattr__(self, "close", to_decimal(self.close))
        object.__setattr__(self, "volume", to_decimal(self.volume))
        object.__setattr__(self, "quote_volume", to_decimal(self.quote_volume))
        object.__setattr__(self, "trades", int(self.trades))
        object.__setattr__(self, "closed", bool(self.closed))
        if self.quote_volume == ZERO and self.volume > ZERO:
            object.__setattr__(self, "quote_volume", self.volume * self.close)
        if self.time.tzinfo is None:
            object.__setattr__(self, "time", self.time.replace(tzinfo=UTC))

    # -- helpers -----------------------------------------------------------

    @property
    def typical_price(self) -> Decimal:
        """``(high + low + close) / 3`` — the standard VWAP/volume-profile price."""
        return (self.high + self.low + self.close) / Decimal(3)

    @property
    def range(self) -> Decimal:
        """``high - low`` (never negative for well-formed bars)."""
        return self.high - self.low if self.high >= self.low else ZERO

    @property
    def is_bullish(self) -> bool:
        return self.close >= self.open

    def to_dict(self) -> dict[str, Any]:
        return {
            "time": self.time.isoformat().replace("+00:00", "Z"),
            "open": format(self.open, "f"),
            "high": format(self.high, "f"),
            "low": format(self.low, "f"),
            "close": format(self.close, "f"),
            "volume": format(self.volume, "f"),
            "quote_volume": format(self.quote_volume, "f"),
            "trades": self.trades,
            "closed": self.closed,
        }

    @classmethod
    def from_mapping(cls, row: dict[str, Any]) -> "Bar":
        """Build from a Binance kline array-as-dict, a DB row or an API payload.

        Accepts both snake_case and the exchange's camelCase keys, and both
        millisecond epoch and ISO timestamps.
        """
        raw_time = row.get("time", row.get("open_time", row.get("openTime")))
        if isinstance(raw_time, (int, float)):
            moment = datetime.fromtimestamp(float(raw_time) / 1000.0, tz=UTC)
        elif isinstance(raw_time, datetime):
            moment = raw_time
        else:
            text = str(raw_time).replace("Z", "+00:00")
            moment = datetime.fromisoformat(text)
        return cls(
            time=moment,
            open=to_decimal(row.get("open", row.get("o", "0"))),
            high=to_decimal(row.get("high", row.get("h", "0"))),
            low=to_decimal(row.get("low", row.get("l", "0"))),
            close=to_decimal(row.get("close", row.get("c", "0"))),
            volume=to_decimal(row.get("volume", row.get("v", "0"))),
            quote_volume=to_decimal(row.get("quote_volume", row.get("quoteVolume", "0"))),
            trades=int(row.get("trades", row.get("numberOfTrades", 0)) or 0),
            closed=bool(row.get("closed", row.get("is_closed", True))),
        )


def _clean(bars: Sequence[Bar]) -> list[Bar]:
    """Drop ``None`` entries so every indicator can assume real bars."""
    return [b for b in bars if b is not None]


def _nones(n: int) -> list[Any]:
    return [None] * max(0, n)


# --------------------------------------------------------------------------
# Moving averages
# --------------------------------------------------------------------------


def sma(values: Sequence[Decimal], period: int) -> list[Decimal | None]:
    """Simple moving average.

    ``SMA[i] = mean(values[i - period + 1 .. i])`` for ``i >= period - 1``,
    otherwise ``None``.  The window is trailing *and inclusive* of the current
    value, so the last element of the output is the average of the most recent
    ``period`` values.
    """
    series = [to_decimal(v) for v in values]
    n = len(series)
    out: list[Decimal | None] = _nones(n)
    if period <= 0 or n < period:
        return out
    window = sum(series[:period], ZERO)
    out[period - 1] = window / Decimal(period)
    for i in range(period, n):
        window += series[i] - series[i - period]
        out[i] = window / Decimal(period)
    return out


def ema(values: Sequence[Decimal], period: int) -> list[Decimal | None]:
    """Exponential moving average **seeded with the SMA**.

    ``alpha = 2 / (period + 1)``

    * ``EMA[period - 1] = SMA(values[0 .. period - 1])``
    * ``EMA[i] = alpha * values[i] + (1 - alpha) * EMA[i - 1]`` for ``i >= period``

    The SMA seed makes the series depend only on the supplied window (a
    "recursive from the first bar" EMA would depend on where the data starts,
    which is unacceptable for a backtest that slices history differently).
    Fewer than ``period`` values yields all ``None``.
    """
    series = [to_decimal(v) for v in values]
    n = len(series)
    out: list[Decimal | None] = _nones(n)
    if period <= 0 or n < period:
        return out
    with localcontext() as ctx:
        ctx.prec = PRECISION
        alpha = Decimal(2) / Decimal(period + 1)
        seed = sum(series[:period], ZERO) / Decimal(period)
        out[period - 1] = seed
        previous = seed
        for i in range(period, n):
            previous = alpha * series[i] + (ONE - alpha) * previous
            out[i] = previous
    return out


def wilder_rma(values: Sequence[Decimal], period: int) -> list[Decimal | None]:
    """Wilder's smoothing (a.k.a. RMA / SMMA / Wilder's MA).

    ``RMA[period - 1] = SMA(values[0 .. period - 1])`` and for ``i >= period``

    ``RMA[i] = (RMA[i - 1] * (period - 1) + values[i]) / period``

    which is algebraically identical to ``alpha = 1 / period`` exponential
    smoothing.  This is the smoothing Wilder used for ATR, RSI and ADX, and it
    is *not* interchangeable with :func:`ema`.
    """
    series = [to_decimal(v) for v in values]
    n = len(series)
    out: list[Decimal | None] = _nones(n)
    if period <= 0 or n < period:
        return out
    with localcontext() as ctx:
        ctx.prec = PRECISION
        seed = sum(series[:period], ZERO) / Decimal(period)
        out[period - 1] = seed
        previous = seed
        p = Decimal(period)
        for i in range(period, n):
            previous = (previous * (p - ONE) + series[i]) / p
            out[i] = previous
    return out


def ema_slope(
    values: Sequence[Decimal], period: int, lookback: int = 10
) -> list[Decimal | None]:
    """Signed, level-normalised slope of an EMA.

    ``slope[i] = (EMA[i] - EMA[i - lookback]) / EMA[i - lookback]``

    The result is a **dimensionless fraction** of the EMA ``lookback`` bars ago
    (multiply by ``100`` for percent).  Dividing by the level makes the number
    comparable across symbols: BTC at 100k and DOGE at 0.1 both read as the same
    relative move.  Only the *sign* and rough magnitude are meaningful, which is
    how :mod:`neeldesk.data.regime` consumes it (a rising 50-EMA with ADX above
    the trend threshold is ``TREND_UP``).

    ``None`` until the EMA has ``lookback`` prior values; ``None`` as well when
    the reference EMA is zero (degenerate, non-positive prices).
    """
    series = [to_decimal(v) for v in values]
    n = len(series)
    out: list[Decimal | None] = _nones(n)
    if period <= 0 or lookback <= 0:
        return out
    smoothed = ema(series, period)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        for i in range(n):
            now = smoothed[i]
            before = smoothed[i - lookback] if i - lookback >= 0 else None
            if now is None or before is None or before == ZERO:
                continue
            out[i] = (now - before) / abs(before)
    return out


# --------------------------------------------------------------------------
# RSI / MACD
# --------------------------------------------------------------------------


def rsi(bars: Sequence[Bar], period: int = 14) -> list[float | None]:
    """Wilder's Relative Strength Index over closes.

    For ``i >= period``:

    * ``delta = close[i] - close[i - 1]``
    * ``gain = max(delta, 0)``, ``loss = max(-delta, 0)``
    * ``avg_gain = WilderRMA(gains, period)[i]``, ``avg_loss = WilderRMA(losses, period)[i]``
    * ``RS = avg_gain / avg_loss``; ``RSI = 100 - 100 / (1 + RS)``

    Edge cases, all explicit:

    * fewer than ``period + 1`` bars -> all ``None``;
    * ``avg_loss == 0`` and ``avg_gain > 0`` -> ``100.0``;
    * ``avg_gain == 0`` and ``avg_loss > 0`` -> ``0.0``;
    * **flat series** (``avg_gain == avg_loss == 0``) -> ``50.0``.  This is the
      neutral reading: neither side has any evidence, and returning ``100`` or
      ``0`` would fabricate a trend out of no movement.
    """
    series = [b.close for b in _clean(bars)]
    n = len(series)
    out: list[float | None] = _nones(n)
    if period <= 0 or n < period + 1:
        return out
    # ``deltas[j]`` is the change from bar ``j`` to bar ``j + 1``, i.e. index 0
    # is the change *into* bar 1.  Building it this way (rather than prepending a
    # placeholder at bar 0 and smoothing the whole list) is what puts the first
    # Wilder seed on the change series ``1..period`` and therefore the first RSI
    # on bar ``period`` — the convention Wilder published.  A leading placeholder
    # would shift every value one bar early and make the first RSI appear on bar
    # ``period - 1``, which no charting package agrees with.
    gains: list[Decimal] = []
    losses: list[Decimal] = []
    for i in range(1, n):
        delta = series[i] - series[i - 1]
        gains.append(delta if delta > ZERO else ZERO)
        losses.append(-delta if delta < ZERO else ZERO)
    avg_gain = wilder_rma(gains, period)
    avg_loss = wilder_rma(losses, period)
    hundred = HUNDRED
    with localcontext() as ctx:
        ctx.prec = PRECISION
        for i in range(period, n):
            # ``avg_gain[i - 1]`` is the smoothed change ending at bar ``i``.
            g = avg_gain[i - 1]
            losses_i = avg_loss[i - 1]
            if g is None or losses_i is None:
                continue
            if losses_i == ZERO and g == ZERO:
                out[i] = 50.0
            elif losses_i == ZERO:
                out[i] = 100.0
            elif g == ZERO:
                out[i] = 0.0
            else:
                rs = g / losses_i
                out[i] = float(hundred - hundred / (ONE + rs))
    return out


def macd(
    bars: Sequence[Bar], fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[list[Decimal | None], list[Decimal | None], list[Decimal | None]]:
    """Moving Average Convergence Divergence (Appel).

    * ``line = EMA(close, fast) - EMA(close, slow)``
    * ``signal_line = EMA(line, signal)`` — the *first* value is the SMA of the
      first ``signal`` defined ``line`` values, exactly like :func:`ema`
    * ``histogram = line - signal_line``

    Returns ``(line, signal_line, histogram)``, each aligned to ``bars``.
    ``line`` needs ``slow`` bars; ``signal_line`` and ``histogram`` need
    ``slow + signal - 1``.
    """
    series = [b.close for b in _clean(bars)]
    n = len(series)
    fast_line = ema(series, fast)
    slow_line = ema(series, slow)
    line: list[Decimal | None] = _nones(n)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        for i in range(n):
            f, s = fast_line[i], slow_line[i]
            if f is None or s is None:
                continue
            line[i] = f - s
    defined = [v for v in line if v is not None]
    signal_defined = ema(defined, signal)
    signal_line: list[Decimal | None] = _nones(n)
    histogram: list[Decimal | None] = _nones(n)
    cursor = 0
    with localcontext() as ctx:
        ctx.prec = PRECISION
        for i in range(n):
            if line[i] is None:
                continue
            value = signal_defined[cursor]
            cursor += 1
            signal_line[i] = value
            if value is not None:
                histogram[i] = line[i] - value
    return line, signal_line, histogram


# --------------------------------------------------------------------------
# True range family
# --------------------------------------------------------------------------


def _true_ranges(bars: Sequence[Bar]) -> list[Decimal]:
    """``TR[i] = max(high-low, |high-prev_close|, |low-prev_close|)``.

    ``TR[0] = high[0] - low[0]`` because there is no previous close.  This is
    the standard definition and matches the first-bar convention used by
    Binance/TradingView.
    """
    clean = _clean(bars)
    out: list[Decimal] = []
    for i, bar in enumerate(clean):
        span = bar.range
        if i == 0:
            out.append(span)
            continue
        previous_close = clean[i - 1].close
        out.append(max(span, abs(bar.high - previous_close), abs(bar.low - previous_close)))
    return out


def true_range(bars: Sequence[Bar]) -> list[Decimal]:
    """Public wrapper around :func:`_true_ranges` (aligned, never ``None``)."""
    return _true_ranges(bars)


def atr(bars: Sequence[Bar], period: int = 14) -> list[Decimal | None]:
    """Average True Range, Wilder-smoothed.

    ``ATR = WilderRMA(TR, period)`` where ``TR`` is defined in
    :func:`_true_ranges`.  Needs ``period`` bars; the first value is the SMA of
    the first ``period`` true ranges.
    """
    return wilder_rma(_true_ranges(bars), period)


def bollinger(
    bars: Sequence[Bar], period: int = 20, mult: Decimal | float = 2.0
) -> tuple[
    list[Decimal | None],
    list[Decimal | None],
    list[Decimal | None],
    list[Decimal | None],
]:
    """Bollinger Bands over closes.

    * ``middle = SMA(close, period)``
    * ``sigma = population standard deviation of the same window``
      (``sqrt(sum((x - mean)^2) / period)`` — Bollinger's own definition; the
      sample ``n-1`` deviation would widen every band slightly and is not what
      the indicator means)
    * ``upper = middle + mult * sigma``, ``lower = middle - mult * sigma``
    * ``width = (upper - lower) / middle`` — the band width as a **fraction of
      price** (multiply by 100 for percent).  Being a ratio it is comparable
      across symbols (BTC at 100k and DOGE at 0.1) and is the input to
      :func:`bollinger_width_percentile`, which is how SQUEEZE is detected.

    ``middle`` needs ``period`` bars; ``upper``/``lower``/``width`` need at
    least two bars inside the window (a single bar has zero variance, so the
    bands collapse onto the middle and width is ``0``).
    """
    series = [b.close for b in _clean(bars)]
    n = len(series)
    upper: list[Decimal | None] = _nones(n)
    middle: list[Decimal | None] = _nones(n)
    lower: list[Decimal | None] = _nones(n)
    width: list[Decimal | None] = _nones(n)
    if period <= 0 or n < period:
        return upper, middle, lower, width
    factor = to_decimal(mult)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        window_sum = sum(series[:period], ZERO)
        for i in range(period - 1, n):
            if i >= period:
                window_sum += series[i] - series[i - period]
            mean = window_sum / Decimal(period)
            variance = ZERO
            for j in range(i - period + 1, i + 1):
                variance += (series[j] - mean) ** 2
            variance /= Decimal(period)
            sigma = variance.sqrt()
            mid = mean
            up = mid + factor * sigma
            low = mid - factor * sigma
            middle[i] = mid
            upper[i] = up
            lower[i] = low
            width[i] = (up - low) / mid if mid > ZERO else None
    return upper, middle, lower, width


def percentile_rank(values: Sequence[Decimal | float], value: Decimal | float) -> float | None:
    """Percentile rank of ``value`` inside ``values``, in ``[0, 100]``.

    Uses the **mid-rank** definition, which is what a trading desk means by
    "this reading is in the Nth percentile":

    ``rank = 100 * (count(v < value) + 0.5 * count(v == value)) / n``

    Mid-rank gives 50 for a value sitting in the middle of the sample, makes a
    constant sample return 50 for a value equal to it, and returns ``0`` for a
    value below every observation.  ``None`` for an empty sample or a ``None``
    value.
    """
    if value is None:
        return None
    sample = [to_decimal(v) for v in values if v is not None]
    if not sample:
        return None
    target = to_decimal(value)
    below = sum(1 for v in sample if v < target)
    equal = sum(1 for v in sample if v == target)
    return 100.0 * (below + 0.5 * equal) / len(sample)


def bollinger_width_percentile(
    bars: Sequence[Bar], period: int = 20, lookback: int = 100, mult: Decimal | float = 2.0
) -> list[float | None]:
    """Percentile rank of the current Bollinger width inside its own history.

    At index ``i`` the sample is the ``lookback`` **previous** widths
    (``i - lookback .. i - 1``), excluding bar ``i`` itself.  Comparing a value
    against a window that already contains it is a subtle look-ahead: it makes a
    squeeze look less squeezed and, in the limit of ``lookback = 1``, always
    yields 50.  Excluding the current bar makes the reading stable and causal.

    ``None`` until at least one prior width exists.  A low value (``<= 20``) is
    a *squeeze* — see :mod:`neeldesk.data.regime`.
    """
    _, _, _, width = bollinger(bars, period, mult)
    n = len(width)
    out: list[float | None] = _nones(n)
    history: list[Decimal] = []
    for i in range(n):
        current = width[i]
        if current is not None and history:
            sample = history[-lookback:] if lookback > 0 else history
            out[i] = percentile_rank(sample, current)
        if current is not None:
            history.append(current)
    return out


# --------------------------------------------------------------------------
# ADX / DMI
# --------------------------------------------------------------------------


def adx(
    bars: Sequence[Bar], period: int = 14
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """Wilder's Average Directional Index with ``+DI`` / ``-DI``.

    Computed exactly as Wilder defined it (and as TradingView plots it):

    * ``up = high[i] - high[i-1]``, ``down = low[i-1] - low[i]`` (0 at ``i = 0``)
    * ``+DM = up if (up > down and up > 0) else 0``
    * ``-DM = down if (down > up and down > 0) else 0``
    * ``TR`` as in :func:`_true_ranges`
    * ``+DI = 100 * WilderRMA(+DM, period) / WilderRMA(TR, period)``,
      ``-DI`` likewise
    * ``DX = 100 * |+DI - -DI| / (+DI + -DI)``, with ``DX = 0`` when both are 0
    * ``ADX = WilderRMA(DX, period)``

    Note the smoothing: the DIs use Wilder-smoothed DM and TR (not the raw
    ratio), and the ADX is a *second* Wilder smoothing applied to DX.  The first
    defined DX sits at ``i = period`` and the first ADX at ``i = 2 * period - 1``.
    Returns ``(adx, plus_di, minus_di)``, each aligned to ``bars``.
    """
    clean = _clean(bars)
    n = len(clean)
    adx_out: list[float | None] = _nones(n)
    plus_out: list[float | None] = _nones(n)
    minus_out: list[float | None] = _nones(n)
    if period <= 0 or n < 2 * period:
        return adx_out, plus_out, minus_out
    # Directional movement is only defined from the *second* bar onwards, so the
    # DM and TR series are both sliced to bars ``1..n-1`` before smoothing.  Both
    # must start at the same bar: smoothing a DM list that carries a placeholder
    # at bar 0 against a TR list that does not would pair each bar's DM with the
    # previous bar's TR, shifting the whole DI/ADX series one bar early.
    tr = _true_ranges(clean)[1:]
    plus_dm: list[Decimal] = []
    minus_dm: list[Decimal] = []
    for i in range(1, n):
        up = clean[i].high - clean[i - 1].high
        down = clean[i - 1].low - clean[i].low
        plus_dm.append(up if (up > down and up > ZERO) else ZERO)
        minus_dm.append(down if (down > up and down > ZERO) else ZERO)
    tr_smoothed = wilder_rma(tr, period)
    plus_smoothed = wilder_rma(plus_dm, period)
    minus_smoothed = wilder_rma(minus_dm, period)
    dx: list[Decimal | None] = _nones(n)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        # Sliced index ``j`` corresponds to bar ``j + 1``.
        for j in range(len(tr_smoothed)):
            i = j + 1
            tr_i, p_i, m_i = tr_smoothed[j], plus_smoothed[j], minus_smoothed[j]
            if tr_i is None or p_i is None or m_i is None:
                continue
            if tr_i == ZERO:
                plus_di = ZERO
                minus_di = ZERO
            else:
                plus_di = (HUNDRED * p_i) / tr_i
                minus_di = (HUNDRED * m_i) / tr_i
            plus_out[i] = float(plus_di)
            minus_out[i] = float(minus_di)
            total = plus_di + minus_di
            dx[i] = (HUNDRED * abs(plus_di - minus_di)) / total if total > ZERO else ZERO
    defined_dx = [v for v in dx if v is not None]
    adx_defined = wilder_rma(defined_dx, period)
    cursor = 0
    for i in range(n):
        if dx[i] is None:
            continue
        value = adx_defined[cursor]
        cursor += 1
        if value is not None:
            adx_out[i] = float(value)
    return adx_out, plus_out, minus_out


# --------------------------------------------------------------------------
# VWAP
# --------------------------------------------------------------------------


def _utc_day(bar: Bar) -> str:
    return bar.time.astimezone(UTC).strftime("%Y-%m-%d")


def vwap(bars: Sequence[Bar], period: int | None = None) -> list[Decimal | None]:
    """Volume-weighted average price of the typical price.

    ``VWAP = sum(typical_price * volume) / sum(volume)`` with
    ``typical_price = (high + low + close) / 3``.

    * ``period is None`` (default): the accumulation is **anchored to the UTC
      calendar day**.  The window resets at ``00:00:00Z``, which is the
      convention the desk uses for a "session" VWAP.  (The exchange's own daily
      kline boundary is ``00:00 UTC`` too, so daily and intraday views agree.)
    * ``period = N``: a **rolling** VWAP over the trailing ``N`` bars including
      the current one.

    Zero-volume windows yield ``None`` rather than a division by zero, and a
    window whose total volume is zero never fabricates a price.
    """
    clean = _clean(bars)
    n = len(clean)
    out: list[Decimal | None] = _nones(n)
    if n == 0:
        return out
    if period is not None and period <= 0:
        return out
    with localcontext() as ctx:
        ctx.prec = PRECISION
        if period is None:
            day = _utc_day(clean[0])
            pv = ZERO
            vol = ZERO
            for i, bar in enumerate(clean):
                current_day = _utc_day(bar)
                if current_day != day:
                    day = current_day
                    pv = ZERO
                    vol = ZERO
                pv += bar.typical_price * bar.volume
                vol += bar.volume
                out[i] = pv / vol if vol > ZERO else None
            return out
        pv = ZERO
        vol = ZERO
        for i, bar in enumerate(clean):
            pv += bar.typical_price * bar.volume
            vol += bar.volume
            if i >= period:
                old = clean[i - period]
                pv -= old.typical_price * old.volume
                vol -= old.volume
            if i >= period - 1:
                out[i] = pv / vol if vol > ZERO else None
    return out


# --------------------------------------------------------------------------
# Donchian channels (exclusive of the current bar)
# --------------------------------------------------------------------------


def donchian(
    bars: Sequence[Bar], period: int
) -> tuple[list[Decimal | None], list[Decimal | None]]:
    """Donchian channels over the **previous** ``period`` completed bars.

    ``upper[i] = max(high[i - period .. i - 1])``
    ``lower[i] = min(low[i - period .. i - 1])``

    Bar ``i`` itself is **excluded**.  That is the whole point of a breakout
    channel: "has the current close exceeded the highest high of the last N
    bars?" is only a question if the current bar is not part of the answer.
    Including it would make ``close > upper`` impossible in the same bar and
    would leak the current high into a stop/exit level.

    ``None`` for ``i < period``.  The tests assert both the max/min identity and
    that mutating ``high[i]`` cannot move ``upper[i]``.
    """
    clean = _clean(bars)
    n = len(clean)
    upper: list[Decimal | None] = _nones(n)
    lower: list[Decimal | None] = _nones(n)
    if period <= 0 or n < period:
        return upper, lower
    highs = [b.high for b in clean]
    lows = [b.low for b in clean]
    for i in range(period, n):
        upper[i] = max(highs[i - period : i])
        lower[i] = min(lows[i - period : i])
    return upper, lower


# --------------------------------------------------------------------------
# Volume profile
# --------------------------------------------------------------------------


def volume_profile(
    bars: Sequence[Bar], bins: int = 24, lookback: int = 200
) -> dict[str, Any]:
    """Volume-at-price histogram with a point of control and value area.

    * Only the last ``lookback`` bars are used.
    * Each bar's **entire volume** is assigned to the single bin containing its
      typical price ``(h + l + c) / 3``.  Spreading volume linearly across
      ``high..low`` is the alternative; it smooths the profile and hides exactly
      the single-price clusters (POC) that this indicator exists to find, so the
      discrete assignment is used deliberately.
    * ``bin_width = (max_high - min_low) / bins``; bar ``k`` covers
      ``[min_low + k * bin_width, min_low + (k + 1) * bin_width)`` and the last
      bin is closed at the top so the maximum is included.
    * ``poc`` is the centre of the heaviest bin; ties go to the **lowest** price
      bin (deterministic, and the conservative side for a long).
    * ``value_area_high``/``value_area_low`` are the bounds of the smallest
      contiguous run of bins containing ``>= 70%`` of total volume, grown
      one bin at a time from the POC towards whichever neighbouring bin holds
      more volume (the standard Market Profile construction).

    Returns ``{"poc", "value_area_high", "value_area_low", "histogram",
    "bin_width", "low", "high", "total_volume", "bars_used", "share"}``.

    ``histogram`` is a list of ``(bucket_price, volume)`` tuples in ascending
    price order, where ``bucket_price`` is the **centre** of the bucket
    (``low + (k + 0.5) * bin_width``) and ``volume`` is the Decimal volume
    assigned to it.  ``share`` is the aligned list of volume fractions
    (dimensionless floats) so a caller can drop it straight into a prompt.

    Degenerate input (no bars, one price, zero volume) returns a well-formed
    dictionary with ``poc = None`` and an empty histogram rather than raising.
    """
    clean = _clean(bars)
    used = clean[-lookback:] if lookback and lookback > 0 else clean
    result: dict[str, Any] = {
        "poc": None,
        "value_area_high": None,
        "value_area_low": None,
        "histogram": [],
        "share": [],
        "bin_width": ZERO,
        "low": None,
        "high": None,
        "total_volume": ZERO,
        "bars_used": len(used),
    }
    if not used or bins <= 0:
        return result
    low = min(b.low for b in used)
    high = max(b.high for b in used)
    result["low"] = low
    result["high"] = high
    total_volume = sum((b.volume for b in used), ZERO)
    result["total_volume"] = total_volume
    if high <= low:
        # A perfectly flat window: one bin holding everything at that price.
        result["bin_width"] = ZERO
        result["poc"] = low
        result["value_area_low"] = low
        result["value_area_high"] = high
        result["histogram"] = [(low, total_volume)]
        result["share"] = [1.0 if total_volume > ZERO else 0.0]
        return result
    span = high - low
    width = span / Decimal(bins)
    result["bin_width"] = width
    volumes = [ZERO] * bins
    for bar in used:
        if bar.volume <= ZERO:
            continue
        ratio = (bar.typical_price - low) / span
        index = int(ratio * bins)
        index = max(0, min(bins - 1, index))
        volumes[index] += bar.volume
    histogram: list[tuple[Decimal, Decimal]] = []
    shares: list[float] = []
    for k in range(bins):
        volume = volumes[k]
        histogram.append((low + width * (Decimal(k) + Decimal("0.5")), volume))
        shares.append(float(volume / total_volume) if total_volume > ZERO else 0.0)
    result["histogram"] = histogram
    result["share"] = shares
    poc_index = max(range(bins), key=lambda k: (volumes[k], -k))
    result["poc"] = low + width * (Decimal(poc_index) + Decimal("0.5"))
    if total_volume <= ZERO:
        return result
    target = total_volume * Decimal("0.70")
    lo = hi = poc_index
    accumulated = volumes[poc_index]
    while accumulated < target and (lo > 0 or hi < bins - 1):
        below = volumes[lo - 1] if lo > 0 else None
        above = volumes[hi + 1] if hi < bins - 1 else None
        if above is None or (below is not None and below >= above):
            lo -= 1
            accumulated += volumes[lo]
        else:
            hi += 1
            accumulated += volumes[hi]
    result["value_area_low"] = low + width * Decimal(lo)
    result["value_area_high"] = low + width * Decimal(hi + 1)
    return result


# --------------------------------------------------------------------------
# Swing structure
# --------------------------------------------------------------------------


def swing_points(
    bars: Sequence[Bar], lookback: int = DEFAULT_SWING_LOOKBACK
) -> tuple[list[tuple[int, datetime, Decimal]], list[tuple[int, datetime, Decimal]]]:
    """Fractal swing highs and lows.

    Bar ``i`` is a **swing high** when ``high[i]`` is strictly greater than the
    ``lookback`` highs before it and greater than or equal to the ``lookback``
    highs after it.  Swing lows mirror this on ``low``.  Strict-before /
    non-strict-after is what makes a double top (two equal highs) register as a
    swing instead of disappearing, and it keeps the rule a pure function of the
    window.

    A swing can only be confirmed once ``lookback`` **closed** bars exist to its
    right, so the newest ``lookback`` bars never produce swings.  When the final
    bar is still forming (``closed = False``) it cannot confirm anything, because
    the live candle's high/low can still change on the next tick.

    The right-hand comparison window is *always exactly* ``lookback`` bars.  It
    must not grow to ``lookback + 1`` just because the last bar is unclosed: that
    would re-test already-confirmed swings against a wider window and silently
    delete them, making the swing set flip whenever the live bar's ``closed``
    flag toggles.  A swing that has been confirmed is final — appending bars can
    only ever *add* swings, never remove one.

    Returns ``(highs, lows)`` as lists of ``(index, time, price)`` in ascending
    index order.
    """
    clean = _clean(bars)
    n = len(clean)
    highs: list[tuple[int, datetime, Decimal]] = []
    lows: list[tuple[int, datetime, Decimal]] = []
    if lookback <= 0 or n < 2 * lookback + 1:
        return highs, lows
    if clean and not clean[-1].closed:
        # The forming bar cannot confirm anything, so the last *closed* bar is
        # the newest valid right-hand edge.
        last_closed = n - 2
    else:
        last_closed = n - 1
    # ``i`` is confirmable only when ``lookback`` bars to its right are closed.
    for i in range(lookback, last_closed - lookback + 1):
        bar = clean[i]
        left_high = clean[i - lookback : i]
        right_high = clean[i + 1 : i + lookback + 1]
        left_low = clean[i - lookback : i]
        right_low = clean[i + 1 : i + lookback + 1]
        if all(bar.high > other.high for other in left_high) and all(
            bar.high >= other.high for other in right_high
        ):
            highs.append((i, bar.time, bar.high))
        if all(bar.low < other.low for other in left_low) and all(
            bar.low <= other.low for other in right_low
        ):
            lows.append((i, bar.time, bar.low))
    return highs, lows


@dataclass(frozen=True, slots=True)
class MarketStructure:
    """Swing-based market structure summary.

    ``trend`` is ``"UP"``, ``"DOWN"`` or ``"RANGE"``.  The four
    ``higher_*``/``lower_*`` flags describe the last two confirmed swings of each
    kind.

    ``break_of_structure`` is ``"BULLISH"``, ``"BEARISH"`` or ``"NONE"``:

    * ``"BULLISH"`` — the latest close is **strictly above** the last confirmed
      swing high.
    * ``"BEARISH"`` — the latest close is **strictly below** the last confirmed
      swing low.
    * ``"NONE"`` — price is still inside the last confirmed swing range, or no
      swing has been confirmed yet.

    The break is a fact about price versus the last confirmed swing; it is
    deliberately *not* gated on ``trend``.  A close above the last swing high is
    reported even when the prevailing trend is still ``"DOWN"``, because that is
    exactly the reversal an analyst must see.  ``trend`` and the flags are left
    untouched by the break (one close does not confirm a trend change).
    """

    trend: Literal["UP", "DOWN", "RANGE"]
    higher_highs: bool
    higher_lows: bool
    lower_highs: bool
    lower_lows: bool
    last_swing_high: Decimal | None
    last_swing_low: Decimal | None
    break_of_structure: Literal["NONE", "BULLISH", "BEARISH"]
    swing_high_count: int = 0
    swing_low_count: int = 0
    as_of_index: int = -1
    detail: str = ""

    @property
    def is_trending(self) -> bool:
        return self.trend in {"UP", "DOWN"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "trend": self.trend,
            "higher_highs": self.higher_highs,
            "higher_lows": self.higher_lows,
            "lower_highs": self.lower_highs,
            "lower_lows": self.lower_lows,
            "last_swing_high": format(self.last_swing_high, "f")
            if self.last_swing_high is not None
            else None,
            "last_swing_low": format(self.last_swing_low, "f")
            if self.last_swing_low is not None
            else None,
            "break_of_structure": self.break_of_structure,
            "swing_high_count": self.swing_high_count,
            "swing_low_count": self.swing_low_count,
            "detail": self.detail,
        }


def market_structure(bars: Sequence[Bar], lookback: int = 50) -> MarketStructure:
    """Classify structure from the swings inside the last ``lookback`` bars.

    Swings come from :func:`swing_points` with the module default
    :data:`DEFAULT_SWING_LOOKBACK` (5) and only **confirmed** swings are used, so
    the newest bars can never define the structure they are being judged by.

    Rules (all deterministic):

    * **Uptrend** (``"UP"``) — the last two swing highs are higher *and* the last
      two swing lows are higher (higher highs + higher lows).
    * **Downtrend** (``"DOWN"``) — the mirror image (lower highs + lower lows).
    * **Range** (``"RANGE"``) — anything else, including "higher highs but lower
      lows" (an expanding range, which is not a trend) and every case with fewer
      than two swings of either kind.

    ``break_of_structure`` reports price against the last confirmed swing,
    independently of ``trend``: ``"BULLISH"`` when the latest close is strictly
    above the last confirmed swing high, ``"BEARISH"`` when strictly below the
    last confirmed swing low, otherwise ``"NONE"``.
    """
    clean = _clean(bars)
    window = clean[-lookback:] if lookback and lookback > 0 else clean
    offset = len(clean) - len(window)
    highs, lows = swing_points(window, DEFAULT_SWING_LOOKBACK)
    highs = [(i + offset, t, p) for i, t, p in highs]
    lows = [(i + offset, t, p) for i, t, p in lows]

    higher_highs = lower_highs = higher_lows = lower_lows = False
    if len(highs) >= 2:
        higher_highs = highs[-1][2] > highs[-2][2]
        lower_highs = highs[-1][2] < highs[-2][2]
    if len(lows) >= 2:
        higher_lows = lows[-1][2] > lows[-2][2]
        lower_lows = lows[-1][2] < lows[-2][2]

    if higher_highs and higher_lows:
        trend: Literal["UP", "DOWN", "RANGE"] = "UP"
    elif lower_highs and lower_lows:
        trend = "DOWN"
    else:
        trend = "RANGE"

    last_swing_high = highs[-1][2] if highs else None
    last_swing_low = lows[-1][2] if lows else None
    close = clean[-1].close if clean else None
    break_of_structure: Literal["NONE", "BULLISH", "BEARISH"] = "NONE"
    detail = ""
    if close is not None:
        if last_swing_high is not None and close > last_swing_high:
            break_of_structure = "BULLISH"
            detail = (
                "close above the last confirmed swing high"
                + (" (with the trend)" if trend == "UP" else f" against a {trend} structure")
            )
        elif last_swing_low is not None and close < last_swing_low:
            break_of_structure = "BEARISH"
            detail = (
                "close below the last confirmed swing low"
                + (" (with the trend)" if trend == "DOWN" else f" against a {trend} structure")
            )
    if not detail:
        detail = f"{len(highs)} confirmed swing highs, {len(lows)} confirmed swing lows"

    return MarketStructure(
        trend=trend,
        higher_highs=higher_highs,
        higher_lows=higher_lows,
        lower_highs=lower_highs,
        lower_lows=lower_lows,
        last_swing_high=last_swing_high,
        last_swing_low=last_swing_low,
        break_of_structure=break_of_structure,
        swing_high_count=len(highs),
        swing_low_count=len(lows),
        as_of_index=len(clean) - 1,
        detail=detail,
    )


# --------------------------------------------------------------------------
# Correlation
# --------------------------------------------------------------------------


def correlation(
    a: Sequence[Decimal | float | None],
    b: Sequence[Decimal | float | None],
    lookback: int | None = None,
) -> float | None:
    """Pearson correlation of two aligned series over the trailing ``lookback``.

    ``r = sum((x - mx)(y - my)) / sqrt(sum((x - mx)^2) * sum((y - my)^2))``

    * Only pairs where **both** values are defined are used; the function
      returns ``None`` when fewer than 2 such pairs exist.
    * Returns ``None`` when either series has zero variance (a constant series
      has no defined correlation — ``0.0`` would falsely mean "uncorrelated").
    * ``lookback`` counts *pairs*, not raw indices.
    """
    pairs: list[tuple[Decimal, Decimal]] = []
    for x, y in zip(a, b):
        if x is None or y is None:
            continue
        pairs.append((to_decimal(x), to_decimal(y)))
    if lookback is not None and lookback > 0:
        pairs = pairs[-lookback:]
    n = len(pairs)
    if n < 2:
        return None
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    with localcontext() as ctx:
        ctx.prec = PRECISION
        mean_x = sum(xs, ZERO) / Decimal(n)
        mean_y = sum(ys, ZERO) / Decimal(n)
        cov = sum(((x - mean_x) * (y - mean_y) for x, y in pairs), ZERO)
        var_x = sum(((x - mean_x) ** 2 for x in xs), ZERO)
        var_y = sum(((y - mean_y) ** 2 for y in ys), ZERO)
        denominator = (var_x * var_y).sqrt()
        if denominator == ZERO:
            return None
        return float(cov / denominator)


# --------------------------------------------------------------------------
# Bundle
# --------------------------------------------------------------------------

#: Default (timeframe-suffix) -> indicator set produced by the bundle builder.
_BUNDLE_ATR_PERIOD = 14
_BUNDLE_RSI_PERIOD = 14
_BUNDLE_ADX_PERIOD = 14
_BUNDLE_BB_PERIOD = 20
_BUNDLE_BB_LOOKBACK = 100
_BUNDLE_VWAP_PERIOD = 20
_BUNDLE_STRUCTURE_LOOKBACK = 50

#: Number of price buckets in the volume profile attached to the bundle.
_BUNDLE_PROFILE_BINS = 24


def _latest(series: Sequence[Any]) -> Any:
    """Last defined value of an aligned series, or ``None``."""
    for value in reversed(series):
        if value is not None:
            return value
    return None


def _json_scalar(value: Any) -> Any:
    """Make one indicator value JSON-safe (Decimal -> str, floats rounded)."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 8)
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return {k: _json_scalar(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_scalar(v) for v in value]
    return str(value)


def compute_indicator_bundle(
    bars_by_tf: dict[str, Sequence[Bar]],
    reference_price: Decimal,
    *,
    trailing_window: int = DEFAULT_TRAILING_WINDOW,
) -> dict[str, Any]:
    """Latest indicator values per timeframe, ready for JSON and for prompts.

    The key shape is ``<indicator>_<period>_<timeframe>`` (period omitted where
    the indicator has none), e.g.::

        ema20_15m  ema50_15m  rsi_14_15m  macd_hist_15m  atr_14_15m
        bb_width_pct_15m  vwap_15m  adx_14_1h  structure_1h_trend
        poc_200_15m  atr_pct_14_1h  bb_width_percentile_4h  volume_ratio_20_15m

    plus per-timeframe ``<tf>_bars``, ``<tf>_bars_closed``, ``<tf>_last_close``,
    ``<tf>_last_time``, ``<tf>_bar_closed`` and the cross-timeframe
    ``btc_eth_correlation``-style entries are *not* built here (correlation is
    exposed as a function so the caller decides which two series to pair).

    **Units.** Every ratio key states its unit in its name so a prompt can never
    misread one; the sweeps below are the authoritative list.

    ===========================  =======  ==========================================
    key                          unit     meaning
    ===========================  =======  ==========================================
    ``atr_14_<tf>``              price    ATR in quote currency
    ``atr_pct_14_<tf>``          PERCENT  ``100 * ATR / reference_price`` (e.g. 1.2)
    ``adx_14_<tf>``              0-100    Wilder ADX, e.g. 31.4 (NOT 0-1)
    ``plus_di_14_<tf>``          0-100    ``+DI``
    ``minus_di_14_<tf>``         0-100    ``-DI``
    ``rsi_14_<tf>``              0-100    Wilder RSI (flat series -> 50)
    ``bb_width_<tf>``            FRACTION ``(upper - lower) / middle`` (e.g. 0.0751)
    ``bb_width_pct_<tf>``        PERCENT  ``100 * bb_width`` (e.g. 7.51)
    ``bb_width_percentile_<tf>`` 0-100    mid-rank percentile of ``bb_width``
    ``atr_pct_percentile_<tf>``  0-100    mid-rank percentile of ``atr_pct``
    ``ema20_slope_<tf>``         FRACTION relative EMA change over 10 bars
    ``macd_*``                   price    MACD line / signal / histogram
    ``vwap_*``                   price    session-anchored and 20-bar rolling
    ``volume_ratio_20_<tf>``     x        last volume / SMA(volume, 20)
    ``structure_<tf>_trend``     literal  ``"UP"`` | ``"DOWN"`` | ``"RANGE"``
    ===========================  =======  ==========================================

    ``atr_pct_14_<tf>`` is ``100 * ATR14 / reference_price`` (percent of the
    reference price, normally the last close), which is the volatility measure
    the Scanner ranks on and the regime classifier thresholds.

    ``poc_200_<tf>`` is the point of control of the last 200 bars of that
    timeframe; the ``volume_profile_<tf>`` entry carries the full profile.
    ``structure_<tf>_trend`` is ``"UP"``/``"DOWN"``/``"RANGE"``.

    Data-quality contract: a timeframe with fewer than :data:`MIN_BARS_FOR_BUNDLE`
    bars, or with any missing/zero price, contributes ``None`` for every
    indicator key (the ``<tf>_bars`` count is still reported).  Nothing here
    ever raises on short, empty or malformed input — an agent must be able to
    distinguish "no data" from "flat data".
    """
    reference = to_decimal(reference_price)
    bundle: dict[str, Any] = {}
    for timeframe, bars in sorted((bars_by_tf or {}).items()):
        clean = _clean(bars or [])
        suffix = str(timeframe)
        bundle[f"{suffix}_bars"] = len(clean)
        bundle[f"{suffix}_bars_closed"] = sum(1 for b in clean if b.closed)
        if not clean:
            bundle[f"{suffix}_last_close"] = None
            bundle[f"{suffix}_last_time"] = None
            bundle[f"{suffix}_bar_closed"] = None
            continue
        last = clean[-1]
        bundle[f"{suffix}_last_close"] = format(last.close, "f")
        bundle[f"{suffix}_last_time"] = last.time.isoformat().replace("+00:00", "Z")
        bundle[f"{suffix}_bar_closed"] = last.closed
        if len(clean) < MIN_BARS_FOR_BUNDLE:
            continue

        closes = [b.close for b in clean]
        volumes = [b.volume for b in clean]

        for period in (20, 50, 200):
            bundle[f"ema{period}_{suffix}"] = _json_scalar(_latest(ema(closes, period)))
        bundle[f"ema20_slope_{suffix}"] = _json_scalar(
            _latest(ema_slope(closes, 20, 10))
        )
        bundle[f"rsi_{_BUNDLE_RSI_PERIOD}_{suffix}"] = _json_scalar(
            _latest(rsi(clean, _BUNDLE_RSI_PERIOD))
        )
        macd_line, macd_signal, macd_hist = macd(clean)
        bundle[f"macd_line_{suffix}"] = _json_scalar(_latest(macd_line))
        bundle[f"macd_signal_{suffix}"] = _json_scalar(_latest(macd_signal))
        bundle[f"macd_hist_{suffix}"] = _json_scalar(_latest(macd_hist))

        atr_series = atr(clean, _BUNDLE_ATR_PERIOD)
        latest_atr = _latest(atr_series)
        bundle[f"atr_{_BUNDLE_ATR_PERIOD}_{suffix}"] = _json_scalar(latest_atr)
        bundle[f"atr_pct_{_BUNDLE_ATR_PERIOD}_{suffix}"] = _json_scalar(
            (HUNDRED * latest_atr) / reference if latest_atr is not None and reference > ZERO else None
        )
        atr_pcts = [
            (HUNDRED * value) / reference
            for value in atr_series[-(trailing_window or 0) :]
            if value is not None and reference > ZERO
        ]
        bundle[f"atr_pct_percentile_{suffix}"] = (
            percentile_rank(atr_pcts, (HUNDRED * latest_atr) / reference)
            if latest_atr is not None and atr_pcts and reference > ZERO
            else None
        )

        upper, middle, lower, width = bollinger(clean, _BUNDLE_BB_PERIOD, Decimal("2.0"))
        bundle[f"bb_upper_{suffix}"] = _json_scalar(_latest(upper))
        bundle[f"bb_middle_{suffix}"] = _json_scalar(_latest(middle))
        bundle[f"bb_lower_{suffix}"] = _json_scalar(_latest(lower))
        latest_width = _latest(width)
        # Unit contract, made explicit because the two keys would otherwise lie:
        #   bb_width_<tf>      -> FRACTION of price, e.g. "0.0751"
        #   bb_width_pct_<tf>  -> PERCENT of price,  e.g. "7.51"
        # `bollinger()` returns the fraction (the standard definition), so the
        # `_pct` key is the fraction scaled by 100 and nothing else.
        bundle[f"bb_width_{suffix}"] = _json_scalar(latest_width)
        bundle[f"bb_width_pct_{suffix}"] = _json_scalar(
            (HUNDRED * latest_width) if latest_width is not None else None
        )
        bundle[f"bb_width_percentile_{suffix}"] = _json_scalar(
            _latest(
                bollinger_width_percentile(
                    clean, _BUNDLE_BB_PERIOD, _BUNDLE_BB_LOOKBACK, Decimal("2.0")
                )
            )
        )

        bundle[f"adx_{_BUNDLE_ADX_PERIOD}_{suffix}"] = _json_scalar(
            _latest(adx(clean, _BUNDLE_ADX_PERIOD)[0])
        )
        bundle[f"plus_di_{_BUNDLE_ADX_PERIOD}_{suffix}"] = _json_scalar(
            _latest(adx(clean, _BUNDLE_ADX_PERIOD)[1])
        )
        bundle[f"minus_di_{_BUNDLE_ADX_PERIOD}_{suffix}"] = _json_scalar(
            _latest(adx(clean, _BUNDLE_ADX_PERIOD)[2])
        )

        bundle[f"vwap_{suffix}"] = _json_scalar(_latest(vwap(clean)))
        bundle[f"vwap_{_BUNDLE_VWAP_PERIOD}_{suffix}"] = _json_scalar(
            _latest(vwap(clean, _BUNDLE_VWAP_PERIOD))
        )
        volume_sma = sma(volumes, 20)
        latest_volume_sma = volume_sma[-1]
        bundle[f"volume_ratio_20_{suffix}"] = _json_scalar(
            safe_div(volumes[-1], latest_volume_sma, ONE)
            if latest_volume_sma not in (None, ZERO)
            else None
        )

        structure = market_structure(clean, _BUNDLE_STRUCTURE_LOOKBACK)
        bundle[f"structure_{suffix}_trend"] = structure.trend
        bundle[f"structure_{suffix}_break"] = structure.break_of_structure
        bundle[f"structure_{suffix}_higher_highs"] = structure.higher_highs
        bundle[f"structure_{suffix}_higher_lows"] = structure.higher_lows
        bundle[f"structure_{suffix}_lower_highs"] = structure.lower_highs
        bundle[f"structure_{suffix}_lower_lows"] = structure.lower_lows
        bundle[f"structure_{suffix}_last_swing_high"] = _json_scalar(
            structure.last_swing_high
        )
        bundle[f"structure_{suffix}_last_swing_low"] = _json_scalar(
            structure.last_swing_low
        )

        profile = volume_profile(
            clean, bins=_BUNDLE_PROFILE_BINS, lookback=trailing_window or 200
        )
        bundle[f"poc_{trailing_window or 200}_{suffix}"] = _json_scalar(profile["poc"])
        bundle[f"value_area_high_{suffix}"] = _json_scalar(profile["value_area_high"])
        bundle[f"value_area_low_{suffix}"] = _json_scalar(profile["value_area_low"])
        bundle[f"volume_profile_{suffix}"] = _json_scalar(profile)
    return bundle
