"""PAPER and LIVE executor parity, fill model, and reconciliation tests.

Spec section 14: *"Same scenarios on both executors"*, plus the specific PAPER
fill-model cases (touch without trade-through, partial fill, gap through the
stop) and the reconciliation classifications.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from neeldesk.config import Book, Direction
from neeldesk.exchange.models import (
    AlgoOrderRequest,
    ExchangeAlgoOrder,
    ExchangeOrder,
    ExchangePosition,
    OrderRequest,
    SymbolFilters,
    make_client_id,
)
from neeldesk.execution.fills import (
    BookLevel,
    FillOutcome,
    OrderBookSnapshot,
    PaperFillModel,
    TradePrint,
)
from neeldesk.execution.paper import PaperExecutor
from neeldesk.execution.reconcile import Classification, Reconciler, classify_client_id

FILTERS = SymbolFilters(
    symbol="TESTUSDT",
    tick_size=Decimal("0.01"),
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    min_notional=Decimal("5"),
)


def book(bid: str = "99.99", ask: str = "100.01", qty: str = "1000") -> OrderBookSnapshot:
    return OrderBookSnapshot(
        symbol="TESTUSDT",
        bids=[BookLevel(price=Decimal(bid), qty=Decimal(qty))],
        asks=[BookLevel(price=Decimal(ask), qty=Decimal(qty))],
    )


def market_order(qty: str = "1", side: str = "BUY", cid: str = "ND_t") -> OrderRequest:
    return OrderRequest(
        symbol="TESTUSDT", side=side, order_type="MARKET", quantity=Decimal(qty),
        client_order_id=cid, book=Book.PAPER,
    )


# --------------------------------------------------------------------------
# PAPER fill model: trade-through, partials, gaps
# --------------------------------------------------------------------------


def test_limit_fill_requires_trade_through_not_a_touch() -> None:
    """Spec section 11: "a touch is not enough"."""
    model = PaperFillModel()
    now = datetime.now(tz=UTC)
    # Price touches the limit exactly but prints less than the estimated queue
    # ahead, so the order sits behind the queue and does not fill.
    touching = [TradePrint(price=Decimal("100.00"), qty=Decimal("2"), at=now)]
    result = model.fill_limit(
        side="BUY", quantity=Decimal("1"), limit_price=Decimal("100"),
        prints=touching, filters=FILTERS, queue_ahead_at_arrival=Decimal("5"),
    )
    assert result.outcome is FillOutcome.NO_FILL
    assert "touch is not enough" in result.reason

    # A genuine trade-through fills.
    through = [TradePrint(price=Decimal("99.99"), qty=Decimal("1"), at=now)]
    filled = model.fill_limit(
        side="BUY", quantity=Decimal("1"), limit_price=Decimal("100"),
        prints=through, filters=FILTERS,
    )
    assert filled.outcome is FillOutcome.FILLED
    assert filled.is_maker


def test_limit_fill_can_be_partial_after_queue() -> None:
    model = PaperFillModel()
    now = datetime.now(tz=UTC)
    # Volume at the level only just clears the queue, leaving less than the order.
    prints = [TradePrint(price=Decimal("100"), qty=Decimal("3"), at=now)]
    result = model.fill_limit(
        side="BUY", quantity=Decimal("10"), limit_price=Decimal("100"),
        prints=prints, filters=FILTERS, queue_ahead_at_arrival=Decimal("2"),
    )
    assert result.outcome is FillOutcome.PARTIAL
    assert result.filled_qty == Decimal("1")
    assert result.partial_reason


def test_marketable_fill_walks_the_book() -> None:
    model = PaperFillModel()
    snapshot = OrderBookSnapshot(
        symbol="TESTUSDT",
        bids=[BookLevel(price=Decimal("99.99"), qty=Decimal("100"))],
        asks=[
            BookLevel(price=Decimal("100.01"), qty=Decimal("0.5")),
            BookLevel(price=Decimal("100.05"), qty=Decimal("10")),
        ],
    )
    result = model.fill_marketable(
        side="BUY", quantity=Decimal("2"), book=snapshot, filters=FILTERS
    )
    assert result.filled
    # Volume-weighted across both levels: (0.5*100.01 + 1.5*100.05)/2
    expected = (Decimal("0.5") * Decimal("100.01") + Decimal("1.5") * Decimal("100.05")) / Decimal("2")
    assert result.avg_price == pytest.approx(expected, abs=Decimal("0.01"))
    assert result.levels_consumed == 2


def test_marketable_fill_reports_sensitivity_prices() -> None:
    model = PaperFillModel()
    result = model.fill_marketable(
        side="BUY", quantity=Decimal("1"), book=book(), filters=FILTERS
    )
    assert result.optimistic_price is not None
    assert result.pessimistic_price is not None
    # Pessimistic must be no better than optimistic for the buyer.
    assert result.pessimistic_price >= result.optimistic_price


def test_thin_book_pays_impact_on_the_remainder() -> None:
    model = PaperFillModel()
    thin = OrderBookSnapshot(
        symbol="TESTUSDT",
        bids=[BookLevel(price=Decimal("99.99"), qty=Decimal("0.1"))],
        asks=[BookLevel(price=Decimal("100.01"), qty=Decimal("0.1"))],
    )
    result = model.fill_marketable(
        side="BUY", quantity=Decimal("10"), book=thin, filters=FILTERS
    )
    assert result.filled
    assert result.detail.get("thin_book") is True
    assert result.avg_price > Decimal("100.01"), "a thin book must cost more, never less"


def test_stop_fill_honours_a_gap_past_the_stop() -> None:
    """Spec section 11: gaps fill worse than the stop, never at it."""
    model = PaperFillModel()
    gapped = OrderBookSnapshot(
        symbol="TESTUSDT",
        bids=[BookLevel(price=Decimal("95.00"), qty=Decimal("100"))],
        asks=[BookLevel(price=Decimal("95.01"), qty=Decimal("100"))],
    )
    result = model.fill_stop(
        side="SELL", quantity=Decimal("1"), stop_price=Decimal("98"),
        book=gapped, filters=FILTERS, gap_price=Decimal("95.00"),
    )
    assert result.filled
    assert result.avg_price <= Decimal("95.01"), "the fill must be at the gapped price"
    assert result.detail.get("gapped_past_stop") is True


def test_no_book_means_rejection_not_an_invented_fill() -> None:
    model = PaperFillModel()
    empty = OrderBookSnapshot(symbol="TESTUSDT", bids=[], asks=[])
    result = model.fill_marketable(
        side="BUY", quantity=Decimal("1"), book=empty, filters=FILTERS
    )
    assert result.outcome is FillOutcome.REJECTED
    assert "no order-book depth" in result.reason


def test_funding_sign_convention() -> None:
    model = PaperFillModel()
    long_payment = model.funding_payment(
        direction=Direction.LONG, quantity=Decimal("1"),
        mark_price=Decimal("100"), funding_rate=Decimal("0.0001"),
    )
    short_payment = model.funding_payment(
        direction=Direction.SHORT, quantity=Decimal("1"),
        mark_price=Decimal("100"), funding_rate=Decimal("0.0001"),
    )
    assert long_payment > 0, "a LONG pays positive funding"
    assert short_payment < 0, "a SHORT receives positive funding"
    assert long_payment == -short_payment


# --------------------------------------------------------------------------
# PAPER executor behaviour
# --------------------------------------------------------------------------


async def test_paper_executor_entry_and_snapshot(paper_executor: PaperExecutor) -> None:
    result = await paper_executor.place_order(market_order("1"), reference_price=Decimal("100"))
    assert result.ok and result.filled_qty == Decimal("1")
    snapshot = await paper_executor.snapshot()
    assert snapshot.open_positions == 1
    assert snapshot.fees_paid > 0
    assert isinstance(snapshot.equity, Decimal)


async def test_paper_executor_refuses_without_depth(paper_executor: PaperExecutor) -> None:
    paper_executor.books.clear()
    result = await paper_executor.place_order(market_order("1"), reference_price=Decimal("100"))
    assert not result.ok
    assert result.error_code == "NO_DEPTH"


async def test_paper_executor_rejects_below_minimum(paper_executor: PaperExecutor) -> None:
    result = await paper_executor.place_order(
        market_order("0.0001"), reference_price=Decimal("100")
    )
    assert not result.ok


async def test_paper_stop_order_rests_until_triggered(paper_executor: PaperExecutor) -> None:
    await paper_executor.place_order(market_order("1"), reference_price=Decimal("100"))
    request = AlgoOrderRequest(
        symbol="TESTUSDT", side="SELL", order_type="STOP_MARKET",
        trigger_price=Decimal("98"), client_algo_id="ND_stop", book=Book.PAPER,
        close_position=True,
    )
    result = await paper_executor.place_algo_order(request, reference_price=Decimal("100"))
    assert result.ok
    assert await paper_executor.open_algo_orders()


async def test_paper_stop_triggers_when_mark_crosses(paper_executor: PaperExecutor) -> None:
    await paper_executor.place_order(market_order("1"), reference_price=Decimal("100"))
    await paper_executor.place_algo_order(
        AlgoOrderRequest(
            symbol="TESTUSDT", side="SELL", order_type="STOP_MARKET",
            trigger_price=Decimal("98"), client_algo_id="ND_stop", book=Book.PAPER,
            close_position=True,
        ),
        reference_price=Decimal("100"),
    )
    paper_executor.update_mark("TESTUSDT", Decimal("97.5"))
    stop = paper_executor.check_stop_trigger("TESTUSDT")
    assert stop is not None, "the stop must trigger once the mark crosses it"


async def test_paper_close_position_reduces_to_flat(paper_executor: PaperExecutor) -> None:
    await paper_executor.place_order(market_order("1"), reference_price=Decimal("100"))
    result = await paper_executor.close_position(
        "TESTUSDT", direction=Direction.LONG, quantity=Decimal("1"), reason="test"
    )
    assert result.ok
    position = await paper_executor.position_for("TESTUSDT")
    assert position is None or position.is_flat


async def test_paper_liquidation_detection(paper_executor: PaperExecutor) -> None:
    await paper_executor.place_order(
        OrderRequest(
            symbol="TESTUSDT", side="BUY", order_type="MARKET", quantity=Decimal("1"),
            client_order_id="ND_lev", book=Book.PAPER, leverage=10,
        ),
        reference_price=Decimal("100"),
    )
    position = paper_executor.open_positions["TESTUSDT"]
    paper_executor.update_mark("TESTUSDT", position.liquidation_price - Decimal("0.01"))
    assert paper_executor.check_liquidation("TESTUSDT")


# --------------------------------------------------------------------------
# Reconciliation
# --------------------------------------------------------------------------


def test_client_id_classification() -> None:
    ours = make_client_id("nd-a", Book.PAPER, "plan_1", "entry", 1)
    foreign = make_client_id("nd-b", Book.PAPER, "plan_1", "entry", 1)
    manual = "web_abc123"
    assert classify_client_id(ours, "nd-a") is Classification.OURS
    assert classify_client_id(foreign, "nd-a") is Classification.FOREIGN_INSTANCE
    assert classify_client_id(manual, "nd-a") is Classification.FOREIGN
    assert classify_client_id(None, "nd-a") is Classification.FOREIGN


class FakeReconcileExecutor:
    def __init__(self, orders, algos, positions) -> None:
        self._orders = orders
        self._algos = algos
        self._positions = positions
        self.cancelled: list[str] = []

    async def open_orders(self):
        return self._orders

    async def open_algo_orders(self):
        return self._algos

    async def positions(self, *, include_foreign: bool = True):
        return self._positions

    async def cancel_all_orders(self, symbol):
        self.cancelled.append(f"orders:{symbol}")

    async def cancel_all_algo_orders(self, symbol):
        self.cancelled.append(f"algos:{symbol}")


def _order(cid: str, symbol: str = "TESTUSDT") -> ExchangeOrder:
    return ExchangeOrder(
        symbol=symbol, order_id="1", client_order_id=cid, side="BUY", order_type="MARKET",
        status="NEW", quantity=Decimal("1"), executed_qty=Decimal("0"),
        price=Decimal("0"), avg_price=Decimal("0"), stop_price=Decimal("0"),
        reduce_only=False, position_side="BOTH", updated_at=datetime.now(tz=UTC),
    )


def _position(symbol: str = "TESTUSDT", qty: str = "1") -> ExchangePosition:
    return ExchangePosition(
        symbol=symbol, position_side="BOTH", quantity=Decimal(qty),
        entry_price=Decimal("100"), mark_price=Decimal("100"),
        unrealized_pnl=Decimal("0"), liquidation_price=Decimal("90"),
        leverage=10, isolated_margin=Decimal("10"), margin_type="ISOLATED",
    )


async def test_reconcile_detects_a_foreign_instance() -> None:
    foreign = make_client_id("nd-other", Book.PAPER, "plan_9", "entry", 1)
    executor = FakeReconcileExecutor([_order(foreign)], [], [])
    alerts: list[tuple] = []

    async def alert(level, code, message, detail):
        alerts.append((level, code))

    reconciler = Reconciler(instance_id="nd-a", alert=alert)
    report = await reconciler.reconcile(executor, Book.PAPER)
    assert report.foreign_instance_detected is True
    assert ("CRITICAL", "FOREIGN_INSTANCE") in alerts
    assert reconciler.foreign_instance_detected[Book.PAPER] is True


async def test_reconcile_cleans_up_orphans() -> None:
    ours = make_client_id("nd-a", Book.PAPER, "plan_gone", "entry", 1)
    executor = FakeReconcileExecutor([_order(ours)], [], [])
    reconciler = Reconciler(
        instance_id="nd-a", known_plan_ids=lambda: ["plan_current"]
    )
    report = await reconciler.reconcile(executor, Book.PAPER)
    assert "TESTUSDT" in report.orphan_symbols
    assert any("TESTUSDT" in call for call in executor.cancelled)


async def test_reconcile_adopts_our_own_orders() -> None:
    ours = make_client_id("nd-a", Book.PAPER, "plan_current", "entry", 1)
    executor = FakeReconcileExecutor([_order(ours)], [], [_position()])
    reconciler = Reconciler(instance_id="nd-a", known_plan_ids=lambda: ["plan_current"])
    report = await reconciler.reconcile(executor, Book.PAPER)
    assert report.foreign_instance_detected is False
    classifications = {o.classification for o in report.orders}
    assert Classification.OURS in classifications


async def test_reconcile_marks_unprotected_positions() -> None:
    ours = make_client_id("nd-a", Book.PAPER, "plan_current", "entry", 1)
    executor = FakeReconcileExecutor([_order(ours)], [], [_position()])
    reconciler = Reconciler(instance_id="nd-a", known_plan_ids=lambda: ["plan_current"])
    report = await reconciler.reconcile(executor, Book.PAPER)
    assert "TESTUSDT" in report.unprotected_symbols, "a position without a stop must be flagged"


async def test_reconcile_never_touches_foreign_positions() -> None:
    executor = FakeReconcileExecutor([_order("manual_order")], [], [_position("MANUALUSDT")])
    reconciler = Reconciler(instance_id="nd-a")
    report = await reconciler.reconcile(executor, Book.PAPER)
    assert "MANUALUSDT" in report.foreign_symbols
    assert not any("MANUALUSDT" in call for call in executor.cancelled), (
        "a FOREIGN symbol must never have its orders cancelled"
    )


async def test_an_unreachable_exchange_is_one_warning_not_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from neeldesk.exchange.rest import BinanceAPIError

    class BadKey:
        async def open_orders(self) -> list[object]:
            raise BinanceAPIError(-2014, "API-key format invalid.", status_code=401)

    with caplog.at_level(logging.WARNING, logger="neeldesk.execution.reconcile"):
        report = await Reconciler(instance_id="nd-main-01").reconcile(BadKey(), Book.LIVE)
    assert report.ok is False and "-2014" in (report.error or "")
    records = [r for r in caplog.records if r.name == "neeldesk.execution.reconcile"]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert records[0].exc_info is None


def test_a_repeating_snapshot_failure_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from neeldesk.api import app as api_app

    api_app._snapshot_log_seen.clear()
    with caplog.at_level(logging.WARNING, logger="neeldesk.api"):
        for _ in range(5):
            api_app._log_snapshot_failure("LIVE", RuntimeError("bad key"))
        api_app._log_snapshot_failure("LIVE", RuntimeError("a different problem"))
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
