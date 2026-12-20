"""Market regime classification from 4h and 1h candles.

The classifier answers exactly one question: *what kind of market are we in right
now?*  It does not answer "should we trade?", and it cannot stop a trade.

**Regime, including SHOCK, is information — not a block (spec section 6).**  A
regime label is handed to the analysts as context so that they can weigh
evidence appropriately: a breakout signal means something different in a
low-volatility squeeze than in a volatility shock.  Nothing in this module can
veto, size, delay or reject a trade, and no code path here returns "no trade".
The Critic, the News Analyst's event block and the deterministic validator are
the only components with blocking authority, and they live elsewhere.  Treating
SHOCK as a prohibition would also be wrong on the merits: shocks are precisely
when dislocations and the best risk-adjusted entries appear.

Priority order (first match wins, evaluated top to bottom)
----------------------------------------------------------

1. **SHOCK** — volatility is extreme.  Any of:
   * current 1h ATR% is strictly above the ``shock_atr_percentile``-th percentile
     of the trailing 200 1h ATR% values (default 97th), or
   * current 1h ATR% is strictly greater than ``shock_atr_mult`` times the median
     of that same trailing distribution (default 3x), or
   * ``news_shock=True`` — the caller (News Analyst / event layer) has flagged a
     severe event.
2. **SQUEEZE** — Bollinger width sits in the lowest ``squeeze_percentile``% of its
   own trailing distribution (default 20%).  Measured on 4h when available, with
   an automatic fall back to 1h.  Squeeze is checked *after* shock because an
   extreme-ATR tape can also print a narrow band, and mislabelling a shock as a
   quiet squeeze is the more dangerous error.
3. **TREND_UP / TREND_DOWN** — 4h ADX above ``adx_trend_threshold`` (default 25)
   plus the sign of the 4h EMA50 slope.  4h and 1h agreement is preferred; when
   1h disagrees it is recorded in ``reasons`` and the 4h label stands, because 4h
   is the higher-timeframe context this classifier is anchored on.
4. **RANGE** — 4h ADX below ``adx_range_threshold`` (default 20).
5. **RANGE** with an explicit explanation for the ambiguous middle
   (ADX between the two thresholds, or missing slope/ADX data).

The two ADX thresholds are deliberately different: 20 and 25 create a hysteresis
band so that a market oscillating around 22 does not flip label every bar, which
would make any regime-conditioned statistic (the Reviewer's base rates by regime)
meaningless.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Any

from neeldesk.config import Regime
from neeldesk.data.indicators import (
    Bar,
    adx,
    atr,
    bollinger,
    bollinger_width_percentile,
    ema,
    ema_slope,
    percentile_rank,
)
from neeldesk.money import HUNDRED, PRECISION, ZERO, to_decimal

__all__ = [
    "RegimeResult",
    "classify_regime",
    "regime_is_shock",
    "regime_label",
]

#: Minimum bars per timeframe before a classification is considered
#: decision-quality.  Below this the function still returns its best effort but
#: sets ``data_ok = False`` so the caller can mark the context package degraded.
MIN_BARS_4H = 60
MIN_BARS_1H = 60

#: Trailing window for the ATR%/BB-width distributions (spec: 200 values).
TRAILING_WINDOW = 200

#: Percentile of the trailing ATR% distribution above which 1h volatility counts
#: as a shock, when the caller does not override ``shock_atr_percentile``.
DEFAULT_SHOCK_PERCENTILE = 97.0


@dataclass(frozen=True, slots=True)
class RegimeResult:
    """One regime classification with the evidence behind it.

    Every numeric field is ``None`` when it could not be computed; the
    ``reasons`` list always states which branch fired and why, so a human or an
    agent can audit the label instead of trusting it.  ``data_ok`` is ``False``
    when either timeframe has fewer than :data:`MIN_BARS_4H` /
    :data:`MIN_BARS_1H` bars.
    """

    regime: Regime
    adx_4h: float | None = None
    adx_1h: float | None = None
    ema50_slope_4h: float | None = None
    bb_width_percentile_4h: float | None = None
    bb_width_percentile_1h: float | None = None
    atr_pct_1h: float | None = None
    atr_percentile_1h: float | None = None
    atr_pct_median_1h: float | None = None
    ema50_slope_1h: float | None = None
    reasons: list[str] = field(default_factory=list)
    as_of: datetime | None = None
    data_ok: bool = False
    bars_4h: int = 0
    bars_1h: int = 0

    @property
    def is_shock(self) -> bool:
        return self.regime is Regime.SHOCK

    @property
    def is_trend(self) -> bool:
        return self.regime in (Regime.TREND_UP, Regime.TREND_DOWN)

    @property
    def direction(self) -> str | None:
        """``"LONG"``/``"SHORT"`` for trends, ``None`` otherwise.

        Provided so callers do not have to string-match the enum when they want
        the directional hint a trend regime carries.
        """
        if self.regime is Regime.TREND_UP:
            return "LONG"
        if self.regime is Regime.TREND_DOWN:
            return "SHORT"
        return None

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe view (Decimals are already strings; floats rounded)."""
        return {
            "regime": self.regime.value,
            "adx_4h": _round(self.adx_4h),
            "adx_1h": _round(self.adx_1h),
            "ema50_slope_4h": _round(self.ema50_slope_4h),
            "ema50_slope_1h": _round(self.ema50_slope_1h),
            "bb_width_percentile_4h": _round(self.bb_width_percentile_4h),
            "bb_width_percentile_1h": _round(self.bb_width_percentile_1h),
            "atr_pct_1h": _round(self.atr_pct_1h),
            "atr_percentile_1h": _round(self.atr_percentile_1h),
            "atr_pct_median_1h": _round(self.atr_pct_median_1h),
            "reasons": list(self.reasons),
            "as_of": self.as_of.isoformat().replace("+00:00", "Z") if self.as_of else None,
            "data_ok": self.data_ok,
            "bars_4h": self.bars_4h,
            "bars_1h": self.bars_1h,
            "is_shock": self.is_shock,
            "is_trend": self.is_trend,
            "direction": self.direction,
        }


def _round(value: float | None, places: int = 8) -> float | None:
    return None if value is None else round(float(value), places)


def _clean(bars: Sequence[Bar] | None) -> list[Bar]:
    if not bars:
        return []
    return [b for b in bars if b is not None]


def _last_defined(series: Sequence[Any]) -> Any:
    for value in reversed(series):
        if value is not None:
            return value
    return None


def _median(values: Sequence[float]) -> float | None:
    ordered = sorted(v for v in values if v is not None)
    n = len(ordered)
    if n == 0:
        return None
    middle = n // 2
    if n % 2 == 1:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _atr_percent_series(bars: Sequence[Bar], period: int = 14) -> list[float]:
    """``100 * ATR[i] / close[i]`` — ATR as a percent of price, per bar.

    Percent-of-price (rather than raw ATR) is what makes a volatility threshold
    transferable between a 100,000 USDT BTC candle and a 0.10 USDT DOGE candle,
    and it is the quantity the Scanner ranks on.
    """
    series = atr(bars, period)
    out: list[float] = []
    with localcontext() as ctx:
        ctx.prec = PRECISION
        for i, value in enumerate(series):
            if value is None:
                continue
            close = bars[i].close
            if close <= ZERO:
                continue
            out.append(float((HUNDRED * value) / close))
    return out


def _bb_width_percentile(bars: Sequence[Bar], period: int = 20, lookback: int = 100) -> float | None:
    if not bars:
        return None
    return _last_defined(bollinger_width_percentile(bars, period, lookback))


def _current_bb_width_percentile(bars: Sequence[Bar], period: int = 20) -> float | None:
    """Percentile of the *current* width inside the trailing width distribution."""
    _, _, _, width = bollinger(bars, period, Decimal("2.0"))
    history = [w for w in width if w is not None]
    if len(history) < 2:
        return None
    return percentile_rank(history[:-1], history[-1])


def classify_regime(
    bars_4h: Sequence[Bar] | None,
    bars_1h: Sequence[Bar] | None,
    *,
    adx_trend_threshold: float = 25.0,
    adx_range_threshold: float = 20.0,
    squeeze_percentile: float = 20.0,
    shock_atr_percentile: float = DEFAULT_SHOCK_PERCENTILE,
    shock_atr_mult: float = 3.0,
    news_shock: bool = False,
    trailing_window: int = TRAILING_WINDOW,
) -> RegimeResult:
    """Classify the current regime.  **Never raises.**

    Parameters mirror the spec's defaults.  ``bars_*`` may be ``None``, empty or
    too short; the function degrades to the best label it can justify and
    records the degradation in ``reasons`` / ``data_ok``.

    Returned ``Regime`` is one of ``SHOCK``, ``SQUEEZE``, ``TREND_UP``,
    ``TREND_DOWN``, ``RANGE``.  See the module docstring for the priority order
    and for why this is information rather than a gate.
    """
    reasons: list[str] = []
    four = _clean(bars_4h)
    one = _clean(bars_1h)
    bars_4h_count = len(four)
    bars_1h_count = len(one)
    data_ok = bars_4h_count >= MIN_BARS_4H and bars_1h_count >= MIN_BARS_1H
    if not data_ok:
        reasons.append(
            f"degraded data: {bars_4h_count} 4h bars (need {MIN_BARS_4H}), "
            f"{bars_1h_count} 1h bars (need {MIN_BARS_1H}); best-effort classification"
        )

    # -- 4h measurements ---------------------------------------------------
    adx_4h: float | None = None
    ema50_slope_4h: float | None = None
    if four:
        adx_4h = _last_defined(adx(four, 14)[0])
        closes_4h = [b.close for b in four]
        ema50_slope_4h = _last_defined(ema_slope(closes_4h, 50, 10))

    # -- 1h measurements ---------------------------------------------------
    adx_1h: float | None = None
    ema50_slope_1h: float | None = None
    atr_pct_1h: float | None = None
    atr_percentile_1h: float | None = None
    atr_pct_median_1h: float | None = None
    if one:
        adx_1h = _last_defined(adx(one, 14)[0])
        closes_1h = [b.close for b in one]
        ema50_slope_1h = _last_defined(ema_slope(closes_1h, 50, 10))
        atr_pcts = _atr_percent_series(one, 14)
        if atr_pcts:
            window = atr_pcts[-trailing_window:] if trailing_window > 0 else atr_pcts
            atr_pct_1h = atr_pcts[-1]
            atr_pct_median_1h = _median(window)
            # Percentile of the current reading inside the trailing window
            # (which includes it) — a "where are we in the distribution" reading
            # rather than the causal squeeze test used for Bollinger width.
            atr_percentile_1h = percentile_rank(window, atr_pct_1h)

    # -- squeeze measurements ---------------------------------------------
    bb_pct_4h = _current_bb_width_percentile(four, 20) if four else None
    bb_pct_1h = _current_bb_width_percentile(one, 20) if one else None

    as_of: datetime | None = None
    for source in (four, one):
        if source:
            candidate = source[-1].time
            if as_of is None or candidate > as_of:
                as_of = candidate
    if as_of is not None and as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)

    # ------------------------------------------------------------------
    # 1. SHOCK — highest priority: extreme volatility invalidates every
    #    other label, including trend.
    # ------------------------------------------------------------------
    shock = False
    if news_shock:
        shock = True
        reasons.append("SHOCK: news_shock flag set by the event layer")
    if atr_pct_1h is not None and atr_percentile_1h is not None:
        if atr_percentile_1h > shock_atr_percentile:
            shock = True
            reasons.append(
                f"SHOCK: 1h ATR% {atr_pct_1h:.4f} is above the "
                f"{shock_atr_percentile:.1f}th percentile of the trailing "
                f"{min(bars_1h_count, trailing_window)} readings "
                f"(percentile {atr_percentile_1h:.2f})"
            )
        if (
            atr_pct_median_1h is not None
            and atr_pct_median_1h > 0
            and atr_pct_1h > shock_atr_mult * atr_pct_median_1h
        ):
            shock = True
            reasons.append(
                f"SHOCK: 1h ATR% {atr_pct_1h:.4f} exceeds {shock_atr_mult:.1f}x the "
                f"trailing median {atr_pct_median_1h:.4f}"
            )
    if shock:
        return RegimeResult(
            regime=Regime.SHOCK,
            adx_4h=adx_4h,
            adx_1h=adx_1h,
            ema50_slope_4h=ema50_slope_4h,
            ema50_slope_1h=ema50_slope_1h,
            bb_width_percentile_4h=bb_pct_4h,
            bb_width_percentile_1h=bb_pct_1h,
            atr_pct_1h=atr_pct_1h,
            atr_percentile_1h=atr_percentile_1h,
            atr_pct_median_1h=atr_pct_median_1h,
            reasons=reasons,
            as_of=as_of,
            data_ok=data_ok,
            bars_4h=bars_4h_count,
            bars_1h=bars_1h_count,
        )

    # ------------------------------------------------------------------
    # 2. SQUEEZE — 4h preferred, 1h fallback.
    # ------------------------------------------------------------------
    squeeze_source: str | None = None
    squeeze_value: float | None = None
    if bb_pct_4h is not None and bb_pct_4h <= squeeze_percentile:
        squeeze_source, squeeze_value = "4h", bb_pct_4h
    elif bb_pct_1h is not None and bb_pct_1h <= squeeze_percentile:
        squeeze_source, squeeze_value = "1h", bb_pct_1h
    if squeeze_source is not None:
        reasons.append(
            f"SQUEEZE: {squeeze_source} Bollinger width percentile {squeeze_value:.2f} "
            f"is at or below {squeeze_percentile:.1f}"
        )
        if bb_pct_4h is not None and bb_pct_4h <= squeeze_percentile and bb_pct_1h is not None:
            reasons.append(f"1h Bollinger width percentile {bb_pct_1h:.2f}")
        return RegimeResult(
            regime=Regime.SQUEEZE,
            adx_4h=adx_4h,
            adx_1h=adx_1h,
            ema50_slope_4h=ema50_slope_4h,
            ema50_slope_1h=ema50_slope_1h,
            bb_width_percentile_4h=bb_pct_4h,
            bb_width_percentile_1h=bb_pct_1h,
            atr_pct_1h=atr_pct_1h,
            atr_percentile_1h=atr_percentile_1h,
            atr_pct_median_1h=atr_pct_median_1h,
            reasons=reasons,
            as_of=as_of,
            data_ok=data_ok,
            bars_4h=bars_4h_count,
            bars_1h=bars_1h_count,
        )

    # ------------------------------------------------------------------
    # 3. TREND — 4h ADX above threshold and a signed EMA50 slope.
    # ------------------------------------------------------------------
    if adx_4h is not None and adx_4h > adx_trend_threshold:
        if ema50_slope_4h is None:
            reasons.append(
                f"RANGE: 4h ADX {adx_4h:.2f} > {adx_trend_threshold:.1f} but the 4h "
                "EMA50 slope is undefined (needs 50+10 bars), so no direction can be "
                "asserted"
            )
        elif ema50_slope_4h == 0:
            reasons.append(
                f"RANGE: 4h ADX {adx_4h:.2f} > {adx_trend_threshold:.1f} but the 4h "
                "EMA50 slope is exactly flat"
            )
        else:
            trend = Regime.TREND_UP if ema50_slope_4h > 0 else Regime.TREND_DOWN
            reasons.append(
                f"{trend.value}: 4h ADX {adx_4h:.2f} > {adx_trend_threshold:.1f} and "
                f"4h EMA50 slope {ema50_slope_4h:+.5f}%/bar "
                f"({'rising' if ema50_slope_4h > 0 else 'falling'})"
            )
            if adx_1h is not None and ema50_slope_1h is not None and ema50_slope_1h != 0:
                one_trend = Regime.TREND_UP if ema50_slope_1h > 0 else Regime.TREND_DOWN
                if one_trend is trend:
                    reasons.append(
                        f"1h agrees: ADX {adx_1h:.2f}, EMA50 slope "
                        f"{ema50_slope_1h:+.5f}%/bar"
                    )
                else:
                    reasons.append(
                        f"DISAGREEMENT: 1h reads {one_trend.value} (ADX "
                        f"{adx_1h if adx_1h is not None else float('nan'):.2f}, EMA50 slope "
                        f"{ema50_slope_1h:+.5f}%/bar) while 4h reads {trend.value}; the 4h "
                        "label stands because it is the higher-timeframe context"
                    )
            else:
                reasons.append(
                    "1h agreement not evaluated: 1h ADX or EMA50 slope undefined"
                )
            return RegimeResult(
                regime=trend,
                adx_4h=adx_4h,
                adx_1h=adx_1h,
                ema50_slope_4h=ema50_slope_4h,
                ema50_slope_1h=ema50_slope_1h,
                bb_width_percentile_4h=bb_pct_4h,
                bb_width_percentile_1h=bb_pct_1h,
                atr_pct_1h=atr_pct_1h,
                atr_percentile_1h=atr_percentile_1h,
                atr_pct_median_1h=atr_pct_median_1h,
                reasons=reasons,
                as_of=as_of,
                data_ok=data_ok,
                bars_4h=bars_4h_count,
                bars_1h=bars_1h_count,
            )

    # ------------------------------------------------------------------
    # 4/5. RANGE — either a genuinely low ADX, or an ambiguous middle.
    # ------------------------------------------------------------------
    if adx_4h is None:
        reasons.append(
            "RANGE: 4h ADX is undefined (needs at least 28 4h bars); defaulting to "
            "the non-directional label rather than inventing a trend"
        )
    elif adx_4h < adx_range_threshold:
        reasons.append(
            f"RANGE: 4h ADX {adx_4h:.2f} < {adx_range_threshold:.1f} (no directional "
            "trend)"
        )
    else:
        reasons.append(
            f"RANGE: 4h ADX {adx_4h:.2f} is inside the {adx_range_threshold:.1f}-"
            f"{adx_trend_threshold:.1f} hysteresis band; the trend is not established "
            "and the direction is unconfirmed"
        )
    if ema50_slope_4h is not None:
        reasons.append(f"4h EMA50 slope {ema50_slope_4h:+.5f}%/bar")
    if bb_pct_4h is not None:
        reasons.append(f"4h Bollinger width percentile {bb_pct_4h:.2f}")
    return RegimeResult(
        regime=Regime.RANGE,
        adx_4h=adx_4h,
        adx_1h=adx_1h,
        ema50_slope_4h=ema50_slope_4h,
        ema50_slope_1h=ema50_slope_1h,
        bb_width_percentile_4h=bb_pct_4h,
        bb_width_percentile_1h=bb_pct_1h,
        atr_pct_1h=atr_pct_1h,
        atr_percentile_1h=atr_percentile_1h,
        atr_pct_median_1h=atr_pct_median_1h,
        reasons=reasons,
        as_of=as_of,
        data_ok=data_ok,
        bars_4h=bars_4h_count,
        bars_1h=bars_1h_count,
    )


def regime_label(result: RegimeResult | Regime | str) -> str:
    """Normalise anything regime-shaped to its string label."""
    if isinstance(result, RegimeResult):
        return result.regime.value
    if isinstance(result, Regime):
        return result.value
    return str(result)


def regime_is_shock(result: RegimeResult | Regime | str) -> bool:
    """``True`` when the regime is SHOCK.

    Convenience for *display and context*, never for gating: see the module
    docstring — SHOCK is information, not a block.
    """
    return regime_label(result) == Regime.SHOCK.value
