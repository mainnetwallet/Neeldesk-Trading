"""Code-only shadow book and walk-forward backtest tests.

Spec section 9: the benchmark runs on its own balance with fixed risk, statistics are
gated at 30 trades, walk-forward windows purge/embargo their edges, and the final
out-of-sample period is never used for a choice.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from neeldesk.config import Direction, Regime, SetupId
from neeldesk.exchange.models import SymbolFilters
from neeldesk.strategies.backtest import (
    MIN_SAMPLE,
    BacktestConfig,
    Backtester,
    SlippageModel,
    bootstrap_ci,
    build_windows,
    buy_and_hold,
    max_drawdown_pct,
)
from neeldesk.strategies.benchmark import ShadowBook
from neeldesk.strategies.setups import (
    Bar,
    BenchmarkExitPlan,
    SetupSignal,
    benchmark_position_size,
    benchmark_risk_pct,
    donchian_channels,
    evaluate_s0,
    S0State,
)

FILTERS = SymbolFilters(
    symbol="TESTUSDT", tick_size=Decimal("0.01"), step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"), min_notional=Decimal("5"),
)


def signal(setup: SetupId = SetupId.S1, direction: Direction = Direction.LONG) -> SetupSignal:
    return SetupSignal(
        setup=setup, symbol="TESTUSDT", direction=direction, regime=Regime.TREND_UP,
        trigger_price=Decimal("100"), trigger_timeframe="15m",
        candle_open_time=datetime.now(tz=UTC), suggested_stop=Decimal("98"),
        suggested_targets=[(1.0, Decimal("102")), (2.0, Decimal("104"))], atr=Decimal("1"),
    )


# --------------------------------------------------------------------------
# Benchmark sizing and risk
# --------------------------------------------------------------------------


def test_benchmark_risk_is_setup_specific() -> None:
    assert benchmark_risk_pct(SetupId.S0, s0_pct=Decimal("0.2"), other_pct=Decimal("0.5")) == Decimal("0.2")
    for setup in (SetupId.S1, SetupId.S2, SetupId.S3, SetupId.S4):
        assert benchmark_risk_pct(setup, s0_pct=Decimal("0.2"), other_pct=Decimal("0.5")) == Decimal("0.5")


def test_benchmark_size_targets_the_configured_risk() -> None:
    qty = benchmark_position_size(
        balance=Decimal("10000"), risk_pct=Decimal("0.5"), entry_price=Decimal("100"),
        stop_price=Decimal("98"), step_size=Decimal("0.001"), min_qty=Decimal("0.001"),
        min_notional=Decimal("5"),
    )
    # 0.5% of 10000 = 50 USDT risk, 2 USDT per unit -> 25 units
    assert qty == Decimal("25.000")
    assert abs(Decimal("100") - Decimal("98")) * qty == Decimal("50.000")


def test_benchmark_skips_rather_than_rounding_up() -> None:
    """Spec section 6: benchmark sizes fall below the minimum on a small book."""
    qty = benchmark_position_size(
        balance=Decimal("20"), risk_pct=Decimal("0.5"), entry_price=Decimal("100"),
        stop_price=Decimal("98"), step_size=Decimal("0.001"), min_qty=Decimal("0.001"),
        min_notional=Decimal("50"),
    )
    assert qty == Decimal("0")


# --------------------------------------------------------------------------
# §6 benchmark exit rules
# --------------------------------------------------------------------------


def test_exit_ladder_matches_the_spec() -> None:
    s1 = BenchmarkExitPlan.for_setup(SetupId.S1)
    assert s1.partials == [(1.0, 30.0), (2.0, 30.0)]
    assert s1.move_stop_to_breakeven_at_r == 1.0
    assert s1.trail_mode == "ATR"

    s3 = BenchmarkExitPlan.for_setup(SetupId.S3)
    assert s3.partials == [(1.0, 50.0), (2.0, 50.0)]
    assert s3.trail_mode == "NONE"

    s0 = BenchmarkExitPlan.for_setup(SetupId.S0)
    assert s0.partials == []
    assert s0.trail_mode == "CHANNEL"


# --------------------------------------------------------------------------
# S0 Donchian maths on fixed vectors
# --------------------------------------------------------------------------


def daily(index: int, close: str) -> Bar:
    value = Decimal(close)
    return Bar(
        time=datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=index),
        open=value, high=value + 1, low=value - 1, close=value, volume=Decimal("1"),
    )


def test_s0_channels_use_only_previous_completed_candles() -> None:
    bars = [daily(i, str(100 + i)) for i in range(40)]
    upper, exits = donchian_channels(bars, [10], last_index=39)
    assert upper[10] == max(b.high for b in bars[29:39])
    assert exits[10] == min(b.low for b in bars[34:39])


def test_s0_enters_on_a_strict_close_above_the_upper_channel() -> None:
    bars = [daily(i, "100") for i in range(30)]
    bars.append(daily(30, "105"))  # closes strictly above the channel
    state = S0State()
    result = evaluate_s0(bars, symbol="TESTUSDT", lookbacks=[10], state=state)
    assert result.entered is True
    assert result.trend_share > 0


def test_s0_does_not_enter_on_a_close_at_the_channel() -> None:
    """Spec section 6: "a daily close strictly above the upper channel"."""
    bars = [daily(i, "100") for i in range(30)]
    upper, _ = donchian_channels(bars, [10], last_index=30)
    channel = upper[10]
    # Close exactly at the channel high is not *strictly* above it.
    bars.append(
        Bar(
            time=datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=30),
            open=Decimal("100"), high=channel, low=Decimal("99"), close=channel, volume=Decimal("1"),
        )
    )
    result = evaluate_s0(bars, symbol="TESTUSDT", lookbacks=[10], state=S0State())
    assert result.entered is False


def test_s0_stop_never_moves_down() -> None:
    bars = [daily(i, str(100 + i)) for i in range(40)]
    state = S0State()
    first = evaluate_s0(bars, symbol="T", lookbacks=[10, 20], state=state)
    recorded = state.stop_price
    # Now make the market collapse: the ratcheted stop must not fall.
    for i in range(40, 50):
        bars.append(daily(i, "50"))
    evaluate_s0(bars, symbol="T", lookbacks=[10, 20], state=state)
    assert state.stop_price >= recorded
    assert first.stop_price <= state.stop_price


def test_s0_exits_below_the_exit_channel() -> None:
    """A close strictly above the upper channel enters; strictly below the exit
    channel leaves.  The series is built so the breakout is explicit."""
    bars = [daily(i, "100") for i in range(20)]
    # A close strictly above the upper channel (high 101) enters the trend.
    bars.append(
        Bar(
            time=datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=20),
            open=Decimal("100"), high=Decimal("110"), low=Decimal("100"),
            close=Decimal("110"), volume=Decimal("1"),
        )
    )
    state = S0State()
    entered = evaluate_s0(bars, symbol="T", lookbacks=[10], state=state)
    assert entered.entered is True
    assert state.in_trend[10] is True

    # A close strictly below the exit channel (low 99) ends it.
    bars.append(
        Bar(
            time=datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=21),
            open=Decimal("110"), high=Decimal("110"), low=Decimal("80"),
            close=Decimal("80"), volume=Decimal("1"),
        )
    )
    exited = evaluate_s0(bars, symbol="T", lookbacks=[10], state=state)
    assert exited.exited is True
    assert state.in_trend[10] is False


# --------------------------------------------------------------------------
# Shadow book behaviour
# --------------------------------------------------------------------------


def test_shadow_book_enters_with_risk_based_size() -> None:
    book = ShadowBook(balance=Decimal("10000"))
    trade = book.try_enter(signal(), filters=FILTERS, atr=Decimal("1"))
    assert trade is not None
    position = book.open["TESTUSDT"]
    assert position.risk_usdt == Decimal("50.000")


def test_shadow_book_skips_a_below_minimum_size() -> None:
    """0.5% of a 20 USDT book cannot buy one step at a 5 USDT minimum notional."""
    tight = SymbolFilters(
        symbol="TESTUSDT", tick_size=Decimal("0.01"), step_size=Decimal("0.001"),
        min_qty=Decimal("0.001"), min_notional=Decimal("50"),
    )
    book = ShadowBook(balance=Decimal("20"))
    assert book.try_enter(signal(), filters=tight, atr=Decimal("1")) is None
    assert book.skipped and "below the exchange minimum" in book.skipped[-1]["reason"]


def test_shadow_book_takes_partials_then_trails() -> None:
    book = ShadowBook(balance=Decimal("10000"))
    book.try_enter(signal(), filters=FILTERS, atr=Decimal("1"))
    book.on_mark("TESTUSDT", mark_price=Decimal("102"), high=Decimal("102.1"), low=Decimal("100.5"))
    position = book.open["TESTUSDT"]
    assert position.closed_pct == 30.0
    assert position.stop_price >= Decimal("100"), "the stop moves to breakeven at +1R"

    book.on_mark("TESTUSDT", mark_price=Decimal("104"), high=Decimal("104.1"), low=Decimal("103"))
    assert book.open["TESTUSDT"].closed_pct == 60.0

    result = book.on_mark("TESTUSDT", mark_price=Decimal("101"), high=Decimal("101"), low=Decimal("99.9"))
    assert result is not None and result.exit_reason == "stop"


def test_shadow_target_fills_only_once() -> None:
    """Regression: a later bar above +1R must not re-fill the +1R target."""
    book = ShadowBook(balance=Decimal("10000"))
    book.try_enter(signal(), filters=FILTERS, atr=Decimal("1"))
    book.on_mark("TESTUSDT", mark_price=Decimal("102"), high=Decimal("102.1"), low=Decimal("100.5"))
    book.on_mark("TESTUSDT", mark_price=Decimal("102.5"), high=Decimal("102.6"), low=Decimal("101.5"))
    assert book.open["TESTUSDT"].closed_pct == 30.0, "still only 30% closed"


def test_shadow_bar_spanning_stop_and_target_is_a_loss() -> None:
    book = ShadowBook(balance=Decimal("10000"))
    book.try_enter(signal(), filters=FILTERS, atr=Decimal("1"))
    result = book.on_mark("TESTUSDT", mark_price=Decimal("101"), high=Decimal("103"), low=Decimal("97"))
    assert result is not None
    assert result.exit_reason == "stop"
    assert result.r_multiple < 0


def test_shadow_statistics_are_gated_below_30_trades() -> None:
    book = ShadowBook(balance=Decimal("10000"))
    book.try_enter(signal(), filters=FILTERS, atr=Decimal("1"))
    book.on_mark("TESTUSDT", mark_price=Decimal("104"), high=Decimal("104.1"), low=Decimal("103"))
    book.on_mark("TESTUSDT", mark_price=Decimal("101"), high=Decimal("101"), low=Decimal("99"))
    stats = book.stats()
    assert stats.trades == 1
    assert stats.sample_size_ok is False
    assert stats.win_rate is None
    assert stats.expectancy_r is None
    assert stats.profit_factor is None


def test_shadow_funding_sign() -> None:
    book = ShadowBook(balance=Decimal("10000"))
    book.try_enter(signal(), filters=FILTERS, atr=Decimal("1"))
    payment = book.apply_funding("TESTUSDT", funding_rate=Decimal("0.0001"), mark_price=Decimal("100"))
    assert payment > 0, "a LONG pays positive funding"


# --------------------------------------------------------------------------
# Walk-forward windows
# --------------------------------------------------------------------------


def test_windows_are_rolling_and_non_overlapping_in_train() -> None:
    config = BacktestConfig(
        setups=[SetupId.S1], symbols=["TESTUSDT"],
        start_date=datetime(2024, 1, 1, tzinfo=UTC), end_date=datetime(2025, 6, 1, tzinfo=UTC),
        train_days=180, validation_days=60, test_days=60, step_days=60, embargo_days=5,
    )
    windows = build_windows(config)
    assert len(windows) >= 2
    for window in windows:
        assert window.train_end == window.validation_start
        assert window.validation_end == window.test_start
        assert window.test_start < window.test_end
        assert window.embargo_days == 5
    # Successive windows step forward by `step_days`.
    assert windows[1].train_start - windows[0].train_start == timedelta(days=60)


def test_a_short_range_produces_no_windows() -> None:
    config = BacktestConfig(
        setups=[SetupId.S1], symbols=["TESTUSDT"],
        start_date=datetime(2024, 1, 1, tzinfo=UTC), end_date=datetime(2024, 2, 1, tzinfo=UTC),
    )
    assert build_windows(config) == []


# --------------------------------------------------------------------------
# Statistics and honesty
# --------------------------------------------------------------------------


def test_bootstrap_requires_30_samples() -> None:
    assert bootstrap_ci([1.0] * (MIN_SAMPLE - 1)) is None
    interval = bootstrap_ci([0.5] * MIN_SAMPLE)
    assert interval is not None
    low, high = interval
    assert low <= 0.5 <= high


def test_max_drawdown_from_equity_changes() -> None:
    changes = [Decimal("10"), Decimal("-30"), Decimal("5")]
    # start 100 -> 110 -> 80 -> 85; peak 110, trough 80 => 27.27%
    assert max_drawdown_pct(changes, Decimal("100")) == pytest.approx(27.27, abs=0.01)


def test_buy_and_hold_computes_return_and_volatility() -> None:
    bars = [daily(i, str(100 + i)) for i in range(100)]
    result = buy_and_hold(
        bars, start=bars[0].time, end=bars[-1].time, balance=Decimal("10000")
    )
    assert result["return_pct"] == pytest.approx(99.0, abs=0.5)
    assert result["annualised_volatility_pct"] is not None


# --------------------------------------------------------------------------
# Backtester end to end
# --------------------------------------------------------------------------


def synthetic_bars(symbol: str, timeframe: str, start: datetime, end: datetime) -> list[Bar]:
    """Deterministic pseudo-random walk, so the engine is exercised without history."""
    rng = random.Random(hash((symbol, timeframe)) % 2**32)
    bars: list[Bar] = []
    price = Decimal("100")
    step = {"15m": timedelta(minutes=15), "1h": timedelta(hours=1),
            "4h": timedelta(hours=4), "1d": timedelta(days=1)}[timeframe]
    moment = start
    while moment <= end:
        open_price = price
        drift = Decimal(str(rng.uniform(-0.008, 0.010)))
        close_price = price * (Decimal(1) + drift)
        high = max(open_price, close_price) * Decimal("1.002")
        low = min(open_price, close_price) * Decimal("0.998")
        bars.append(Bar(time=moment, open=open_price, high=high, low=low, close=close_price,
                        volume=Decimal("100"), closed=True))
        price = close_price
        moment += step
    return bars


async def test_backtest_runs_walk_forward_and_labels_its_limits() -> None:
    config = BacktestConfig(
        setups=[SetupId.S1], symbols=["TESTUSDT"],
        start_date=datetime(2024, 1, 1, tzinfo=UTC), end_date=datetime(2024, 12, 31, tzinfo=UTC),
        train_days=90, validation_days=30, test_days=30, step_days=30,
        slippage_model=SlippageModel.PROXY_SLIPPAGE, final_oos_days=30,
    )
    runner = Backtester(
        load_bars=synthetic_bars,
        filters_for=lambda symbol: FILTERS,
        load_funding=lambda symbol, start, end: [],
    )
    result = runner.run(config)
    assert result.status == "COMPLETED", result.error
    assert result.windows, "at least one walk-forward window must run"
    # Spec section 9: these caveats must be present in the report.
    assert "point-in-time" in result.survivorship_note.lower()
    assert "30 trades" in result.overfitting_note.lower()
    assert result.buy_hold
    if result.final_oos is not None:
        note = result.oos_note.lower()
        assert "held out" in note or "out-of-sample" in note
        assert "looked at once" in note or "no parameter" in note


async def test_backtest_reports_a_too_short_range_as_a_failure() -> None:
    config = BacktestConfig(
        setups=[SetupId.S1], symbols=["TESTUSDT"],
        start_date=datetime(2024, 1, 1, tzinfo=UTC), end_date=datetime(2024, 1, 20, tzinfo=UTC),
    )
    runner = Backtester(load_bars=synthetic_bars, filters_for=lambda symbol: FILTERS)
    result = runner.run(config)
    assert result.status == "FAILED"
    assert "too short" in (result.error or "")


async def test_backtest_never_claims_ai_evidence() -> None:
    """Spec section 9: the AI is never run over history as evidence."""
    import inspect

    from neeldesk.strategies import backtest as module

    source = inspect.getsource(module)
    for forbidden in ("MeetingRunner", "OpenAIClient", "run_meeting"):
        assert forbidden not in source, f"the backtester must not invoke {forbidden}"
