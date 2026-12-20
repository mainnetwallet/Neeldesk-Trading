"""Position protection and kill-switch failure tests.

Spec section 10 and section 14 ("Safety tests: the protection state machine
(partial fill, rejected stop, duplicate stop, rejected close); kill switch,
including a restart in the middle and FAILED_UNPROTECTED").
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from neeldesk.config import Book, Direction
from neeldesk.exchange.models import SymbolFilters
from neeldesk.execution.base import ExecutionResult
from neeldesk.execution.kill_switch import (
    KillSwitch,
    KillSwitchScope,
    KillSwitchState,
    _position_is_ours,
)
from neeldesk.execution.protection import ProtectionController, ProtectionOutcome
from neeldesk.execution.state_machine import (
    PLAN_TRANSITIONS,
    PROTECTION_TRANSITIONS,
    PlanState,
    PlanStateMachine,
    ProtectionState,
    ProtectionStateMachine,
    TransitionError,
)

FILTERS = SymbolFilters(
    symbol="TESTUSDT",
    tick_size=Decimal("0.01"),
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    min_notional=Decimal("5"),
)


# --------------------------------------------------------------------------
# State machine transition tables
# --------------------------------------------------------------------------


def test_plan_lifecycle_happy_path() -> None:
    path = [
        PlanState.DETECTED,
        PlanState.MEETING,
        PlanState.ARMED,
        PlanState.ENTERING,
        PlanState.OPEN,
        PlanState.CLOSED,
        PlanState.REVIEWED,
    ]
    for current, target in zip(path, path[1:]):
        assert PlanStateMachine.can_transition(current, target), f"{current} -> {target}"


@pytest.mark.parametrize(
    "current,target",
    [
        (PlanState.DETECTED, PlanState.OPEN),
        (PlanState.CLOSED, PlanState.ARMED),
        (PlanState.REVIEWED, PlanState.OPEN),
        (PlanState.REJECTED, PlanState.MEETING),
        (PlanState.OPEN, PlanState.ARMED),
    ],
)
def test_illegal_plan_transitions_raise(current: PlanState, target: PlanState) -> None:
    assert not PlanStateMachine.can_transition(current, target)
    with pytest.raises(TransitionError):
        PlanStateMachine.assert_transition(current, target, "test")


def test_terminal_plan_states_have_no_exit_except_review() -> None:
    for state in (PlanState.REJECTED, PlanState.EXPIRED, PlanState.INVALIDATED):
        assert PLAN_TRANSITIONS[state] == frozenset()
    assert PLAN_TRANSITIONS[PlanState.CLOSED] == frozenset({PlanState.REVIEWED})


def test_protection_cannot_regress_to_unprotected() -> None:
    """A PROTECTED position may never become UNPROTECTED directly."""
    assert not ProtectionStateMachine.can_transition(
        ProtectionState.PROTECTED, ProtectionState.UNPROTECTED
    )
    with pytest.raises(TransitionError):
        ProtectionStateMachine.assert_transition(
            ProtectionState.PROTECTED, ProtectionState.UNPROTECTED, "lost the stop"
        )


def test_protection_happy_path() -> None:
    path = [
        ProtectionState.UNPROTECTED,
        ProtectionState.PROTECTION_PENDING,
        ProtectionState.PROTECTED,
        ProtectionState.EXITING,
    ]
    for current, target in zip(path, path[1:]):
        assert ProtectionStateMachine.can_transition(current, target)


def test_no_new_entry_while_any_position_unprotected() -> None:
    assert ProtectionStateMachine.allows_new_entry([ProtectionState.PROTECTED])
    assert ProtectionStateMachine.allows_new_entry([])
    assert not ProtectionStateMachine.allows_new_entry(
        [ProtectionState.PROTECTED, ProtectionState.PROTECTION_PENDING]
    )
    assert not ProtectionStateMachine.allows_new_entry([ProtectionState.UNPROTECTED])


def test_transition_records_are_emitted() -> None:
    transition = PlanStateMachine.transition(
        "plan_1", PlanState.ARMED, PlanState.ENTERING, "trigger hit"
    )
    assert transition is not None
    assert transition.from_state == "ARMED" and transition.to_state == "ENTERING"
    # A no-op produces no record.
    assert PlanStateMachine.transition("plan_1", PlanState.ARMED, PlanState.ARMED, "again") is None


# --------------------------------------------------------------------------
# Protection controller
# --------------------------------------------------------------------------


class FakePosition:
    def __init__(
        self, qty: str = "1", entry: str = "100", mark: str = "100", symbol: str = "TESTUSDT"
    ) -> None:
        self.symbol = symbol
        self.quantity = Decimal(qty)
        self.entry_price = Decimal(entry)
        self.mark_price = Decimal(mark)
        self.liquidation_price = Decimal("0")
        self.unrealized_pnl = Decimal("0")
        self.raw: dict = {}
        self.is_flat = self.quantity == 0

    @property
    def side(self) -> Direction:
        return Direction.LONG if self.quantity > 0 else Direction.SHORT


class FakeExecutor:
    """A controllable executor that can fail on demand."""

    book = Book.PAPER

    def __init__(self, *, position: FakePosition | None = None, fail_stop: bool = False,
                 fail_close: bool = False) -> None:
        self.position = position
        self.fail_stop = fail_stop
        self.fail_close = fail_close
        self.algo_orders: list[dict] = []
        self.stop_attempts = 0
        self.close_attempts = 0
        self.cancelled: list[str] = []

    async def position_for(self, symbol: str):
        return self.position

    async def open_algo_orders(self):
        return []

    async def place_algo_order(self, request, *, reference_price):
        self.stop_attempts += 1
        if self.fail_stop:
            return ExecutionResult(
                ok=False, book=Book.PAPER, action="place_algo_order",
                error_code="REJECTED", error_message="stop rejected by the exchange",
            )
        self.algo_orders.append({"clientAlgoId": request.client_algo_id, "trigger": request.trigger_price})
        return ExecutionResult(ok=True, book=Book.PAPER, action="place_algo_order", status="NEW")

    async def cancel_algo_order(self, symbol, *, client_algo_id=None, algo_id=None):
        self.cancelled.append(client_algo_id or "")
        return ExecutionResult(ok=True, book=Book.PAPER, action="cancel_algo_order")

    async def close_position(self, symbol, *, direction, quantity, reason="close"):
        self.close_attempts += 1
        if self.fail_close:
            return ExecutionResult(
                ok=False, book=Book.PAPER, action="close_position",
                error_code="REJECTED", error_message="close rejected",
            )
        self.position = None
        return ExecutionResult(ok=True, book=Book.PAPER, action="close_position", status="FILLED")


async def test_protection_succeeds_first_time() -> None:
    executor = FakeExecutor(position=FakePosition())
    controller = ProtectionController(instance_id="nd-t", stop_retry_attempts=3, retry_delay_seconds=0)
    result = await controller.protect(
        executor=executor, book=Book.PAPER, symbol="TESTUSDT", filters=FILTERS,
        stop_price=Decimal("98"), direction=Direction.LONG, plan_id="plan_1",
    )
    assert result.outcome is ProtectionOutcome.PROTECTED
    assert controller.state_for(Book.PAPER, "TESTUSDT") is ProtectionState.PROTECTED
    assert executor.stop_attempts == 1


async def test_rejected_stop_is_retried_then_position_closed() -> None:
    """Spec section 10: retry a bounded number, then close with reduce-only."""
    executor = FakeExecutor(position=FakePosition(), fail_stop=True)
    controller = ProtectionController(instance_id="nd-t", stop_retry_attempts=3, retry_delay_seconds=0)
    result = await controller.protect(
        executor=executor, book=Book.PAPER, symbol="TESTUSDT", filters=FILTERS,
        stop_price=Decimal("98"), direction=Direction.LONG, plan_id="plan_1",
    )
    assert executor.stop_attempts == 3, "the stop must be retried a bounded number of times"
    assert executor.close_attempts == 1, "the position must be closed with a reduce-only order"
    assert result.outcome is ProtectionOutcome.CLOSED_AFTER_FAILURE
    assert result.alert_level == "CRITICAL"


async def test_failed_stop_and_failed_close_reports_unprotected() -> None:
    executor = FakeExecutor(position=FakePosition(), fail_stop=True, fail_close=True)
    controller = ProtectionController(instance_id="nd-t", stop_retry_attempts=2, retry_delay_seconds=0)
    result = await controller.protect(
        executor=executor, book=Book.PAPER, symbol="TESTUSDT", filters=FILTERS,
        stop_price=Decimal("98"), direction=Direction.LONG, plan_id="plan_1",
    )
    assert result.outcome is ProtectionOutcome.FAILED_UNPROTECTED
    assert result.alert_level == "CRITICAL"
    assert "EMERGENCY" in (result.alert_message or "")


async def test_no_position_means_nothing_to_protect() -> None:
    executor = FakeExecutor(position=None)
    controller = ProtectionController(instance_id="nd-t", retry_delay_seconds=0)
    result = await controller.protect(
        executor=executor, book=Book.PAPER, symbol="TESTUSDT", filters=FILTERS,
        stop_price=Decimal("98"), direction=Direction.LONG, plan_id="plan_1",
    )
    assert result.outcome is ProtectionOutcome.NO_POSITION


async def test_duplicate_stop_is_not_created() -> None:
    """``clientAlgoId`` idempotency: a retry must not stack a second stop."""

    class IdempotentExecutor(FakeExecutor):
        async def open_algo_orders(self):
            return [
                type("A", (), {
                    "symbol": "TESTUSDT", "order_type": "STOP_MARKET",
                    "client_algo_id": controller_stop_id, "trigger_price": Decimal("98"),
                })()
            ]

    from neeldesk.execution.protection import _stop_client_id

    controller_stop_id = _stop_client_id("nd-t", Book.PAPER, "plan_1", "TESTUSDT")
    executor = IdempotentExecutor(position=FakePosition())
    controller = ProtectionController(instance_id="nd-t", retry_delay_seconds=0)
    result = await controller.protect(
        executor=executor, book=Book.PAPER, symbol="TESTUSDT", filters=FILTERS,
        stop_price=Decimal("98"), direction=Direction.LONG, plan_id="plan_1",
    )
    assert result.outcome is ProtectionOutcome.ALREADY_PROTECTED
    assert executor.stop_attempts == 0, "no new stop may be placed when one already exists"


async def test_stop_client_id_is_deterministic_and_parses_as_ours() -> None:
    from neeldesk.exchange.models import is_ours, parse_client_id
    from neeldesk.execution.protection import _stop_client_id

    first = _stop_client_id("nd-t", Book.PAPER, "plan_1", "TESTUSDT")
    second = _stop_client_id("nd-t", Book.PAPER, "plan_1", "TESTUSDT")
    assert first == second, "a retry must produce the same ID so the exchange rejects the duplicate"
    assert len(first) <= 36, "must fit Binance's clientAlgoId limit"
    assert parse_client_id(first) is not None, "the ID must parse as a NEELDESK ID"
    assert is_ours(first, "nd-t"), "reconciliation must recognise our own stop"


async def test_widening_a_stop_is_refused() -> None:
    executor = FakeExecutor(position=FakePosition(entry="100", mark="101"))
    executor.position.raw = {"neeldesk_stop_price": "98"}
    controller = ProtectionController(instance_id="nd-t", retry_delay_seconds=0)
    result = await controller.move_stop(
        executor=executor, book=Book.PAPER, symbol="TESTUSDT", filters=FILTERS,
        new_stop=Decimal("96"), direction=Direction.LONG, plan_id="plan_1",
    )
    assert "Refusing to widen" in (result.alert_message or "")
    assert executor.stop_attempts == 0


# --------------------------------------------------------------------------
# Kill switch
# --------------------------------------------------------------------------


class FakeKillBook:
    """A book the kill switch can flatten, with controllable failures."""

    def __init__(self, *, fail_close: bool = False, positions: list | None = None,
                 enabled: bool = True) -> None:
        self.book = Book.PAPER
        self._enabled = enabled
        self.fail_close = fail_close
        self._positions = positions if positions is not None else [FakePosition()]
        self.closed = 0
        self.disable_calls = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def set_enabled(self, enabled: bool, *, actor: str = "operator") -> None:
        self.disable_calls += 1
        self._enabled = enabled

    async def positions(self, *, include_foreign: bool = True):
        return self._positions

    async def open_orders(self):
        return []

    async def open_algo_orders(self):
        return []

    async def cancel_all_orders(self, symbol):
        return ExecutionResult(ok=True, book=Book.PAPER, action="cancel_all_orders")

    async def cancel_all_algo_orders(self, symbol):
        return ExecutionResult(ok=True, book=Book.PAPER, action="cancel_all_algo_orders")

    async def close_position(self, symbol, *, direction, quantity, reason="close"):
        if self.fail_close:
            return ExecutionResult(
                ok=False, book=Book.PAPER, action="close_position",
                error_code="REJECTED", error_message="close rejected",
            )
        self.closed += 1
        self._positions = []
        return ExecutionResult(ok=True, book=Book.PAPER, action="close_position", status="FILLED")


def _ours_position(qty: str = "1") -> FakePosition:
    position = FakePosition(qty=qty)
    position.raw = {"neeldesk_ours": True, "neeldesk_has_stop": True}
    return position


def _foreign_position() -> FakePosition:
    position = FakePosition(qty="1")
    position.raw = {"neeldesk_foreign": True, "neeldesk_ours": False, "neeldesk_has_stop": False}
    return position


async def test_kill_switch_flattens_and_disables() -> None:
    book = FakeKillBook(positions=[_ours_position()])
    kill = KillSwitch(resolve_books=lambda: [book], instance_id="nd-t", retry_seconds=0, max_attempts=3)
    result = await kill.trigger()
    assert result.state is KillSwitchState.FLAT_VERIFIED
    assert result.ok
    assert book.closed == 1
    assert book.enabled is False, "the kill switch must switch the book off"
    assert kill.active is False


async def test_kill_switch_never_touches_foreign_positions() -> None:
    book = FakeKillBook(positions=[_foreign_position()])
    kill = KillSwitch(resolve_books=lambda: [book], instance_id="nd-t", retry_seconds=0, max_attempts=2)
    result = await kill.trigger()
    assert book.closed == 0, "a FOREIGN position must never be closed"
    assert result.foreign_untouched, "the foreign position must be reported"
    # With only a foreign position left, nothing of ours remains -> flat.
    assert result.state is KillSwitchState.FLAT_VERIFIED


async def test_kill_switch_reports_failed_unprotected() -> None:
    book = FakeKillBook(positions=[_ours_position()], fail_close=True)
    book._positions[0].raw["neeldesk_has_stop"] = False
    kill = KillSwitch(resolve_books=lambda: [book], instance_id="nd-t", retry_seconds=0, max_attempts=2)
    result = await kill.trigger()
    assert result.state is KillSwitchState.FAILED_UNPROTECTED
    assert result.state.is_failure


async def test_kill_switch_reports_failed_protected_when_a_stop_remains() -> None:
    book = FakeKillBook(positions=[_ours_position()], fail_close=True)
    kill = KillSwitch(resolve_books=lambda: [book], instance_id="nd-t", retry_seconds=0, max_attempts=2)
    result = await kill.trigger()
    assert result.state is KillSwitchState.FAILED_PROTECTED


async def test_kill_switch_resumes_after_a_restart() -> None:
    """Spec section 10: "the sequence resumes after a restart"."""
    kill = KillSwitch(resolve_books=lambda: [FakeKillBook()], instance_id="nd-t", retry_seconds=0, max_attempts=2)
    kill.restore(KillSwitchState.CLOSING)
    resumed = await kill.resume_if_needed()
    assert resumed is not None
    assert resumed.state is KillSwitchState.FLAT_VERIFIED


async def test_kill_switch_reruns_a_failed_state_after_restart() -> None:
    kill = KillSwitch(resolve_books=lambda: [FakeKillBook()], instance_id="nd-t", retry_seconds=0, max_attempts=2)
    kill.restore(KillSwitchState.FAILED_UNPROTECTED)
    assert kill.active is True, "a failed kill must keep blocking new entries"
    resumed = await kill.resume_if_needed()
    assert resumed is not None


async def test_kill_switch_scope_live_only() -> None:
    paper = FakeKillBook()
    live = FakeKillBook()
    live.book = Book.LIVE
    kill = KillSwitch(resolve_books=lambda: [paper, live], instance_id="nd-t", retry_seconds=0, max_attempts=2)
    await kill.trigger(scope=KillSwitchScope.LIVE)
    assert live.disable_calls == 1
    assert paper.disable_calls == 0, "a LIVE-scoped kill must not touch the PAPER book"


async def test_kill_switch_active_blocks_new_entries_until_reset() -> None:
    kill = KillSwitch(resolve_books=lambda: [FakeKillBook(positions=[_ours_position()], fail_close=True)],
                      instance_id="nd-t", retry_seconds=0, max_attempts=1)
    await kill.trigger()
    assert kill.active is True
    await kill.reset()
    assert kill.active is False
    assert kill.state is KillSwitchState.IDLE


def test_position_attribution_helpers() -> None:
    ours = _ours_position()
    foreign = _foreign_position()
    assert _position_is_ours(ours, "nd-t")
    assert not _position_is_ours(foreign, "nd-t")
    unknown = FakePosition()
    assert not _position_is_ours(unknown, "nd-t"), "unknown attribution must fail safe (foreign)"
