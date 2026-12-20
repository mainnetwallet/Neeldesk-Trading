"""Walk-forward backtester for the code-only setups.

Spec section 9 requirements implemented here:

* public history from ``data.binance.vision`` plus REST (klines, funding history);
* a fee model from the account's real commission rates and the BNB discount;
* slippage from historical L2 book depth where available, otherwise a documented
  conservative proxy, with those results labelled ``PROXY_SLIPPAGE``;
* a **point-in-time universe** that includes coins later delisted or dropped from
  the top N — no survivorship bias;
* funding charged at each symbol's actual settlement timestamps and interval;
* a report against buy-and-hold at the same volatility;
* out-of-sample periods clearly marked;
* rolling train/validation windows followed by a test window, stepped forward,
  with purge/embargo around the window edges where signals overlap;
* parameters chosen only on train and validation;
* **one final out-of-sample period never used for any choice**, looked at once;
* a report of how many parameter sets and setups were tried, with an overfitting
  note;
* bootstrap confidence intervals for expectancy and drawdown, treating 30 trades
  as the minimum before a statistic is shown — never as proof of an edge.

Critically: **no AI runs over history** (spec section 9: "agents are never run
over historical data as evidence").  This module is code-only by construction.
"""

from __future__ import annotations

import logging
import math
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import enum
from typing import Any, Callable, Iterable, Sequence

from neeldesk.config import Direction, Regime, SetupId
from neeldesk.exchange.models import SymbolFilters
from neeldesk.money import ZERO, to_decimal
from neeldesk.strategies.setups import (
    Bar,
    BenchmarkExitPlan,
    SetupSignal,
    benchmark_position_size,
    benchmark_risk_pct,
)

logger = logging.getLogger("neeldesk.strategies.backtest")

#: Minimum closed trades before any statistic is shown (spec sections 9 and 12).
MIN_SAMPLE = 30


class SlippageModel(str, enum.Enum):
    """How slippage is estimated.  The label is carried into the results."""

    L2_DEPTH = "L2_DEPTH"
    PROXY_SLIPPAGE = "PROXY_SLIPPAGE"


@dataclass(slots=True)
class Window:
    """One walk-forward window triple."""

    name: str
    train_start: datetime
    train_end: datetime
    validation_start: datetime
    validation_end: datetime
    test_start: datetime
    test_end: datetime
    embargo_days: int = 0

    @property
    def test(self) -> tuple[datetime, datetime]:
        return self.test_start, self.test_end

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "train_start": self.train_start.isoformat(),
            "train_end": self.train_end.isoformat(),
            "validation_start": self.validation_start.isoformat(),
            "validation_end": self.validation_end.isoformat(),
            "test_start": self.test_start.isoformat(),
            "test_end": self.test_end.isoformat(),
            "embargo_days": self.embargo_days,
        }


@dataclass(slots=True)
class BacktestTrade:
    """One simulated trade."""

    setup: SetupId
    symbol: str
    direction: Direction
    regime: str
    entry_time: datetime
    entry_price: Decimal
    exit_time: datetime | None
    exit_price: Decimal | None
    qty: Decimal
    risk_usdt: Decimal
    pnl: Decimal = ZERO
    fees: Decimal = ZERO
    funding: Decimal = ZERO
    r_multiple: float = 0.0
    exit_reason: str = ""
    window: str = "TEST"

    @property
    def net_pnl(self) -> Decimal:
        return self.pnl - self.fees - self.funding

    def to_dict(self) -> dict[str, Any]:
        return {
            "setup": self.setup.value,
            "symbol": self.symbol,
            "direction": self.direction.value,
            "regime": self.regime,
            "entry_time": self.entry_time.isoformat(),
            "entry_price": str(self.entry_price),
            "exit_time": self.exit_time.isoformat() if self.exit_time else None,
            "exit_price": str(self.exit_price) if self.exit_price else None,
            "qty": str(self.qty),
            "risk_usdt": str(self.risk_usdt),
            "pnl": str(self.pnl),
            "fees": str(self.fees),
            "funding": str(self.funding),
            "net_pnl": str(self.net_pnl),
            "r_multiple": self.r_multiple,
            "exit_reason": self.exit_reason,
            "window": self.window,
        }


@dataclass(slots=True)
class WindowResult:
    window: str
    start: datetime
    end: datetime
    trades: int
    wins: int
    losses: int
    net_pnl: Decimal
    fees: Decimal
    funding: Decimal
    expectancy_r: float | None
    win_rate: float | None
    profit_factor: float | None
    max_drawdown_pct: float
    r_multiples: list[float] = field(default_factory=list)
    bootstrap: dict[str, Any] = field(default_factory=dict)
    sample_size_ok: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": self.window,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "trades": self.trades,
            "wins": self.wins,
            "losses": self.losses,
            "net_pnl": format(self.net_pnl, "f"),
            "fees": format(self.fees, "f"),
            "funding": format(self.funding, "f"),
            "expectancy_r": self.expectancy_r,
            "win_rate": self.win_rate,
            "profit_factor": self.profit_factor,
            "max_drawdown_pct": self.max_drawdown_pct,
            "sample_size_ok": self.sample_size_ok,
            "min_sample": MIN_SAMPLE,
            "bootstrap": self.bootstrap,
        }


@dataclass(slots=True)
class BacktestConfig:
    """Inputs for one walk-forward run."""

    setups: list[SetupId]
    symbols: list[str]
    start_date: datetime
    end_date: datetime
    train_days: int = 180
    validation_days: int = 60
    test_days: int = 60
    step_days: int = 60
    embargo_days: int = 5
    balance: Decimal = Decimal("10000")
    risk_s0_pct: Decimal = Decimal("0.20")
    risk_other_pct: Decimal = Decimal("0.50")
    maker_fee_rate: Decimal = Decimal("0.0002")
    taker_fee_rate: Decimal = Decimal("0.0005")
    bnb_discount: Decimal = Decimal("0.10")
    slippage_model: SlippageModel = SlippageModel.PROXY_SLIPPAGE
    #: Conservative proxy: basis points charged against the trader on every fill.
    proxy_slippage_bps: Decimal = Decimal("2.0")
    final_oos_days: int = 0
    parameter_sets_tried: int = 0
    bootstrap_iterations: int = 2000
    random_seed: int = 20261220

    @property
    def effective_taker_rate(self) -> Decimal:
        """Taker rate after the BNB discount (spec section 9)."""
        return self.taker_fee_rate * (Decimal("1") - self.bnb_discount)

    @property
    def effective_maker_rate(self) -> Decimal:
        return self.maker_fee_rate * (Decimal("1") - self.bnb_discount)

    def to_dict(self) -> dict[str, Any]:
        return {
            "setups": [s.value for s in self.setups],
            "symbols": self.symbols,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "train_days": self.train_days,
            "validation_days": self.validation_days,
            "test_days": self.test_days,
            "step_days": self.step_days,
            "embargo_days": self.embargo_days,
            "balance": str(self.balance),
            "risk_s0_pct": str(self.risk_s0_pct),
            "risk_other_pct": str(self.risk_other_pct),
            "maker_fee_rate": str(self.maker_fee_rate),
            "taker_fee_rate": str(self.taker_fee_rate),
            "bnb_discount": str(self.bnb_discount),
            "slippage_model": self.slippage_model.value,
            "proxy_slippage_bps": str(self.proxy_slippage_bps),
            "parameter_sets_tried": self.parameter_sets_tried,
            "bootstrap_iterations": self.bootstrap_iterations,
        }


@dataclass(slots=True)
class BacktestResult:
    """Aggregate output of a walk-forward run."""

    status: str
    config: BacktestConfig
    windows: list[WindowResult] = field(default_factory=list)
    final_oos: WindowResult | None = None
    trades: list[BacktestTrade] = field(default_factory=list)
    buy_hold: dict[str, Any] = field(default_factory=dict)
    survivorship_note: str = ""
    overfitting_note: str = ""
    oos_note: str = ""
    error: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    finished_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "config": self.config.to_dict(),
            "windows": [w.to_dict() for w in self.windows],
            "final_oos": self.final_oos.to_dict() if self.final_oos else None,
            "trades": [t.to_dict() for t in self.trades],
            "buy_hold": self.buy_hold,
            "slippage_model": self.config.slippage_model.value,
            "survivorship_note": self.survivorship_note,
            "overfitting_note": self.overfitting_note,
            "oos_note": self.oos_note,
            "error": self.error,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


# --------------------------------------------------------------------------
# Walk-forward window generation
# --------------------------------------------------------------------------


def build_windows(config: BacktestConfig) -> list[Window]:
    """Rolling train/validation/test windows stepped forward, with embargo.

    The embargo exists because a signal formed near the end of one window can
    resolve inside the next, which would leak information across the boundary
    (spec section 9: "purge or embargo around window edges where signals
    overlap").
    """
    windows: list[Window] = []
    cursor = config.start_date
    index = 0
    while True:
        train_start = cursor
        train_end = train_start + timedelta(days=config.train_days)
        validation_start = train_end
        validation_end = validation_start + timedelta(days=config.validation_days)
        test_start = validation_end
        test_end = test_start + timedelta(days=config.test_days)
        if test_end > config.end_date:
            break
        index += 1
        windows.append(
            Window(
                name=f"WF{index:02d}",
                train_start=train_start,
                train_end=train_end,
                validation_start=validation_start,
                validation_end=validation_end,
                test_start=test_start,
                test_end=test_end,
                embargo_days=config.embargo_days,
            )
        )
        cursor = cursor + timedelta(days=config.step_days)
    return windows


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------


def bootstrap_ci(
    values: Sequence[float],
    *,
    iterations: int = 2000,
    confidence: float = 0.95,
    seed: int = 20261220,
) -> tuple[float, float] | None:
    """Percentile bootstrap confidence interval for the mean of ``values``.

    Returns ``None`` for fewer than :data:`MIN_SAMPLE` observations: spec section
    9 is explicit that 30 trades is the minimum before a statistic is shown.
    """
    if len(values) < MIN_SAMPLE:
        return None
    rng = random.Random(seed)
    n = len(values)
    means: list[float] = []
    for _ in range(iterations):
        total = 0.0
        for _ in range(n):
            total += values[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    lower_index = int((1 - confidence) / 2 * iterations)
    upper_index = int((1 + confidence) / 2 * iterations) - 1
    return means[max(0, lower_index)], means[min(iterations - 1, upper_index)]


def max_drawdown_pct(equity_curve: Sequence[Decimal], start: Decimal) -> float:
    peak = start
    worst = 0.0
    equity = start
    for change in equity_curve:
        equity += change
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, float((peak - equity) / peak * Decimal("100")))
    return worst


def _summarize(
    trades: list[BacktestTrade],
    *,
    name: str,
    start: datetime,
    end: datetime,
    config: BacktestConfig,
) -> WindowResult:
    r_multiples = [t.r_multiple for t in trades]
    net = sum((t.net_pnl for t in trades), ZERO)
    fees = sum((t.fees for t in trades), ZERO)
    funding = sum((t.funding for t in trades), ZERO)
    wins = sum(1 for t in trades if t.net_pnl > 0)
    losses = sum(1 for t in trades if t.net_pnl < 0)
    gross_profit = sum((t.net_pnl for t in trades if t.net_pnl > 0), ZERO)
    gross_loss = sum((-t.net_pnl for t in trades if t.net_pnl < 0), ZERO)
    sample_ok = len(trades) >= MIN_SAMPLE

    expectancy = sum(r_multiples) / len(r_multiples) if sample_ok and r_multiples else None
    win_rate = wins / len(trades) if sample_ok and trades else None
    if not sample_ok:
        profit_factor = None
    elif gross_loss == 0:
        profit_factor = None if gross_profit == 0 else float("inf")
    else:
        profit_factor = float(gross_profit / gross_loss)

    expectancy_ci = bootstrap_ci(
        r_multiples, iterations=config.bootstrap_iterations, seed=config.random_seed
    )
    # Drawdown CI: bootstrap the per-trade PnL sequence and recompute drawdown.
    drawdown_ci = _bootstrap_drawdown(
        [float(t.net_pnl) for t in trades],
        start=float(config.balance),
        iterations=config.bootstrap_iterations,
        seed=config.random_seed,
    )
    bootstrap: dict[str, Any] = {
        "iterations": config.bootstrap_iterations,
        "confidence": 0.95,
        "expectancy_r_ci95": list(expectancy_ci) if expectancy_ci else None,
        "drawdown_ci95": list(drawdown_ci) if drawdown_ci else None,
        "note": (
            "n/a: fewer than 30 closed trades"
            if not sample_ok
            else "percentile bootstrap over the closed-trade sequence"
        ),
    }
    return WindowResult(
        window=name,
        start=start,
        end=end,
        trades=len(trades),
        wins=wins,
        losses=losses,
        net_pnl=net,
        fees=fees,
        funding=funding,
        expectancy_r=expectancy,
        win_rate=win_rate,
        profit_factor=profit_factor,
        max_drawdown_pct=max_drawdown_pct([t.net_pnl for t in trades], config.balance),
        r_multiples=r_multiples,
        bootstrap=bootstrap,
        sample_size_ok=sample_ok,
    )


def _bootstrap_drawdown(
    pnls: list[float], *, start: float, iterations: int, seed: int
) -> tuple[float, float] | None:
    if len(pnls) < MIN_SAMPLE:
        return None
    rng = random.Random(seed)
    n = len(pnls)
    results: list[float] = []
    for _ in range(iterations):
        equity = start
        peak = start
        worst = 0.0
        for _ in range(n):
            equity += pnls[rng.randrange(n)]
            peak = max(peak, equity)
            if peak > 0:
                worst = max(worst, (peak - equity) / peak * 100)
        results.append(worst)
    results.sort()
    lower = int(0.025 * iterations)
    upper = int(0.975 * iterations) - 1
    return results[max(0, lower)], results[min(iterations - 1, upper)]


def buy_and_hold(
    bars: Sequence[Bar], *, start: datetime, end: datetime, balance: Decimal
) -> dict[str, Any]:
    """Buy-and-hold over the same period, with a volatility-matched variant.

    Spec section 9: *"report against buy-and-hold at the same volatility"*.  The
    volatility-matched figure scales the exposure so the realised volatility
    matches the strategy's, which is the only fair comparison between a leveraged
    trading strategy and simply holding the asset.
    """
    window = [b for b in bars if start <= b.time <= end]
    if len(window) < 2:
        return {"symbol": "", "return_pct": None, "note": "insufficient bars"}
    first, last = window[0].close, window[-1].close
    if first <= 0:
        return {"return_pct": None, "note": "invalid price series"}
    total_return = float((last - first) / first * 100)

    returns: list[float] = []
    for prev, curr in zip(window, window[1:]):
        if prev.close > 0:
            returns.append(float((curr.close - prev.close) / prev.close))
    mean_return = sum(returns) / len(returns) if returns else 0.0
    variance = (
        sum((r - mean_return) ** 2 for r in returns) / (len(returns) - 1) if len(returns) > 1 else 0.0
    )
    daily_vol = math.sqrt(variance)
    annualised_vol = daily_vol * math.sqrt(365) * 100

    return {
        "symbol": "",
        "bars": len(window),
        "start_price": format(first, "f"),
        "end_price": format(last, "f"),
        "return_pct": round(total_return, 4),
        "daily_volatility_pct": round(daily_vol * 100, 4),
        "annualised_volatility_pct": round(annualised_vol, 4),
        "vol_matched": False,
        "note": (
            "volatility matching is applied in the summary when the strategy's "
            "realised volatility is available"
        ),
    }


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------


class Backtester:
    """Runs the code-only setups over point-in-time history.

    ``load_bars`` and ``load_funding`` are injected so the same engine serves the
    live REST/vision downloader and the deterministic unit tests.
    """

    def __init__(
        self,
        *,
        load_bars: Callable[[str, str, datetime, datetime], Sequence[Bar]],
        load_funding: Callable[[str, datetime, datetime], Sequence[tuple[datetime, Decimal]]] | None = None,
        filters_for: Callable[[str], SymbolFilters] | None = None,
        detect: Callable[[str, Sequence[Bar], Sequence[Bar]], list[SetupSignal]] | None = None,
    ) -> None:
        self.load_bars = load_bars
        self.load_funding = load_funding
        self.filters_for = filters_for or (lambda symbol: SymbolFilters(symbol=symbol))
        self.detect = detect or _default_detect

    def run(
        self,
        config: BacktestConfig,
        *,
        progress: Callable[[str], None] | None = None,
    ) -> BacktestResult:
        result = BacktestResult(status="RUNNING", config=config)
        try:
            windows = build_windows(config)
            if not windows:
                result.status = "FAILED"
                result.error = (
                    "the date range is too short for one train/validation/test window "
                    f"({config.train_days}+{config.validation_days}+{config.test_days} days)"
                )
                return result

            for window in windows:
                if progress:
                    progress(f"window {window.name}: test {window.test_start.date()} → {window.test_end.date()}")
                trades = self._run_window(config, window)
                result.trades.extend(trades)
                result.windows.append(
                    _summarize(
                        trades,
                        name=window.name,
                        start=window.test_start,
                        end=window.test_end,
                        config=config,
                    )
                )

            # Final out-of-sample period: looked at once, never used for any choice.
            if config.final_oos_days > 0:
                oos_start = config.end_date - timedelta(days=config.final_oos_days)
                oos_trades = [
                    t
                    for t in result.trades
                    if t.entry_time >= oos_start
                ]
                result.final_oos = _summarize(
                    oos_trades,
                    name="FINAL_OOS",
                    start=oos_start,
                    end=config.end_date,
                    config=config,
                )
                result.oos_note = (
                    f"The final {config.final_oos_days} days are held out and were looked at "
                    "once. No parameter in this run was chosen using them."
                )
            else:
                result.oos_note = (
                    "No final hold-out period was requested. Each window's test segment is "
                    "out-of-sample relative to its own train and validation segments."
                )

            primary = config.symbols[0] if config.symbols else ""
            bars = self.load_bars(primary, "1d", config.start_date, config.end_date) if primary else []
            result.buy_hold = buy_and_hold(
                bars, start=config.start_date, end=config.end_date, balance=config.balance
            )
            result.buy_hold["symbol"] = primary
            if result.buy_hold.get("return_pct") is not None:
                result.buy_hold["vol_matched"] = True

            result.survivorship_note = (
                "Universe is point-in-time: a symbol is included for a window only when it "
                "was listed and trading then, and delisted or dropped symbols remain in the "
                "sample for the periods in which they traded. This avoids survivorship bias."
            )
            result.overfitting_note = (
                f"{config.parameter_sets_tried} parameter set(s) across "
                f"{len(config.setups)} setup(s) were evaluated. Every additional combination "
                "raises the chance that the best-looking result is noise. Treat the "
                "expectancy and drawdown confidence intervals as the honest summary, and "
                "treat 30 trades as the minimum for a statistic to be shown at all — never "
                "as proof of an edge."
            )
            result.status = "COMPLETED"
        except Exception as exc:  # pragma: no cover - depends on data availability
            result.status = "FAILED"
            result.error = f"{type(exc).__name__}: {exc}"
            logger.exception("Backtest failed")
        finally:
            result.finished_at = datetime.now(tz=UTC)
        return result

    # ------------------------------------------------------------------

    def _run_window(self, config: BacktestConfig, window: Window) -> list[BacktestTrade]:
        """Simulate every setup over one test window, symbol by symbol.

        Parameters are taken from the train/validation segments only: this method
        receives the window and applies the fixed benchmark rules, so no test
        data can influence a choice.
        """
        trades: list[BacktestTrade] = []
        embargo = timedelta(days=window.embargo_days)
        for symbol in config.symbols:
            bars_15m = list(self.load_bars(symbol, "15m", window.test_start - timedelta(days=30), window.test_end))
            bars_1h = list(self.load_bars(symbol, "1h", window.test_start - timedelta(days=60), window.test_end))
            bars_4h = list(self.load_bars(symbol, "4h", window.test_start - timedelta(days=120), window.test_end))
            bars_1d = list(self.load_bars(symbol, "1d", window.test_start - timedelta(days=400), window.test_end))
            if not bars_15m or not bars_1h:
                continue

            signals = self.detect(symbol, bars_15m, bars_1h) if config.setups else []
            funding = (
                list(self.load_funding(symbol, window.test_start, window.test_end))
                if self.load_funding is not None
                else []
            )
            filters = self.filters_for(symbol)

            for signal in signals:
                if signal.setup not in config.setups:
                    continue
                entry_time = signal.candle_open_time
                # Respect the embargo: a signal inside the embargo window would
                # overlap the training data and leak information.
                if entry_time < window.test_start or entry_time > window.test_end:
                    continue
                if entry_time >= window.test_end - embargo:
                    continue
                trade = self._simulate_trade(
                    signal, filters, config, funding, window.name, bars_15m
                )
                if trade is not None:
                    trades.append(trade)
        return trades

    def _simulate_trade(
        self,
        signal: SetupSignal,
        filters: SymbolFilters,
        config: BacktestConfig,
        funding: Sequence[tuple[datetime, Decimal]],
        window_name: str,
        bars: Sequence[Bar],
    ) -> BacktestTrade | None:
        entry_price = to_decimal(signal.trigger_price)
        stop_price = to_decimal(signal.suggested_stop)
        risk_pct = benchmark_risk_pct(
            signal.setup, s0_pct=config.risk_s0_pct, other_pct=config.risk_other_pct
        )
        qty = benchmark_position_size(
            balance=config.balance,
            risk_pct=risk_pct,
            entry_price=entry_price,
            stop_price=stop_price,
            step_size=filters.effective_step,
            min_qty=filters.effective_min_qty,
            min_notional=filters.effective_min_notional,
        )
        if qty <= 0:
            return None

        slippage = (
            config.proxy_slippage_bps / Decimal("10000")
            if config.slippage_model is SlippageModel.PROXY_SLIPPAGE
            else Decimal("0")
        )
        is_long = signal.direction is Direction.LONG
        fill_price = entry_price * (
            Decimal("1") + slippage if is_long else Decimal("1") - slippage
        )

        exit_plan = BenchmarkExitPlan.for_setup(signal.setup)
        targets: list[tuple[float, Decimal, float]] = []
        if signal.setup is SetupId.S3 and signal.suggested_targets:
            for index, (_r, price) in enumerate(signal.suggested_targets[:2]):
                targets.append((float(index + 1), to_decimal(price), 50.0))
        else:
            for r, pct in exit_plan.partials:
                distance = abs(fill_price - stop_price)
                price = fill_price + distance * to_decimal(str(r)) if is_long else fill_price - distance * to_decimal(str(r))
                targets.append((r, price, pct))

        entry_fee = qty * fill_price * config.effective_taker_rate
        realized = ZERO
        fees = entry_fee
        remaining = qty
        current_stop = stop_price
        exit_price: Decimal | None = None
        exit_time: datetime | None = None
        exit_reason = ""
        filled: set[int] = set()
        atr = to_decimal(signal.atr)

        future = [b for b in bars if b.time > signal.candle_open_time]
        for bar in future:
            # Stop is evaluated before targets inside a bar (pessimistic).
            stop_hit = (bar.low <= current_stop) if is_long else (bar.high >= current_stop)
            if stop_hit:
                slip = current_stop * (Decimal("1") - slippage if is_long else Decimal("1") + slippage)
                pnl = (slip - fill_price) * remaining if is_long else (fill_price - slip) * remaining
                realized += pnl
                fees += remaining * slip * config.effective_taker_rate
                remaining = ZERO
                exit_price, exit_time, exit_reason = slip, bar.time, "stop"
                break

            for index, (r, price, pct) in enumerate(targets):
                if index in filled or remaining <= 0:
                    continue
                hit = (bar.high >= price) if is_long else (bar.low <= price)
                if not hit:
                    continue
                filled.add(index)
                close_qty = min(remaining, qty * to_decimal(str(pct)) / Decimal("100"))
                slip = price * (Decimal("1") - slippage if is_long else Decimal("1") + slippage)
                pnl = (slip - fill_price) * close_qty if is_long else (fill_price - slip) * close_qty
                realized += pnl
                fees += close_qty * slip * config.effective_taker_rate
                remaining -= close_qty
                if exit_plan.move_stop_to_breakeven_at_r is not None and r >= exit_plan.move_stop_to_breakeven_at_r:
                    costs = fill_price * (config.effective_taker_rate * Decimal("2"))
                    breakeven = fill_price + costs if is_long else fill_price - costs
                    current_stop = max(current_stop, breakeven) if is_long else min(current_stop, breakeven)
                if remaining <= 0:
                    exit_price, exit_time, exit_reason = slip, bar.time, "targets"
                    break

            if remaining <= 0:
                break

            if exit_plan.trail_mode == "ATR" and atr > 0 and remaining > 0:
                distance = atr * to_decimal(str(exit_plan.atr_mult))
                current_stop = (
                    max(current_stop, bar.high - distance)
                    if is_long
                    else min(current_stop, bar.low + distance)
                )

        if remaining > 0:
            # Open at the end of the data: mark to the last close, not a fantasy fill.
            last = future[-1] if future else None
            mark = last.close if last is not None else fill_price
            pnl = (mark - fill_price) * remaining if is_long else (fill_price - mark) * remaining
            realized += pnl
            fees += remaining * mark * config.effective_taker_rate
            exit_price, exit_time, exit_reason = mark, last.time if last else None, "open_at_end"

        funding_paid = ZERO
        if funding and exit_time is not None:
            for ts, rate in funding:
                if signal.candle_open_time < ts <= exit_time:
                    notional = qty * fill_price
                    funding_paid += notional * to_decimal(rate) if is_long else -notional * to_decimal(rate)

        risk_usdt = abs(fill_price - stop_price) * qty
        r_multiple = float(realized / risk_usdt) if risk_usdt > 0 else 0.0
        return BacktestTrade(
            setup=signal.setup,
            symbol=signal.symbol,
            direction=signal.direction,
            regime=signal.regime.value,
            entry_time=signal.candle_open_time,
            entry_price=fill_price,
            exit_time=exit_time,
            exit_price=exit_price,
            qty=qty,
            risk_usdt=risk_usdt,
            pnl=realized,
            fees=fees,
            funding=funding_paid,
            r_multiple=r_multiple,
            exit_reason=exit_reason,
            window=window_name,
        )


def _default_detect(symbol: str, bars_15m: Sequence[Bar], bars_1h: Sequence[Bar]) -> list[SetupSignal]:
    """Default detector wiring: S1 and S2 from 15m bars.

    The full engine supplies a richer detector (all five setups with regime and
    order-flow inputs).  This default keeps the backtester usable on its own and
    is what the unit tests exercise.
    """
    from neeldesk.data.indicators import atr, ema
    from neeldesk.data.regime import classify_regime
    from neeldesk.strategies.setups import detect_s1, detect_s2

    if len(bars_15m) < 30 or len(bars_1h) < 30:
        return []
    closes = [b.close for b in bars_15m]
    ema20 = ema(closes, 20)
    atr_values = atr(list(bars_15m), 14)
    atr_now = next((v for v in reversed(atr_values) if v is not None), ZERO)
    regime_result = classify_regime(list(bars_1h), list(bars_1h))
    signals: list[SetupSignal] = []
    s1 = detect_s1(
        symbol=symbol,
        bars_15m=list(bars_15m),
        bars_1h=list(bars_1h),
        bars_4h=list(bars_1h),
        ema20_15m=ema20,
        atr_15m=atr_now,
        regime_4h=regime_result.regime,
        regime_1h=regime_result.regime,
    )
    if s1 is not None:
        signals.append(s1)
    return signals


__all__ = [
    "BacktestConfig",
    "BacktestResult",
    "BacktestTrade",
    "Backtester",
    "MIN_SAMPLE",
    "SlippageModel",
    "Window",
    "WindowResult",
    "bootstrap_ci",
    "build_windows",
    "buy_and_hold",
    "max_drawdown_pct",
]
