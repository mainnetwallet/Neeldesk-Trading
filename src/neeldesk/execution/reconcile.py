"""Startup and runtime reconciliation.

Spec section 2: *"After restart: reconcile first, then resume.  No new entry is
placed until reconciliation has finished; every open order, algo order and
position is classified as ours, orphaned (clean up) or FOREIGN (leave alone)."*

Spec section 3.1: *"every order and algo order carries a client ID made of the
NEELDESK prefix plus this installation's ``instance_id``.  If the exchange shows
open orders, algo orders or fills with the NEELDESK prefix and a different
``instance_id``, block new entries, raise a critical alert, and keep managing only
this installation's own positions."*

Classification
--------------
``OURS``
    Client ID carries this installation's tag.  Fully managed: adopted, stops
    re-verified, state rebuilt from the exchange (which is the source of truth).
``ORPHAN``
    Carries the NEELDESK prefix and this installation's tag, but the local state
    has no matching plan/position — a leftover from a crash.  Cancelled and
    logged.
``FOREIGN``
    No NEELDESK prefix, or a NEELDESK prefix from another installation.  Never
    touched.  The symbol is marked so the engine will not trade it, because in
    one-way mode a manual position and a bot position on the same symbol merge
    into a single net position.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable

from neeldesk.config import Book
from neeldesk.exchange.rest import BinanceError
from neeldesk.exchange.models import (
    ExchangeAlgoOrder,
    ExchangeOrder,
    ExchangePosition,
    is_foreign_neeldesk,
    is_ours,
    parse_client_id,
)
from neeldesk.money import ZERO, to_decimal

logger = logging.getLogger("neeldesk.execution.reconcile")


class Classification(str, Enum):
    OURS = "OURS"
    ORPHAN = "ORPHAN"
    FOREIGN = "FOREIGN"
    FOREIGN_INSTANCE = "FOREIGN_INSTANCE"


@dataclass(slots=True)
class ClassifiedOrder:
    kind: str  # ORDER | ALGO
    symbol: str
    client_id: str
    classification: Classification
    detail: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "symbol": self.symbol,
            "client_id": self.client_id,
            "classification": self.classification.value,
            "detail": self.detail,
        }


@dataclass(slots=True)
class ClassifiedPosition:
    symbol: str
    quantity: Decimal
    entry_price: Decimal
    classification: Classification
    has_stop: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "quantity": str(self.quantity),
            "entry_price": str(self.entry_price),
            "classification": self.classification.value,
            "has_stop": self.has_stop,
            "detail": self.detail,
        }


@dataclass(slots=True)
class ReconcileReport:
    book: Book
    ok: bool
    started_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    finished_at: datetime | None = None
    orders: list[ClassifiedOrder] = field(default_factory=list)
    positions: list[ClassifiedPosition] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    foreign_symbols: list[str] = field(default_factory=list)
    orphan_symbols: list[str] = field(default_factory=list)
    unprotected_symbols: list[str] = field(default_factory=list)
    foreign_instance_detected: bool = False
    error: str | None = None

    @property
    def needs_protection(self) -> list[str]:
        return list(self.unprotected_symbols)

    def to_dict(self) -> dict[str, Any]:
        return {
            "book": self.book.value,
            "ok": self.ok,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "orders": [o.to_dict() for o in self.orders],
            "positions": [p.to_dict() for p in self.positions],
            "actions": self.actions,
            "foreign_symbols": self.foreign_symbols,
            "orphan_symbols": self.orphan_symbols,
            "unprotected_symbols": self.unprotected_symbols,
            "foreign_instance_detected": self.foreign_instance_detected,
            "error": self.error,
        }


#: ``async def alert(level, code, message, detail) -> None``
AlertHook = Callable[[str, str, str, dict[str, Any]], Awaitable[None]]


def classify_client_id(client_id: str | None, instance_id: str) -> Classification:
    """Classify one client ID."""
    parsed = parse_client_id(client_id)
    if parsed is None:
        return Classification.FOREIGN
    if is_ours(client_id, instance_id):
        return Classification.OURS
    if is_foreign_neeldesk(client_id, instance_id):
        return Classification.FOREIGN_INSTANCE
    return Classification.FOREIGN


class Reconciler:
    """Reconciles one book against the exchange (or the PAPER simulation)."""

    def __init__(
        self,
        *,
        instance_id: str,
        known_plan_ids: Callable[[], Iterable[str]] | None = None,
        known_symbols: Callable[[], Iterable[str]] | None = None,
        alert: AlertHook | None = None,
    ) -> None:
        self.instance_id = instance_id
        self._known_plan_ids = known_plan_ids or (lambda: ())
        self._known_symbols = known_symbols or (lambda: ())
        self._alert = alert
        self.last_reports: dict[Book, ReconcileReport] = {}
        #: Symbols that must never be traded because a foreign party has activity.
        self.foreign_symbols: dict[Book, set[str]] = {Book.PAPER: set(), Book.LIVE: set()}
        #: Set when another NEELDESK installation's IDs are visible.
        self.foreign_instance_detected: dict[Book, bool] = {Book.PAPER: False, Book.LIVE: False}

    # ------------------------------------------------------------------

    async def reconcile(self, executor: Any, book: Book, *, clean_orphans: bool = True) -> ReconcileReport:
        """Classify everything and clean up what is safe to clean up."""
        report = ReconcileReport(book=book, ok=False)
        try:
            known_plans = set(self._known_plan_ids())
            known_symbols = set(self._known_symbols())

            orders = await _maybe_await(executor.open_orders())
            algos = await _maybe_await(executor.open_algo_orders())
            positions = await _maybe_await(executor.positions(include_foreign=True))

            algo_symbols = {a.symbol for a in algos if _algo_is_stop(a)}
            order_symbols = {o.symbol for o in orders}

            for order in orders:
                report.orders.append(
                    self._classify_order(order, known_plans, known_symbols, algo_symbols, order_symbols)
                )
            for algo in algos:
                report.orders.append(
                    self._classify_algo(algo, known_plans, known_symbols, algo_symbols, order_symbols)
                )

            foreign: set[str] = set()
            orphan_symbols: set[str] = set()
            unprotected: list[str] = []

            for item in report.orders:
                if item.classification is Classification.FOREIGN:
                    foreign.add(item.symbol)
                elif item.classification is Classification.FOREIGN_INSTANCE:
                    foreign.add(item.symbol)
                    report.foreign_instance_detected = True
                elif item.classification is Classification.ORPHAN:
                    orphan_symbols.add(item.symbol)

            for position in positions:
                if position.is_flat:
                    continue
                classification = self._classify_position(
                    position, order_symbols, algo_symbols, known_symbols, foreign
                )
                has_stop = position.symbol in algo_symbols
                report.positions.append(
                    ClassifiedPosition(
                        symbol=position.symbol,
                        quantity=position.quantity,
                        entry_price=position.entry_price,
                        classification=classification,
                        has_stop=has_stop,
                        detail=(
                            "stop present"
                            if has_stop
                            else "NO STOP on the exchange — protection required"
                        ),
                    )
                )
                if classification in {Classification.FOREIGN, Classification.FOREIGN_INSTANCE}:
                    foreign.add(position.symbol)
                elif not has_stop:
                    unprotected.append(position.symbol)

            # Orphan cleanup: cancel NEELDESK orders with no local plan.
            if clean_orphans and orphan_symbols:
                for symbol in sorted(orphan_symbols):
                    if symbol in foreign:
                        continue
                    await _maybe_await(executor.cancel_all_orders(symbol))
                    await _maybe_await(executor.cancel_all_algo_orders(symbol))
                    report.actions.append(f"cancelled orphan orders on {symbol}")

            report.foreign_symbols = sorted(foreign)
            report.orphan_symbols = sorted(orphan_symbols)
            report.unprotected_symbols = sorted(set(unprotected))
            report.ok = report.error is None
        except BinanceError as exc:
            # The exchange was unreachable or rejected the request (bad key, timeout...).
            # That is an operating condition, not a bug: one line, no traceback.
            report.error = str(exc)
            report.ok = False
            logger.warning("Reconciliation could not run for the %s book: %s", book.value, exc)
        except Exception as exc:  # pragma: no cover - network
            report.error = str(exc)
            report.ok = False
            logger.exception("Reconciliation failed for the %s book", book.value)

        report.finished_at = datetime.now(tz=UTC)
        self.last_reports[book] = report
        self.foreign_symbols[book] = set(report.foreign_symbols)
        if report.foreign_instance_detected:
            self.foreign_instance_detected[book] = True
            logger.critical(
                "Another NEELDESK installation's orders were found in the %s book; "
                "new entries are blocked.",
                book.value,
            )
            if self._alert is not None:
                await self._alert(
                    "CRITICAL",
                    "FOREIGN_INSTANCE",
                    "Another NEELDESK installation's orders are present on this account. "
                    "New entries are blocked; only this installation's own positions are managed. "
                    "Use one dedicated sub-account or API key per installation.",
                    report.to_dict(),
                )
        return report

    # ------------------------------------------------------------------

    def _classify_order(
        self,
        order: ExchangeOrder,
        known_plans: set[str],
        known_symbols: set[str],
        algo_symbols: set[str],
        order_symbols: set[str],
    ) -> ClassifiedOrder:
        classification = classify_client_id(order.client_order_id, self.instance_id)
        detail = ""
        if classification is Classification.OURS:
            parsed = parse_client_id(order.client_order_id) or {}
            plan_code = parsed.get("plan_code", "")
            if known_plans and not any(p.endswith(plan_code) for p in known_plans) and plan_code != "noplan":
                classification = Classification.ORPHAN
                detail = f"NEELDESK order for unknown plan code {plan_code!r}"
            else:
                detail = "adopted; the exchange is the source of truth"
        elif classification is Classification.FOREIGN_INSTANCE:
            detail = "NEELDESK prefix from a different instance_id — never touched"
        else:
            detail = "no NEELDESK client ID — manual order, never touched"
        return ClassifiedOrder(
            kind="ORDER",
            symbol=order.symbol,
            client_id=order.client_order_id,
            classification=classification,
            detail=detail,
            raw=order.raw,
        )

    def _classify_algo(
        self,
        algo: ExchangeAlgoOrder,
        known_plans: set[str],
        known_symbols: set[str],
        algo_symbols: set[str],
        order_symbols: set[str],
    ) -> ClassifiedOrder:
        client_id = algo.client_algo_id
        classification = classify_client_id(client_id, self.instance_id)
        detail = ""
        if classification is Classification.OURS:
            detail = "adopted; the stop quantity follows the exchange position"
        elif classification is Classification.FOREIGN_INSTANCE:
            detail = "NEELDESK prefix from a different instance_id — never touched"
        else:
            detail = "no NEELDESK client ID — manual algo order, never touched"
        return ClassifiedOrder(
            kind="ALGO",
            symbol=algo.symbol,
            client_id=client_id,
            classification=classification,
            detail=detail,
            raw=algo.raw,
        )

    def _classify_position(
        self,
        position: ExchangePosition,
        order_symbols: set[str],
        algo_symbols: set[str],
        known_symbols: set[str],
        foreign: set[str],
    ) -> Classification:
        if position.symbol in foreign:
            return Classification.FOREIGN
        # In one-way mode positions have no client ID, so attribution is by
        # evidence: a NEELDESK order or algo order on the symbol, or a local
        # position record.
        if position.symbol in order_symbols or position.symbol in algo_symbols:
            return Classification.OURS
        if known_symbols and position.symbol in known_symbols:
            return Classification.OURS
        return Classification.FOREIGN


def _algo_is_stop(algo: ExchangeAlgoOrder) -> bool:
    return str(algo.order_type).upper() in {"STOP", "STOP_MARKET", "TRAILING_STOP_MARKET"}


async def _maybe_await(value: Any) -> Any:
    import asyncio

    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        return await value
    return value


__all__ = [
    "Classification",
    "ClassifiedOrder",
    "ClassifiedPosition",
    "ReconcileReport",
    "Reconciler",
    "classify_client_id",
]
