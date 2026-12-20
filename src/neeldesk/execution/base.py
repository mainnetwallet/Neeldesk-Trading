"""The ``Executor`` interface implemented by both books.

Spec section 2: *"PAPER and LIVE complete in the first release, behind one
``Executor`` interface, with separate switches, balances, positions and PnL."*

Everything above this interface (the engine, the state machines, the plan
lifecycle) is book-agnostic.  Everything below it is book-specific: PAPER walks a
simulated book, LIVE talks to Binance.  The interface is deliberately small and
entirely in terms of domain objects so that the two implementations are
swappable, and so the same scenario tests run against both (spec section 14:
"Same scenarios on both executors").
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from neeldesk.config import Book, Direction
from neeldesk.exchange.models import (
    AccountSnapshot,
    AlgoOrderRequest,
    ExchangeAlgoOrder,
    ExchangeOrder,
    ExchangePosition,
    OrderRequest,
)
from neeldesk.execution.validator import ValidationResult


@dataclass(slots=True)
class ExecutionResult:
    """Outcome of one executor action."""

    ok: bool
    book: Book
    action: str
    symbol: str = ""
    client_order_id: str | None = None
    client_algo_id: str | None = None
    exchange_id: str | None = None
    filled_qty: Decimal = Decimal("0")
    avg_price: Decimal = Decimal("0")
    status: str = ""
    error_code: str | None = None
    error_message: str | None = None
    validation: ValidationResult | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "book": self.book.value,
            "action": self.action,
            "symbol": self.symbol,
            "client_order_id": self.client_order_id,
            "client_algo_id": self.client_algo_id,
            "exchange_id": self.exchange_id,
            "filled_qty": str(self.filled_qty),
            "avg_price": str(self.avg_price),
            "status": self.status,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "validation": self.validation.to_dict() if self.validation else None,
            "at": self.at.isoformat() if self.at else None,
        }


@dataclass(slots=True)
class BookSnapshot:
    """Per-book equity and exposure, used by the UI and by sizing."""

    book: Book
    enabled: bool
    equity: Decimal
    cash: Decimal
    unrealized: Decimal
    realized_today: Decimal
    day_pnl: Decimal
    peak_equity: Decimal
    drawdown_pct: float
    fees_paid: Decimal
    funding_paid: Decimal
    margin_used: Decimal
    available_margin: Decimal
    open_positions: int
    loss_at_stop: Decimal = Decimal("0")
    exposure_pct: float = 0.0
    foreign_positions: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book.value,
            "enabled": self.enabled,
            "equity": format(self.equity, "f"),
            "cash": format(self.cash, "f"),
            "unrealized": format(self.unrealized, "f"),
            "realized_today": format(self.realized_today, "f"),
            "day_pnl": format(self.day_pnl, "f"),
            "peak_equity": format(self.peak_equity, "f"),
            "drawdown_pct": self.drawdown_pct,
            "fees_paid": format(self.fees_paid, "f"),
            "funding_paid": format(self.funding_paid, "f"),
            "margin_used": format(self.margin_used, "f"),
            "available_margin": format(self.available_margin, "f"),
            "open_positions": self.open_positions,
            "loss_at_stop": format(self.loss_at_stop, "f"),
            "exposure_pct": self.exposure_pct,
            "foreign_positions": self.foreign_positions,
        }


class Executor(ABC):
    """One trading book."""

    def __init__(self, book: Book) -> None:
        self.book = book

    # -- identity & state --------------------------------------------------
    @property
    @abstractmethod
    def enabled(self) -> bool:
        """Whether this book is currently switched on."""

    @abstractmethod
    async def set_enabled(self, enabled: bool, *, actor: str = "operator") -> None:
        """Turn the book on or off, persisting the choice."""

    @abstractmethod
    async def snapshot(self) -> BookSnapshot:
        """Current equity, exposure and PnL for this book."""

    @abstractmethod
    async def account(self) -> AccountSnapshot:
        """The book's account view (real for LIVE, simulated for PAPER)."""

    # -- positions & orders ------------------------------------------------
    @abstractmethod
    async def positions(self, *, include_foreign: bool = True) -> list[ExchangePosition]:
        """Open positions.  FOREIGN positions are returned but never acted on."""

    @abstractmethod
    async def open_orders(self) -> list[ExchangeOrder]:
        """Open orders."""

    @abstractmethod
    async def open_algo_orders(self) -> list[ExchangeAlgoOrder]:
        """Open conditional algo orders."""

    @abstractmethod
    async def position_for(self, symbol: str) -> ExchangePosition | None:
        """The position for one symbol, or ``None`` when flat."""

    # -- mutation ----------------------------------------------------------
    @abstractmethod
    async def place_order(
        self, request: OrderRequest, *, reference_price: Decimal, validation: ValidationResult | None = None
    ) -> ExecutionResult:
        """Place an order.  The request must already be validated."""

    @abstractmethod
    async def cancel_order(
        self, symbol: str, *, client_order_id: str | None = None, order_id: str | None = None
    ) -> ExecutionResult:
        """Cancel one order."""

    @abstractmethod
    async def cancel_all_orders(self, symbol: str) -> ExecutionResult:
        """Cancel every open order for a symbol."""

    @abstractmethod
    async def place_algo_order(
        self,
        request: AlgoOrderRequest,
        *,
        reference_price: Decimal,
        validation: ValidationResult | None = None,
    ) -> ExecutionResult:
        """Place a conditional algo order (the position's stop, TP or trail)."""

    @abstractmethod
    async def cancel_algo_order(
        self, symbol: str, *, client_algo_id: str | None = None, algo_id: str | None = None
    ) -> ExecutionResult:
        """Cancel one conditional algo order."""

    @abstractmethod
    async def cancel_all_algo_orders(self, symbol: str) -> ExecutionResult:
        """Cancel every open algo order for a symbol."""

    @abstractmethod
    async def set_leverage(self, symbol: str, leverage: int) -> ExecutionResult:
        """Set leverage (isolated margin, one-way mode)."""

    @abstractmethod
    async def set_margin_type(self, symbol: str, margin_type: str = "ISOLATED") -> ExecutionResult:
        """Set the margin type.  NEELDESK is isolated-only."""

    @abstractmethod
    async def close_position(
        self, symbol: str, *, direction: Direction, quantity: Decimal, reason: str = "close"
    ) -> ExecutionResult:
        """Close (or reduce) a position with a reduce-only order."""

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:  # pragma: no cover - trivial default
        return None

    async def stop(self) -> None:  # pragma: no cover - trivial default
        return None


__all__ = ["BookSnapshot", "ExecutionResult", "Executor"]
