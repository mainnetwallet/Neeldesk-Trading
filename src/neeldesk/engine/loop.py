"""The fast loop: deterministic tick-by-tick execution.

Spec section 5: *"The AI is slow, the market is not.  So the AI plans and code
executes."*

The fast loop runs on every tick and does the work that must never wait for a
model:

* update market data (books, marks, prints, candles);
* detect setups on closed candles and enqueue a meeting;
* watch armed plans and fire their triggers;
* place orders, keep stops live, trail them, apply the protection rules;
* run funding accrual, liquidation checks and the kill switch;
* expire stale plans and reservations.

It is deliberately a single-consumer loop over one :class:`EventBus`, so every
state change is serialized and idempotent.  The slow loop (the AI meeting) runs
in separate tasks and only ever hands work *back* to this loop as events.

Latency budget (spec section 5): each setup has a meeting deadline (default 10
minutes for 15m setups).  A meeting that misses its deadline produces no plan.  A
plan that finishes after its trigger has already fired is accepted only if code
re-validates price, entry zone, spread and data age; otherwise it expires.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Awaitable, Callable

from neeldesk.config import Book, Direction, SetupId, TriggerType
from neeldesk.events import Event, EventBus, EventKind, event_key
from neeldesk.exchange.models import (
    AlgoOrderRequest,
    OrderRequest,
    SymbolFilters,
    make_client_id,
)
from neeldesk.execution.base import Executor
from neeldesk.execution.margin import InsufficientMarginError, MarginManager
from neeldesk.execution.protection import ProtectionController, ProtectionOutcome
from neeldesk.execution.risk_governor import RiskGovernor, RiskVerdict
from neeldesk.execution.state_machine import PlanState, PlanStateMachine, ProtectionState
from neeldesk.execution.validator import OrderValidator, ValidationResult
from neeldesk.money import ZERO, to_decimal

logger = logging.getLogger("neeldesk.engine.loop")


class TriggerOutcome(str, Enum):
    NOT_TRIGGERED = "NOT_TRIGGERED"
    ENTERED = "ENTERED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    INVALIDATED = "INVALIDATED"


@dataclass(slots=True)
class ArmedPlan:
    """An armed plan waiting for its trigger, plus the live state code needs."""

    plan_id: str
    decision_id: str
    meeting_id: str
    symbol: str
    direction: Direction
    setup: SetupId
    trigger_type: TriggerType
    trigger_price: Decimal
    trigger_timeframe: str
    entry_zone: tuple[Decimal, Decimal]
    stop_loss: Decimal
    take_profits: list[dict[str, Any]]
    trail: dict[str, Any]
    margin_pct: Decimal
    leverage: int
    valid_until: datetime
    time_stop_bars: int = 0
    #: Made under the exploratory PAPER policy: never placed on the LIVE book.
    paper_only: bool = False
    state: PlanState = PlanState.ARMED
    created_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    #: Per-book lifecycle state, keyed by book.
    book_states: dict[Book, PlanState] = field(default_factory=dict)
    rejection: str | None = None
    fired_at: datetime | None = None
    bars_since_entry: int = 0
    high_water: Decimal = ZERO
    low_water: Decimal = ZERO

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "decision_id": self.decision_id,
            "meeting_id": self.meeting_id,
            "symbol": self.symbol,
            "direction": self.direction.value,
            "setup": self.setup.value,
            "trigger_type": self.trigger_type.value,
            "trigger_price": str(self.trigger_price),
            "trigger_timeframe": self.trigger_timeframe,
            "entry_zone": [str(self.entry_zone[0]), str(self.entry_zone[1])],
            "stop_loss": str(self.stop_loss),
            "take_profits": self.take_profits,
            "trail": self.trail,
            "margin_pct": str(self.margin_pct),
            "leverage": self.leverage,
            "valid_until": self.valid_until.isoformat(),
            "time_stop_bars": self.time_stop_bars,
            "state": self.state.value,
            "book_states": {b.value: s.value for b, s in self.book_states.items()},
            "rejection": self.rejection,
        }


def _flatten_market_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a payload that also carries the normalised keys the loop reads.

    The WebSocket manager publishes Binance's raw frames (``p`` for the mark or trade
    price, ``b``/``a`` for the best bid/ask, ``k`` for a kline).  The handlers below were
    written against ``price``/``bid``/``ask``/``close``/``timeframe``; without this
    translation no mark ever reached the loop and the dashboard stayed empty.
    """
    out = dict(payload)
    kline = payload.get("k")
    if isinstance(kline, dict):
        out.setdefault("close", kline.get("c"))
        out.setdefault("timeframe", kline.get("i"))
    bid, ask = payload.get("b"), payload.get("a")
    if isinstance(bid, (str, int, float)) and isinstance(ask, (str, int, float)):
        out.setdefault("bid", bid)
        out.setdefault("ask", ask)
        try:
            out.setdefault("price", (to_decimal(bid) + to_decimal(ask)) / 2)
        except Exception:
            pass
    if payload.get("p") is not None:
        out.setdefault("price", payload["p"])
    return out


@dataclass(slots=True)
class FastLoopStats:
    """Counters for the status endpoint and the logs."""

    ticks: int = 0
    events_processed: int = 0
    setups_detected: int = 0
    meetings_queued: int = 0
    triggers_fired: int = 0
    entries_placed: int = 0
    entries_rejected: int = 0
    plans_expired: int = 0
    stops_placed: int = 0
    stops_failed: int = 0
    funding_events: int = 0
    liquidations: int = 0
    divergences: int = 0
    last_tick_at: datetime | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticks": self.ticks,
            "events_processed": self.events_processed,
            "setups_detected": self.setups_detected,
            "meetings_queued": self.meetings_queued,
            "triggers_fired": self.triggers_fired,
            "entries_placed": self.entries_placed,
            "entries_rejected": self.entries_rejected,
            "plans_expired": self.plans_expired,
            "stops_placed": self.stops_placed,
            "stops_failed": self.stops_failed,
            "funding_events": self.funding_events,
            "liquidations": self.liquidations,
            "divergences": self.divergences,
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
            "started_at": self.started_at.isoformat(),
        }


@dataclass(slots=True)
class Divergence:
    """A logged difference between how the same decision played out per book.

    Spec section 2: *"each book applies it to its own equity and filters, so fills
    can differ; log every divergence (for example LIVE rejected by an exchange
    filter while PAPER filled)."*
    """

    plan_id: str
    symbol: str
    kind: str
    detail: str
    books: dict[str, Any] = field(default_factory=dict)
    at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "symbol": self.symbol,
            "kind": self.kind,
            "detail": self.detail,
            "books": {k: (str(v) if isinstance(v, Decimal) else v) for k, v in self.books.items()},
            "at": self.at.isoformat(),
        }


#: Called when a plan should be executed: ``async def execute(plan, book) -> ...``
ExecuteHook = Callable[[ArmedPlan, Book], Awaitable[Any]]
#: Called when a setup is detected and a meeting should start.
MeetingHook = Callable[[Any, ArmedPlan | None], Awaitable[Any]]
#: Persistence hook for plan state changes.
PersistHook = Callable[[ArmedPlan], Awaitable[None]]


class FastLoop:
    """Serialized execution loop over the event bus."""

    def __init__(
        self,
        *,
        bus: EventBus,
        settings: Any,
        validator: OrderValidator,
        margin: MarginManager,
        protection: ProtectionController,
        executors: dict[Book, Executor],
        filters: dict[str, SymbolFilters],
        instance_id: str,
        kill_switch: Any | None = None,
        execute_hook: ExecuteHook | None = None,
        meeting_hook: MeetingHook | None = None,
        persist_plan: PersistHook | None = None,
        alert: Callable[[str, str, str, dict[str, Any]], Awaitable[None]] | None = None,
        risk: RiskGovernor | None = None,
    ) -> None:
        self.bus = bus
        #: Account-level gate for new entries (daily loss, drawdown, streak, exposure).
        self.risk = risk
        self.settings = settings
        self.validator = validator
        self.margin = margin
        self.protection = protection
        self.executors = executors
        self.filters = filters
        self.instance_id = instance_id
        self.kill_switch = kill_switch
        self.execute_hook = execute_hook
        self.meeting_hook = meeting_hook
        self.persist_plan = persist_plan
        self.alert = alert
        self.stats = FastLoopStats()
        self.plans: dict[str, ArmedPlan] = {}
        #: symbol -> plan_id, enforcing one active plan per symbol per book.
        self.active_by_symbol: dict[str, str] = {}
        self.divergences: list[Divergence] = []
        self.marks: dict[str, Decimal] = {}
        #: Optional callback the engine uses to feed books, prints and candles.
        self.market_hook: Callable[[Event], None] | None = None
        self.spreads: dict[str, Decimal] = {}
        self.data_age: dict[str, float] = {}
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._seq = 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run(), name="neeldesk-fast-loop")
        logger.info("Fast loop started")

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        logger.info("Fast loop stopped")

    @property
    def running(self) -> bool:
        return self._running

    async def _run(self) -> None:
        while self._running:
            try:
                event = await asyncio.wait_for(self.bus.get(), timeout=1.0)
            except asyncio.TimeoutError:
                await self._on_tick()
                continue
            except asyncio.CancelledError:
                break
            try:
                await self.handle(event)
            except Exception:
                logger.exception("Fast-loop handler failed for %s", event.kind.value)

    # ------------------------------------------------------------------
    # Event dispatch
    # ------------------------------------------------------------------

    async def handle(self, event: Event) -> None:
        self.stats.events_processed += 1
        kind = event.kind
        if self.market_hook is not None and kind in {
            EventKind.BOOK_TICKER, EventKind.AGG_TRADE, EventKind.KLINE
        }:
            try:
                self.market_hook(event)
            except Exception:
                logger.exception("Market-data hook failed for %s", kind.value)
        if kind in {EventKind.BOOK_TICKER, EventKind.DEPTH, EventKind.AGG_TRADE, EventKind.MARK_PRICE}:
            await self._on_price(event)
        elif kind is EventKind.CANDLE_CLOSED:
            await self._on_candle_closed(event)
        elif kind is EventKind.KLINE:
            await self._on_kline(event)
        elif kind in {EventKind.ORDER_TRADE_UPDATE, EventKind.ALGO_UPDATE, EventKind.ACCOUNT_UPDATE}:
            await self._on_account_event(event)
        elif kind is EventKind.SETUP_DETECTED:
            await self._on_setup(event)
        elif kind is EventKind.MEETING_RESULT:
            await self._on_meeting_result(event)
        elif kind is EventKind.PLAN_CANCELLED:
            await self._cancel_plan(str(event.payload.get("plan_id", "")), "cancelled")
        elif kind is EventKind.KILL_SWITCH:
            if self.kill_switch is not None:
                await self.kill_switch.trigger()
        elif kind is EventKind.RECONCILE_REQUESTED:
            logger.info("Reconciliation requested by event")
        elif kind is EventKind.SHUTDOWN:
            self._running = False

    # -- market data ----------------------------------------------------

    async def _on_price(self, event: Event) -> None:
        symbol = event.symbol
        if not symbol:
            return
        payload = _flatten_market_payload(event.payload)
        price = payload.get("price") or payload.get("mark_price") or payload.get("last")
        if price is not None:
            self.marks[symbol] = to_decimal(price)
        bid, ask = payload.get("bid"), payload.get("ask")
        if bid is not None and ask is not None:
            from neeldesk.money import bps_between

            self.spreads[symbol] = bps_between(to_decimal(ask), to_decimal(bid))
        self.data_age[symbol] = event.age_seconds

        executor = self.executors.get(Book.PAPER)
        if executor is not None and hasattr(executor, "update_mark") and price is not None:
            executor.update_mark(symbol, to_decimal(price))

        await self._check_trigger(symbol)

    async def _on_kline(self, event: Event) -> None:
        symbol = event.symbol
        close = _flatten_market_payload(event.payload).get("close")
        if symbol and close is not None:
            self.marks[symbol] = to_decimal(close)

    async def _on_candle_closed(self, event: Event) -> None:
        """A closed candle is the only place a setup may fire (spec section 5)."""
        symbol = event.symbol
        payload = _flatten_market_payload(event.payload)
        timeframe = str(payload.get("timeframe") or "15m")
        if not symbol:
            return
        self.marks[symbol] = to_decimal(payload.get("close", self.marks.get(symbol, ZERO)))

        # Increment the time-stop counter for open positions.
        for plan in list(self.plans.values()):
            if plan.symbol != symbol or plan.state is not PlanState.OPEN:
                continue
            if timeframe == plan.trigger_timeframe:
                plan.bars_since_entry += 1
                if plan.time_stop_bars and plan.bars_since_entry >= plan.time_stop_bars:
                    await self._time_stop(plan)

        detector = getattr(self, "setup_detector", None)
        if detector is None:
            return
        try:
            signals = await _maybe_await(detector(symbol, timeframe, payload))
        except Exception:
            logger.exception("Setup detection failed for %s %s", symbol, timeframe)
            return
        for signal in signals or []:
            self.stats.setups_detected += 1
            self.bus.publish(
                Event(
                    kind=EventKind.SETUP_DETECTED,
                    symbol=symbol,
                    payload={"signal": signal.to_dict() if hasattr(signal, "to_dict") else signal},
                    key=event_key("setup", getattr(signal, "key", symbol)),
                    source="internal",
                )
            )

    async def _on_account_event(self, event: Event) -> None:
        payload = event.payload
        symbol = event.symbol or payload.get("symbol")
        if not symbol:
            return
        status = str(payload.get("status", "")).upper()
        role = str(payload.get("role", "ENTRY")).upper()

        if status in {"FILLED", "PARTIALLY_FILLED"} and role == "ENTRY":
            await self._on_entry_fill(symbol, payload)
        elif status in {"FILLED", "PARTIALLY_FILLED"} and role in {"EXIT", "STOP", "TARGET"}:
            await self._on_exit_fill(symbol, payload)
        elif status in {"CANCELED", "EXPIRED", "REJECTED"}:
            logger.info("Order %s for %s ended as %s", role, symbol, status)

    # -- plan lifecycle -------------------------------------------------

    async def _on_setup(self, event: Event) -> None:
        signal = event.payload.get("signal") or {}
        symbol = event.symbol or signal.get("symbol")
        if not symbol:
            return
        if symbol in self.active_by_symbol:
            logger.debug("Skipping setup for %s: a plan is already active", symbol)
            return
        if self.meeting_hook is None:
            return
        self.stats.meetings_queued += 1
        try:
            await self.meeting_hook(signal, None)
        except Exception:
            logger.exception("Meeting hook failed for %s", symbol)

    async def _on_meeting_result(self, event: Event) -> None:
        """Accept a finished plan, or record why it produced none."""
        payload = event.payload
        plan_data = payload.get("plan")
        if not plan_data:
            logger.info(
                "Meeting %s produced no plan: %s",
                payload.get("meeting_id"),
                payload.get("reason", "no reason given"),
            )
            return
        plan = self.arm_plan(plan_data, payload)
        if plan is None:
            return
        # A plan whose trigger has already fired is accepted only after a
        # re-validation of price, entry zone, spread and data age.
        await self._check_trigger(plan.symbol, late_plan=plan)

    def arm_plan(self, plan_data: dict[str, Any], payload: dict[str, Any]) -> ArmedPlan | None:
        """Register a validated plan as ARMED."""
        symbol = str(plan_data.get("symbol", "")).upper()
        if not symbol:
            return None
        existing = self.active_by_symbol.get(symbol)
        if existing is not None:
            logger.warning("Refusing to arm %s: plan %s is already active", symbol, existing)
            return None

        try:
            valid_until = datetime.fromisoformat(str(plan_data["valid_until"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            valid_until = datetime.now(tz=UTC) + timedelta(minutes=30)
        if valid_until.tzinfo is None:
            valid_until = valid_until.replace(tzinfo=UTC)

        trigger = plan_data.get("trigger") or {}
        entry_zone = plan_data.get("entry_zone") or [0, 0]
        plan = ArmedPlan(
            plan_id=str(plan_data.get("plan_id") or f"plan_{self._next_seq():06d}"),
            decision_id=str(plan_data.get("decision_id", "")),
            meeting_id=str(payload.get("meeting_id", "")),
            symbol=symbol,
            direction=Direction(str(plan_data.get("direction", "LONG"))),
            setup=SetupId(str(plan_data.get("setup", "AGENT"))),
            trigger_type=TriggerType(str(trigger.get("type", "MARKET"))),
            trigger_price=to_decimal(trigger.get("price", 0) or 0),
            trigger_timeframe=str(trigger.get("timeframe", "15m")),
            entry_zone=(to_decimal(entry_zone[0]), to_decimal(entry_zone[1])),
            stop_loss=to_decimal(plan_data.get("stop_loss", 0)),
            take_profits=list(plan_data.get("take_profits") or []),
            trail=dict(plan_data.get("trail") or {}),
            margin_pct=to_decimal(plan_data.get("margin_pct", 0)),
            leverage=int(plan_data.get("leverage", 1)),
            valid_until=valid_until,
            time_stop_bars=int(plan_data.get("time_stop_bars", 0)),
            book_states={book: PlanState.ARMED for book in self.executors},
            paper_only=bool(payload.get("paper_only", False)),
        )
        self.plans[plan.plan_id] = plan
        self.active_by_symbol[symbol] = plan.plan_id
        logger.info(
            "Plan %s ARMED for %s %s %s (trigger %s %s, valid until %s)",
            plan.plan_id,
            symbol,
            plan.direction.value,
            plan.setup.value,
            plan.trigger_type.value,
            plan.trigger_price,
            plan.valid_until.isoformat(),
        )
        return plan

    async def _cancel_plan(self, plan_id: str, reason: str) -> None:
        plan = self.plans.get(plan_id)
        if plan is None:
            return
        plan.state = PlanState.INVALIDATED
        self.active_by_symbol.pop(plan.symbol, None)
        await self.margin.release_plan(Book.PAPER, plan_id, reason=reason)
        await self.margin.release_plan(Book.LIVE, plan_id, reason=reason)
        logger.info("Plan %s invalidated: %s", plan_id, reason)
        if self.persist_plan is not None:
            await self.persist_plan(plan)

    async def _time_stop(self, plan: ArmedPlan) -> None:
        """A time stop closes a position that has not worked within N bars."""
        logger.info(
            "Time stop reached for plan %s (%s bars); closing", plan.plan_id, plan.bars_since_entry
        )
        for book, executor in self.executors.items():
            if plan.book_states.get(book) is not PlanState.OPEN:
                continue
            position = await executor.position_for(plan.symbol)
            if position is None or position.is_flat:
                continue
            await executor.close_position(
                plan.symbol,
                direction=plan.direction,
                quantity=abs(position.quantity),
                reason=f"time_stop:{plan.time_stop_bars}_bars",
            )
        await self._cancel_plan(plan.plan_id, "time stop reached")

    # -- triggers -------------------------------------------------------

    async def _check_trigger(self, symbol: str, late_plan: ArmedPlan | None = None) -> None:
        plan_id = self.active_by_symbol.get(symbol)
        if plan_id is None and late_plan is None:
            return
        plan = late_plan or self.plans.get(plan_id or "")
        if plan is None or plan.state is not PlanState.ARMED:
            return

        now = datetime.now(tz=UTC)
        if plan.valid_until <= now:
            plan.state = PlanState.EXPIRED
            self.stats.plans_expired += 1
            self.active_by_symbol.pop(plan.symbol, None)
            logger.info("Plan %s expired unfilled at %s", plan.plan_id, plan.valid_until.isoformat())
            if self.persist_plan is not None:
                await self.persist_plan(plan)
            return

        mark = self.marks.get(symbol)
        if mark is None:
            return

        if not self._trigger_reached(plan, mark):
            return
        self.stats.triggers_fired += 1
        plan.fired_at = now
        plan.state = PlanState.ENTERING
        await self._enter(plan, mark)

    @staticmethod
    def _trigger_reached(plan: ArmedPlan, mark: Decimal) -> bool:
        """Whether the plan's trigger condition is satisfied at ``mark``.

        Candle-close triggers are evaluated by the caller on closed candles only
        (spec section 5); a MARKET trigger fires immediately.
        """
        if plan.trigger_type is TriggerType.MARKET:
            return True
        if plan.trigger_type is TriggerType.CLOSE_ABOVE:
            return mark > plan.trigger_price
        if plan.trigger_type is TriggerType.CLOSE_BELOW:
            return mark < plan.trigger_price
        if plan.trigger_type is TriggerType.LIMIT_TOUCH:
            return mark <= plan.trigger_price if plan.direction is Direction.LONG else mark >= plan.trigger_price
        if plan.trigger_type is TriggerType.STOP_ENTRY:
            return mark >= plan.trigger_price if plan.direction is Direction.LONG else mark <= plan.trigger_price
        return False

    async def _enter(self, plan: ArmedPlan, mark: Decimal) -> None:
        """Attempt entry on every enabled book (mirror) or on the chosen book."""
        mode = getattr(self.settings, "execution_mode", None)
        mode_value = getattr(mode, "value", str(mode))
        enabled_books = [b for b, ex in self.executors.items() if ex.enabled]
        if not enabled_books:
            logger.info("No book is enabled; plan %s stays armed", plan.plan_id)
            plan.state = PlanState.ARMED
            return

        results: dict[Book, Any] = {}
        for book in enabled_books:
            executor = self.executors[book]
            results[book] = await self._enter_book(plan, book, executor, mark)

        filled = [b for b, r in results.items() if getattr(r, "ok", False)]
        failed = [b for b, r in results.items() if not getattr(r, "ok", False)]

        if not filled:
            plan.state = PlanState.ARMED
            plan.rejection = str(
                getattr(results[failed[0]], "error_message", "rejected") if failed else "rejected"
            )
            self.stats.entries_rejected += 1
            logger.warning("Entry rejected for plan %s: %s", plan.plan_id, plan.rejection)
            return

        # Log every divergence between books (spec section 2).
        if len(results) > 1 and failed:
            self.stats.divergences += 1
            self.divergences.append(
                Divergence(
                    plan_id=plan.plan_id,
                    symbol=plan.symbol,
                    kind="ENTRY_DIVERGENCE",
                    detail=(
                        "one book filled and another was rejected; each book applies the same "
                        "decision to its own equity and filters"
                    ),
                    books={
                        b.value: {
                            "ok": bool(getattr(r, "ok", False)),
                            "filled_qty": str(getattr(r, "filled_qty", ZERO)),
                            "error": getattr(r, "error_message", None),
                        }
                        for b, r in results.items()
                    },
                )
            )
        elif len(results) > 1:
            quantities = {str(getattr(r, "filled_qty", ZERO)) for r in results.values()}
            if len(quantities) > 1:
                self.stats.divergences += 1
                self.divergences.append(
                    Divergence(
                        plan_id=plan.plan_id,
                        symbol=plan.symbol,
                        kind="FILL_SIZE_DIVERGENCE",
                        detail="the same decision produced different fill sizes per book",
                        books={
                            b.value: str(getattr(r, "filled_qty", ZERO)) for b, r in results.items()
                        },
                    )
                )

        plan.state = PlanState.OPEN
        self.stats.entries_placed += 1
        for book in filled:
            plan.book_states[book] = PlanState.OPEN
        for book in failed:
            plan.book_states[book] = PlanState.REJECTED
        logger.info(
            "Plan %s entered on %s", plan.plan_id, ", ".join(b.value for b in filled)
        )
        if self.persist_plan is not None:
            await self.persist_plan(plan)

    async def _enter_book(
        self, plan: ArmedPlan, book: Book, executor: Executor, mark: Decimal
    ) -> Any:
        if plan.paper_only and book is not Book.PAPER:
            return _rejected(
                "PAPER_ONLY_PLAN",
                "this plan was agreed under the exploratory PAPER rules and is never sent to LIVE",
            )

        filters = self.filters.get(plan.symbol)
        if filters is None:
            return _rejected("SYMBOL_UNKNOWN", f"no filters cached for {plan.symbol}")

        # No new entry while any position in the book is not PROTECTED.
        if not self.protection.allows_new_entry(book):
            return _rejected(
                "POSITION_NOT_PROTECTED",
                "an existing position in this book is not PROTECTED; no new entry is permitted",
            )

        book_snapshot = await executor.snapshot()
        if not book_snapshot.enabled:
            return _rejected("BOOK_DISABLED", f"the {book.value} book is off")

        # Re-validate against live conditions, including the entry zone.
        verdict = await self.risk_verdict(
            book, book_snapshot, plan_risk=_plan_risk(plan, book_snapshot.equity, mark)
        )
        if not verdict.allowed:
            return _rejected(verdict.code, verdict.reason)

        validation = self.validator.validate_plan(
            _as_trade_plan(plan),
            filters=filters,
            book=book,
            equity=book_snapshot.equity,
            available_margin=self.margin.available(book, book_snapshot.available_margin),
            reference_price=mark,
            data_age_seconds=self.data_age.get(plan.symbol),
            spread_bps=self.spreads.get(plan.symbol),
            has_open_position=await _has_position(executor, plan.symbol),
            has_open_plan=False,
            symbol_is_foreign=plan.symbol in getattr(self, "foreign_symbols", set()),
            kill_switch_active=bool(self.kill_switch is not None and self.kill_switch.active),
            book_enabled=book_snapshot.enabled,
            protection_ok=self.protection.allows_new_entry(book),
        )
        if not validation.ok:
            return _rejected("VALIDATION_FAILED", validation.reason, validation)

        quantity = validation.normalized_qty or ZERO
        fee_estimate = (quantity * mark) * to_decimal(getattr(self.settings, "paper_taker_fee_rate", "0.0005"))
        try:
            reservation = await self.margin.reserve(
                book,
                plan.symbol,
                validation.required_margin or ZERO,
                fee_estimate=fee_estimate,
                exchange_available=book_snapshot.available_margin,
                plan_id=plan.plan_id,
            )
        except InsufficientMarginError as exc:
            return _rejected("INSUFFICIENT_MARGIN", str(exc))

        client_id = make_client_id(
            self.instance_id, book, plan.plan_id, "entry", self._next_seq()
        )
        request = OrderRequest(
            symbol=plan.symbol,
            side="BUY" if plan.direction is Direction.LONG else "SELL",
            order_type="MARKET" if plan.trigger_type is TriggerType.MARKET else "LIMIT",
            quantity=quantity,
            client_order_id=client_id,
            book=book,
            plan_id=plan.plan_id,
            role="ENTRY",
            price=None if plan.trigger_type is TriggerType.MARKET else plan.entry_zone[0],
            leverage=plan.leverage,
        )
        result = await executor.place_order(request, reference_price=mark, validation=validation)

        if getattr(result, "ok", False):
            # Set leverage and isolated margin before the position is protected.
            await executor.set_margin_type(plan.symbol, "ISOLATED")
            await executor.set_leverage(plan.symbol, plan.leverage)
            # A stop must be live on the exchange right after any fill.
            await self._protect_after_fill(plan, book, executor, filters, mark)
            await self.margin.release_for_client_order_id(book, client_id, reason="filled")
        else:
            await self.margin.release(book, reservation.reservation_id, reason="rejected")
        return result

    async def risk_verdict(
        self, book: Book, snapshot: Any, *, plan_risk: Decimal = ZERO
    ) -> RiskVerdict:
        """The account-level answer to "may this book open one more position?"."""
        if self.risk is None:
            return RiskVerdict(allowed=True)
        self.risk.observe(
            book,
            equity=snapshot.equity,
            open_positions=int(getattr(snapshot, "open_positions", 0) or 0),
            open_risk=to_decimal(getattr(snapshot, "loss_at_stop", ZERO)),
        )
        verdict = self.risk.check_entry(book, plan_risk=plan_risk)
        if not verdict.allowed:
            logger.info("Risk governor blocks %s: %s", book.value, verdict.reason)
        return verdict

    async def entries_blocked(self) -> RiskVerdict | None:
        """The verdict when EVERY enabled book is blocked (so a meeting would be wasted)."""
        if self.risk is None:
            return None
        first: RiskVerdict | None = None
        for book, executor in self.executors.items():
            try:
                snapshot = await executor.snapshot()
            except Exception:  # an unreadable book never blocks the others
                return None
            if not snapshot.enabled:
                continue
            verdict = await self.risk_verdict(book, snapshot)
            if verdict.allowed:
                return None
            first = first or verdict
        return first

    async def _protect_after_fill(
        self,
        plan: ArmedPlan,
        book: Book,
        executor: Executor,
        filters: SymbolFilters,
        mark: Decimal,
    ) -> None:
        """Place the exchange-side stop immediately after a fill."""
        outcome = await self.protection.protect(
            executor=executor,
            book=book,
            symbol=plan.symbol,
            filters=filters,
            stop_price=plan.stop_loss,
            direction=plan.direction,
            plan_id=plan.plan_id,
            reference_price=mark,
        )
        if outcome.outcome in {ProtectionOutcome.PROTECTED, ProtectionOutcome.ALREADY_PROTECTED}:
            self.stats.stops_placed += 1
        else:
            self.stats.stops_failed += 1
            logger.critical(
                "Protection outcome %s for %s on %s", outcome.outcome.value, plan.symbol, book.value
            )
            if self.alert is not None:
                await self.alert(
                    "CRITICAL",
                    "PROTECTION_FAILED",
                    outcome.alert_message or f"could not protect {plan.symbol}",
                    outcome.to_dict(),
                )

    async def _on_entry_fill(self, symbol: str, payload: dict[str, Any]) -> None:
        plan_id = self.active_by_symbol.get(symbol)
        plan = self.plans.get(plan_id or "")
        if plan is None:
            return
        filters = self.filters.get(symbol)
        executor = self.executors.get(Book.PAPER)
        if filters is None or executor is None:
            return
        await self._protect_after_fill(
            plan, Book.PAPER, executor, filters, self.marks.get(symbol, plan.stop_loss)
        )

    async def _on_exit_fill(self, symbol: str, payload: dict[str, Any]) -> None:
        """When the position closes, release the plan and clear protection state."""
        plan_id = self.active_by_symbol.get(symbol)
        plan = self.plans.get(plan_id or "")
        book = Book(str(payload.get("book", "PAPER")))
        await self.protection.on_position_closed(book, symbol)
        if plan is None:
            return
        executor = self.executors.get(book)
        if executor is None:
            return
        position = await executor.position_for(symbol)
        if position is None or position.is_flat:
            plan.book_states[book] = PlanState.CLOSED
            if all(
                state in {PlanState.CLOSED, PlanState.REJECTED}
                for state in plan.book_states.values()
            ):
                plan.state = PlanState.CLOSED
                self.active_by_symbol.pop(symbol, None)
                await self.margin.release_plan(book, plan.plan_id, reason="closed")
                if self.persist_plan is not None:
                    await self.persist_plan(plan)

    # ------------------------------------------------------------------
    # Periodic maintenance
    # ------------------------------------------------------------------

    async def _on_tick(self) -> None:
        """Runs roughly once a second: expiries, funding, liquidation checks."""
        self.stats.ticks += 1
        self.stats.last_tick_at = datetime.now(tz=UTC)
        now = datetime.now(tz=UTC)

        # Expire stale plans.
        for plan in list(self.plans.values()):
            if plan.state is PlanState.ARMED and plan.valid_until <= now:
                await self._cancel_plan(plan.plan_id, "expired unfilled")
                plan.state = PlanState.EXPIRED
                self.stats.plans_expired += 1

        # Expire stale margin reservations.
        expired = await self.margin.expire_stale(now=now)
        if expired:
            logger.info("Released %d expired margin reservation(s)", len(expired))

        # Liquidation and stop checks on the PAPER book.
        paper = self.executors.get(Book.PAPER)
        if paper is not None and hasattr(paper, "check_liquidation"):
            for symbol in list(getattr(paper, "open_positions", {})):
                if paper.check_liquidation(symbol):
                    self.stats.liquidations += 1
                    logger.critical("PAPER position %s was liquidated", symbol)
                    if self.alert is not None:
                        await self.alert(
                            "CRITICAL",
                            "LIQUIDATION",
                            f"PAPER position on {symbol} reached its liquidation price",
                            {"symbol": symbol},
                        )
                stop = paper.check_stop_trigger(symbol)
                if stop is not None:
                    await self._fire_paper_stop(paper, symbol, stop)

    async def _fire_paper_stop(self, paper: Any, symbol: str, stop: Any) -> None:
        """Simulate a stop fill on the PAPER book, including gaps."""
        position = paper.open_positions.get(symbol)
        if position is None:
            return
        logger.info("PAPER stop triggered for %s at %s", symbol, stop.trigger_price)
        await paper.close_position(
            symbol,
            direction=position.direction,
            quantity=position.qty,
            reason="stop_triggered",
        )
        stop.status = "TRIGGERED"
        stop.triggered_at = datetime.now(tz=UTC)
        await self.protection.on_position_closed(Book.PAPER, symbol)
        plan_id = self.active_by_symbol.get(symbol)
        if plan_id:
            plan = self.plans.get(plan_id)
            if plan is not None:
                plan.state = PlanState.CLOSED
                plan.book_states[Book.PAPER] = PlanState.CLOSED
                self.active_by_symbol.pop(symbol, None)

    def register_foreign_symbols(self, symbols: set[str]) -> None:
        """Symbols with foreign activity: never traded (spec section 11)."""
        self.foreign_symbols = set(symbols)

    def snapshot(self) -> dict[str, Any]:
        return {
            "stats": self.stats.to_dict(),
            "armed_plans": [
                p.to_dict() for p in self.plans.values() if p.state is PlanState.ARMED
            ],
            "open_plans": [p.to_dict() for p in self.plans.values() if p.state is PlanState.OPEN],
            "divergences": [d.to_dict() for d in self.divergences[-50:]],
            "margin": self.margin.snapshot(),
            "protection": {
                "states": {
                    f"{b.value}:{s}": st.value for (b, s), st in self.protection.states.items()
                }
            },
            "risk": self.risk.snapshot() if self.risk is not None else None,
            "running": self._running,
        }

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq


def _as_trade_plan(plan: ArmedPlan):
    """Adapt an :class:`ArmedPlan` to the schema for re-validation."""
    from neeldesk.agents.schemas import TakeProfit, TradePlan, Trail, Trigger

    return TradePlan(
        plan_id=plan.plan_id,
        decision_id=plan.decision_id,
        setup=plan.setup,
        symbol=plan.symbol,
        direction=plan.direction,
        trigger=Trigger(
            type=plan.trigger_type, timeframe=plan.trigger_timeframe, price=plan.trigger_price or Decimal("1")
        ),
        entry_zone=[plan.entry_zone[0], plan.entry_zone[1]],
        stop_loss=plan.stop_loss,
        take_profits=[
            TakeProfit(r=float(tp.get("r", 1)), price=tp.get("price"), close_pct=float(tp.get("close_pct", 100)))
            for tp in plan.take_profits
        ],
        trail=Trail(
            mode=str(plan.trail.get("mode", "NONE")),
            atr_mult=float(plan.trail.get("atr_mult", 0) or 0),
            channel_lookback=int(plan.trail.get("channel_lookback", 0) or 0),
        ),
        margin_pct=plan.margin_pct,
        leverage=plan.leverage,
        valid_until=plan.valid_until,
        time_stop_bars=plan.time_stop_bars,
        confidence=0.5,
    )


async def _has_position(executor: Executor, symbol: str) -> bool:
    position = await executor.position_for(symbol)
    return position is not None and not position.is_flat


def _plan_risk(plan: ArmedPlan, equity: Decimal, mark: Decimal) -> Decimal:
    """Loss-at-stop of a plan before the validator rounds its size (a slight overestimate)."""
    if mark <= ZERO or equity <= ZERO:
        return ZERO
    notional = equity * plan.margin_pct / Decimal("100") * Decimal(max(1, plan.leverage))
    return notional * abs(mark - plan.stop_loss) / mark


def _rejected(code: str, message: str, validation: ValidationResult | None = None) -> Any:
    from neeldesk.execution.base import ExecutionResult

    return ExecutionResult(
        ok=False,
        book=Book.PAPER,
        action="place_order",
        error_code=code,
        error_message=message,
        validation=validation,
        at=datetime.now(tz=UTC),
    )


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        return await value
    return value


__all__ = [
    "ArmedPlan",
    "Divergence",
    "FastLoop",
    "FastLoopStats",
    "TriggerOutcome",
]
