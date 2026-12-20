"""Fast-loop tests: arming, trigger evaluation, entry, protection, divergences.

Spec section 5: state is persisted, every transition is idempotent, one active
plan per symbol per book, and a plan whose trigger fires is executed at once
after re-checking spread, entry zone, data age and protection rules.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from neeldesk.config import Book, Direction, ExecutionMode, Settings, SetupId, TriggerType
from neeldesk.engine.loop import FastLoop
from neeldesk.events import Event, EventBus, EventKind
from neeldesk.exchange.models import SymbolFilters
from neeldesk.execution.kill_switch import KillSwitch
from neeldesk.execution.margin import MarginManager
from neeldesk.execution.paper import PaperExecutor
from neeldesk.execution.protection import ProtectionController, ProtectionState
from neeldesk.execution.state_machine import PlanState
from neeldesk.execution.validator import OrderValidator

FILTERS = SymbolFilters(
    symbol="TESTUSDT",
    tick_size=Decimal("0.01"),
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    min_notional=Decimal("5"),
)


def plan_payload(**overrides) -> dict:
    payload = {
        "plan_id": "plan_t1",
        "decision_id": "dec_t1",
        "symbol": "TESTUSDT",
        "direction": "LONG",
        "setup": "S1",
        "trigger": {"type": "MARKET", "timeframe": "15m", "price": "100"},
        "entry_zone": ["99.5", "100.5"],
        "stop_loss": "98",
        "take_profits": [
            {"r": 1, "price": None, "close_pct": 50},
            {"r": 2, "price": None, "close_pct": 50},
        ],
        "trail": {"mode": "ATR", "atr_mult": 2.5},
        "margin_pct": "20",
        "leverage": 10,
        "valid_until": (datetime.now(tz=UTC) + timedelta(minutes=10)).isoformat(),
        "time_stop_bars": 8,
    }
    payload.update(overrides)
    return payload


@pytest.fixture()
def loop(settings: Settings) -> FastLoop:
    executor = PaperExecutor(start_balance=Decimal("100"), filters={"TESTUSDT": FILTERS})
    from neeldesk.execution.fills import BookLevel, OrderBookSnapshot

    executor.update_book(
        OrderBookSnapshot(
            symbol="TESTUSDT",
            bids=[BookLevel(price=Decimal("99.99"), qty=Decimal("1000"))],
            asks=[BookLevel(price=Decimal("100.01"), qty=Decimal("1000"))],
        )
    )
    kill = KillSwitch(resolve_books=lambda: [executor], instance_id="nd-t", retry_seconds=0, max_attempts=1)
    return FastLoop(
        bus=EventBus(),
        settings=settings,
        validator=OrderValidator(),
        margin=MarginManager(),
        protection=ProtectionController(instance_id="nd-t", retry_delay_seconds=0),
        executors={Book.PAPER: executor},
        filters={"TESTUSDT": FILTERS},
        instance_id="nd-t",
        kill_switch=kill,
    )


def price_event(price: str = "100", symbol: str = "TESTUSDT") -> Event:
    return Event(
        kind=EventKind.BOOK_TICKER,
        symbol=symbol,
        payload={"bid": "99.99", "ask": "100.01", "price": price},
        source="public",
    )


# --------------------------------------------------------------------------
# Arming
# --------------------------------------------------------------------------


def test_plan_is_armed_and_registered(loop: FastLoop) -> None:
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    assert plan is not None
    assert plan.state is PlanState.ARMED
    assert loop.active_by_symbol["TESTUSDT"] == plan.plan_id


def test_only_one_active_plan_per_symbol(loop: FastLoop) -> None:
    first = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    assert first is not None
    second = loop.arm_plan(plan_payload(plan_id="plan_t2"), {"meeting_id": "mtg_2"})
    assert second is None, "one active plan per symbol per book"


# --------------------------------------------------------------------------
# Triggers
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "trigger_type,trigger_price,mark,expected",
    [
        ("MARKET", "100", "100", True),
        ("CLOSE_ABOVE", "100", "101", True),
        ("CLOSE_ABOVE", "100", "99", False),
        ("CLOSE_BELOW", "100", "99", True),
        ("CLOSE_BELOW", "100", "101", False),
        ("LIMIT_TOUCH", "100", "99", True),
        ("LIMIT_TOUCH", "100", "101", False),
        ("STOP_ENTRY", "100", "101", True),
        ("STOP_ENTRY", "100", "99", False),
    ],
)
def test_trigger_evaluation(trigger_type: str, trigger_price: str, mark: str, expected: bool) -> None:
    from neeldesk.engine.loop import ArmedPlan

    plan = ArmedPlan(
        plan_id="p", decision_id="d", meeting_id="m", symbol="TESTUSDT",
        direction=Direction.LONG, setup=SetupId.S1,
        trigger_type=TriggerType(trigger_type), trigger_price=Decimal(trigger_price),
        trigger_timeframe="15m", entry_zone=(Decimal("99"), Decimal("101")),
        stop_loss=Decimal("98"), take_profits=[], trail={},
        margin_pct=Decimal("20"), leverage=10,
        valid_until=datetime.now(tz=UTC) + timedelta(minutes=5),
    )
    assert FastLoop._trigger_reached(plan, Decimal(mark)) is expected


async def test_market_trigger_enters_and_protects(loop: FastLoop) -> None:
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    assert plan.state is PlanState.OPEN
    assert loop.stats.entries_placed == 1
    assert loop.stats.stops_placed == 1
    assert loop.protection.state_for(Book.PAPER, "TESTUSDT") is ProtectionState.PROTECTED

    executor = loop.executors[Book.PAPER]
    position = await executor.position_for("TESTUSDT")
    assert position is not None and not position.is_flat
    algos = await executor.open_algo_orders()
    assert any(a.order_type == "STOP_MARKET" for a in algos), "a stop must be live right after the fill"


async def test_untriggered_plan_stays_armed(loop: FastLoop) -> None:
    plan = loop.arm_plan(
        plan_payload(trigger={"type": "CLOSE_ABOVE", "timeframe": "15m", "price": "105"}),
        {"meeting_id": "mtg_1"},
    )
    await loop.handle(price_event("100"))
    assert plan.state is PlanState.ARMED
    assert loop.stats.entries_placed == 0


async def test_expired_plan_is_not_entered(loop: FastLoop) -> None:
    plan = loop.arm_plan(
        plan_payload(valid_until=(datetime.now(tz=UTC) - timedelta(minutes=1)).isoformat()),
        {"meeting_id": "mtg_1"},
    )
    await loop.handle(price_event())
    assert plan.state is PlanState.EXPIRED
    assert loop.stats.entries_placed == 0
    assert "TESTUSDT" not in loop.active_by_symbol


async def test_stale_data_blocks_entry(loop: FastLoop) -> None:
    """An old market event must not be allowed to trigger an entry.

    ``_on_price`` records each event's own age, so the staleness must be carried
    by the event itself rather than poked into the loop's state: that is exactly
    the real-world case (a feed stalled, then the loop finally processes a
    backlogged tick).
    """
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    stale = Event(
        kind=EventKind.BOOK_TICKER,
        symbol="TESTUSDT",
        payload={"bid": "99.99", "ask": "100.01", "price": "100"},
        source="public",
        at=datetime.now(tz=UTC) - timedelta(seconds=999),
    )
    await loop.handle(stale)
    assert plan.state is PlanState.ARMED, "stale data must prevent entry"
    assert loop.stats.entries_rejected == 1


async def test_kill_switch_blocks_new_entries(loop: FastLoop) -> None:
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    loop.kill_switch.state = __import__(
        "neeldesk.execution.kill_switch", fromlist=["KillSwitchState"]
    ).KillSwitchState.CLOSING
    await loop.handle(price_event())
    assert plan.state is PlanState.ARMED
    assert loop.stats.entries_rejected >= 1


async def test_foreign_symbol_is_never_entered(loop: FastLoop) -> None:
    loop.register_foreign_symbols({"TESTUSDT"})
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    assert plan.state is PlanState.ARMED
    assert loop.stats.entries_placed == 0


async def test_disabled_book_blocks_entry(loop: FastLoop) -> None:
    executor = loop.executors[Book.PAPER]
    await executor.set_enabled(False)
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    assert plan.state is PlanState.ARMED


# --------------------------------------------------------------------------
# Idempotency and state
# --------------------------------------------------------------------------


async def test_duplicate_price_events_do_not_double_enter(loop: FastLoop) -> None:
    loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    await loop.handle(price_event())
    await loop.handle(price_event())
    assert loop.stats.entries_placed == 1, "a triggered plan must enter exactly once"


async def test_meeting_result_without_a_plan_is_ignored(loop: FastLoop) -> None:
    await loop.handle(
        Event(
            kind=EventKind.MEETING_RESULT,
            payload={"meeting_id": "mtg_1", "plan": None, "reason": "no quorum"},
        )
    )
    assert loop.plans == {}


async def test_meeting_result_with_a_plan_arms_it(loop: FastLoop) -> None:
    await loop.handle(
        Event(
            kind=EventKind.MEETING_RESULT,
            payload={"meeting_id": "mtg_1", "plan": plan_payload(), "reason": ""},
        )
    )
    assert "plan_t1" in loop.plans


async def test_event_bus_deduplicates(loop: FastLoop) -> None:
    first = loop.bus.publish(Event(kind=EventKind.BOOK_TICKER, symbol="TESTUSDT", key="k1"))
    second = loop.bus.publish(Event(kind=EventKind.BOOK_TICKER, symbol="TESTUSDT", key="k1"))
    assert first is True and second is False
    assert loop.bus.deduplicator.duplicates == 1


async def test_snapshot_exposes_plan_state(loop: FastLoop) -> None:
    loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    snapshot = loop.snapshot()
    assert len(snapshot["armed_plans"]) == 1
    assert "stats" in snapshot and "margin" in snapshot


async def test_time_stop_closes_a_stale_position(loop: FastLoop) -> None:
    plan = loop.arm_plan(plan_payload(time_stop_bars=2), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    assert plan.state is PlanState.OPEN
    for _ in range(2):
        await loop.handle(
            Event(
                kind=EventKind.CANDLE_CLOSED,
                symbol="TESTUSDT",
                payload={"timeframe": "15m", "close": "100"},
            )
        )
    executor = loop.executors[Book.PAPER]
    position = await executor.position_for("TESTUSDT")
    assert position is None or position.is_flat, "the time stop must close the position"


async def test_paper_stop_triggers_on_mark_move(loop: FastLoop) -> None:
    plan = loop.arm_plan(plan_payload(), {"meeting_id": "mtg_1"})
    await loop.handle(price_event())
    assert plan.state is PlanState.OPEN
    # Move the mark below the stop, then run a maintenance tick.
    await loop.handle(price_event("97.5"))
    await loop._on_tick()
    executor = loop.executors[Book.PAPER]
    position = await executor.position_for("TESTUSDT")
    assert position is None or position.is_flat, "the PAPER stop must fire"
    assert loop.protection.state_for(Book.PAPER, "TESTUSDT") is ProtectionState.UNPROTECTED
