"""Exchange domain models: filters, brackets, client IDs and order requests.

These are pure data structures shared by the REST client, both executors, the
validator and the tests.  Nothing here performs I/O, so the module is trivially
unit-testable on Windows and Linux alike.

The most important type is :class:`SymbolFilters`, which owns the
``min_order_notional`` / ``min_margin`` maths required by spec section 8.1.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from neeldesk.config import Book, Direction
from neeldesk.money import ZERO, round_step_down, round_tick, to_decimal

#: Prefix on every NEELDESK client order / algo ID (spec sections 3.1 and 11).
CLIENT_ID_PREFIX = "ND"

#: Binance requires client IDs to match ``^[\.A-Z\:/a-z0-9_-]{1,36}$``.
CLIENT_ID_MAX_LEN = 36
CLIENT_ID_RE = re.compile(r"^[.A-Za-z0-9_:\-/]{1,36}$")

PositionSide = Literal["BOTH", "LONG", "SHORT"]
OrderSide = Literal["BUY", "SELL"]
WorkingType = Literal["MARK_PRICE", "CONTRACT_PRICE"]
MarginType = Literal["ISOLATED", "CROSSED"]


# --------------------------------------------------------------------------
# Client IDs
# --------------------------------------------------------------------------


def instance_tag(instance_id: str) -> str:
    """Compact, filesystem- and exchange-safe tag for this installation."""
    cleaned = re.sub(r"[^A-Za-z0-9]", "", instance_id)[:8].lower() or "local"
    return cleaned


def make_client_id(
    instance_id: str,
    book: Book,
    plan_id: str | None,
    role: str,
    seq: int,
    *,
    prefix: str = CLIENT_ID_PREFIX,
) -> str:
    """Build a deterministic, idempotent client ID.

    Shape: ``ND_<tag8>_<book1>_<plan6>_<role>_<seq>`` — always ≤ 36 characters.

    ``tag8`` is this installation's ``instance_id`` digest, which is how a
    foreign NEELDESK installation's orders are detected on the exchange
    (spec section 3.1).
    """
    tag = instance_tag(instance_id)
    book_code = "P" if book == Book.PAPER else "L"
    plan_code = re.sub(r"[^A-Za-z0-9]", "", (plan_id or "noplan"))[-6:].lower()
    role_code = re.sub(r"[^A-Za-z0-9]", "", role)[:6].lower() or "gen"
    seq_code = f"{int(seq) % 100000:05d}"
    candidate = f"{prefix}_{tag}_{book_code}_{plan_code}_{role_code}_{seq_code}"
    if len(candidate) > CLIENT_ID_MAX_LEN:  # pragma: no cover - defensive
        candidate = candidate[:CLIENT_ID_MAX_LEN]
    return candidate


def parse_client_id(client_id: str | None) -> dict[str, str] | None:
    """Parse a NEELDESK client ID into its parts.

    Returns ``None`` for anything that is not a NEELDESK ID, which is exactly how
    FOREIGN orders are recognised.
    """
    if not client_id or not client_id.startswith(f"{CLIENT_ID_PREFIX}_"):
        return None
    parts = client_id.split("_")
    if len(parts) < 6:
        return None
    return {
        "prefix": parts[0],
        "instance_tag": parts[1],
        "book": parts[2],
        "plan_code": parts[3],
        "role": parts[4],
        "seq": parts[5],
    }


def is_ours(client_id: str | None, instance_id: str) -> bool:
    """True when the client ID belongs to *this* installation."""
    parsed = parse_client_id(client_id)
    if parsed is None:
        return False
    return parsed["instance_tag"] == instance_tag(instance_id)


def is_foreign_neeldesk(client_id: str | None, instance_id: str) -> bool:
    """True when the ID is NEELDESK's but from another installation."""
    parsed = parse_client_id(client_id)
    if parsed is None:
        return False
    return parsed["instance_tag"] != instance_tag(instance_id)


# --------------------------------------------------------------------------
# Symbol filters
# --------------------------------------------------------------------------


@dataclass(slots=True)
class SymbolFilters:
    """Exchange filters for one symbol, with the derived minimum-order maths.

    Authority is always ``GET /fapi/v1/exchangeInfo`` (spec section 8.1); the
    hard-coded reference snapshot in :mod:`neeldesk.config` is documentation
    only and never used for validation.
    """

    symbol: str
    status: str = "TRADING"
    base_asset: str = ""
    quote_asset: str = "USDT"
    contract_type: str = "PERPETUAL"
    tick_size: Decimal = Decimal("0.01")
    step_size: Decimal = Decimal("0.001")
    min_qty: Decimal = Decimal("0.001")
    max_qty: Decimal = Decimal("1000000")
    min_notional: Decimal = Decimal("5")
    market_step_size: Decimal = Decimal("0.001")
    market_min_qty: Decimal = Decimal("0")
    market_max_qty: Decimal = Decimal("0")
    market_min_notional: Decimal = Decimal("0")
    price_precision: int = 2
    quantity_precision: int = 3
    onboard_date: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    # -- effective limits --------------------------------------------------
    @property
    def effective_min_qty(self) -> Decimal:
        return max(self.min_qty, self.market_min_qty)

    @property
    def effective_step(self) -> Decimal:
        """Step used for market orders when the exchange publishes one."""
        return self.market_step_size if self.market_step_size > 0 else self.step_size

    @property
    def effective_min_notional(self) -> Decimal:
        return max(self.min_notional, self.market_min_notional)

    @property
    def is_tradable(self) -> bool:
        return self.status.upper() == "TRADING"

    @property
    def listing_days(self) -> int | None:
        if self.onboard_date is None:
            return None
        delta = datetime.now(tz=UTC) - self.onboard_date
        return max(0, delta.days)

    # -- the spec's minimum-order maths -----------------------------------
    def min_order_quantity(self, price: Decimal) -> Decimal:
        """Smallest valid quantity at ``price`` (rounded **up** to step size).

        ``max(min_qty, min_notional / price)`` rounded up to the step size, so
        the result is guaranteed to satisfy both the quantity and notional
        filters simultaneously.
        """
        price = to_decimal(price)
        if price <= 0:
            return self.effective_min_qty
        from_notional = self.effective_min_notional / price
        raw = max(self.effective_min_qty, from_notional)
        step = self.effective_step
        if step <= 0:
            return raw
        # Round UP to the step: a smaller size would be rejected.
        from neeldesk.money import round_tick_up

        return round_tick_up(raw, step)

    def min_order_notional(self, price: Decimal) -> Decimal:
        """``min_order_notional`` for the context package: min qty × price."""
        price = to_decimal(price)
        return self.min_order_quantity(price) * price

    def min_margin(self, price: Decimal, leverage: int) -> Decimal:
        """``min_margin = min_order_notional / leverage`` (spec section 8.1)."""
        lev = max(1, int(leverage))
        return self.min_order_notional(price) / Decimal(lev)

    def validate_quantity(self, qty: Decimal, price: Decimal) -> tuple[bool, str]:
        """Check a quantity against the exchange filters.

        Returns ``(ok, reason)``.  Never adjusts the quantity — the caller
        (validator) rejects rather than resizes (spec section 10).
        """
        qty = to_decimal(qty)
        step = self.effective_step
        if qty <= 0:
            return False, "quantity must be positive"
        if step > 0:
            ratio = qty / step
            if ratio != ratio.to_integral_value():
                return False, f"quantity {qty} is not a multiple of stepSize {step}"
        if qty < self.effective_min_qty:
            return False, f"quantity {qty} is below minQty {self.effective_min_qty}"
        if self.max_qty > 0 and qty > self.max_qty:
            return False, f"quantity {qty} exceeds maxQty {self.max_qty}"
        notional = qty * to_decimal(price)
        if notional < self.effective_min_notional:
            return False, (
                f"notional {notional} is below MIN_NOTIONAL {self.effective_min_notional}"
            )
        return True, "ok"

    def normalize_price(self, price: Decimal) -> Decimal:
        return round_tick(to_decimal(price), self.tick_size)

    def normalize_quantity(self, qty: Decimal) -> Decimal:
        return round_step_down(to_decimal(qty), self.effective_step)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "status": self.status,
            "base_asset": self.base_asset,
            "quote_asset": self.quote_asset,
            "contract_type": self.contract_type,
            "tick_size": str(self.tick_size),
            "step_size": str(self.step_size),
            "min_qty": str(self.min_qty),
            "max_qty": str(self.max_qty),
            "min_notional": str(self.min_notional),
            "market_step_size": str(self.market_step_size),
            "market_min_qty": str(self.market_min_qty),
            "market_min_notional": str(self.market_min_notional),
            "price_precision": self.price_precision,
            "quantity_precision": self.quantity_precision,
            "onboard_date": self.onboard_date.isoformat() if self.onboard_date else None,
        }

    @classmethod
    def from_exchange_info(cls, entry: dict[str, Any]) -> "SymbolFilters":
        """Build from one ``symbols[]`` element of ``/fapi/v1/exchangeInfo``."""
        filters = {f.get("filterType"): f for f in entry.get("filters", [])}
        price_filter = filters.get("PRICE_FILTER", {})
        lot = filters.get("LOT_SIZE", {})
        market_lot = filters.get("MARKET_LOT_SIZE", {})
        min_notional = filters.get("MIN_NOTIONAL", {})

        onboard_raw = entry.get("onboardDate")
        onboard: datetime | None = None
        if isinstance(onboard_raw, (int, float)) and onboard_raw:
            onboard = datetime.fromtimestamp(float(onboard_raw) / 1000.0, tz=UTC)

        return cls(
            symbol=str(entry.get("symbol", "")).upper(),
            status=str(entry.get("status", "TRADING")),
            base_asset=str(entry.get("baseAsset", "")),
            quote_asset=str(entry.get("quoteAsset", "USDT")),
            contract_type=str(entry.get("contractType", "PERPETUAL")),
            tick_size=to_decimal(price_filter.get("tickSize", "0.01"), Decimal("0.01")),
            step_size=to_decimal(lot.get("stepSize", "0.001"), Decimal("0.001")),
            min_qty=to_decimal(lot.get("minQty", "0.001"), Decimal("0.001")),
            max_qty=to_decimal(lot.get("maxQty", "1000000"), Decimal("1000000")),
            min_notional=to_decimal(
                min_notional.get("notional", entry.get("minNotional", "5")), Decimal("5")
            ),
            market_step_size=to_decimal(
                market_lot.get("stepSize", lot.get("stepSize", "0.001")), Decimal("0.001")
            ),
            market_min_qty=to_decimal(market_lot.get("minQty", "0"), ZERO),
            market_max_qty=to_decimal(market_lot.get("maxQty", "0"), ZERO),
            market_min_notional=to_decimal(min_notional.get("notional", "0"), ZERO),
            price_precision=int(entry.get("pricePrecision", 2) or 2),
            quantity_precision=int(entry.get("quantityPrecision", 3) or 3),
            onboard_date=onboard,
            raw=entry,
        )


@dataclass(slots=True)
class LeverageBracket:
    """One entry of ``/fapi/v1/leverageBracket`` for a symbol."""

    symbol: str
    bracket: int
    initial_leverage: int
    notional_cap: Decimal
    notional_floor: Decimal
    maint_margin_ratio: Decimal
    cum: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "bracket": self.bracket,
            "initial_leverage": self.initial_leverage,
            "notional_cap": str(self.notional_cap),
            "notional_floor": str(self.notional_floor),
            "maint_margin_ratio": str(self.maint_margin_ratio),
            "cum": str(self.cum),
        }


# --------------------------------------------------------------------------
# Order / algo request value objects
# --------------------------------------------------------------------------


@dataclass(slots=True)
class OrderRequest:
    """A normalised order request, validated before it reaches the transport."""

    symbol: str
    side: OrderSide
    order_type: str
    quantity: Decimal
    client_order_id: str
    book: Book
    plan_id: str | None = None
    role: str = "ENTRY"
    price: Decimal | None = None
    stop_price: Decimal | None = None
    reduce_only: bool = False
    close_position: bool = False
    position_side: PositionSide = "BOTH"
    time_in_force: str | None = None
    working_type: WorkingType = "MARK_PRICE"
    #: Leverage the agent chose for this entry.  Used by the PAPER executor to
    #: compute isolated margin and the liquidation price; ignored by LIVE, where
    #: leverage is set on the symbol through ``POST /fapi/v1/leverage`` before
    #: the order is sent.
    leverage: int = 1

    def to_params(self) -> dict[str, str]:
        """Binance ``POST /fapi/v1/order`` parameters."""
        params: dict[str, str] = {
            "symbol": self.symbol,
            "side": self.side,
            "type": self.order_type,
            "newClientOrderId": self.client_order_id,
            "positionSide": self.position_side,
        }
        if self.close_position:
            params["closePosition"] = "true"
        else:
            params["quantity"] = format(self.quantity, "f")
        if self.price is not None:
            params["price"] = format(self.price, "f")
        if self.stop_price is not None:
            params["stopPrice"] = format(self.stop_price, "f")
        if self.reduce_only and not self.close_position:
            params["reduceOnly"] = "true"
        if self.time_in_force:
            params["timeInForce"] = self.time_in_force
        if self.order_type in {"STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET"}:
            params["workingType"] = self.working_type
        return params

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "order_type": self.order_type,
            "quantity": str(self.quantity),
            "client_order_id": self.client_order_id,
            "book": self.book.value,
            "plan_id": self.plan_id,
            "role": self.role,
            "price": str(self.price) if self.price is not None else None,
            "stop_price": str(self.stop_price) if self.stop_price is not None else None,
            "reduce_only": self.reduce_only,
            "close_position": self.close_position,
            "working_type": self.working_type,
            "leverage": self.leverage,
        }


@dataclass(slots=True)
class AlgoOrderRequest:
    """A conditional algo order (``POST /fapi/v1/algoOrder``)."""

    symbol: str
    side: OrderSide
    order_type: str  # STOP_MARKET | TAKE_PROFIT_MARKET | TRAILING_STOP_MARKET | ...
    trigger_price: Decimal
    client_algo_id: str
    book: Book
    plan_id: str | None = None
    role: str = "STOP"
    quantity: Decimal | None = None
    close_position: bool = False
    reduce_only: bool = True
    position_side: PositionSide = "BOTH"
    working_type: WorkingType = "MARK_PRICE"
    callback_rate: Decimal | None = None
    activation_price: Decimal | None = None
    algo_type: str = "CONDITIONAL"

    def to_params(self) -> dict[str, str]:
        params: dict[str, str] = {
            "algoType": self.algo_type,
            "symbol": self.symbol,
            "side": self.side,
            "type": self.order_type,
            "clientAlgoId": self.client_algo_id,
            "positionSide": self.position_side,
            "workingType": self.working_type,
        }
        if self.order_type == "TRAILING_STOP_MARKET":
            if self.callback_rate is not None:
                params["callbackRate"] = format(self.callback_rate, "f")
            if self.activation_price is not None:
                # ``POST /fapi/v1/algoOrder`` names this ``activatePrice``; the classic
                # ``/fapi/v1/order`` endpoint's ``activationPrice`` is NOT accepted here.
                params["activatePrice"] = format(self.activation_price, "f")
            params["reduceOnly"] = "true"
            if self.quantity is not None:
                params["quantity"] = format(self.quantity, "f")
        else:
            params["triggerPrice"] = format(self.trigger_price, "f")
            if self.close_position:
                params["closePosition"] = "true"
            elif self.quantity is not None:
                params["quantity"] = format(self.quantity, "f")
            if self.reduce_only and not self.close_position:
                params["reduceOnly"] = "true"
        return params

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "order_type": self.order_type,
            "trigger_price": str(self.trigger_price),
            "client_algo_id": self.client_algo_id,
            "book": self.book.value,
            "plan_id": self.plan_id,
            "role": self.role,
            "quantity": str(self.quantity) if self.quantity is not None else None,
            "close_position": self.close_position,
            "reduce_only": self.reduce_only,
            "working_type": self.working_type,
            "algo_type": self.algo_type,
        }


# --------------------------------------------------------------------------
# Exchange account snapshots
# --------------------------------------------------------------------------


@dataclass(slots=True)
class ExchangePosition:
    """One position as reported by ``/fapi/v2/positionRisk``."""

    symbol: str
    position_side: str
    quantity: Decimal
    entry_price: Decimal
    mark_price: Decimal
    unrealized_pnl: Decimal
    liquidation_price: Decimal
    leverage: int
    isolated_margin: Decimal
    margin_type: str
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_flat(self) -> bool:
        return self.quantity == 0

    @property
    def side(self) -> Direction | None:
        if self.quantity > 0:
            return Direction.LONG
        if self.quantity < 0:
            return Direction.SHORT
        return None


@dataclass(slots=True)
class ExchangeOrder:
    """One order as reported by the REST/WS order endpoints."""

    symbol: str
    order_id: str
    client_order_id: str
    side: str
    order_type: str
    status: str
    quantity: Decimal
    executed_qty: Decimal
    price: Decimal
    avg_price: Decimal
    stop_price: Decimal
    reduce_only: bool
    position_side: str
    updated_at: datetime | None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ExchangeAlgoOrder:
    """One conditional algo order from ``/fapi/v1/openAlgoOrders``."""

    symbol: str
    algo_id: str
    client_algo_id: str
    algo_type: str
    order_type: str
    side: str
    status: str
    trigger_price: Decimal
    working_type: str
    quantity: Decimal | None
    close_position: bool
    reduce_only: bool
    position_side: str
    book_time: datetime | None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class AccountSnapshot:
    """``/fapi/v2/account`` reduced to the fields NEELDESK uses."""

    total_wallet_balance: Decimal
    total_unrealized_profit: Decimal
    total_margin_balance: Decimal
    available_balance: Decimal
    total_initial_margin: Decimal
    total_maint_margin: Decimal
    total_position_initial_margin: Decimal
    total_open_order_initial_margin: Decimal
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def equity(self) -> Decimal:
        """Equity including unrealised PnL (spec section 11)."""
        return self.total_margin_balance


__all__ = [
    "AccountSnapshot",
    "AlgoOrderRequest",
    "CLIENT_ID_MAX_LEN",
    "CLIENT_ID_PREFIX",
    "CLIENT_ID_RE",
    "ExchangeAlgoOrder",
    "ExchangeOrder",
    "ExchangePosition",
    "LeverageBracket",
    "MarginType",
    "OrderRequest",
    "OrderSide",
    "PositionSide",
    "SymbolFilters",
    "WorkingType",
    "instance_tag",
    "is_foreign_neeldesk",
    "is_ours",
    "make_client_id",
    "parse_client_id",
]
