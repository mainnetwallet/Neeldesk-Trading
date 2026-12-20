"""Account-level risk governor: limits, loss streak, auto-lift, and the entry gate."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from neeldesk.config import Book, Settings
from neeldesk.engine.loop import FastLoop
from neeldesk.execution.risk_governor import RiskCode, RiskGovernor, RiskLimits
from neeldesk.execution.state_machine import PlanState
from tests.test_engine_loop import loop, plan_payload, price_event  # noqa: F401  (fixture reuse)

D = Decimal
T0 = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)


def governor(**limits) -> RiskGovernor:
    return RiskGovernor(RiskLimits(**limits))


def close_trade(g: RiskGovernor, pnl: str, *, at: datetime = T0, fee: str = "0", symbol: str = "AUSDT") -> None:
    g.record_fill(Book.PAPER, symbol, realized_pnl=D(pnl), fee=D(fee), position_flat=True, now=at)


def test_a_fresh_book_is_allowed() -> None:
    g = governor()
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    assert g.check_entry(Book.PAPER, now=T0).allowed


def test_nothing_observed_means_the_governor_stays_out_of_the_way() -> None:
    assert governor().check_entry(Book.PAPER, now=T0).allowed


def test_daily_loss_limit_blocks_until_the_next_utc_day() -> None:
    g = governor(max_daily_loss_pct=D("10"))
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    g.observe(Book.PAPER, equity=D("89"), now=T0 + timedelta(hours=1))
    verdict = g.check_entry(Book.PAPER, now=T0 + timedelta(hours=1))
    assert not verdict.allowed and verdict.code == RiskCode.DAILY_LOSS_LIMIT
    assert verdict.until == datetime(2026, 12, 22, tzinfo=UTC)

    next_day = T0 + timedelta(days=1)
    g.observe(Book.PAPER, equity=D("89"), now=next_day)
    assert g.check_entry(Book.PAPER, now=next_day).allowed, "a new day starts from the new equity"


def test_a_loss_below_the_daily_limit_is_allowed() -> None:
    g = governor(max_daily_loss_pct=D("10"))
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    g.observe(Book.PAPER, equity=D("92"), now=T0)
    assert g.check_entry(Book.PAPER, now=T0).allowed


def test_drawdown_halt_lifts_itself_and_rebases_the_peak() -> None:
    g = governor(max_daily_loss_pct=D("0"), max_drawdown_pct=D("25"), drawdown_halt_hours=24)
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    g.observe(Book.PAPER, equity=D("70"), now=T0 + timedelta(hours=1))
    verdict = g.check_entry(Book.PAPER, now=T0 + timedelta(hours=2))
    assert not verdict.allowed and verdict.code == RiskCode.DRAWDOWN_HALT

    later = T0 + timedelta(hours=26)
    g.observe(Book.PAPER, equity=D("70"), now=later)
    assert g.check_entry(Book.PAPER, now=later).allowed
    snap = g.snapshot(now=later)["books"]["PAPER"]
    assert snap["drawdown_pct"] == 0.0, "the peak is re-based, not remembered forever"


def test_loss_streak_pauses_entries_then_resets() -> None:
    g = governor(max_consecutive_losses=3, loss_cooldown_minutes=60)
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    for _ in range(2):
        close_trade(g, "-1")
    assert g.check_entry(Book.PAPER, now=T0).allowed
    close_trade(g, "-1")
    verdict = g.check_entry(Book.PAPER, now=T0 + timedelta(minutes=5))
    assert not verdict.allowed and verdict.code == RiskCode.LOSS_STREAK_PAUSE
    assert g.check_entry(Book.PAPER, now=T0 + timedelta(minutes=61)).allowed
    assert g.snapshot(now=T0)["books"]["PAPER"]["consecutive_losses"] == 0


def test_a_win_resets_the_streak() -> None:
    g = governor(max_consecutive_losses=3)
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    close_trade(g, "-1")
    close_trade(g, "-1")
    close_trade(g, "2")
    close_trade(g, "-1")
    assert g.check_entry(Book.PAPER, now=T0).allowed


def test_fees_turn_a_small_win_into_a_loss() -> None:
    g = governor(max_consecutive_losses=1, loss_cooldown_minutes=30)
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    close_trade(g, "0.05", fee="0.10")
    assert g.check_entry(Book.PAPER, now=T0).code == RiskCode.LOSS_STREAK_PAUSE


def test_partial_exits_and_the_entry_fee_are_scored_as_one_trade() -> None:
    g = governor(max_consecutive_losses=1)
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    g.record_fill(Book.PAPER, "AUSDT", realized_pnl=D("0"), fee=D("0.2"), position_flat=False, now=T0)
    g.record_fill(Book.PAPER, "AUSDT", realized_pnl=D("1.0"), fee=D("0.1"), position_flat=False, now=T0)
    assert g.check_entry(Book.PAPER, now=T0).allowed, "a position that is still open is not scored yet"
    g.record_fill(Book.PAPER, "AUSDT", realized_pnl=D("-0.5"), fee=D("0.1"), position_flat=True, now=T0)
    assert g.snapshot(now=T0)["books"]["PAPER"]["wins"] == 1, "+1.0 -0.5 minus 0.4 of fees is a win"
    assert g.check_entry(Book.PAPER, now=T0).allowed


def test_max_open_positions() -> None:
    g = governor(max_open_positions=2)
    g.observe(Book.PAPER, equity=D("100"), open_positions=1, now=T0)
    assert g.check_entry(Book.PAPER, now=T0).allowed
    g.observe(Book.PAPER, equity=D("100"), open_positions=2, now=T0)
    assert g.check_entry(Book.PAPER, now=T0).code == RiskCode.MAX_OPEN_POSITIONS


def test_max_open_risk_counts_the_new_plan() -> None:
    g = governor(max_open_risk_pct=D("6"))
    g.observe(Book.PAPER, equity=D("100"), open_positions=1, open_risk=D("4"), now=T0)
    assert g.check_entry(Book.PAPER, plan_risk=D("2"), now=T0).allowed
    verdict = g.check_entry(Book.PAPER, plan_risk=D("2.5"), now=T0)
    assert not verdict.allowed and verdict.code == RiskCode.MAX_OPEN_RISK


def test_zero_switches_every_check_off() -> None:
    g = governor(
        max_daily_loss_pct=D("0"), max_drawdown_pct=D("0"), max_consecutive_losses=0,
        max_open_positions=0, max_open_risk_pct=D("0"),
    )
    g.observe(Book.PAPER, equity=D("100"), open_positions=50, open_risk=D("90"), now=T0)
    g.observe(Book.PAPER, equity=D("30"), open_positions=50, open_risk=D("90"), now=T0)
    for _ in range(10):
        close_trade(g, "-5")
    assert g.check_entry(Book.PAPER, plan_risk=D("50"), now=T0).allowed


def test_books_are_independent() -> None:
    g = governor(max_daily_loss_pct=D("10"))
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    g.observe(Book.PAPER, equity=D("80"), now=T0)
    g.observe(Book.LIVE, equity=D("100"), now=T0)
    assert not g.check_entry(Book.PAPER, now=T0).allowed
    assert g.check_entry(Book.LIVE, now=T0).allowed


def test_an_unreadable_zero_equity_does_not_look_like_a_fresh_day() -> None:
    g = governor(max_daily_loss_pct=D("10"))
    g.observe(Book.PAPER, equity=D("100"), now=T0)
    g.observe(Book.PAPER, equity=D("0"), now=T0)
    g.observe(Book.PAPER, equity=D("85"), now=T0)
    assert g.check_entry(Book.PAPER, now=T0).code == RiskCode.DAILY_LOSS_LIMIT


def test_limits_come_from_settings(settings: Settings) -> None:
    limits = RiskLimits.from_settings(settings)
    assert limits.max_open_positions == 3 and limits.max_daily_loss_pct == D("10")


# --- the gate in the fast loop -------------------------------------------------


async def test_loop_rejects_an_entry_when_the_daily_loss_limit_is_hit(loop: FastLoop) -> None:  # noqa: F811
    loop.risk = governor(max_daily_loss_pct=D("5"))
    # Seed a day that started at 120 while the book is now at 100 (about -17%).
    loop.risk.observe(Book.PAPER, equity=D("120"))
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    assert plan.state is PlanState.ARMED, "a blocked entry stays unfilled"
    assert loop.stats.entries_placed == 0 and loop.stats.entries_rejected == 1
    assert await loop.executors[Book.PAPER].position_for("TESTUSDT") is None
    assert loop.snapshot()["risk"]["books"]["PAPER"]["entries_allowed"] is False


async def test_loop_enters_normally_inside_the_limits(loop: FastLoop) -> None:  # noqa: F811
    loop.risk = governor(max_open_risk_pct=D("50"))
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    assert plan.state is PlanState.OPEN and loop.stats.entries_placed == 1


async def test_loop_blocks_an_entry_that_would_exceed_the_open_risk_cap(loop: FastLoop) -> None:  # noqa: F811
    # 20% margin x 10 leverage of 100 equity is a 200 notional; a 2% stop is about 4 of risk.
    loop.risk = governor(max_open_risk_pct=D("3"))
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    assert plan.state is PlanState.ARMED and loop.stats.entries_placed == 0


async def test_entries_blocked_only_when_every_enabled_book_is_blocked(loop: FastLoop) -> None:  # noqa: F811
    loop.risk = governor(max_daily_loss_pct=D("5"))
    assert await loop.entries_blocked() is None, "nothing blocked yet"
    loop.risk = governor(max_daily_loss_pct=D("5"))
    loop.risk.observe(Book.PAPER, equity=D("120"))  # the day started higher than the book is now
    blocked = await loop.entries_blocked()
    assert blocked is not None and blocked.code == RiskCode.DAILY_LOSS_LIMIT


async def test_no_governor_means_no_extra_gate(loop: FastLoop) -> None:  # noqa: F811
    assert loop.risk is None
    assert await loop.entries_blocked() is None
    assert loop.snapshot()["risk"] is None


async def test_paper_fills_score_the_trade_when_the_position_goes_flat(loop: FastLoop) -> None:  # noqa: F811
    """Mirrors the engine's fill hook: fees alone make a flat round trip a loss."""
    g = governor(max_consecutive_losses=1, loss_cooldown_minutes=30, max_open_risk_pct=D("50"))
    loop.risk = g
    paper = loop.executors[Book.PAPER]

    def hook(fill) -> None:
        g.record_fill(
            Book.PAPER, fill.symbol, realized_pnl=fill.realized_pnl, fee=fill.fee,
            position_flat=fill.symbol not in paper.open_positions,
        )

    paper._fill_hook = hook
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    assert plan.state is PlanState.OPEN
    assert g.snapshot()["books"]["PAPER"]["trades_scored"] == 0, "still open, so not scored"

    position = paper.open_positions["TESTUSDT"]
    await paper.close_position(
        "TESTUSDT", direction=position.direction, quantity=position.qty, reason="test"
    )
    book = g.snapshot()["books"]["PAPER"]
    assert book["trades_scored"] == 1 and book["wins"] == 0
    assert not g.check_entry(Book.PAPER).allowed
