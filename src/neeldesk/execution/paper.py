"""The PAPER executor.

A complete simulated book that mirrors the LIVE executor's interface, using the
conservative fill model in :mod:`neeldesk.execution.fills` (DECISIONS.md D-08).

State kept in memory and (optionally) persisted by the caller:

* cash balance, realised PnL, fees and funding paid,
* open positions with their isolated margin, stop and liquidation price,
* resting orders and algo orders,
* fills with per-fill sensitivity deltas.

The executor never invents a fill: when the order book is missing, a marketable
order is *rejected* rather than filled at an assumed price.  That is the whole
point of a conservative PAPER book.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Callable, Sequence

from neeldesk.config import Book, Direction
from neeldesk.exchange.models import (
    AccountSnapshot,
    AlgoOrderRequest,
    ExchangeAlgoOrder,
    ExchangeOrder,
    ExchangePosition,
    OrderRequest,
    SymbolFilters,
)
from neeldesk.execution.base import BookSnapshot, ExecutionResult, Executor
from neeldesk.execution.fills import (
    BookLevel,
    FillOutcome,
    OrderBookSnapshot,
    PaperFillModel,
    TradePrint,
)
from neeldesk.execution.validator import OrderValidator, ValidationResult
from neeldesk.money import ZERO, round_step_down, round_tick, to_decimal

logger = logging.getLogger("neeldesk.execution.paper")


@dataclass(slots=True)
class PaperPosition:
    """A simulated open position."""

    symbol: str
    direction: Direction
    qty: Decimal
    entry_price: Decimal
    leverage: int
    isolated_margin: Decimal
    stop_price: Decimal = ZERO
    liquidation_price: Decimal = ZERO
    mark_price: Decimal = ZERO
    plan_id: str | None = None
    realized_pnl: Decimal = ZERO
    fees_paid: Decimal = ZERO
    funding_paid: Decimal = ZERO
    opened_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    #: Per-symbol maintenance margin rate from the leverage bracket table.
    maintenance_rate: Decimal = Decimal("0.005")

    @property
    def notional(self) -> Decimal:
        return self.qty * self.entry_price

    @property
    def unrealized(self) -> Decimal:
        if self.mark_price <= 0:
            return ZERO
        if self.direction is Direction.LONG:
            return (self.mark_price - self.entry_price) * self.qty
        return (self.entry_price - self.mark_price) * self.qty

    def loss_at_stop(self) -> Decimal:
        if self.stop_price <= 0:
            return ZERO
        if self.direction is Direction.LONG:
            return (self.stop_price - self.entry_price) * self.qty
        return (self.entry_price - self.stop_price) * self.qty

    def to_exchange_position(self, *, foreign: bool = False, has_stop: bool = False) -> ExchangePosition:
        signed = self.qty if self.direction is Direction.LONG else -self.qty
        return ExchangePosition(
            symbol=self.symbol,
            position_side="BOTH",
            quantity=signed,
            entry_price=self.entry_price,
            mark_price=self.mark_price or self.entry_price,
            unrealized_pnl=self.unrealized,
            liquidation_price=self.liquidation_price,
            leverage=self.leverage,
            isolated_margin=self.isolated_margin,
            margin_type="ISOLATED",
            raw={
                "neeldesk_ours": not foreign,
                "neeldesk_foreign": foreign,
                "neeldesk_has_stop": has_stop or self.stop_price > 0,
                "plan_id": self.plan_id,
                "book": Book.PAPER.value,
            },
        )


@dataclass(slots=True)
class PaperOrder:
    """A resting simulated order."""

    client_order_id: str
    symbol: str
    side: str
    order_type: str
    qty: Decimal
    price: Decimal | None = None
    stop_price: Decimal | None = None
    reduce_only: bool = False
    close_position: bool = False
    status: str = "NEW"
    filled_qty: Decimal = ZERO
    avg_price: Decimal = ZERO
    role: str = "ENTRY"
    plan_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    reject_reason: str | None = None

    @property
    def is_open(self) -> bool:
        return self.status in {"NEW", "PARTIALLY_FILLED"}

    def to_exchange_order(self) -> ExchangeOrder:
        return ExchangeOrder(
            symbol=self.symbol,
            order_id=self.client_order_id,
            client_order_id=self.client_order_id,
            side=self.side,
            order_type=self.order_type,
            status=self.status,
            quantity=self.qty,
            executed_qty=self.filled_qty,
            price=self.price or ZERO,
            avg_price=self.avg_price,
            stop_price=self.stop_price or ZERO,
            reduce_only=self.reduce_only,
            position_side="BOTH",
            updated_at=self.updated_at,
            raw={"book": Book.PAPER.value, "plan_id": self.plan_id},
        )


@dataclass(slots=True)
class PaperAlgoOrder:
    """A resting simulated conditional order."""

    client_algo_id: str
    symbol: str
    side: str
    order_type: str
    trigger_price: Decimal
    qty: Decimal | None
    close_position: bool = False
    reduce_only: bool = True
    working_type: str = "MARK_PRICE"
    status: str = "NEW"
    role: str = "STOP"
    plan_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    triggered_at: datetime | None = None

    @property
    def is_open(self) -> bool:
        return self.status in {"NEW", "TRIGGERED"}

    def to_exchange_algo(self) -> ExchangeAlgoOrder:
        return ExchangeAlgoOrder(
            symbol=self.symbol,
            algo_id=self.client_algo_id,
            client_algo_id=self.client_algo_id,
            algo_type="CONDITIONAL",
            order_type=self.order_type,
            side=self.side,
            status=self.status,
            trigger_price=self.trigger_price,
            working_type=self.working_type,
            quantity=self.qty,
            close_position=self.close_position,
            reduce_only=self.reduce_only,
            position_side="BOTH",
            book_time=self.created_at,
            raw={"book": Book.PAPER.value, "plan_id": self.plan_id},
        )


@dataclass(slots=True)
class PaperFill:
    """A recorded simulated fill."""

    book: Book
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    fee: Decimal
    is_maker: bool
    role: str
    ts: datetime
    realized_pnl: Decimal = ZERO
    plan_id: str | None = None
    sensitivity: str | None = None
    pessimistic_price: Decimal | None = None
    optimistic_price: Decimal | None = None
    trade_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book.value,
            "symbol": self.symbol,
            "side": self.side,
            "qty": str(self.qty),
            "price": str(self.price),
            "fee": str(self.fee),
            "is_maker": self.is_maker,
            "role": self.role,
            "ts": self.ts.isoformat(),
            "realized_pnl": str(self.realized_pnl),
            "plan_id": self.plan_id,
            "sensitivity": self.sensitivity,
            "pessimistic_price": str(self.pessimistic_price) if self.pessimistic_price else None,
            "optimistic_price": str(self.optimistic_price) if self.optimistic_price else None,
        }


#: Called with a fill so the caller can persist it.
FillHook = Callable[[PaperFill], Any]


class PaperExecutor(Executor):
    """The simulated book."""

    def __init__(
        self,
        *,
        start_balance: Decimal = Decimal("20"),
        latency_ms: int = 150,
        maker_fee_rate: Decimal = Decimal("0.0002"),
        taker_fee_rate: Decimal = Decimal("0.0005"),
        queue_factor: Decimal = Decimal("1.0"),
        filters: dict[str, SymbolFilters] | None = None,
        validator: OrderValidator | None = None,
        fill_hook: FillHook | None = None,
        seed: int | None = 20261220,
    ) -> None:
        super().__init__(Book.PAPER)
        self._enabled = True
        self.start_balance = to_decimal(start_balance)
        self.cash = to_decimal(start_balance)
        self.realized_pnl = ZERO
        self.fees_paid = ZERO
        self.funding_paid = ZERO
        self.peak_equity = to_decimal(start_balance)
        self.model = PaperFillModel(
            latency_ms=latency_ms,
            maker_fee_rate=maker_fee_rate,
            taker_fee_rate=taker_fee_rate,
            queue_factor=queue_factor,
            seed=seed,
        )
        self.validator = validator or OrderValidator()
        self.filters = filters or {}
        # NOTE: the open-position/order collections are named with an ``_open``
        # prefix so they cannot shadow the ``positions()``/``open_orders()``
        # coroutine methods required by the Executor interface.
        self._positions: dict[str, PaperPosition] = {}
        self._orders: dict[str, PaperOrder] = {}
        self._algos: dict[str, PaperAlgoOrder] = {}
        self.fills: list[PaperFill] = []
        self.books: dict[str, OrderBookSnapshot] = {}
        self.prints: dict[str, list[TradePrint]] = {}
        self.marks: dict[str, Decimal] = {}
        self._fill_hook = fill_hook
        self._seq = 0
        self.foreign_symbols: set[str] = set()

    # ------------------------------------------------------------------
    # Convenience accessors (read-only views for the engine and tests)
    # ------------------------------------------------------------------

    @property
    def open_positions(self) -> dict[str, PaperPosition]:
        """Open PAPER positions keyed by symbol."""
        return self._positions

    @property
    def resting_orders(self) -> dict[str, PaperOrder]:
        """Resting PAPER orders keyed by client order ID."""
        return self._orders

    @property
    def resting_algo_orders(self) -> dict[str, PaperAlgoOrder]:
        """Resting PAPER conditional orders keyed by client algo ID."""
        return self._algos

    # ------------------------------------------------------------------
    # Market data feeds (driven by the engine)
    # ------------------------------------------------------------------

    def update_book(self, snapshot: OrderBookSnapshot) -> None:
        self.books[snapshot.symbol] = snapshot
        mid = snapshot.mid
        if mid is not None:
            self.marks[snapshot.symbol] = mid

    def update_mark(self, symbol: str, price: Decimal) -> None:
        self.marks[symbol] = to_decimal(price)
        position = self._positions.get(symbol)
        if position is not None:
            position.mark_price = to_decimal(price)

    def add_print(self, symbol: str, print_: TradePrint, *, keep: int = 500) -> None:
        bucket = self.prints.setdefault(symbol, [])
        bucket.append(print_)
        if len(bucket) > keep:
            del bucket[:-keep]
        self.update_mark(symbol, print_.price)

    def register_filters(self, filters: SymbolFilters) -> None:
        self.filters[filters.symbol] = filters

    # ------------------------------------------------------------------
    # Executor interface
    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def set_enabled(self, enabled: bool, *, actor: str = "operator") -> None:
        self._enabled = bool(enabled)
        logger.info("PAPER book %s by %s", "enabled" if enabled else "disabled", actor)

    async def snapshot(self) -> BookSnapshot:
        unrealized = sum((p.unrealized for p in self._positions.values()), ZERO)
        equity = self.cash + unrealized
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = (
            float((self.peak_equity - equity) / self.peak_equity * Decimal("100"))
            if self.peak_equity > 0
            else 0.0
        )
        margin_used = sum((p.isolated_margin for p in self._positions.values()), ZERO)
        loss_at_stop = sum((p.loss_at_stop() for p in self._positions.values()), ZERO)
        exposure = (
            float(sum((p.notional for p in self._positions.values()), ZERO) / equity * Decimal("100"))
            if equity > 0
            else 0.0
        )
        return BookSnapshot(
            book=Book.PAPER,
            enabled=self._enabled,
            equity=equity,
            cash=self.cash,
            unrealized=unrealized,
            realized_today=self.realized_pnl,
            day_pnl=self.realized_pnl + unrealized,
            peak_equity=self.peak_equity,
            drawdown_pct=drawdown,
            fees_paid=self.fees_paid,
            funding_paid=self.funding_paid,
            margin_used=margin_used,
            available_margin=self.cash - margin_used,
            open_positions=len(self._positions),
            loss_at_stop=loss_at_stop,
            exposure_pct=exposure,
            foreign_positions=len(self.foreign_symbols),
        )

    async def account(self) -> AccountSnapshot:
        unrealized = sum((p.unrealized for p in self._positions.values()), ZERO)
        margin_used = sum((p.isolated_margin for p in self._positions.values()), ZERO)
        equity = self.cash + unrealized
        return AccountSnapshot(
            total_wallet_balance=self.cash,
            total_unrealized_profit=unrealized,
            total_margin_balance=equity,
            available_balance=self.cash - margin_used,
            total_initial_margin=margin_used,
            total_maint_margin=margin_used * Decimal("0.005"),
            total_position_initial_margin=margin_used,
            total_open_order_initial_margin=ZERO,
            raw={"book": Book.PAPER.value, "simulated": True},
        )

    async def positions(self, *, include_foreign: bool = True) -> list[ExchangePosition]:
        return [
            p.to_exchange_position(
                foreign=p.symbol in self.foreign_symbols,
                has_stop=any(
                    a.symbol == p.symbol and a.is_open and a.role == "STOP"
                    for a in self._algos.values()
                ),
            )
            for p in self._positions.values()
        ]

    async def open_orders(self) -> list[ExchangeOrder]:
        return [o.to_exchange_order() for o in self._orders.values() if o.is_open]

    async def open_algo_orders(self) -> list[ExchangeAlgoOrder]:
        return [a.to_exchange_algo() for a in self._algos.values() if a.is_open]

    async def position_for(self, symbol: str) -> ExchangePosition | None:
        position = self._positions.get(symbol)
        if position is None:
            return None
        return position.to_exchange_position(
            foreign=symbol in self.foreign_symbols,
            has_stop=any(
                a.symbol == symbol and a.is_open and a.role == "STOP"
                for a in self._algos.values()
            ),
        )

    # -- mutation ----------------------------------------------------------

    async def place_order(
        self,
        request: OrderRequest,
        *,
        reference_price: Decimal,
        validation: ValidationResult | None = None,
    ) -> ExecutionResult:
        filters = self.filters.get(request.symbol)
        if filters is None:
            return self._fail(request, "SYMBOL_UNKNOWN", f"No filters cached for {request.symbol}")

        result = validation or self.validator.validate_order(
            request, filters=filters, reference_price=reference_price
        )
        if not result.ok:
            order = PaperOrder(
                client_order_id=request.client_order_id,
                symbol=request.symbol,
                side=request.side,
                order_type=request.order_type,
                qty=request.quantity,
                price=request.price,
                stop_price=request.stop_price,
                reduce_only=request.reduce_only,
                close_position=request.close_position,
                status="REJECTED",
                role=request.role,
                plan_id=request.plan_id,
                reject_reason=result.reason,
            )
            self._orders[request.client_order_id] = order
            return self._fail(request, "REJECTED", result.reason, validation=result)

        qty = result.normalized_qty or request.quantity
        book = self.books.get(request.symbol)
        prints = self.prints.get(request.symbol, [])
        side = request.side
        is_entry = request.role == "ENTRY"

        if request.order_type == "MARKET":
            if book is None:
                return self._fail(
                    request,
                    "NO_DEPTH",
                    "No order-book snapshot is available; refusing to invent a PAPER fill.",
                )
            fill = self.model.fill_marketable(
                side=side, quantity=qty, book=book, filters=filters
            )
        elif request.order_type in {"LIMIT", "LIMIT_TOUCH"}:
            if request.price is None:
                return self._fail(request, "NO_PRICE", "A limit order requires a price.")
            fill = self.model.fill_limit(
                side=side,
                quantity=qty,
                limit_price=request.price,
                prints=prints,
                filters=filters,
                queue_ahead_at_arrival=self._queue_ahead(book, side, request.price),
            )
        elif request.order_type in {"STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET"}:
            # A conditional order only fills once its trigger has been reached.
            trigger = request.stop_price or request.price
            if trigger is None or not self._trigger_hit(
                request.order_type, side, trigger, request.symbol
            ):
                order = PaperOrder(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=side,
                    order_type=request.order_type,
                    qty=qty,
                    price=request.price,
                    stop_price=request.stop_price,
                    reduce_only=request.reduce_only,
                    close_position=request.close_position,
                    status="NEW",
                    role=request.role,
                    plan_id=request.plan_id,
                )
                self._orders[request.client_order_id] = order
                return ExecutionResult(
                    ok=True,
                    book=self.book,
                    action="place_order",
                    symbol=request.symbol,
                    client_order_id=request.client_order_id,
                    status="NEW",
                    at=datetime.now(tz=UTC),
                    raw={"note": "conditional order resting until its trigger is reached"},
                )
            if book is None:
                return self._fail(
                    request, "NO_DEPTH", "No order-book snapshot for a triggered stop."
                )
            fill = self.model.fill_stop(
                side=side,
                quantity=qty,
                stop_price=trigger,
                book=book,
                filters=filters,
                gap_price=self.marks.get(request.symbol),
            )
        else:
            return self._fail(
                request, "UNSUPPORTED_ORDER_TYPE", f"{request.order_type} is not supported."
            )

        return await self._apply_fill(request, fill, qty, is_entry=is_entry)

    async def cancel_order(
        self, symbol: str, *, client_order_id: str | None = None, order_id: str | None = None
    ) -> ExecutionResult:
        key = client_order_id or order_id
        order = self._orders.get(key) if key else None
        if order is None:
            for candidate in self._orders.values():
                if candidate.symbol == symbol and candidate.is_open:
                    order = candidate
                    break
        if order is None:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="cancel_order",
                symbol=symbol,
                error_code="NOT_FOUND",
                error_message="No matching PAPER order",
                at=datetime.now(tz=UTC),
            )
        order.status = "CANCELED"
        order.updated_at = datetime.now(tz=UTC)
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="cancel_order",
            symbol=symbol,
            client_order_id=order.client_order_id,
            status="CANCELED",
            at=datetime.now(tz=UTC),
        )

    async def cancel_all_orders(self, symbol: str) -> ExecutionResult:
        cancelled = 0
        for order in self._orders.values():
            if order.symbol == symbol and order.is_open:
                order.status = "CANCELED"
                order.updated_at = datetime.now(tz=UTC)
                cancelled += 1
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="cancel_all_orders",
            symbol=symbol,
            status="CANCELED",
            raw={"cancelled": cancelled},
            at=datetime.now(tz=UTC),
        )

    async def place_algo_order(
        self,
        request: AlgoOrderRequest,
        *,
        reference_price: Decimal,
        validation: ValidationResult | None = None,
    ) -> ExecutionResult:
        filters = self.filters.get(request.symbol)
        if filters is None:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="place_algo_order",
                symbol=request.symbol,
                error_code="SYMBOL_UNKNOWN",
                error_message=f"No filters cached for {request.symbol}",
                at=datetime.now(tz=UTC),
            )
        position = self._positions.get(request.symbol)
        position_qty = ZERO
        position_direction: Direction | None = None
        liquidation: Decimal | None = None
        if position is not None:
            position_qty = position.qty if position.direction is Direction.LONG else -position.qty
            position_direction = position.direction
            liquidation = position.liquidation_price

        result = validation or self.validator.validate_algo_order(
            request,
            filters=filters,
            reference_price=reference_price,
            position_qty=position_qty,
            position_direction=position_direction,
            liquidation=liquidation,
        )
        if not result.ok:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="place_algo_order",
                symbol=request.symbol,
                client_algo_id=request.client_algo_id,
                error_code="REJECTED",
                error_message=result.reason,
                validation=result,
                at=datetime.now(tz=UTC),
            )

        # Idempotency: the same clientAlgoId never creates a duplicate stop.
        existing = self._algos.get(request.client_algo_id)
        if existing is not None and existing.is_open:
            return ExecutionResult(
                ok=True,
                book=self.book,
                action="place_algo_order",
                symbol=request.symbol,
                client_algo_id=request.client_algo_id,
                status=existing.status,
                raw={"note": "duplicate clientAlgoId; existing order returned"},
                at=datetime.now(tz=UTC),
            )

        algo = PaperAlgoOrder(
            client_algo_id=request.client_algo_id,
            symbol=request.symbol,
            side=request.side,
            order_type=request.order_type,
            trigger_price=to_decimal(request.trigger_price),
            qty=to_decimal(request.quantity) if request.quantity is not None else None,
            close_position=request.close_position,
            reduce_only=request.reduce_only,
            working_type=request.working_type,
            role=request.role,
            plan_id=request.plan_id,
        )
        self._algos[request.client_algo_id] = algo
        if request.role == "STOP" and position is not None:
            position.stop_price = algo.trigger_price
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="place_algo_order",
            symbol=request.symbol,
            client_algo_id=request.client_algo_id,
            status="NEW",
            at=datetime.now(tz=UTC),
        )

    async def cancel_algo_order(
        self, symbol: str, *, client_algo_id: str | None = None, algo_id: str | None = None
    ) -> ExecutionResult:
        key = client_algo_id or algo_id
        algo = self._algos.get(key) if key else None
        if algo is None:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="cancel_algo_order",
                symbol=symbol,
                error_code="NOT_FOUND",
                error_message="No matching PAPER algo order",
                at=datetime.now(tz=UTC),
            )
        algo.status = "CANCELED"
        position = self._positions.get(symbol)
        if position is not None and algo.role == "STOP":
            position.stop_price = ZERO
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="cancel_algo_order",
            symbol=symbol,
            client_algo_id=algo.client_algo_id,
            status="CANCELED",
            at=datetime.now(tz=UTC),
        )

    async def cancel_all_algo_orders(self, symbol: str) -> ExecutionResult:
        cancelled = 0
        for algo in self._algos.values():
            if algo.symbol == symbol and algo.is_open:
                algo.status = "CANCELED"
                cancelled += 1
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="cancel_all_algo_orders",
            symbol=symbol,
            status="CANCELED",
            raw={"cancelled": cancelled},
            at=datetime.now(tz=UTC),
        )

    async def set_leverage(self, symbol: str, leverage: int) -> ExecutionResult:
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="set_leverage",
            symbol=symbol,
            status="OK",
            raw={"leverage": leverage, "simulated": True},
            at=datetime.now(tz=UTC),
        )

    async def set_margin_type(self, symbol: str, margin_type: str = "ISOLATED") -> ExecutionResult:
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="set_margin_type",
            symbol=symbol,
            status="OK",
            raw={"margin_type": margin_type, "simulated": True},
            at=datetime.now(tz=UTC),
        )

    async def close_position(
        self,
        symbol: str,
        *,
        direction: Direction,
        quantity: Decimal,
        reason: str = "close",
    ) -> ExecutionResult:
        position = self._positions.get(symbol)
        if position is None:
            return ExecutionResult(
                ok=True,
                book=self.book,
                action="close_position",
                symbol=symbol,
                status="FLAT",
                raw={"note": "already flat"},
                at=datetime.now(tz=UTC),
            )
        filters = self.filters.get(symbol)
        book = self.books.get(symbol)
        qty = min(to_decimal(quantity), position.qty)
        if filters is not None:
            qty = round_step_down(qty, filters.effective_step)
        if qty <= 0:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="close_position",
                symbol=symbol,
                error_code="QUANTITY_BELOW_MIN",
                error_message="Close quantity rounds to zero at the exchange step size.",
                at=datetime.now(tz=UTC),
            )
        side = "SELL" if position.direction is Direction.LONG else "BUY"
        if book is None:
            # No depth: close at the last known mark, which is the honest
            # fallback for a flattening operation (the kill switch needs this to
            # terminate rather than spin forever).
            price = self.marks.get(symbol, position.mark_price or position.entry_price)
            fill = _synthetic_fill(qty, price)
        else:
            fill = self.model.fill_marketable(side=side, quantity=qty, book=book, filters=filters)

        if not fill.filled:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="close_position",
                symbol=symbol,
                error_code="NO_FILL",
                error_message=fill.reason,
                at=datetime.now(tz=UTC),
            )

        request = OrderRequest(
            symbol=symbol,
            side=side,
            order_type="MARKET",
            quantity=fill.filled_qty,
            client_order_id=f"close_{self._next_seq()}",
            book=Book.PAPER,
            plan_id=position.plan_id,
            role="EXIT",
            reduce_only=True,
        )
        result = await self._apply_fill(request, fill, fill.filled_qty, is_entry=False)
        if result.ok:
            result.raw["reason"] = reason
        return result

    # ------------------------------------------------------------------
    # Simulation helpers used by the engine
    # ------------------------------------------------------------------

    async def apply_funding(
        self, symbol: str, *, funding_rate: Decimal, mark_price: Decimal
    ) -> Decimal:
        """Charge or credit funding at a real settlement timestamp."""
        position = self._positions.get(symbol)
        if position is None:
            return ZERO
        payment = self.model.funding_payment(
            direction=position.direction,
            quantity=position.qty,
            mark_price=mark_price,
            funding_rate=funding_rate,
        )
        self.cash -= payment
        self.funding_paid += payment
        position.funding_paid += payment
        return payment

    def check_stop_trigger(self, symbol: str) -> PaperAlgoOrder | None:
        """Return the stop that should fire at the current mark, if any."""
        position = self._positions.get(symbol)
        mark = self.marks.get(symbol)
        if position is None or mark is None:
            return None
        for algo in self._algos.values():
            if algo.symbol != symbol or not algo.is_open or algo.role != "STOP":
                continue
            if position.direction is Direction.LONG and mark <= algo.trigger_price:
                return algo
            if position.direction is Direction.SHORT and mark >= algo.trigger_price:
                return algo
        return None

    def check_target_trigger(self, symbol: str) -> list[PaperAlgoOrder]:
        position = self._positions.get(symbol)
        mark = self.marks.get(symbol)
        if position is None or mark is None:
            return []
        hits: list[PaperAlgoOrder] = []
        for algo in self._algos.values():
            if algo.symbol != symbol or not algo.is_open:
                continue
            if algo.role not in {"TAKE_PROFIT", "TARGET"}:
                continue
            if position.direction is Direction.LONG and mark >= algo.trigger_price:
                hits.append(algo)
            elif position.direction is Direction.SHORT and mark <= algo.trigger_price:
                hits.append(algo)
        return hits

    def check_liquidation(self, symbol: str) -> bool:
        """True when the mark price has reached the position's liquidation price."""
        position = self._positions.get(symbol)
        mark = self.marks.get(symbol)
        if position is None or mark is None or position.liquidation_price <= 0:
            return False
        if position.direction is Direction.LONG:
            return mark <= position.liquidation_price
        return mark >= position.liquidation_price

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    async def _apply_fill(
        self, request: OrderRequest, fill: Any, qty: Decimal, *, is_entry: bool
    ) -> ExecutionResult:
        now = datetime.now(tz=UTC)
        realized = ZERO
        position = self._positions.get(request.symbol)

        if is_entry:
            # Isolated margin is notional / leverage, exactly as the validator
            # computed it.  Using leverage here is what makes the PAPER book's
            # equity, exposure and liquidation figures comparable with LIVE.
            leverage = max(1, int(getattr(request, "leverage", 1) or 1))
            margin = (fill.filled_qty * fill.avg_price) / Decimal(leverage)
            if position is not None:
                # Adding to an existing position: weighted average entry.
                total_qty = position.qty + fill.filled_qty
                position.entry_price = (
                    position.entry_price * position.qty + fill.avg_price * fill.filled_qty
                ) / total_qty
                position.qty = total_qty
                position.isolated_margin += margin
            else:
                direction = Direction.LONG if request.side == "BUY" else Direction.SHORT
                maintenance = Decimal("0.005")
                self._positions[request.symbol] = PaperPosition(
                    symbol=request.symbol,
                    direction=direction,
                    qty=fill.filled_qty,
                    entry_price=fill.avg_price,
                    leverage=leverage,
                    isolated_margin=margin,
                    mark_price=fill.avg_price,
                    plan_id=request.plan_id,
                    maintenance_rate=maintenance,
                    liquidation_price=self.model.liquidation_price(
                        direction, fill.avg_price, leverage, maintenance
                    ),
                )
            self.cash -= fill.fee
            self.fees_paid += fill.fee
        else:
            if position is None:
                return self._fail(
                    request,
                    "NO_POSITION",
                    f"No PAPER position for {request.symbol} to reduce.",
                )
            closing = min(fill.filled_qty, position.qty)
            if position.direction is Direction.LONG:
                realized = (fill.avg_price - position.entry_price) * closing
            else:
                realized = (position.entry_price - fill.avg_price) * closing
            self.cash += realized - fill.fee
            self.realized_pnl += realized
            self.fees_paid += fill.fee
            position.realized_pnl += realized
            position.fees_paid += fill.fee
            position.qty -= closing
            released_margin = position.isolated_margin * (closing / (position.qty + closing))
            position.isolated_margin -= released_margin
            if position.qty <= 0:
                del self._positions[request.symbol]
                for algo in self._algos.values():
                    if algo.symbol == request.symbol and algo.is_open:
                        algo.status = "CANCELED"

        self._seq += 1
        record = PaperFill(
            book=Book.PAPER,
            symbol=request.symbol,
            side=request.side,
            qty=fill.filled_qty,
            price=fill.avg_price,
            fee=fill.fee,
            is_maker=fill.is_maker,
            role=request.role,
            ts=now,
            realized_pnl=realized,
            plan_id=request.plan_id,
            sensitivity=fill.profile.value if hasattr(fill, "profile") else None,
            pessimistic_price=getattr(fill, "pessimistic_price", None),
            optimistic_price=getattr(fill, "optimistic_price", None),
            trade_key=f"paper|{request.client_order_id}|{self._seq}",
        )
        self.fills.append(record)
        if self._fill_hook is not None:
            outcome = self._fill_hook(record)
            if hasattr(outcome, "__await__"):
                await outcome

        return ExecutionResult(
            ok=True,
            book=self.book,
            action="place_order",
            symbol=request.symbol,
            client_order_id=request.client_order_id,
            exchange_id=request.client_order_id,
            filled_qty=fill.filled_qty,
            avg_price=fill.avg_price,
            status="FILLED" if fill.outcome is FillOutcome.FILLED else fill.outcome.value,
            raw={
                "fee": str(fill.fee),
                "is_maker": fill.is_maker,
                "slippage_bps": str(getattr(fill, "slippage_bps", ZERO)),
                "realized_pnl": str(realized),
                "sensitivity": record.sensitivity,
            },
            at=now,
        )

    def _queue_ahead(self, book: OrderBookSnapshot | None, side: str, price: Decimal) -> Decimal:
        """Estimate the resting quantity at the limit price when the order arrives."""
        if book is None:
            return ZERO
        for level in book.depth(side):
            if level.price == price:
                return level.qty
        return ZERO

    def _trigger_hit(
        self, order_type: str, side: str, trigger: Decimal, symbol: str
    ) -> bool:
        """Whether a conditional order's trigger has been reached.

        The trigger is evaluated against the mark price, matching the
        ``workingType`` the LIVE executor uses for stops (DECISIONS.md D-06).
        When no mark is known the answer is ``False``: a conditional order must
        never fire on absent data.
        """
        mark = self.marks.get(symbol)
        if mark is None:
            return False
        is_stop = order_type in {"STOP", "STOP_MARKET"}
        if is_stop:
            # A protective SELL stop fires at or below its trigger; a protective
            # BUY stop fires at or above it.
            return mark <= trigger if side == "SELL" else mark >= trigger
        # Take-profit: mirrored.
        return mark >= trigger if side == "SELL" else mark <= trigger

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _fail(
        self,
        request: OrderRequest,
        code: str,
        message: str,
        *,
        validation: ValidationResult | None = None,
    ) -> ExecutionResult:
        return ExecutionResult(
            ok=False,
            book=self.book,
            action="place_order",
            symbol=request.symbol,
            client_order_id=request.client_order_id,
            error_code=code,
            error_message=message,
            validation=validation,
            at=datetime.now(tz=UTC),
        )


def _synthetic_fill(qty: Decimal, price: Decimal) -> Any:
    """A marketable fill at a known price, used only for flattening without depth."""
    from neeldesk.execution.fills import FillResult

    return FillResult(
        outcome=FillOutcome.FILLED,
        filled_qty=qty,
        avg_price=price,
        fee=qty * price * Decimal("0.0005"),
        is_maker=False,
        reason="closed at the last known mark (no order-book depth available)",
        detail={"synthetic": True},
    )


__all__ = [
    "PaperAlgoOrder",
    "PaperExecutor",
    "PaperFill",
    "PaperOrder",
    "PaperPosition",
]
