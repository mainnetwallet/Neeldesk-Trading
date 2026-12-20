"""Account-level risk governor: the gate that sits above every individual plan.

The :class:`~neeldesk.execution.validator.OrderValidator` judges one plan at a time
(geometry, stop, margin, filters).  Nothing judged the *account*: after a bad run the
desk could keep opening positions until the balance was gone.  This module adds that
missing layer, in code and not as an agent's choice:

* **Daily loss limit** - equity down ``max_daily_loss_pct`` from the day's first
  reading (UTC day, unrealised included): no new entries until the next UTC day.
* **Drawdown halt** - equity ``max_drawdown_pct`` below the peak: no new entries for
  ``drawdown_halt_hours``, after which the peak is re-based to the current equity so
  the desk is not locked out forever.
* **Loss-streak pause** - ``max_consecutive_losses`` losing trades in a row (fees
  included): no new entries for ``loss_cooldown_minutes``.
* **Open positions** - at most ``max_open_positions`` per book.
* **Open risk** - the loss-at-stop of all open positions plus the new plan may not
  exceed ``max_open_risk_pct`` of equity.

A limit of ``0`` switches that one check off.  The governor only ever *blocks new
entries*.  It never closes, reduces or touches an open position and never moves a stop:
managing what is already open stays with the Position Manager, the protection layer
and the kill switch.  Every check is per book, so a bad PAPER day does not stop LIVE.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from neeldesk.config import Book

ZERO = Decimal("0")
HUNDRED = Decimal("100")


class RiskCode:
    """Machine-readable block reasons (shown to operators and recorded in rejections)."""

    DAILY_LOSS_LIMIT = "DAILY_LOSS_LIMIT"
    DRAWDOWN_HALT = "DRAWDOWN_HALT"
    LOSS_STREAK_PAUSE = "LOSS_STREAK_PAUSE"
    MAX_OPEN_POSITIONS = "MAX_OPEN_POSITIONS"
    MAX_OPEN_RISK = "MAX_OPEN_RISK"


@dataclass(frozen=True, slots=True)
class RiskLimits:
    """The limits; ``0`` disables the matching check."""

    max_daily_loss_pct: Decimal = Decimal("10")
    max_drawdown_pct: Decimal = Decimal("25")
    drawdown_halt_hours: int = 24
    max_consecutive_losses: int = 4
    loss_cooldown_minutes: int = 60
    max_open_positions: int = 3
    max_open_risk_pct: Decimal = Decimal("6")

    @classmethod
    def from_settings(cls, settings: Any) -> "RiskLimits":
        def dec(name: str, default: str) -> Decimal:
            return Decimal(str(getattr(settings, name, default)))

        def num(name: str, default: int) -> int:
            return int(getattr(settings, name, default))

        return cls(
            max_daily_loss_pct=dec("risk_max_daily_loss_pct", "10"),
            max_drawdown_pct=dec("risk_max_drawdown_pct", "25"),
            drawdown_halt_hours=num("risk_drawdown_halt_hours", 24),
            max_consecutive_losses=num("risk_max_consecutive_losses", 4),
            loss_cooldown_minutes=num("risk_loss_cooldown_minutes", 60),
            max_open_positions=num("risk_max_open_positions", 3),
            max_open_risk_pct=dec("risk_max_open_risk_pct", "6"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_daily_loss_pct": str(self.max_daily_loss_pct),
            "max_drawdown_pct": str(self.max_drawdown_pct),
            "drawdown_halt_hours": self.drawdown_halt_hours,
            "max_consecutive_losses": self.max_consecutive_losses,
            "loss_cooldown_minutes": self.loss_cooldown_minutes,
            "max_open_positions": self.max_open_positions,
            "max_open_risk_pct": str(self.max_open_risk_pct),
        }


@dataclass(frozen=True, slots=True)
class RiskVerdict:
    """The governor's answer for one new entry."""

    allowed: bool
    code: str = ""
    reason: str = ""
    #: When the block lifts, if it lifts by itself.
    until: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "code": self.code,
            "reason": self.reason,
            "until": self.until.isoformat() if self.until else None,
        }


ALLOWED = RiskVerdict(allowed=True)


@dataclass(slots=True)
class _BookRisk:
    day: date | None = None
    day_start_equity: Decimal = ZERO
    equity: Decimal = ZERO
    peak_equity: Decimal = ZERO
    open_positions: int = 0
    open_risk: Decimal = ZERO
    streak: int = 0
    cooldown_until: datetime | None = None
    halt_until: datetime | None = None
    #: realised result (after fees) of the position being worked, by symbol.
    working: dict[str, Decimal] = field(default_factory=dict)
    trades: int = 0
    wins: int = 0


class RiskGovernor:
    """Per-book account risk state and the entry gate.  Not thread-safe (event loop only)."""

    def __init__(self, limits: RiskLimits | None = None) -> None:
        self.limits = limits or RiskLimits()
        self._books: dict[Book, _BookRisk] = {}

    # ------------------------------------------------------------------
    # Feeding it
    # ------------------------------------------------------------------

    def observe(
        self,
        book: Book,
        *,
        equity: Decimal,
        open_positions: int = 0,
        open_risk: Decimal = ZERO,
        now: datetime | None = None,
    ) -> None:
        """Record the book's current equity and exposure (call before every check)."""
        now = _utc(now)
        state = self._books.setdefault(book, _BookRisk())
        if equity <= 0:
            return  # an empty or unreadable book must not look like a fresh day
        today = now.date()
        if state.day != today or state.day_start_equity <= 0:
            state.day = today
            state.day_start_equity = equity
        state.equity = equity
        state.peak_equity = max(state.peak_equity, equity)
        state.open_positions = max(0, int(open_positions))
        state.open_risk = max(ZERO, open_risk)
        self._maybe_trip_drawdown(state, now)
        # The halt lifts by itself: re-base the peak so the desk is not locked out forever.
        if state.halt_until is not None and now >= state.halt_until:
            state.halt_until = None
            state.peak_equity = equity

    def record_fill(
        self,
        book: Book,
        symbol: str,
        *,
        realized_pnl: Decimal,
        fee: Decimal,
        position_flat: bool,
        now: datetime | None = None,
    ) -> None:
        """Add one fill to the position being worked; when it is flat the trade is scored.

        Entry fills carry ``realized_pnl == 0`` and a fee, so a trade's result includes
        every fee it paid.  Partial exits are summed with the final exit.
        """
        now = _utc(now)
        state = self._books.setdefault(book, _BookRisk())
        state.working[symbol] = state.working.get(symbol, ZERO) + realized_pnl - fee
        if not position_flat:
            return
        net = state.working.pop(symbol, ZERO)
        state.trades += 1
        if net < 0:
            state.streak += 1
            limit = self.limits.max_consecutive_losses
            if limit > 0 and state.streak >= limit:
                state.cooldown_until = now + timedelta(minutes=self.limits.loss_cooldown_minutes)
                state.streak = 0
        else:
            state.wins += 1
            state.streak = 0

    # ------------------------------------------------------------------
    # The gate
    # ------------------------------------------------------------------

    def check_entry(
        self,
        book: Book,
        *,
        plan_risk: Decimal = ZERO,
        now: datetime | None = None,
    ) -> RiskVerdict:
        """May ``book`` open one more position right now?  Pure read; changes nothing."""
        now = _utc(now)
        state = self._books.get(book)
        if state is None or state.equity <= 0:
            return ALLOWED  # nothing observed yet: the per-plan validator still applies
        limits = self.limits

        if limits.max_daily_loss_pct > 0 and state.day_start_equity > 0:
            lost = (state.day_start_equity - state.equity) / state.day_start_equity * HUNDRED
            if lost >= limits.max_daily_loss_pct:
                tomorrow = datetime.combine(
                    (state.day or now.date()) + timedelta(days=1), datetime.min.time(), tzinfo=UTC
                )
                return RiskVerdict(
                    False,
                    RiskCode.DAILY_LOSS_LIMIT,
                    f"{book.value} is down {lost:.2f}% today (limit {limits.max_daily_loss_pct}%); "
                    "no new entries until the next UTC day.",
                    tomorrow,
                )

        if state.halt_until is not None and now < state.halt_until:
            dd = self._drawdown_pct(state)
            return RiskVerdict(
                False,
                RiskCode.DRAWDOWN_HALT,
                f"{book.value} hit the drawdown limit ({limits.max_drawdown_pct}% below its peak, "
                f"now {dd:.2f}%); new entries are halted until {state.halt_until:%Y-%m-%d %H:%M} UTC.",
                state.halt_until,
            )

        if state.cooldown_until is not None and now < state.cooldown_until:
            return RiskVerdict(
                False,
                RiskCode.LOSS_STREAK_PAUSE,
                f"{limits.max_consecutive_losses} losing trades in a row on {book.value}; "
                f"paused until {state.cooldown_until:%H:%M} UTC.",
                state.cooldown_until,
            )

        if limits.max_open_positions > 0 and state.open_positions >= limits.max_open_positions:
            return RiskVerdict(
                False,
                RiskCode.MAX_OPEN_POSITIONS,
                f"{book.value} already holds {state.open_positions} open position(s) "
                f"(limit {limits.max_open_positions}).",
            )

        if limits.max_open_risk_pct > 0:
            total = (state.open_risk + max(ZERO, plan_risk)) / state.equity * HUNDRED
            if total > limits.max_open_risk_pct:
                return RiskVerdict(
                    False,
                    RiskCode.MAX_OPEN_RISK,
                    f"open risk would be {total:.2f}% of equity with this plan "
                    f"(limit {limits.max_open_risk_pct}%).",
                )
        return ALLOWED

    # ------------------------------------------------------------------
    # Reading it
    # ------------------------------------------------------------------

    def snapshot(self, now: datetime | None = None) -> dict[str, Any]:
        now = _utc(now)
        books: dict[str, Any] = {}
        for book, state in self._books.items():
            verdict = self.check_entry(book, now=now)
            day_pnl_pct = (
                float((state.equity - state.day_start_equity) / state.day_start_equity * HUNDRED)
                if state.day_start_equity > 0
                else 0.0
            )
            books[book.value] = {
                "entries_allowed": verdict.allowed,
                "block": None if verdict.allowed else verdict.to_dict(),
                "day_pnl_pct": round(day_pnl_pct, 4),
                "drawdown_pct": round(self._drawdown_pct(state), 4),
                "consecutive_losses": state.streak,
                "open_positions": state.open_positions,
                "open_risk": format(state.open_risk, "f"),
                "trades_scored": state.trades,
                "wins": state.wins,
            }
        return {"limits": self.limits.to_dict(), "books": books}

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _drawdown_pct(state: _BookRisk) -> float:
        if state.peak_equity <= 0:
            return 0.0
        return float((state.peak_equity - state.equity) / state.peak_equity * HUNDRED)

    def _maybe_trip_drawdown(self, state: _BookRisk, now: datetime) -> None:
        limit = self.limits.max_drawdown_pct
        if limit <= 0 or state.halt_until is not None or state.peak_equity <= 0:
            return
        drawdown = (state.peak_equity - state.equity) / state.peak_equity * HUNDRED
        if drawdown >= limit:
            state.halt_until = now + timedelta(hours=max(1, self.limits.drawdown_halt_hours))


def _utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(tz=UTC)
    return now if now.tzinfo else now.replace(tzinfo=UTC)


__all__ = ["ALLOWED", "RiskCode", "RiskGovernor", "RiskLimits", "RiskVerdict"]
