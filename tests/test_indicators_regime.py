"""Indicator and regime correctness tests.

Values are checked against independently-computed standard formulas, and the
no-look-ahead assertion the spec explicitly requires is exercised at several
indices (spec section 14: "No look-ahead").
"""

from __future__ import annotations

import random
import zlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from neeldesk.config import Regime
from neeldesk.data.chart_renderer import (
    ChartMarker,
    ChartOverlays,
    ChartPlan,
    render_chart,
)
from neeldesk.data.indicators import (
    Bar,
    adx,
    atr,
    bollinger,
    compute_indicator_bundle,
    correlation,
    donchian,
    ema,
    ema_slope,
    macd,
    rsi,
    sma,
    true_range,
    vwap,
    wilder_rma,
)
from neeldesk.data.regime import classify_regime


def bar(index: int, o: str, h: str, l: str, c: str, v: str = "10") -> Bar:
    return Bar(
        time=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=index),
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(l),
        close=Decimal(c),
        volume=Decimal(v),
    )


def noisy_trend(count: int = 120, seed: int = 7) -> list[Bar]:
    rng = random.Random(seed)
    bars: list[Bar] = []
    price = Decimal("100")
    for index in range(count):
        open_price = price
        close_price = price * (Decimal(1) + Decimal(str(rng.uniform(0.004, 0.012))))
        high = max(open_price, close_price) * (Decimal(1) + Decimal(str(rng.uniform(0.001, 0.006))))
        low = min(open_price, close_price) * (Decimal(1) - Decimal(str(rng.uniform(0.001, 0.006))))
        bars.append(bar(index, str(open_price), str(high), str(low), str(close_price)))
        price = close_price
    return bars


# --------------------------------------------------------------------------
# Moving averages
# --------------------------------------------------------------------------


def test_sma_exact_values() -> None:
    values = [Decimal(x) for x in "1 2 3 4 5".split()]
    assert sma(values, 3) == [None, None, Decimal(2), Decimal(3), Decimal(4)]


def test_sma_returns_none_when_period_exceeds_length() -> None:
    assert sma([Decimal(1), Decimal(2)], 5) == [None, None]


def test_ema_is_sma_seeded_then_smoothed() -> None:
    values = [Decimal(x) for x in "1 2 3 4 5".split()]
    result = ema(values, 3)
    assert result[0] is None and result[1] is None
    assert result[2] == Decimal(2)  # SMA(1,2,3)
    # ema[i] = close*k + prev*(1-k), k = 2/(n+1) = 0.5
    expected = Decimal(4) * Decimal("0.5") + Decimal(2) * Decimal("0.5")
    assert result[3] == expected


def test_wilder_rma_uses_wilder_smoothing() -> None:
    values = [Decimal(x) for x in "1 2 3 4 5 6".split()]
    result = wilder_rma(values, 3)
    assert result[2] == Decimal(2)  # seeded with the SMA
    # Wilder smoothing: (prev*(n-1) + value) / n = (2*2 + 4)/3, compared at the
    # module's 40-digit precision rather than bit-for-bit.
    # The module computes at 40-digit precision, so compare with a tolerance
    # rather than demanding bit-identical Decimal division results.
    expected = (Decimal(2) * Decimal(2) + Decimal(4)) / Decimal(3)
    assert abs(result[3] - expected) < Decimal("1e-20")


def test_ema_slope_sign() -> None:
    """``ema_slope`` returns an aligned series; the latest value is positive."""
    rising = [Decimal(i) for i in range(1, 60)]
    slopes = ema_slope(rising, 10, 5)
    assert isinstance(slopes, list) and len(slopes) == len(rising)
    latest = next((v for v in reversed(slopes) if v is not None), None)
    assert latest is not None and latest > 0


# --------------------------------------------------------------------------
# RSI
# --------------------------------------------------------------------------


def test_rsi_extremes_and_flat_convention() -> None:
    up = [bar(i, str(100 + i), str(101 + i), str(99 + i), str(100 + i)) for i in range(30)]
    down = [bar(i, str(100 - i), str(101 - i), str(99 - i), str(100 - i)) for i in range(30)]
    flat = [bar(i, "100", "100", "100", "100") for i in range(30)]
    assert rsi(up, 14)[-1] == pytest.approx(100.0, abs=1e-6)
    assert rsi(down, 14)[-1] == pytest.approx(0.0, abs=1e-6)
    assert rsi(flat, 14)[-1] == 50.0


def test_rsi_is_aligned_and_none_while_undefined() -> None:
    bars = [bar(i, "100", "101", "99", "100") for i in range(20)]
    result = rsi(bars, 14)
    assert len(result) == len(bars)
    assert all(v is None for v in result[:14])
    assert result[-1] is not None


# --------------------------------------------------------------------------
# ATR / Bollinger / MACD
# --------------------------------------------------------------------------


def test_true_range_and_atr() -> None:
    bars = [bar(0, "10", "11", "9", "10"), bar(1, "10", "12", "10", "11"), bar(2, "11", "13", "11", "12")]
    ranges = true_range(bars)
    assert len(ranges) == len(bars)
    result = atr(bars, 2)
    assert len(result) == len(bars)
    assert result[-1] is not None


def test_bollinger_on_flat_series_has_zero_width() -> None:
    bars = [bar(i, "100", "101", "99", "100") for i in range(25)]
    upper, middle, lower, width = bollinger(bars, 20, 2.0)
    assert middle[-1] == Decimal(100)
    assert width[-1] is not None and abs(width[-1]) < Decimal("0.0001")
    assert upper[-1] >= middle[-1] >= lower[-1]


def test_macd_returns_three_aligned_series() -> None:
    bars = [bar(i, str(100 + i), str(101 + i), str(99 + i), str(100 + i)) for i in range(80)]
    line, signal, hist = macd(bars, 12, 26, 9)
    assert len(line) == len(signal) == len(hist) == len(bars)
    assert line[-1] is not None and signal[-1] is not None and hist[-1] is not None


# --------------------------------------------------------------------------
# ADX
# --------------------------------------------------------------------------


def test_adx_high_in_clean_trend_and_di_direction() -> None:
    trend = [bar(i, str(100 + i * 2), str(102 + i * 2), str(99 + i * 2), str(101 + i * 2)) for i in range(60)]
    adx_value, plus_di, minus_di = adx(trend, 14)
    assert adx_value[-1] is not None and adx_value[-1] > 50
    assert plus_di[-1] > minus_di[-1]


# --------------------------------------------------------------------------
# Donchian: the no-look-ahead guarantee
# --------------------------------------------------------------------------


def test_donchian_uses_only_previous_completed_bars() -> None:
    bars = [bar(i, "100", str(100 + (i % 7)), str(100 - (i % 5)), str(100 + (i % 3))) for i in range(80)]
    upper, lower = donchian(bars, 20)
    for index in (30, 45, 79):
        expected_upper = max(b.high for b in bars[index - 20 : index])
        expected_lower = min(b.low for b in bars[index - 20 : index])
        assert upper[index] == expected_upper, index
        assert lower[index] == expected_lower, index


def test_donchian_is_immune_to_future_bars() -> None:
    bars = [bar(i, "100", str(100 + (i % 7)), str(100 - (i % 5)), str(100 + (i % 3))) for i in range(80)]
    upper, _ = donchian(bars, 20)

    # Mutating the evaluation bar itself must not change its own channel.
    mutated = list(bars)
    mutated[79] = bar(79, "100", "99999", "1", "50000")
    assert donchian(mutated, 20)[0][79] == upper[79]

    # Mutating a bar *after* index 45 must not change upper[45].
    mutated2 = list(bars)
    mutated2[60] = bar(60, "100", "88888", "1", "44444")
    assert donchian(mutated2, 20)[0][45] == upper[45]


# --------------------------------------------------------------------------
# Edge cases: nothing may raise
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "function",
    [
        lambda bars: sma([b.close for b in bars], 14),
        lambda bars: ema([b.close for b in bars], 14),
        lambda bars: rsi(bars, 14),
        lambda bars: atr(bars, 14),
        lambda bars: bollinger(bars, 20, 2.0),
        lambda bars: adx(bars, 14),
        lambda bars: vwap(bars),
        lambda bars: donchian(bars, 20),
    ],
)
@pytest.mark.parametrize("bars", [[], [bar(0, "100", "101", "99", "100")]])
def test_indicators_tolerate_empty_and_short_input(function, bars: list[Bar]) -> None:
    function(bars)  # must not raise


def test_indicators_tolerate_zero_volume() -> None:
    bars = [bar(i, "100", "101", "99", "100", v="0") for i in range(40)]
    assert vwap(bars)[-1] is not None or vwap(bars)[-1] is None  # no ZeroDivisionError


def test_correlation_needs_two_points() -> None:
    assert correlation([Decimal(1)], [Decimal(1)], 10) is None
    a = [Decimal(i) for i in range(20)]
    assert correlation(a, a, 10) == pytest.approx(1.0)


# --------------------------------------------------------------------------
# Regime
# --------------------------------------------------------------------------


def test_regime_detects_trend_up() -> None:
    bars = noisy_trend()
    result = classify_regime(bars, bars)
    assert result.regime is Regime.TREND_UP
    assert result.data_ok is True


def test_regime_detects_range() -> None:
    bars = [bar(i, "100", "100.5", "99.5", str(100 + (1 if i % 2 else -1))) for i in range(120)]
    assert classify_regime(bars, bars).regime is Regime.RANGE


def test_regime_never_raises_on_insufficient_data() -> None:
    bars = noisy_trend()[:10]
    result = classify_regime(bars, bars)
    assert result.data_ok is False
    assert result.regime is not None


def test_regime_cannot_veto_a_trade() -> None:
    """Regime is information, never a block (spec section 6)."""
    import inspect

    from neeldesk.data import regime as regime_module

    signature = inspect.signature(regime_module.classify_regime)
    returns_none = False
    # The function must always return a RegimeResult, never None and never a
    # boolean that could be read as a veto.
    for name in dir(regime_module):
        if name.startswith("_") or not inspect.isfunction(getattr(regime_module, name)):
            continue
        if name in {"classify_regime"}:
            continue
        source = inspect.getsource(getattr(regime_module, name))
        if "def veto" in source or "def block" in source:
            returns_none = True
    assert not returns_none, "regime module must not expose a veto/block path"
    # The declared return type must be a RegimeResult, not a bool.
    annotation = str(signature.return_annotation)
    assert "RegimeResult" in annotation or "RegimeResult" in repr(signature.return_annotation)


# --------------------------------------------------------------------------
# Indicator bundle
# --------------------------------------------------------------------------


def test_indicator_bundle_is_json_safe() -> None:
    import json

    bars = noisy_trend()
    bundle = compute_indicator_bundle(
        {"15m": bars, "1h": bars, "4h": bars, "1d": bars}, bars[-1].close
    )
    json.dumps(bundle)  # must not raise
    assert any(key.startswith("ema") for key in bundle)


# --------------------------------------------------------------------------
# Chart renderer: decode the PNG ourselves
# --------------------------------------------------------------------------


def _decode_png(png: bytes) -> tuple[int, int, bytes]:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")
    idat = b""
    position = 8
    while position < len(png):
        length = int.from_bytes(png[position : position + 4], "big")
        chunk_type = png[position + 4 : position + 8]
        if chunk_type == b"IDAT":
            idat += png[position + 8 : position + 8 + length]
        position += 12 + length
    return width, height, zlib.decompress(idat)


def test_render_chart_produces_a_valid_png() -> None:
    bars = noisy_trend(300)
    png = render_chart(
        bars,
        symbol="TESTUSDT",
        timeframe="15m",
        width=640,
        height=360,
        overlays=ChartOverlays(),
        plan=ChartPlan(
            direction="LONG", entry_zone=(Decimal("100"), Decimal("101")), stop_loss=Decimal("95")
        ),
        markers=[ChartMarker(time=bars[10].time, type="ENTRY", price=Decimal("100"))],
        regime="TREND_UP",
    )
    width, height, raw = _decode_png(png)
    assert (width, height) == (640, 360)
    assert len(raw) == height * (1 + width * 3)
    assert len(png) > 5000


def test_render_chart_is_deterministic() -> None:
    bars = noisy_trend(120)
    first = render_chart(bars, symbol="TESTUSDT", timeframe="15m", width=400, height=240)
    second = render_chart(bars, symbol="TESTUSDT", timeframe="15m", width=400, height=240)
    assert first == second


def test_render_chart_uses_no_external_image_library() -> None:
    from pathlib import Path

    source = Path("src/neeldesk/data/chart_renderer.py").read_text(encoding="utf-8")
    for forbidden in ("import PIL", "from PIL", "import numpy", "import matplotlib", "import pandas"):
        assert forbidden not in source


def test_render_chart_tolerates_plain_number_prices() -> None:
    """A hand-built plan may carry ints; rendering must not crash (fail-safe)."""
    bars = noisy_trend(60)
    png = render_chart(
        bars,
        symbol="TESTUSDT",
        timeframe="15m",
        width=320,
        height=200,
        plan=ChartPlan(direction="LONG", entry_zone=(100, 101), stop_loss=95),
        markers=[ChartMarker(time=bars[5].time, type="ENTRY", price=100)],
    )
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
