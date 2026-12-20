"""Code-only shadow book.

Spec section 9: *"Code-only shadow book: the benchmark rules of section 6 without
AI.  Compare with the AI book, after costs including AI cost.  Show clearly
whether the agents add value."*

Spec section 6: the benchmark trades on its own ``BENCHMARK_BALANCE`` (default
10,000 USDT) with a fixed risk per trade — 0.2% for S0, 0.5% for S1–S4 — because
those sizes fall below the exchange minimum on a 20 USDT book.  Comparisons with
the AI book are therefore made in **percent and R, never in USDT**.

The shadow book is deliberately literal: it follows the setup's own direction, it
applies the benchmark exit ladder without discretion, and it never consults the
AI.  That is what makes it a fair control.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from neeldesk.config import Direction, SetupId
from neeldesk.exchange.models import SymbolFilters
from neeldesk.money import ZERO, round_step_down, to_decimal
from neeldesk.strategies.setups import (
    Bar,
    BenchmarkExitPlan,
    SetupSignal,
    benchmark_position_size,
    benchmark_risk_pct,
)

logger = logging.getLogger("neeldesk.strategies.benchmark")


@dataclass(slots=True)
class ShadowPosition:
    """One open benchmark position."""

    trade_id: str
    setup: SetupId
    symbol: str
    direction: Direction
    qty: Decimal
    entry_price: Decimal
    initial_stop: Decimal
    stop_price: Decimal
    risk_usdt: Decimal
    exit_plan: BenchmarkExitPlan
    targets: list[tuple[float, Decimal, float]] = field(default_factory=list)
    opened_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    fees_paid: Decimal = ZERO
    funding_paid: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    closed_pct: float = 0.0
    #: Indices into ``targets`` that have already been filled.  Without this a
    #: later bar that is still above an earlier target would re-fill it, silently
    #: closing far more of the position than the benchmark rules allow.
    filled_targets: set[int] = field(default_factory=set)
    trail_anchor: Decimal = ZERO
    atr_at_entry: Decimal = ZERO
    regime: str = "UNKNOWN"

    @property
    def risk_per_unit(self) -> Decimal:
        return abs(self.entry_price - self.initial_stop)

    @property
    def remaining_qty(self) -> Decimal:
        return self.qty

    def unrealized(self, mark: Decimal) -> Decimal:
        if self.direction is Direction.LONG:
            return (mark - self.entry_price) * self.qty
        return (self.entry_price - mark) * self.qty

    def r_multiple(self, mark: Decimal) -> float:
        if self.risk_per_unit <= 0:
            return 0.0
        return float(self.unrealized(mark) / (self.risk_per_unit * self.qty))

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "setup": self.setup.value,
            "symbol": self.symbol,
            "direction": self.direction.value,
            "qty": str(self.qty),
            "entry_price": str(self.entry_price),
            "stop_price": str(self.stop_price),
            "initial_stop": str(self.initial_stop),
            "risk_usdt": str(self.risk_usdt),
            "targets": [[r, str(p), pct] for r, p, pct in self.targets],
            "opened_at": self.opened_at.isoformat(),
            "fees_paid": str(self.fees_paid),
            "funding_paid": str(self.funding_paid),
            "realized_pnl": str(self.realized_pnl),
            "closed_pct": self.closed_pct,
            "regime": self.regime,
        }


@dataclass(slots=True)
class ShadowTrade:
    """A completed benchmark trade, kept for the performance comparison."""

    trade_id: str
    setup: SetupId
    symbol: str
    direction: Direction
    regime: str
    qty: Decimal
    entry_time: datetime
    entry_price: Decimal
    initial_stop: Decimal
    exit_time: datetime | None = None
    exit_price: Decimal | None = None
    realized_pnl: Decimal = ZERO
    fees: Decimal = ZERO
    funding: Decimal = ZERO
    r_multiple: float = 0.0
    exit_reason: str = ""
    state: str = "OPEN"

    @property
    def net_pnl(self) -> Decimal:
        return self.realized_pnl - self.fees - self.funding

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "setup": self.setup.value,
            "symbol": self.symbol,
            "direction": self.direction.value,
            "regime": self.regime,
            "qty": str(self.qty),
            "entry_time": self.entry_time.isoformat(),
            "entry_price": str(self.entry_price),
            "initial_stop": str(self.initial_stop),
            "exit_time": self.exit_time.isoformat() if self.exit_time else None,
            "exit_price": str(self.exit_price) if self.exit_price else None,
            "realized_pnl": str(self.realized_pnl),
            "fees": str(self.fees),
            "funding": str(self.funding),
            "net_pnl": str(self.net_pnl),
            "r_multiple": self.r_multiple,
            "exit_reason": self.exit_reason,
            "state": self.state,
        }


@dataclass(slots=True)
class ShadowStats:
    """Aggregate benchmark statistics with explicit sample-size gating."""

    trades: int = 0
    wins: int = 0
    losses: int = 0
    gross_profit: Decimal = ZERO
    gross_loss: Decimal = ZERO
    fees: Decimal = ZERO
    funding: Decimal = ZERO
    net_pnl: Decimal = ZERO
    r_sum: float = 0.0
    equity: Decimal = ZERO
    peak_equity: Decimal = ZERO
    max_drawdown_pct: float = 0.0

    #: Spec section 12: statistics read "n/a" until there are >= 30 closed trades.
    MIN_SAMPLE = 30

    @property
    def sample_size_ok(self) -> bool:
        return self.trades >= self.MIN_SAMPLE

    @property
    def win_rate(self) -> float | None:
        if not self.sample_size_ok:
            return None
        return self.wins / self.trades if self.trades else None

    @property
    def expectancy_r(self) -> float | None:
        if not self.sample_size_ok:
            return None
        return self.r_sum / self.trades if self.trades else None

    @property
    def profit_factor(self) -> float | None:
        if not self.sample_size_ok:
            return None
        if self.gross_loss == 0:
            return None if self.gross_profit == 0 else float("inf")
        return float(self.gross_profit / self.gross_loss)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trades": self.trades,
            "wins": self.wins,
            "losses": self.losses,
            "sample_size_ok": self.sample_size_ok,
            "min_sample": self.MIN_SAMPLE,
            "net_pnl": format(self.net_pnl, "f"),
            "fees": format(self.fees, "f"),
            "funding": format(self.funding, "f"),
            "gross_profit": format(self.gross_profit, "f"),
            "gross_loss": format(self.gross_loss, "f"),
            "equity": format(self.equity, "f"),
            "max_drawdown_pct": self.max_drawdown_pct,
            "win_rate": self.win_rate,
            "expectancy_r": self.expectancy_r,
            "profit_factor": self.profit_factor,
        }


class ShadowBook:
    """The code-only benchmark book."""

    def __init__(
        self,
        *,
        balance: Decimal = Decimal("10000"),
        risk_s0_pct: Decimal = Decimal("0.20"),
        risk_other_pct: Decimal = Decimal("0.50"),
        maker_fee_rate: Decimal = Decimal("0.0002"),
        taker_fee_rate: Decimal = Decimal("0.0005"),
    ) -> None:
        self.start_balance = to_decimal(balance)
        self.balance = to_decimal(balance)
        self.risk_s0_pct = to_decimal(risk_s0_pct)
        self.risk_other_pct = to_decimal(risk_other_pct)
        self.maker_fee_rate = to_decimal(maker_fee_rate)
        self.taker_fee_rate = to_decimal(taker_fee_rate)
        self.open: dict[str, ShadowPosition] = {}
        self.closed: list[ShadowTrade] = []
        self.skipped: list[dict[str, Any]] = []
        self._seq = 0

    # ------------------------------------------------------------------
    # Entry
    # ------------------------------------------------------------------

    def try_enter(
        self,
        signal: SetupSignal,
        *,
        filters: SymbolFilters,
        atr: Decimal = ZERO,
        mark_price: Decimal | None = None,
    ) -> ShadowTrade | None:
        """Enter the benchmark trade for ``signal``, or record why it was skipped.

        A size below the exchange minimum means the benchmark **skips** the trade.
        It never rounds up, for the same reason the AI book never does (spec 8.1).
        """
        if signal.symbol in self.open:
            self.skipped.append(
                {"symbol": signal.symbol, "setup": signal.setup.value, "reason": "already open"}
            )
            return None

        entry_price = to_decimal(mark_price) if mark_price is not None else signal.trigger_price
        stop_price = to_decimal(signal.suggested_stop)
        risk_pct = benchmark_risk_pct(
            signal.setup, s0_pct=self.risk_s0_pct, other_pct=self.risk_other_pct
        )
        qty = benchmark_position_size(
            balance=self.balance,
            risk_pct=risk_pct,
            entry_price=entry_price,
            stop_price=stop_price,
            step_size=filters.effective_step,
            min_qty=filters.effective_min_qty,
            min_notional=filters.effective_min_notional,
        )
        if qty <= 0:
            self.skipped.append(
                {
                    "symbol": signal.symbol,
                    "setup": signal.setup.value,
                    "reason": (
                        "computed size is below the exchange minimum; the benchmark skips "
                        "rather than rounding up"
                    ),
                    "risk_pct": str(risk_pct),
                    "entry_price": str(entry_price),
                    "stop_price": str(stop_price),
                }
            )
            return None

        self._seq += 1
        trade_id = f"shadow_{self._seq:06d}"
        exit_plan = BenchmarkExitPlan.for_setup(signal.setup)
        risk_usdt = abs(entry_price - stop_price) * qty

        targets: list[tuple[float, Decimal, float]] = []
        if signal.setup is SetupId.S3 and signal.suggested_targets:
            # S3's benchmark exits are structural, not R multiples: 50% at the
            # range midpoint and 50% just inside the far edge.
            for idx, (_r, price) in enumerate(signal.suggested_targets[:2]):
                targets.append((float(idx + 1), to_decimal(price), 50.0))
        else:
            for r, pct in exit_plan.partials:
                price = (
                    entry_price + (entry_price - stop_price) * to_decimal(str(r))
                    if signal.direction is Direction.LONG
                    else entry_price - (stop_price - entry_price) * to_decimal(str(r))
                )
                targets.append((r, price, pct))

        position = ShadowPosition(
            trade_id=trade_id,
            setup=signal.setup,
            symbol=signal.symbol,
            direction=signal.direction,
            qty=qty,
            entry_price=entry_price,
            initial_stop=stop_price,
            stop_price=stop_price,
            risk_usdt=risk_usdt,
            exit_plan=exit_plan,
            targets=targets,
            regime=signal.regime.value,
            atr_at_entry=to_decimal(atr),
            trail_anchor=entry_price,
        )
        entry_fee = qty * entry_price * self.taker_fee_rate
        position.fees_paid += entry_fee
        self.balance -= entry_fee
        self.open[signal.symbol] = position

        trade = ShadowTrade(
            trade_id=trade_id,
            setup=signal.setup,
            symbol=signal.symbol,
            direction=signal.direction,
            regime=signal.regime.value,
            qty=qty,
            entry_time=signal.candle_open_time,
            entry_price=entry_price,
            initial_stop=stop_price,
            fees=entry_fee,
            state="OPEN",
        )
        return trade

    # ------------------------------------------------------------------
    # Management
    # ------------------------------------------------------------------

    def on_mark(
        self,
        symbol: str,
        *,
        mark_price: Decimal,
        high: Decimal | None = None,
        low: Decimal | None = None,
        at: datetime | None = None,
    ) -> ShadowTrade | None:
        """Apply the benchmark exit ladder at the current price.

        Order of checks inside one bar is deliberately conservative: the stop is
        evaluated **before** the targets, so a bar that touches both is counted as
        a loss.  Assuming the favourable outcome when both are possible is the
        classic way a backtest lies.
        """
        position = self.open.get(symbol)
        if position is None:
            return None
        mark = to_decimal(mark_price)
        bar_high = to_decimal(high) if high is not None else mark
        bar_low = to_decimal(low) if low is not None else mark
        now = at or datetime.now(tz=UTC)
        is_long = position.direction is Direction.LONG

        # 1. Stop first (pessimistic when a bar spans both).
        stop_hit = (bar_low <= position.stop_price) if is_long else (bar_high >= position.stop_price)
        if stop_hit:
            return self._close(position, position.stop_price, "stop", now, remaining=True)

        # 2. Targets, in order.  Each target fills at most once.
        for index, (r, price, pct) in enumerate(position.targets):
            if index in position.filled_targets:
                continue
            if position.closed_pct >= 100.0 or position.qty <= 0:
                break
            hit = (bar_high >= price) if is_long else (bar_low <= price)
            if not hit:
                continue
            position.filled_targets.add(index)
            self._partial(position, price, pct, now)
            if position.exit_plan.move_stop_to_breakeven_at_r is not None and r >= (
                position.exit_plan.move_stop_to_breakeven_at_r
            ):
                # Move the stop to entry plus costs (spec section 6).
                costs = position.entry_price * (self.taker_fee_rate * Decimal("2"))
                breakeven = (
                    position.entry_price + costs if is_long else position.entry_price - costs
                )
                if is_long:
                    position.stop_price = max(position.stop_price, breakeven)
                else:
                    position.stop_price = min(position.stop_price, breakeven)
            if position.qty <= 0:
                return self._finalize(position, price, "targets", now)

        # 3. ATR trail for the remainder.
        if position.exit_plan.trail_mode == "ATR" and position.atr_at_entry > 0 and position.qty > 0:
            distance = position.atr_at_entry * to_decimal(str(position.exit_plan.atr_mult))
            if is_long:
                candidate = bar_high - distance
                position.stop_price = max(position.stop_price, candidate)
            else:
                candidate = bar_low + distance
                position.stop_price = min(position.stop_price, candidate)

        # 4. S0 trailing channel: the stop never moves down.
        if position.exit_plan.trail_mode == "CHANNEL" and position.qty > 0:
            if is_long:
                position.stop_price = max(position.stop_price, bar_low)
            else:
                position.stop_price = min(position.stop_price, bar_high)

        return None

    def apply_funding(self, symbol: str, *, funding_rate: Decimal, mark_price: Decimal) -> Decimal:
        position = self.open.get(symbol)
        if position is None:
            return ZERO
        notional = position.qty * to_decimal(mark_price)
        rate = to_decimal(funding_rate)
        payment = notional * rate if position.direction is Direction.LONG else -notional * rate
        position.funding_paid += payment
        self.balance -= payment
        return payment

    def force_close(self, symbol: str, *, price: Decimal, reason: str = "forced") -> ShadowTrade | None:
        position = self.open.get(symbol)
        if position is None:
            return None
        return self._close(position, to_decimal(price), reason, datetime.now(tz=UTC), remaining=True)

    # ------------------------------------------------------------------
    # Statistics
    # ------------------------------------------------------------------

    def stats(self) -> ShadowStats:
        stats = ShadowStats()
        equity = self.start_balance
        peak = self.start_balance
        max_dd = 0.0
        for trade in self.closed:
            stats.trades += 1
            stats.fees += trade.fees
            stats.funding += trade.funding
            stats.r_sum += trade.r_multiple
            if trade.realized_pnl > 0:
                stats.wins += 1
                stats.gross_profit += trade.realized_pnl
            elif trade.realized_pnl < 0:
                stats.losses += 1
                stats.gross_loss += abs(trade.realized_pnl)
            equity += trade.net_pnl
            peak = max(peak, equity)
            if peak > 0:
                max_dd = max(max_dd, float((peak - equity) / peak * Decimal("100")))
        stats.equity = equity
        stats.peak_equity = peak
        stats.net_pnl = equity - self.start_balance
        stats.max_drawdown_pct = max_dd
        return stats

    def to_dict(self) -> dict[str, Any]:
        return {
            "balance": format(self.balance, "f"),
            "start_balance": format(self.start_balance, "f"),
            "open_positions": [p.to_dict() for p in self.open.values()],
            "closed_trades": [t.to_dict() for t in self.closed],
            "skipped": self.skipped[-50:],
            "stats": self.stats().to_dict(),
        }

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _partial(
        self, position: ShadowPosition, price: Decimal, pct: float, at: datetime
    ) -> None:
        close_qty = position.qty * to_decimal(str(pct)) / Decimal("100")
        close_qty = min(close_qty, position.qty)
        if close_qty <= 0:
            return
        pnl = (
            (price - position.entry_price) * close_qty
            if position.direction is Direction.LONG
            else (position.entry_price - price) * close_qty
        )
        fee = close_qty * price * self.taker_fee_rate
        position.realized_pnl += pnl
        position.fees_paid += fee
        self.balance += pnl - fee
        position.qty -= close_qty
        position.closed_pct = min(100.0, position.closed_pct + pct)

    def _close(
        self,
        position: ShadowPosition,
        price: Decimal,
        reason: str,
        at: datetime,
        *,
        remaining: bool,
    ) -> ShadowTrade:
        # Capture the original size before any partial fill mutates it, so the
        # recorded trade reports the size that was actually opened.
        original_qty = position.qty
        if remaining and position.qty > 0:
            self._partial(position, price, 100.0, at)
        trade = ShadowTrade(
            trade_id=position.trade_id,
            setup=position.setup,
            symbol=position.symbol,
            direction=position.direction,
            regime=position.regime,
            qty=original_qty,
            entry_time=position.opened_at,
            entry_price=position.entry_price,
            initial_stop=position.initial_stop,
            exit_time=at,
            exit_price=price,
            realized_pnl=position.realized_pnl,
            fees=position.fees_paid,
            funding=position.funding_paid,
            r_multiple=(
                float(position.realized_pnl / position.risk_usdt)
                if position.risk_usdt > 0
                else 0.0
            ),
            exit_reason=reason,
            state="CLOSED",
        )
        self.closed.append(trade)
        self.open.pop(position.symbol, None)
        return trade

    def _finalize(
        self, position: ShadowPosition, price: Decimal, reason: str, at: datetime
    ) -> ShadowTrade:
        return self._close(position, price, reason, at, remaining=False)


__all__ = ["ShadowBook", "ShadowPosition", "ShadowStats", "ShadowTrade"]
