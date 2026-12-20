"""Deterministic Scanner: universe filtering and candidate ranking.

The Scanner turns the full USDⓈ-M perpetual universe into a short, ranked list of
symbols worth looking at.  It is the only component that chooses *where* to look;
it never chooses *whether* to trade, and it has no veto power over anything.

Two responsibilities, kept strictly apart:

1. **Universe filter** — hard, explainable exclusions from
   ``/fapi/v1/exchangeInfo`` and ``/ticker/24hr`` (spec section 7):

   * ``quoteAsset == "USDT"`` and ``contractType == "PERPETUAL"``
     (USDⓈ-M perpetuals only),
   * ``status == "TRADING"``,
   * 24h quote volume ``>= UNIVERSE_MIN_VOLUME_24H_USDT``,
   * spread ``<= UNIVERSE_MAX_SPREAD_BPS``,
   * listing age ``>= UNIVERSE_MIN_LISTING_DAYS``,
   * a usable two-sided book (``bid > 0`` and ``ask > 0``).  A missing book means
     the spread is *unknown*, and an unverifiable spread is treated as failing the
     spread rule — fail closed, exactly as the validator does elsewhere.

   Every exclusion records a machine-readable reason in
   :class:`UniverseSelection` so the Scanner page can explain an empty list
   instead of silently showing nothing.

2. **Composite ranking** — see :func:`composite_score`.  The formula is fully
   documented, uses no randomness, no clock and no hash ordering, and breaks every
   tie on the symbol name, so the same inputs always produce the same ranks.

The exchange's ``exchangeInfo`` is always the authority for filters: nothing here
hard-codes a step size, a minimum quantity or a minimum notional (spec section
8.1).  ``min_order_notional`` and ``min_margin_at_1x`` are delegated to
:meth:`neeldesk.exchange.models.SymbolFilters.min_order_notional` and
:meth:`~neeldesk.exchange.models.SymbolFilters.min_margin`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from neeldesk.config import Regime, Settings, get_settings
from neeldesk.data.indicators import percentile_rank
from neeldesk.exchange.models import SymbolFilters
from neeldesk.money import ZERO, as_str, bps_between, to_decimal

__all__ = [
    "COMPOSITE_WEIGHTS",
    "DEFAULT_COMPOSITE_WEIGHTS",
    "ScannerCandidateRow",
    "ScannerSnapshot",
    "Ticker24h",
    "build_rows",
    "build_snapshot",
    "composite_score",
    "filter_universe",
    "rank_universe",
    "select_universe",
    "spread_bps",
    "UniverseSelection",
]

#: Composite-score weights.  Volume dominates because it is the best single proxy
#: for "can this market absorb our size", then tradable volatility (ATR%), then
#: cost of crossing (spread), then directional strength (ADX/regime).
DEFAULT_COMPOSITE_WEIGHTS: dict[str, float] = {
    "volume": 0.40,
    "atr": 0.25,
    "spread": 0.20,
    "trend": 0.15,
}
COMPOSITE_WEIGHTS = DEFAULT_COMPOSITE_WEIGHTS

#: ADX at or below which a market has no trend at all (matches
#: :func:`neeldesk.data.regime.classify_regime`'s ``adx_range_threshold``).
TREND_ADX_FLOOR = 20.0

#: ADX at which the trend component saturates.
TREND_ADX_FULL = 40.0

#: Per-regime multiplier on the trend component.  A directional label is worth
#: most when the regime actually says "trend"; in a squeeze the energy exists but
#: the direction is unknown, in a range there is no energy, and in a shock the
#: direction is unreliable.
REGIME_TREND_MULTIPLIER: dict[str, float] = {
    Regime.TREND_UP.value: 1.0,
    Regime.TREND_DOWN.value: 1.0,
    Regime.SQUEEZE.value: 0.6,
    Regime.RANGE.value: 0.3,
    Regime.SHOCK.value: 0.5,
}

#: Exclusion reasons emitted by :func:`select_universe`.
EXCLUSION_NOT_USDT_PERPETUAL = "not a USDT perpetual"
EXCLUSION_NOT_TRADING = "status is not TRADING"
EXCLUSION_LOW_VOLUME = "24h quote volume below UNIVERSE_MIN_VOLUME_24H_USDT"
EXCLUSION_WIDE_SPREAD = "spread above UNIVERSE_MAX_SPREAD_BPS"
EXCLUSION_NO_BOOK = "no two-sided book (spread unverifiable)"
EXCLUSION_YOUNG_LISTING = "listing age below UNIVERSE_MIN_LISTING_DAYS"
EXCLUSION_NO_PRICE = "no positive last price"


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Ticker24h:
    """One ``/fapi/v1/ticker/24hr`` row reduced to the fields the Scanner uses.

    ``bid``/``ask`` are the current best bid and ask from
    ``/fapi/v1/ticker/bookTicker`` (or the WS ``bookTicker`` stream).  They are
    ``None`` when the caller genuinely has no book, which is *not* the same as a
    zero price and is handled as "spread unverifiable".
    """

    symbol: str
    last_price: Decimal
    quote_volume: Decimal = ZERO
    bid: Decimal | None = None
    ask: Decimal | None = None
    price_change_pct_24h: Decimal | None = None
    open_price: Decimal | None = None
    high_price: Decimal | None = None
    low_price: Decimal | None = None
    trade_count: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", str(self.symbol).upper())
        object.__setattr__(self, "last_price", to_decimal(self.last_price))
        object.__setattr__(self, "quote_volume", to_decimal(self.quote_volume))
        for name in ("bid", "ask", "price_change_pct_24h", "open_price", "high_price", "low_price"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, to_decimal(value))
        object.__setattr__(self, "trade_count", int(self.trade_count))

    @property
    def mid_price(self) -> Decimal:
        """Book mid when both sides exist, otherwise the last trade price."""
        if self.bid is not None and self.ask is not None and self.bid > ZERO and self.ask > ZERO:
            return (self.bid + self.ask) / Decimal(2)
        return self.last_price

    @property
    def has_book(self) -> bool:
        return self.bid is not None and self.ask is not None and self.bid > ZERO and self.ask > ZERO

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any]) -> "Ticker24h":
        """Build from Binance camelCase, snake_case, or an existing object."""

        def pick(*keys: str) -> Any:
            for key in keys:
                if key in row and row[key] is not None:
                    return row[key]
            return None

        bid = pick("bid", "bidPrice", "best_bid")
        ask = pick("ask", "askPrice", "best_ask")
        change = pick("price_change_pct_24h", "priceChangePercent")
        return cls(
            symbol=str(pick("symbol") or ""),
            last_price=to_decimal(pick("last", "last_price", "lastPrice", "price") or "0"),
            quote_volume=to_decimal(
                pick("quote_volume_24h", "quote_volume", "quoteVolume") or "0"
            ),
            bid=to_decimal(bid) if bid is not None else None,
            ask=to_decimal(ask) if ask is not None else None,
            price_change_pct_24h=to_decimal(change) if change is not None else None,
            open_price=to_decimal(pick("open_price", "openPrice"))
            if pick("open_price", "openPrice") is not None
            else None,
            high_price=to_decimal(pick("high_price", "highPrice"))
            if pick("high_price", "highPrice") is not None
            else None,
            low_price=to_decimal(pick("low_price", "lowPrice"))
            if pick("low_price", "lowPrice") is not None
            else None,
            trade_count=int(pick("trade_count", "count") or 0),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "last_price": format(self.last_price, "f"),
            "quote_volume_24h": format(self.quote_volume, "f"),
            "bid": format(self.bid, "f") if self.bid is not None else None,
            "ask": format(self.ask, "f") if self.ask is not None else None,
            "price_change_pct_24h": format(self.price_change_pct_24h, "f")
            if self.price_change_pct_24h is not None
            else None,
            "trade_count": self.trade_count,
        }


def _coerce_ticker(value: Ticker24h | Mapping[str, Any]) -> Ticker24h:
    if isinstance(value, Ticker24h):
        return value
    return Ticker24h.from_mapping(value)


# --------------------------------------------------------------------------
# Spread
# --------------------------------------------------------------------------


def spread_bps(bid: Decimal | float | str | None, ask: Decimal | float | str | None) -> Decimal:
    """Spread in basis points, using :func:`neeldesk.money.bps_between`.

    ``bps_between(bid, ask)`` divides by the mid price, so the result is
    independent of the price level and comparable across symbols.  A missing or
    non-positive side returns ``0`` (``bps_between``'s own rule for
    non-positive inputs) — callers that need to distinguish "no book" from
    "perfectly tight book" must check :attr:`Ticker24h.has_book` themselves,
    which :func:`select_universe` does.
    """
    if bid is None or ask is None:
        return ZERO
    return bps_between(to_decimal(bid), to_decimal(ask))


# --------------------------------------------------------------------------
# Universe selection
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UniverseSelection:
    """The symbols that passed the hard universe filters, plus why others did not."""

    included: list[str] = field(default_factory=list)
    excluded: dict[str, str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def universe_size(self) -> int:
        return len(self.included)

    def to_dict(self) -> dict[str, Any]:
        return {
            "universe_size": self.universe_size,
            "included": list(self.included),
            "excluded": dict(sorted(self.excluded.items())),
            "counts": dict(sorted(self.counts.items())),
        }


def select_universe(
    *,
    filters: Mapping[str, SymbolFilters],
    tickers: Mapping[str, Ticker24h | Mapping[str, Any]],
    min_volume_24h_usdt: Decimal | float | str,
    max_spread_bps: Decimal | float | str,
    min_listing_days: int,
    now: datetime | None = None,
    prices: Mapping[str, Decimal | float | str] | None = None,
) -> UniverseSelection:
    """Apply the hard universe filters and report every exclusion reason.

    ``now`` is injectable so listing age is a pure function of the inputs (the
    default is the current UTC instant).  Symbols present in ``filters`` but
    missing from ``tickers`` are excluded as having no price.

    ``prices`` optionally overrides the price used for the *price-dependent*
    checks (a positive last price is required; the symbol is otherwise excluded
    as having no price).  The Scanner's own reference price is normally the
    ticker's ``last_price``; an explicit map is what the live engine passes when
    it holds a fresher mark price than the 24h ticker.
    """
    reference_now = now or datetime.now(tz=UTC)
    if reference_now.tzinfo is None:
        reference_now = reference_now.replace(tzinfo=UTC)
    volume_floor = to_decimal(min_volume_24h_usdt)
    spread_ceiling = to_decimal(max_spread_bps)

    included: list[str] = []
    excluded: dict[str, str] = {}
    counts: dict[str, int] = {}

    def exclude(symbol: str, reason: str) -> None:
        excluded[symbol] = reason
        counts[reason] = counts.get(reason, 0) + 1

    for symbol in sorted(filters):
        spec = filters[symbol]
        name = spec.symbol.upper()

        if spec.quote_asset.upper() != "USDT" or spec.contract_type.upper() != "PERPETUAL":
            exclude(name, EXCLUSION_NOT_USDT_PERPETUAL)
            continue
        if not spec.is_tradable:
            exclude(name, EXCLUSION_NOT_TRADING)
            continue

        raw_ticker = tickers.get(symbol, tickers.get(name))
        override_price = None
        if prices:
            override_price = prices.get(symbol, prices.get(name))
        if raw_ticker is None and override_price is None:
            exclude(name, EXCLUSION_NO_PRICE)
            continue
        ticker = (
            _coerce_ticker(raw_ticker)
            if raw_ticker is not None
            else Ticker24h(symbol=name, last_price=to_decimal(override_price))
        )
        price = to_decimal(override_price) if override_price is not None else ticker.last_price
        if price <= ZERO:
            exclude(name, EXCLUSION_NO_PRICE)
            continue

        if ticker.quote_volume < volume_floor:
            exclude(name, EXCLUSION_LOW_VOLUME)
            continue
        if not ticker.has_book:
            exclude(name, EXCLUSION_NO_BOOK)
            continue
        if spread_bps(ticker.bid, ticker.ask) > spread_ceiling:
            exclude(name, EXCLUSION_WIDE_SPREAD)
            continue

        listing_days = _listing_days(spec, reference_now)
        if listing_days is None:
            exclude(name, EXCLUSION_YOUNG_LISTING)
            continue
        if listing_days < int(min_listing_days):
            exclude(name, EXCLUSION_YOUNG_LISTING)
            continue

        included.append(name)

    return UniverseSelection(included=included, excluded=excluded, counts=counts)


def _listing_days(spec: SymbolFilters, now: datetime) -> int | None:
    """Listing age in whole days, or ``None`` when the exchange gave no date.

    An unknown ``onboardDate`` is *not* assumed to be old: without a date the
    listing-age rule cannot be satisfied, so the symbol is excluded.
    """
    if spec.onboard_date is None:
        return None
    onboard = spec.onboard_date
    if onboard.tzinfo is None:
        onboard = onboard.replace(tzinfo=UTC)
    return max(0, (now - onboard).days)


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


def _percentile_scores(values: Mapping[str, float]) -> dict[str, float]:
    """Mid-rank percentile of each value inside the whole mapping, in ``[0, 1]``.

    Higher value -> higher score.  Ties receive identical scores, an all-equal
    sample scores 0.5 everywhere, and an empty sample yields an empty mapping.
    Deterministic because it depends only on the multiset of values.
    """
    if not values:
        return {}
    sample = list(values.values())
    return {
        symbol: (percentile_rank(sample, value) or 0.0) / 100.0
        for symbol, value in values.items()
    }


def _clamp01(value: float) -> float:
    return 0.0 if value < 0.0 else (1.0 if value > 1.0 else value)


def _trend_score(adx_14: float | None, regime_label: str) -> float:
    """Directional-strength component, in ``[0, 1]``.

    ``base = clamp((ADX - 20) / (40 - 20), 0, 1)`` — zero at or below ADX 20
    (no trend), one at ADX 40 or above.  Multiplied by
    :data:`REGIME_TREND_MULTIPLIER` for the regime, because ADX measures the
    *presence* of directional movement while the regime says how much that
    movement can be trusted as a trend.
    """
    if adx_14 is None:
        return 0.0
    base = _clamp01((float(adx_14) - TREND_ADX_FLOOR) / (TREND_ADX_FULL - TREND_ADX_FLOOR))
    return base * REGIME_TREND_MULTIPLIER.get(regime_label.upper(), 0.5)


def composite_score(
    *,
    volume_score: float,
    spread_score: float,
    atr_score: float,
    trend_score: float,
    weights: Mapping[str, float] | None = None,
) -> float:
    """Deterministic composite rank score in ``[0, 1]``.

    .. code-block:: text

        score = 0.40 * volume_score      # cross-sectional percentile of 24h quote volume
              + 0.25 * atr_score         # cross-sectional percentile of ATR%14 (opportunity)
              + 0.20 * spread_score      # clamp(1 - spread_bps / UNIVERSE_MAX_SPREAD_BPS, 0, 1)
              + 0.15 * trend_score       # ADX/regime strength, see _trend_score

    * ``volume_score`` and ``atr_score`` are **cross-sectional percentiles**
      (mid-rank, see :func:`_percentile_scores`), so they are scale-free: the
      ranking does not change when the whole market's volume or volatility doubles.
    * ``spread_score`` is **absolute**, because 15 bps of spread costs the same
      regardless of what the rest of the universe is doing.  It is measured
      against the configured ``UNIVERSE_MAX_SPREAD_BPS`` ceiling, so a symbol
      exactly at the ceiling scores 0 and one with a perfect book scores 1.
    * ``trend_score`` is absolute too (ADX is already a normalised 0-100 measure).

    Weights default to :data:`DEFAULT_COMPOSITE_WEIGHTS`; a caller may override
    them but the function never normalises them, so passing weights that do not
    sum to 1 changes the score's range, not the ordering, which is all that the
    rank consumes.  The result is rounded to 10 decimals so that floating-point
    noise cannot reorder two otherwise identical candidates.
    """
    active = dict(weights or DEFAULT_COMPOSITE_WEIGHTS)
    total = (
        active.get("volume", 0.0) * _clamp01(volume_score)
        + active.get("atr", 0.0) * _clamp01(atr_score)
        + active.get("spread", 0.0) * _clamp01(spread_score)
        + active.get("trend", 0.0) * _clamp01(trend_score)
    )
    return round(total, 10)


# --------------------------------------------------------------------------
# Output rows
# --------------------------------------------------------------------------


def _money(value: Decimal | None, places: int = 8) -> str | None:
    """Decimal-safe money string: quantized, trailing zeros trimmed, min 2 dp.

    ``Decimal("50")`` -> ``"50.00"``, ``Decimal("104.6252")`` -> ``"104.6252"``,
    ``None`` -> ``None``.  This matches the API contract's money-as-string rule
    while keeping the exchange's own precision.
    """
    if value is None:
        return None
    quantized = value.quantize(Decimal(1).scaleb(-places))
    text = as_str(quantized) or "0"
    if "." in text:
        text = text.rstrip("0")
        integer, _, fraction = text.partition(".")
        if len(fraction) < 2:
            fraction = fraction.ljust(2, "0")
        text = f"{integer}.{fraction}"
    else:
        text = f"{text}.00"
    return text


@dataclass(frozen=True, slots=True)
class ScannerCandidateRow:
    """One ranked Scanner candidate.

    Field names and types are exactly those of ``GET /api/scanner`` in the frozen
    API contract (:file:`docs/API_CONTRACT.md` section 4).  ``quote_volume_24h``,
    ``min_order_notional``, ``min_margin_at_1x`` and ``last`` are Decimals and are
    serialised as **strings** by :meth:`to_dict`; ``spread_bps`` and
    ``atr_pct_14`` are plain JSON numbers because they are ratios, not money.
    """

    rank: int
    symbol: str
    quote_volume_24h: Decimal
    spread_bps: Decimal
    listing_days: int
    regime: str
    atr_pct_14: float | None
    signals_today: list[str]
    min_order_notional: Decimal
    min_margin_at_1x: Decimal
    last: Decimal
    notes: str = ""
    #: Ranking diagnostics.  Not part of the API contract (``to_dict`` omits
    #: them) but invaluable when a human asks "why is this symbol rank 7?".
    score: float = 0.0
    adx_14: float | None = None
    price_change_pct_24h: Decimal | None = None

    def to_dict(self) -> dict[str, Any]:
        """Exactly the contract's field set, money as strings."""
        return {
            "rank": int(self.rank),
            "symbol": self.symbol,
            "quote_volume_24h": _money(self.quote_volume_24h, 2),
            "spread_bps": round(float(self.spread_bps), 6),
            "listing_days": int(self.listing_days),
            "regime": self.regime,
            "atr_pct_14": None if self.atr_pct_14 is None else round(float(self.atr_pct_14), 8),
            "signals_today": list(self.signals_today),
            "min_order_notional": _money(self.min_order_notional),
            "min_margin_at_1x": _money(self.min_margin_at_1x),
            "last": _money(self.last),
            "notes": self.notes,
        }


@dataclass(frozen=True, slots=True)
class ScannerSnapshot:
    """The ``GET /api/scanner`` payload: timestamp, universe size and ranked rows."""

    as_of: datetime
    universe_size: int
    items: list[ScannerCandidateRow] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Contract-exact payload (money as strings, ISO-8601 UTC ``Z`` stamps)."""
        moment = self.as_of
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return {
            "as_of": moment.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "universe_size": int(self.universe_size),
            "items": [row.to_dict() for row in self.items],
        }


# --------------------------------------------------------------------------
# Builder
# --------------------------------------------------------------------------


def _regime_label(value: Any) -> str:
    if value is None:
        return Regime.RANGE.value
    inner = getattr(value, "regime", None)
    if inner is not None:
        return str(getattr(inner, "value", inner))
    return str(getattr(value, "value", value))


def build_rows(
    *,
    filters: Mapping[str, SymbolFilters],
    tickers: Mapping[str, Ticker24h | Mapping[str, Any]],
    settings: Settings | None = None,
    atr_pct_14: Mapping[str, float | Decimal | None] | None = None,
    adx_14: Mapping[str, float | None] | None = None,
    regimes: Mapping[str, Any] | None = None,
    signals_today: Mapping[str, Sequence[str]] | None = None,
    notes: Mapping[str, str] | None = None,
    prices: Mapping[str, Decimal | float | str] | None = None,
    now: datetime | None = None,
    as_of: datetime | None = None,
    limit: int | None = None,
    min_volume_24h_usdt: Decimal | float | str | None = None,
    max_spread_bps: Decimal | float | str | None = None,
    min_listing_days: int | None = None,
    weights: Mapping[str, float] | None = None,
) -> list[ScannerCandidateRow]:
    """Filter the universe, rank it, and build the API-contract rows.

    Only ``filters`` and ``tickers`` are required.  The thresholds come from
    :class:`neeldesk.config.Settings` (``UNIVERSE_MIN_VOLUME_24H_USDT``,
    ``UNIVERSE_MAX_SPREAD_BPS``, ``UNIVERSE_MIN_LISTING_DAYS``,
    ``UNIVERSE_SIZE``) unless overridden per call, which is what the tests do.

    ``min_order_notional`` and ``min_margin_at_1x`` are computed by
    :class:`~neeldesk.exchange.models.SymbolFilters` — never hard-coded (spec
    section 8.1):

    ``min_order_notional = min_order_quantity(price) * price`` with
    ``min_order_quantity = ceil(max(min_qty, min_notional / price) / step_size) * step_size``
    and ``min_margin_at_1x = min_order_notional / 1``.

    ``atr_pct_14``, ``adx_14``, ``regimes`` and ``signals_today`` are keyed by
    symbol and are supplied by the caller (normally
    :func:`neeldesk.data.indicators.compute_indicator_bundle` and
    :func:`neeldesk.data.regime.classify_regime`).  Missing entries never
    fabricate a value: they lower the symbol's score and are named in ``notes``.

    ``prices`` is the reference-price map used for the price-dependent maths
    (``min_order_notional``, ``min_margin_at_1x`` and the row's ``last``).  It
    overrides the ticker's ``last_price`` where present, and defaults to the
    ticker price when absent, so a caller holding a fresher mark price than the
    24h ticker can pass it without rebuilding the tickers.

    Rows are ordered by descending composite score, then descending 24h quote
    volume, then ascending symbol — a total order with no ties, so the ranking is
    reproducible byte for byte.  ``limit`` truncates the tail (default
    ``settings.universe_size``); pass ``limit=0`` or ``None`` with
    ``settings=None`` for the full ranked list.
    """
    config = settings if settings is not None else get_settings()
    reference_now = now or as_of or datetime.now(tz=UTC)
    if reference_now.tzinfo is None:
        reference_now = reference_now.replace(tzinfo=UTC)

    volume_floor = (
        to_decimal(min_volume_24h_usdt)
        if min_volume_24h_usdt is not None
        else config.universe_min_volume_24h_usdt
    )
    spread_ceiling = (
        to_decimal(max_spread_bps)
        if max_spread_bps is not None
        else config.universe_max_spread_bps
    )
    listing_floor = (
        int(min_listing_days)
        if min_listing_days is not None
        else int(config.universe_min_listing_days)
    )
    row_limit = config.universe_size if limit is None else int(limit)

    selection = select_universe(
        filters=filters,
        tickers=tickers,
        min_volume_24h_usdt=volume_floor,
        max_spread_bps=spread_ceiling,
        min_listing_days=listing_floor,
        now=reference_now,
        prices=prices,
    )

    resolved_tickers = {
        symbol: _coerce_ticker(tickers.get(symbol, tickers.get(symbol.upper())))
        for symbol in selection.included
    }

    # -- cross-sectional components ---------------------------------------
    volume_scores = _percentile_scores(
        {symbol: float(t.quote_volume) for symbol, t in resolved_tickers.items()}
    )
    atr_values: dict[str, float] = {}
    for symbol in selection.included:
        raw = (atr_pct_14 or {}).get(symbol)
        if raw is None:
            raw = (atr_pct_14 or {}).get(symbol.upper())
        if raw is not None:
            atr_values[symbol] = float(raw)
    atr_scores = _percentile_scores(atr_values)

    rows: list[ScannerCandidateRow] = []
    for symbol in selection.included:
        spec = filters[symbol]
        ticker = resolved_tickers[symbol]
        override_price = (prices or {}).get(symbol, (prices or {}).get(symbol.upper()))
        price = to_decimal(override_price) if override_price is not None else ticker.last_price
        regime_text = _regime_label((regimes or {}).get(symbol, (regimes or {}).get(symbol.upper())))
        atr_value = atr_values.get(symbol)
        adx_value = (adx_14 or {}).get(symbol, (adx_14 or {}).get(symbol.upper()))
        adx_float = None if adx_value is None else float(adx_value)

        spread = spread_bps(ticker.bid, ticker.ask)
        spread_score = (
            _clamp01(1.0 - float(spread) / float(spread_ceiling))
            if spread_ceiling > ZERO
            else 0.0
        )
        score = composite_score(
            volume_score=volume_scores.get(symbol, 0.0),
            spread_score=spread_score,
            atr_score=atr_scores.get(symbol, 0.0),
            trend_score=_trend_score(adx_float, regime_text),
            weights=weights,
        )

        listing_days = _listing_days(spec, reference_now) or 0
        # Exchange-authoritative minimums (spec section 8.1) — never hard-coded.
        min_notional = spec.min_order_notional(price)
        min_margin = spec.min_margin(price, 1)

        supplied_signals = (signals_today or {}).get(
            symbol, (signals_today or {}).get(symbol.upper(), ())
        )
        signals = sorted({str(s) for s in supplied_signals or ()})

        note_parts: list[str] = []
        custom_note = (notes or {}).get(symbol, (notes or {}).get(symbol.upper()))
        if custom_note:
            note_parts.append(str(custom_note))
        if atr_value is None:
            note_parts.append("atr unavailable")
        if adx_float is None:
            note_parts.append("adx unavailable")
        if spread_ceiling > ZERO and float(spread) >= 0.8 * float(spread_ceiling):
            note_parts.append("spread near universe ceiling")
        if regime_text == Regime.SHOCK.value:
            note_parts.append("volatility shock (information, not a block)")
        if regime_text == Regime.SQUEEZE.value:
            note_parts.append("bollinger squeeze")
        if signals:
            note_parts.append("setups today: " + ",".join(signals))

        rows.append(
            ScannerCandidateRow(
                rank=0,  # assigned after sorting
                symbol=symbol,
                quote_volume_24h=ticker.quote_volume,
                spread_bps=spread,
                listing_days=listing_days,
                regime=regime_text,
                atr_pct_14=None if atr_value is None else float(atr_value),
                signals_today=signals,
                min_order_notional=min_notional,
                min_margin_at_1x=min_margin,
                last=price,
                notes="; ".join(note_parts),
                score=score,
                adx_14=adx_float,
                price_change_pct_24h=ticker.price_change_pct_24h,
            )
        )

    rows.sort(key=lambda row: (-row.score, -row.quote_volume_24h, row.symbol))
    ranked = [
        ScannerCandidateRow(
            rank=index + 1,
            symbol=row.symbol,
            quote_volume_24h=row.quote_volume_24h,
            spread_bps=row.spread_bps,
            listing_days=row.listing_days,
            regime=row.regime,
            atr_pct_14=row.atr_pct_14,
            signals_today=row.signals_today,
            min_order_notional=row.min_order_notional,
            min_margin_at_1x=row.min_margin_at_1x,
            last=row.last,
            notes=row.notes,
            score=row.score,
            adx_14=row.adx_14,
            price_change_pct_24h=row.price_change_pct_24h,
        )
        for index, row in enumerate(rows)
    ]
    if row_limit and row_limit > 0:
        return ranked[:row_limit]
    return ranked


def build_snapshot(**kwargs: Any) -> ScannerSnapshot:
    """``build_rows`` wrapped in the API-contract :class:`ScannerSnapshot`.

    ``universe_size`` is the number of symbols that passed the hard universe
    filters (before ``limit`` truncation), and ``items`` is the ranked,
    truncated list — so a caller can tell "the universe is thin today" apart from
    "we only asked for the top 25".

    The ``as_of`` timestamp defaults to ``now``/``as_of`` when supplied and to the
    current UTC instant otherwise.
    """
    as_of = kwargs.get("as_of") or kwargs.get("now") or datetime.now(tz=UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    rows = build_rows(**kwargs)
    settings = kwargs.get("settings")
    limit = kwargs.get("limit")
    if limit is None:
        limit = (settings or get_settings()).universe_size
    # universe_size must count the filtered universe, not the truncated page.
    filters = kwargs.get("filters") or {}
    tickers = kwargs.get("tickers") or {}
    config = settings if settings is not None else get_settings()
    selection = select_universe(
        filters=filters,
        tickers=tickers,
        min_volume_24h_usdt=(
            kwargs["min_volume_24h_usdt"]
            if kwargs.get("min_volume_24h_usdt") is not None
            else config.universe_min_volume_24h_usdt
        ),
        max_spread_bps=(
            kwargs["max_spread_bps"]
            if kwargs.get("max_spread_bps") is not None
            else config.universe_max_spread_bps
        ),
        min_listing_days=(
            int(kwargs["min_listing_days"])
            if kwargs.get("min_listing_days") is not None
            else int(config.universe_min_listing_days)
        ),
        now=kwargs.get("now") or as_of,
    )
    return ScannerSnapshot(as_of=as_of, universe_size=selection.universe_size, items=rows)


def filter_universe(
    *,
    filters: Mapping[str, SymbolFilters],
    tickers: Mapping[str, Ticker24h | Mapping[str, Any]],
    settings: Settings | None = None,
    min_volume_24h_usdt: Decimal | float | str | None = None,
    max_spread_bps: Decimal | float | str | None = None,
    min_listing_days: int | None = None,
    now: datetime | None = None,
) -> UniverseSelection:
    """Convenience wrapper over :func:`select_universe` using settings defaults.

    Exposed because the Scanner page and the preflight report both want "why is
    this symbol not in the universe?" without building rows.
    """
    config = settings if settings is not None else get_settings()
    return select_universe(
        filters=filters,
        tickers=tickers,
        min_volume_24h_usdt=(
            to_decimal(min_volume_24h_usdt)
            if min_volume_24h_usdt is not None
            else config.universe_min_volume_24h_usdt
        ),
        max_spread_bps=(
            to_decimal(max_spread_bps)
            if max_spread_bps is not None
            else config.universe_max_spread_bps
        ),
        min_listing_days=(
            int(min_listing_days)
            if min_listing_days is not None
            else int(config.universe_min_listing_days)
        ),
        now=now,
    )


# --------------------------------------------------------------------------
# Named ranking entry point
# --------------------------------------------------------------------------


def rank_universe(
    *,
    filters: Mapping[str, SymbolFilters],
    tickers: Mapping[str, Ticker24h | Mapping[str, Any]],
    settings: Settings | None = None,
    atr_pct_14: Mapping[str, float | Decimal | None] | None = None,
    adx_14: Mapping[str, float | None] | None = None,
    regimes: Mapping[str, Any] | None = None,
    prices: Mapping[str, Decimal | float | str] | None = None,
    weights: Mapping[str, float] | None = None,
    now: datetime | None = None,
    limit: int | None = None,
    min_volume_24h_usdt: Decimal | float | str | None = None,
    max_spread_bps: Decimal | float | str | None = None,
    min_listing_days: int | None = None,
) -> list[tuple[str, float]]:
    """Rank the tradable universe by the composite score (symbol, score) pairs.

    A thin, explicit view of the *ranking* step on its own, for callers that want
    the ordered symbols without materialising API rows (the backtester's
    point-in-time universe, the desk's "what is hot right now" panel, and tests).

    The ordering is exactly the one :func:`build_rows` uses — descending composite
    score, then descending 24h quote volume, then ascending symbol — so the two
    can never disagree.  ``score`` is the rounded composite in ``[0, 1]``.

    Returns pairs in rank order; ``limit`` (default ``settings.universe_size``)
    truncates the tail.  Pass ``limit=0`` for the full list.
    """
    rows = build_rows(
        filters=filters,
        tickers=tickers,
        settings=settings,
        atr_pct_14=atr_pct_14,
        adx_14=adx_14,
        regimes=regimes,
        prices=prices,
        weights=weights,
        now=now,
        limit=limit,
        min_volume_24h_usdt=min_volume_24h_usdt,
        max_spread_bps=max_spread_bps,
        min_listing_days=min_listing_days,
    )
    return [(row.symbol, row.score) for row in rows]
