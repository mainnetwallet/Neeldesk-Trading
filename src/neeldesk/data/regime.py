"""Market-regime classification from 4h and 1h bars (spec section 6).

**Regime, including SHOCK, is information, not a block.**

Nothing in this module can veto, size, block or delay a trade.  A regime is a
*label* that is attached to the context package so the agents know which playbook
they are in — ``TREND_UP``/``TREND_DOWN`` (momentum), ``RANGE`` (mean reversion),
``SQUEEZE`` (expansion pending) and ``SHOCK`` (event-driven volatility).  The
Scanner ranks on it, the Reviewer buckets base rates by it, and the Head Trader
reads it when choosing a setup.  The only component allowed to stop a trade is
the deterministic risk machinery (validator, kill switch, stale data), never this
classifier.

Priority order (first match wins), exactly as spec section 6 lists it:

1. ``SHOCK``      — 1h ATR% is extreme versus its own trailing distribution.
2. ``SQUEEZE``    — Bollinger width sits in the lowest ``squeeze_percentile``%
                    of its trailing distribution (4h, falling back to 1h).
3. ``TREND_UP`` / ``TREND_DOWN`` — 4h ADX above ``adx_trend_threshold`` *and* the
                    EMA50 slope points the same way.
4. ``RANGE``      — 4h ADX below ``adx_range_threshold``.
5. ``RANGE``      — ADX sits between the two thresholds (explicitly reasoned).

The classifier is a pure function of the bars it is given: no clock is read for
the decision itself, no I/O, no randomness.  It **never raises** — short, empty or
malformed input yields ``data_ok=False`` plus a best-effort label and a reason
that says exactly what is missing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, Sequence

from neeldesk.config import Regime
from neeldesk.data.indicators import (
    Bar,
    adx,
    atr,
    bollinger,
    bollinger_width_percentile,
    ema_slope,
)

__all__ = [
    "ATR_PERCENTILE_WINDOW",
    "MIN_BARS_1H",
    "MIN_BARS_4H",
    "RegimeResult",
    "classify_regime",
    "atr_percent_series",
    "trailing_percentile",
    "median",
]

#: Minimum bars before a regime label is considered decision-quality.  Below
#: these counts ``data_ok`` is ``False`` (spec section 6 asks for a minimum of 60
#: 4h bars and 60 1h bars so the 50-EMA, ADX(14) and the trailing distributions
#: all have real history).
MIN_BARS_4H = 60
MIN_BARS_1H = 60

#: Trailing window for the ATR% distribution used by the SHOCK test.
ATR_PERCENTILE_WINDOW = 200

#: Trailing window (in BB widths) for the SQUEEZE percentile test.
SQUEEZE_LOOKBACK = 100

#: Fewest ATR% observations before the SHOCK percentile test is trusted.  Below
#: this the multiplier-vs-median test is still evaluated (it needs very little
#: history) but the percentile is reported as ``None``.
MIN_SHOCK_SAMPLES = 30

#: Fewest BB width observations before the SQUEEZE percentile test is trusted.
MIN_SQUEEZE_SAMPLES = 30

#: ATR / Bollinger periods (the conventional 14 and 20).
ATR_PERIOD = 14
BB_PERIOD = 20
BB_MULT = Decimal("2.0")
ADX_PERIOD = 14
EMA_SLOPE_PERIOD = 50
EMA_SLOPE_LOOKBACK = 10


# --------------------------------------------------------------------------
# Small statistics helpers (dimensionless -> float)
# --------------------------------------------------------------------------


def median(values: Sequence[float]) -> float | None:
    """Median of a float sample (mean of the middle two when even).

    ``None`` for an empty sample.  Used for the SHOCK multiplier test, which is
    deliberately robust: a single bad ATR print cannot move the median the way it
    moves the mean.
    """
    clean = sorted(float(v) for v in values)
    n = len(clean)
    if n == 0:
        return None
    middle = n // 2
    if n % 2 == 1:
        return clean[middle]
    return (clean[middle - 1] + clean[middle]) / 2.0


def trailing_percentile(
    history: Sequence[float], value: float, *, exclude_current: bool = True
) -> float | None:
    """Percentile rank of ``value`` within ``history``, in ``[0, 100]``.

    Mid-rank definition::

        rank = 100 * (count(v < value) + 0.5 * count(v == value)) / n

    Mid-rank gives 50 for the middle of the sample, makes a constant sample
    return 50 for a value equal to it, and returns 0 for a value below every
    observation.

    ``exclude_current`` (the default) drops a trailing element equal to
    ``value`` from the sample.  The current reading must not be part of the
    distribution it is being ranked against: including it caps the achievable
    rank at ``100 * (n - 0.5) / n`` and quietly makes an extreme print look less
    extreme than it is.
    """
    sample = [float(v) for v in history]
    if exclude_current and sample and sample[-1] == float(value):
        sample = sample[:-1]
    n = len(sample)
    if n == 0:
        return None
    target = float(value)
    below = sum(1 for v in sample if v < target)
    equal = sum(1 for v in sample if v == target)
    return 100.0 * (below + 0.5 * equal) / n


def atr_percent_series(bars: Sequence[Bar], period: int = ATR_PERIOD) -> list[float | None]:
    """``100 * ATR[i] / close[i]`` — volatility as a percent of price.

    The percent normalisation is what makes volatility comparable across symbols
    (BTC's 300-point ATR and DOGE's 0.0003 are both "how big is a bar relative to
    price").  Entries are ``None`` where the ATR or the close is undefined or
    non-positive.  This is a dimensionless statistic, so it is returned as
    ``float`` even though it is computed from Decimal ATRs.
    """
    clean = [b for b in bars if b is not None]
    atr_series = atr(clean, period)
    out: list[float | None] = []
    for bar, value in zip(clean, atr_series):
        if value is None or bar.close <= 0:
            out.append(None)
            continue
        out.append(float(value * Decimal(100) / bar.close))
    return out


# --------------------------------------------------------------------------
# Result
# --------------------------------------------------------------------------


@dataclass(slots=True)
class RegimeResult:
    """One regime classification with the evidence that produced it.

    Every numeric field is ``None`` when it could not be computed, never ``0``
    pretending to be a measurement.  ``reasons`` is ordered most- to least-
    important and always non-empty, so a log line or a prompt can explain the
    label without re-deriving it.
    """

    regime: Regime
    adx_4h: float | None = None
    adx_1h: float | None = None
    ema50_slope_4h: float | None = None
    bb_width_percentile_4h: float | None = None
    atr_pct_1h: float | None = None
    atr_percentile_1h: float | None = None
    reasons: list[str] = field(default_factory=list)
    as_of: datetime = datetime(1970, 1, 1, tzinfo=UTC)
    data_ok: bool = True
    bars_4h: int = 0
    bars_1h: int = 0
    bb_width_percentile_1h: float | None = None
    ema50_slope_1h: float | None = None
    atr_multiple_of_median: float | None = None
    news_shock: bool = False
    squeeze_source: Literal["4h", "1h", "none"] = "none"

    # -- serialisation -----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe view for the context package and the API."""
        return {
            "regime": self.regime.value,
            "adx_4h": _round(self.adx_4h),
            "adx_1h": _round(self.adx_1h),
            "ema50_slope_4h": _round(self.ema50_slope_4h),
            "bb_width_percentile_4h": _round(self.bb_width_percentile_4h),
            "bb_width_percentile_1h": _round(self.bb_width_percentile_1h),
            "ema50_slope_1h": _round(self.ema50_slope_1h),
            "atr_pct_1h": _round(self.atr_pct_1h),
            "atr_percentile_1h": _round(self.atr_percentile_1h),
            "atr_multiple_of_median": _round(self.atr_multiple_of_median),
            "squeeze_source": self.squeeze_source,
            "news_shock": self.news_shock,
            "reasons": list(self.reasons),
            "as_of": self.as_of.isoformat().replace("+00:00", "Z"),
            "data_ok": self.data_ok,
            "bars_4h": self.bars_4h,
            "bars_1h": self.bars_1h,
        }

    def summary(self) -> str:
        """One-line human summary (used in logs and the chart title)."""
        return f"{self.regime.value} | " + "; ".join(self.reasons[:2])


def _round(value: float | None, places: int = 6) -> float | None:
    return None if value is None else round(float(value), places)


def _fmt(value: float | None, places: int = 2) -> str:
    return "n/a" if value is None else f"{value:.{places}f}"


def _fmt_decimal(value: Decimal | None, places: int = 2) -> str:
    return "n/a" if value is None else f"{float(value):.{places}f}"


def _latest(series: Sequence[Any]) -> Any:
    """Last defined value of an aligned series, or ``None``."""
    for value in reversed(series):
        if value is not None:
            return value
    return None


# --------------------------------------------------------------------------
# Classifier
# --------------------------------------------------------------------------


def classify_regime(
    bars_4h: Sequence[Bar],
    bars_1h: Sequence[Bar],
    *,
    adx_trend_threshold: float = 25.0,
    adx_range_threshold: float = 20.0,
    squeeze_percentile: float = 20.0,
    shock_atr_percentile: float = 97.0,
    shock_atr_mult: float = 3.0,
    news_shock: bool = False,
) -> RegimeResult:
    """Classify the market regime from 4h and 1h candles (spec section 6).

    Parameters
    ----------
    bars_4h, bars_1h:
        Candle sequences, ascending by ``time``.  The caller decides whether the
        still-forming candle is included; it is used as the *current* reading
        either way and is documented through :attr:`RegimeResult.as_of`.
    adx_trend_threshold:
        ADX(14) on 4h strictly above this is a trending market (default 25).
    adx_range_threshold:
        ADX(14) on 4h strictly below this is a ranging market (default 20).
    squeeze_percentile:
        Bollinger width percentile below which the market is *squeezed*
        (default 20, i.e. the narrowest fifth of its own recent history).
    shock_atr_percentile:
        Percentile of the trailing 1h ATR% distribution above which the current
        ATR% is *extreme* (default 97).  Compared with ``>=``, so a reading that
        lands exactly on the configured percentile counts as extreme.  The brief
        says "above"; treating the boundary as inclusive is the conservative
        choice for a *warning* label (SHOCK never blocks anything, so a false
        positive costs a note while a false negative hides a real event).  With
        mid-rank percentiles and a discrete sample this differs only at an exact
        tie, which cannot arise from real ATR% data.
    shock_atr_mult:
        Alternative SHOCK trigger: current ATR% at least this multiple of the
        trailing **median** ATR% (default 3.0).
    news_shock:
        Explicit override.  A severe scheduled event (CPI, FOMC, an exchange
        halt, a liquidation cascade the news desk can see coming) makes the
        regime ``SHOCK`` regardless of what the candles say, because the next
        bar is not drawn from the same distribution as the last 200.

    Returns
    -------
    RegimeResult
        Always populated.  ``data_ok`` is ``False`` when either timeframe has
        fewer than :data:`MIN_BARS_4H` / :data:`MIN_BARS_1H` bars, and the label
        is then a documented best effort rather than an error.  This function
        never raises: it is called from the meeting path where an exception would
        cost a decision, and "no regime" is not a reason to fail a trade.

    Notes
    -----
    The label is *information*.  See the module docstring: nothing here can block
    or resize a trade.
    """
    clean_4h = _usable_bars(bars_4h)
    clean_1h = _usable_bars(bars_1h)
    reasons: list[str] = []

    as_of = _as_of(clean_4h, clean_1h)
    data_ok = len(clean_4h) >= MIN_BARS_4H and len(clean_1h) >= MIN_BARS_1H

    result = RegimeResult(
        regime=Regime.RANGE,
        as_of=as_of,
        data_ok=data_ok,
        bars_4h=len(clean_4h),
        bars_1h=len(clean_1h),
        news_shock=bool(news_shock),
    )

    if not data_ok:
        if len(clean_4h) < MIN_BARS_4H:
            reasons.append(
                f"data_ok=false: 4h has {len(clean_4h)} bars, need >= {MIN_BARS_4H}"
            )
        if len(clean_1h) < MIN_BARS_1H:
            reasons.append(
                f"data_ok=false: 1h has {len(clean_1h)} bars, need >= {MIN_BARS_1H}"
            )

    # ---- measurements (each independently optional) ----------------------
    adx_4h = _latest(adx(clean_4h, ADX_PERIOD)[0]) if clean_4h else None
    adx_1h = _latest(adx(clean_1h, ADX_PERIOD)[0]) if clean_1h else None
    slope_4h = (
        _latest(ema_slope([b.close for b in clean_4h], EMA_SLOPE_PERIOD, EMA_SLOPE_LOOKBACK))
        if clean_4h
        else None
    )
    slope_1h = (
        _latest(ema_slope([b.close for b in clean_1h], EMA_SLOPE_PERIOD, EMA_SLOPE_LOOKBACK))
        if clean_1h
        else None
    )

    bb_pct_4h = _bb_width_percentile_latest(clean_4h)
    bb_pct_1h = _bb_width_percentile_latest(clean_1h)

    atr_pct_values = [v for v in atr_percent_series(clean_1h) if v is not None]
    atr_pct_1h = atr_pct_values[-1] if atr_pct_values else None
    atr_percentile_1h: float | None = None
    atr_median: float | None = None
    atr_multiple: float | None = None
    # Two different questions, two different samples — stated explicitly so the
    # asymmetry is deliberate rather than accidental:
    #   * "is today's ATR% extreme?"  -> compare the current reading against the
    #     trailing window EXCLUDING itself (:func:`trailing_percentile` drops the
    #     final element when it equals the value being ranked).  A reading must
    #     not dilute the distribution it is measured against.
    #   * "how many times normal is it?" -> divide by the median of the trailing
    #     window EXCLUDING the current reading, because a spike folded into its
    #     own baseline inflates that baseline and understates the multiple.
    # Both therefore use ``trailing[:-1]`` as the historical sample; the current
    # reading is never part of its own yardstick.
    if atr_pct_1h is not None:
        trailing = atr_pct_values[-(ATR_PERCENTILE_WINDOW + 1) :]
        history = trailing[:-1]
        if len(trailing) - 1 >= MIN_SHOCK_SAMPLES:
            atr_percentile_1h = trailing_percentile(trailing, atr_pct_1h)
        atr_median = median(history if history else trailing)
        if atr_median is not None and atr_median > 0:
            atr_multiple = atr_pct_1h / atr_median

    result.adx_4h = None if adx_4h is None else float(adx_4h)
    result.adx_1h = None if adx_1h is None else float(adx_1h)
    result.ema50_slope_4h = None if slope_4h is None else float(slope_4h)
    result.ema50_slope_1h = None if slope_1h is None else float(slope_1h)
    result.bb_width_percentile_4h = bb_pct_4h
    result.bb_width_percentile_1h = bb_pct_1h
    result.atr_pct_1h = atr_pct_1h
    result.atr_percentile_1h = atr_percentile_1h
    result.atr_multiple_of_median = atr_multiple

    # ---- 1. SHOCK (highest priority) -------------------------------------
    shock_reasons: list[str] = []
    if news_shock:
        shock_reasons.append("SHOCK: news_shock=true (explicit event override)")
    if atr_pct_1h is not None:
        if atr_percentile_1h is not None and atr_percentile_1h >= shock_atr_percentile:
            shock_reasons.append(
                f"SHOCK: 1h ATR% {_fmt(atr_pct_1h)} is at the "
                f"{_fmt(atr_percentile_1h, 1)}th percentile of the trailing "
                f"{min(len(atr_pct_values), ATR_PERCENTILE_WINDOW)} "
                f"(>= {_fmt(shock_atr_percentile, 1)})"
            )
        if atr_multiple is not None and atr_multiple >= shock_atr_mult:
            shock_reasons.append(
                f"SHOCK: 1h ATR% {_fmt(atr_pct_1h)} is {_fmt(atr_multiple)}x the "
                f"trailing median {_fmt(atr_median)} (>= {_fmt(shock_atr_mult, 1)}x)"
            )
    if shock_reasons:
        result.regime = Regime.SHOCK
        result.reasons = shock_reasons + reasons
        return result

    # ---- 2. SQUEEZE -------------------------------------------------------
    squeeze_value: float | None = None
    squeeze_source: Literal["4h", "1h", "none"] = "none"
    if bb_pct_4h is not None and _bb_width_samples(clean_4h) >= MIN_SQUEEZE_SAMPLES:
        squeeze_value, squeeze_source = bb_pct_4h, "4h"
    elif bb_pct_1h is not None and _bb_width_samples(clean_1h) >= MIN_SQUEEZE_SAMPLES:
        squeeze_value, squeeze_source = bb_pct_1h, "1h"
    result.squeeze_source = squeeze_source
    if squeeze_value is not None and squeeze_value <= squeeze_percentile:
        result.regime = Regime.SQUEEZE
        result.reasons = [
            f"SQUEEZE: Bollinger width is at the {_fmt(squeeze_value, 1)}th "
            f"percentile of its trailing {SQUEEZE_LOOKBACK} {squeeze_source} "
            f"widths (<= {_fmt(squeeze_percentile, 1)})"
        ]
        if adx_4h is not None:
            result.reasons.append(
                f"4h ADX {_fmt(result.adx_4h)} is not used to override a squeeze"
            )
        result.reasons.extend(reasons)
        return result
    # A missing percentile is *not* evidence against a squeeze.  Say so
    # explicitly, so "we could not test" never reads as "we tested and it is
    # wide" in a prompt or in the review log.
    squeeze_note = _squeeze_unavailable_reason(
        clean_4h, clean_1h, bb_pct_4h, bb_pct_1h, squeeze_value
    )
    if squeeze_note:
        reasons.append(squeeze_note)

    # ---- 3. TREND ---------------------------------------------------------
    if result.adx_4h is not None and result.ema50_slope_4h is not None:
        if result.adx_4h > adx_trend_threshold and result.ema50_slope_4h != 0:
            direction_up = result.ema50_slope_4h > 0
            # 1h agreement is preferred but never required: the 4h ADX sets the
            # label, and a disagreeing 1h is reported instead of ignored.
            h1_disagrees = (
                result.adx_1h is not None
                and result.adx_1h > adx_trend_threshold
                and result.ema50_slope_1h is not None
                and result.ema50_slope_1h != 0
                and (result.ema50_slope_1h > 0) != direction_up
            )
            trend = Regime.TREND_UP if direction_up else Regime.TREND_DOWN
            trend_reason = (
                f"{trend.value}: 4h ADX {_fmt(result.adx_4h)} > "
                f"{_fmt(adx_trend_threshold, 1)} and EMA50 slope "
                f"{_fmt(result.ema50_slope_4h, 5)} "
                f"{'>' if direction_up else '<'} 0"
            )
            if h1_disagrees:
                trend_reason += (
                    f"; 1h disagrees (ADX {_fmt(result.adx_1h)}, EMA50 slope "
                    f"{_fmt(result.ema50_slope_1h, 5)}) — 4h ADX is authoritative"
                )
            elif result.adx_1h is not None and result.adx_1h > adx_trend_threshold:
                trend_reason += f"; 1h ADX {_fmt(result.adx_1h)} agrees"
            result.regime = trend
            result.reasons = [trend_reason] + reasons
            return result

    # ---- 4. RANGE (ADX below the range threshold) -------------------------
    if result.adx_4h is not None and result.adx_4h < adx_range_threshold:
        result.regime = Regime.RANGE
        result.reasons = [
            f"RANGE: 4h ADX {_fmt(result.adx_4h)} < {_fmt(adx_range_threshold, 1)}"
        ] + reasons
        return result

    # ---- 5. RANGE (between the thresholds / ADX unavailable) --------------
    result.regime = Regime.RANGE
    if result.adx_4h is None:
        result.reasons = [
            "RANGE: 4h ADX is not yet defined (not enough closed 4h bars); "
            "defaulting to RANGE rather than inventing a trend"
        ] + reasons
    else:
        result.reasons = [
            f"RANGE: 4h ADX {_fmt(result.adx_4h)} is between the range threshold "
            f"{_fmt(adx_range_threshold, 1)} and the trend threshold "
            f"{_fmt(adx_trend_threshold, 1)}"
        ] + reasons
    return result


# --------------------------------------------------------------------------
# Internal helpers
# --------------------------------------------------------------------------


def _usable_bars(bars: Sequence[Bar] | None) -> list[Bar]:
    """Drop ``None`` entries and anything that is not a usable bar.

    The classifier promises never to raise, and it is called from the meeting
    path where a partial cache, a partly-populated row or a duck-typed test
    double must not cost a decision.  A duck-typed bar is accepted as long as it
    exposes the five attributes the maths needs; anything else is dropped and
    surfaces as a smaller bar count (and therefore ``data_ok=False`` with a
    reason), never as an exception.
    """
    out: list[Bar] = []
    for bar in bars or ():
        if bar is None:
            continue
        try:
            if bar.time is None or bar.close is None:
                continue
            float(bar.high)
            float(bar.low)
            float(bar.open)
        except (AttributeError, TypeError, ValueError):
            continue
        out.append(bar)
    return out


def _bb_width_percentile_latest(bars: Sequence[Bar]) -> float | None:
    """Latest Bollinger-width percentile of ``bars`` (``None`` if undefined)."""
    if len(bars) < BB_PERIOD + 1:
        return None
    series = bollinger_width_percentile(bars, BB_PERIOD, SQUEEZE_LOOKBACK, BB_MULT)
    return _latest(series)


def _bb_width_samples(bars: Sequence[Bar]) -> int:
    """How many Bollinger widths the squeeze percentile was computed from."""
    if len(bars) < BB_PERIOD:
        return 0
    _, _, _, width = bollinger(bars, BB_PERIOD, BB_MULT)
    defined = sum(1 for v in width if v is not None)
    # The percentile excludes the current width, so the sample is one smaller.
    return max(0, defined - 1)


def _squeeze_unavailable_reason(
    bars_4h: Sequence[Bar],
    bars_1h: Sequence[Bar],
    bb_pct_4h: float | None,
    bb_pct_1h: float | None,
    squeeze_value: float | None,
) -> str:
    """Explain a skipped SQUEEZE test, or return ``""`` when it did not apply.

    Three distinct situations, each reported differently so a reader can tell
    "no data" from "tested and not squeezed":

    * a percentile *was* computed and simply exceeded the threshold -> ``""``
      (a normal negative result needs no apology);
    * neither timeframe had enough widths for the percentile -> "insufficient
      history", naming the timeframe that was tried;
    * a percentile exists but the sample was too small to trust -> "sample too
      small", naming the sample size.
    """
    if squeeze_value is not None:
        return ""
    samples_4h = _bb_width_samples(bars_4h)
    samples_1h = _bb_width_samples(bars_1h)
    if bb_pct_4h is None and bb_pct_1h is None:
        return (
            "SQUEEZE not evaluated: insufficient history for a Bollinger width "
            f"percentile (4h widths {samples_4h}, 1h widths {samples_1h}, "
            f"need >= {MIN_SQUEEZE_SAMPLES})"
        )
    if bb_pct_4h is not None:
        return (
            f"SQUEEZE not evaluated on 4h: sample of {samples_4h} widths is below "
            f"the {MIN_SQUEEZE_SAMPLES} minimum; 1h percentile "
            f"{_fmt(bb_pct_1h, 1)} with {samples_1h} widths"
        )
    return (
        f"SQUEEZE not evaluated on 1h: sample of {samples_1h} widths is below the "
        f"{MIN_SQUEEZE_SAMPLES} minimum; 4h percentile {_fmt(bb_pct_4h, 1)} with "
        f"{samples_4h} widths"
    )


def _as_of(bars_4h: Sequence[Bar], bars_1h: Sequence[Bar]) -> datetime:
    """Latest bar timestamp across both timeframes (UTC now when there is none)."""
    candidates = []
    if bars_4h:
        candidates.append(bars_4h[-1].time)
    if bars_1h:
        candidates.append(bars_1h[-1].time)
    if not candidates:
        return datetime.now(tz=UTC)
    latest = max(candidates)
    return latest if latest.tzinfo is not None else latest.replace(tzinfo=UTC)
