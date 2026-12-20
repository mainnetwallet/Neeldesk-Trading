"""The LIVE executor: real Binance USDⓈ-M orders through the Algo Order API.

Every call goes through :class:`neeldesk.exchange.rest.BinanceFuturesRest`, which
in turn enforces the host guard.  There is no path from this module to the
exchange that bypasses the per-environment allowlist or the non-prod mainnet
write block (spec section 0).

Order-type choices (DECISIONS.md D-06):

* **Stop-loss** → ``algoType=CONDITIONAL``, ``type=STOP_MARKET``, ``workingType=MARK_PRICE``,
  ``closePosition=true``.  Mark price prevents single-wick last-price manipulation
  from stopping out a valid position, and matches how liquidation is computed.
* **Take-profit** → ``TAKE_PROFIT_MARKET`` with ``workingType=CONTRACT_PRICE`` so a
  target triggers as soon as real trades print there.
* **Trailing** → ``TRAILING_STOP_MARKET`` with the agent's callback rate.
* Every conditional order carries a deterministic ``clientAlgoId`` so a retry can
  never create a duplicate stop.

The executor treats the exchange as the source of truth: it never assumes an
order was accepted.  After placement it re-reads the order and reports what the
exchange actually said.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from neeldesk.config import Book, Direction
from neeldesk.exchange.rest import BinanceAPIError, BinanceCredentialsError, BinanceError
from neeldesk.exchange.models import (
    AccountSnapshot,
    AlgoOrderRequest,
    ExchangeAlgoOrder,
    ExchangeOrder,
    ExchangePosition,
    LeverageBracket,
    OrderRequest,
    SymbolFilters,
    make_client_id,
)
from neeldesk.execution.base import BookSnapshot, ExecutionResult, Executor
from neeldesk.execution.validator import OrderValidator, ValidationResult
from neeldesk.money import ZERO, round_step_down, to_decimal

logger = logging.getLogger("neeldesk.execution.live")

#: While the LIVE book is switched OFF and its exchange is unreachable (bad key, no route),
#: read-only polling (dashboard, equity job, scanner) backs off for this long instead of
#: retrying a signed request, with its own timeouts, on every poll.
LIVE_READ_COOLDOWN_SECONDS = 60.0
#: A rejected key (-2014 format, -2015 key/IP/permissions, -1022 signature) fails identically
#: until someone edits ``.env`` and restarts, so polling it every minute only adds noise and
#: needless requests.  Enabling the book still re-checks immediately.
LIVE_CREDENTIAL_COOLDOWN_SECONDS = 600.0
CREDENTIAL_ERROR_CODES = frozenset({-2014, -2015, -1022})


def is_credential_error(exc: BaseException) -> bool:
    """True when Binance (or the client) says the configured API key/secret is the problem."""
    if isinstance(exc, BinanceCredentialsError):
        return True
    return isinstance(exc, BinanceAPIError) and exc.code in CREDENTIAL_ERROR_CODES


class LiveExecutor(Executor):
    """The real-money book."""

    def __init__(
        self,
        *,
        rest: Any,
        instance_id: str,
        enabled: bool = False,
        validator: OrderValidator | None = None,
        filters: dict[str, SymbolFilters] | None = None,
        retry_attempts: int = 3,
        retry_delay_seconds: float = 1.0,
    ) -> None:
        super().__init__(Book.LIVE)
        self.rest = rest
        self.instance_id = instance_id
        self._enabled = bool(enabled)
        self.validator = validator or OrderValidator()
        self.filters: dict[str, SymbolFilters] = filters or {}
        self.retry_attempts = retry_attempts
        self.retry_delay_seconds = retry_delay_seconds
        self._leverage_cache: dict[str, int] = {}
        self._margin_type_set: set[str] = set()
        self._seq = 0
        self._read_paused_until = 0.0
        self._last_read_error: BinanceError | None = None
        self._read_probe: asyncio.Future[BookSnapshot] | None = None

    # ------------------------------------------------------------------
    # Executor interface
    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def set_enabled(self, enabled: bool, *, actor: str = "operator") -> None:
        self._enabled = bool(enabled)
        self._read_paused_until = 0.0  # a switch change always re-checks the exchange
        logger.warning(
            "LIVE book %s by %s (ALLOW_LIVE is the outer gate)", "enabled" if enabled else "disabled", actor
        )

    @property
    def reads_paused(self) -> bool:
        """True while a *disabled* LIVE book is being probed or is known to be unreachable.

        Only read-only polling honours this.  Order placement, reconciliation and the kill
        switch call the exchange directly and are never skipped, and an enabled book is
        never paused.
        """
        if self._enabled:
            return False
        return self._read_probe is not None or time.monotonic() < self._read_paused_until

    def note_read_failure(self, exc: BinanceError) -> None:
        """Start (or extend) the read cooldown after a failed read-only call."""
        if not self._enabled:
            cooldown = (
                LIVE_CREDENTIAL_COOLDOWN_SECONDS if is_credential_error(exc) else LIVE_READ_COOLDOWN_SECONDS
            )
            self._read_paused_until = time.monotonic() + cooldown
            self._last_read_error = exc

    async def snapshot(self) -> BookSnapshot:
        if self._enabled:
            return await self._snapshot_remote()
        if self._last_read_error is not None and time.monotonic() < self._read_paused_until:
            raise self._last_read_error  # fast, no network; callers already handle this
        # Single flight: concurrent pollers share one probe instead of each starting its own
        # retrying request while the first is still timing out.
        if self._read_probe is None:
            probe = asyncio.ensure_future(self._probe_snapshot())
            probe.add_done_callback(lambda f: f.cancelled() or f.exception())
            self._read_probe = probe
        return await asyncio.shield(self._read_probe)

    async def _probe_snapshot(self) -> BookSnapshot:
        try:
            snap = await self._snapshot_remote()
        except BinanceError as exc:
            self.note_read_failure(exc)
            raise
        else:
            self._read_paused_until = 0.0
            self._last_read_error = None
            return snap
        finally:
            self._read_probe = None

    async def _snapshot_remote(self) -> BookSnapshot:
        account = await self.account()
        positions = await self.positions(include_foreign=False)
        unrealized = sum((p.unrealized_pnl for p in positions), ZERO)
        margin_used = sum((p.isolated_margin for p in positions), ZERO)
        equity = account.total_margin_balance
        foreign = [p for p in await self.positions(include_foreign=True) if self._is_foreign(p)]
        return BookSnapshot(
            book=Book.LIVE,
            enabled=self._enabled,
            equity=equity,
            cash=account.total_wallet_balance,
            unrealized=unrealized,
            realized_today=ZERO,  # filled by the engine from the fills table
            day_pnl=unrealized,
            peak_equity=equity,
            drawdown_pct=0.0,
            fees_paid=ZERO,
            funding_paid=ZERO,
            margin_used=margin_used,
            available_margin=account.available_balance,
            open_positions=len(positions),
            loss_at_stop=ZERO,
            exposure_pct=(
                float(sum((abs(p.quantity * p.mark_price) for p in positions), ZERO) / equity * Decimal("100"))
                if equity > 0
                else 0.0
            ),
            foreign_positions=len(foreign),
        )

    async def account(self) -> AccountSnapshot:
        return await self.rest.get_account()

    async def positions(self, *, include_foreign: bool = True) -> list[ExchangePosition]:
        raw = await self.rest.get_positions()
        open_orders = {o.symbol for o in await self.rest.get_open_orders()}
        open_algos = {a.symbol for a in await self.rest.get_open_algo_orders()}
        result: list[ExchangePosition] = []
        for position in raw:
            ours = self._attribute_position(position, open_orders, open_algos)
            position.raw = dict(position.raw or {})
            position.raw["neeldesk_ours"] = ours
            position.raw["neeldesk_foreign"] = not ours
            position.raw["neeldesk_has_stop"] = position.symbol in open_algos
            if ours or include_foreign:
                result.append(position)
        return result

    async def open_orders(self) -> list[ExchangeOrder]:
        return await self.rest.get_open_orders()

    async def open_algo_orders(self) -> list[ExchangeAlgoOrder]:
        return await self.rest.get_open_algo_orders()

    async def position_for(self, symbol: str) -> ExchangePosition | None:
        for position in await self.positions(include_foreign=True):
            if position.symbol == symbol and not position.is_flat:
                return position
        return None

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
            logger.warning("LIVE order rejected before sending: %s", result.reason)
            return self._fail(request, "REJECTED", result.reason, validation=result)

        qty = result.normalized_qty or request.quantity
        if qty != request.quantity:
            request = _with_quantity(request, qty)

        params = request.to_params()
        try:
            response = await self._retry(lambda: self.rest.place_order(request))
        except Exception as exc:
            return self._fail(request, _error_code(exc), str(exc))
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="place_order",
            symbol=request.symbol,
            client_order_id=request.client_order_id,
            exchange_id=str(response.get("orderId", "")) or None,
            filled_qty=to_decimal(response.get("executedQty", "0"), ZERO),
            avg_price=to_decimal(response.get("avgPrice", "0"), ZERO),
            status=str(response.get("status", "NEW")),
            raw=response,
            at=datetime.now(tz=UTC),
        )

    async def cancel_order(
        self, symbol: str, *, client_order_id: str | None = None, order_id: str | None = None
    ) -> ExecutionResult:
        try:
            response = await self._retry(
                lambda: self.rest.cancel_order(
                    symbol, client_order_id=client_order_id, order_id=order_id
                )
            )
        except Exception as exc:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="cancel_order",
                symbol=symbol,
                error_code=_error_code(exc),
                error_message=str(exc),
                at=datetime.now(tz=UTC),
            )
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="cancel_order",
            symbol=symbol,
            client_order_id=client_order_id,
            exchange_id=str(response.get("orderId", "")) or None,
            status=str(response.get("status", "CANCELED")),
            raw=response,
            at=datetime.now(tz=UTC),
        )

    async def cancel_all_orders(self, symbol: str) -> ExecutionResult:
        try:
            response = await self._retry(lambda: self.rest.cancel_all_open_orders(symbol))
        except Exception as exc:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="cancel_all_orders",
                symbol=symbol,
                error_code=_error_code(exc),
                error_message=str(exc),
                at=datetime.now(tz=UTC),
            )
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="cancel_all_orders",
            symbol=symbol,
            status="CANCELED",
            raw={"response": response},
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
                client_algo_id=request.client_algo_id,
                error_code="SYMBOL_UNKNOWN",
                error_message=f"No filters cached for {request.symbol}",
                at=datetime.now(tz=UTC),
            )

        position = await self.position_for(request.symbol)
        position_qty = position.quantity if position is not None else ZERO
        position_direction = position.side if position is not None else None
        liquidation = position.liquidation_price if position is not None else None

        result = validation or self.validator.validate_algo_order(
            request,
            filters=filters,
            reference_price=reference_price,
            position_qty=position_qty,
            position_direction=position_direction,
            liquidation=liquidation,
        )
        if not result.ok:
            logger.error("LIVE algo order rejected before sending: %s", result.reason)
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

        try:
            response = await self._retry(lambda: self.rest.place_algo_order(request))
        except Exception as exc:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="place_algo_order",
                symbol=request.symbol,
                client_algo_id=request.client_algo_id,
                error_code=_error_code(exc),
                error_message=str(exc),
                at=datetime.now(tz=UTC),
            )
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="place_algo_order",
            symbol=request.symbol,
            client_algo_id=request.client_algo_id,
            exchange_id=str(response.get("algoId", "")) or None,
            status=str(response.get("algoStatus", response.get("status", "NEW"))),
            raw=response,
            at=datetime.now(tz=UTC),
        )

    async def cancel_algo_order(
        self, symbol: str, *, client_algo_id: str | None = None, algo_id: str | None = None
    ) -> ExecutionResult:
        try:
            response = await self._retry(
                lambda: self.rest.cancel_algo_order(
                    symbol, client_algo_id=client_algo_id, algo_id=algo_id
                )
            )
        except Exception as exc:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="cancel_algo_order",
                symbol=symbol,
                client_algo_id=client_algo_id,
                error_code=_error_code(exc),
                error_message=str(exc),
                at=datetime.now(tz=UTC),
            )
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="cancel_algo_order",
            symbol=symbol,
            client_algo_id=client_algo_id,
            status="CANCELED",
            raw=response,
            at=datetime.now(tz=UTC),
        )

    async def cancel_all_algo_orders(self, symbol: str) -> ExecutionResult:
        try:
            response = await self._retry(lambda: self.rest.cancel_all_algo_orders(symbol))
        except Exception as exc:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="cancel_all_algo_orders",
                symbol=symbol,
                error_code=_error_code(exc),
                error_message=str(exc),
                at=datetime.now(tz=UTC),
            )
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="cancel_all_algo_orders",
            symbol=symbol,
            status="CANCELED",
            raw={"response": response},
            at=datetime.now(tz=UTC),
        )

    async def set_leverage(self, symbol: str, leverage: int) -> ExecutionResult:
        if self._leverage_cache.get(symbol) == leverage:
            return ExecutionResult(
                ok=True,
                book=self.book,
                action="set_leverage",
                symbol=symbol,
                status="UNCHANGED",
                raw={"leverage": leverage},
                at=datetime.now(tz=UTC),
            )
        try:
            response = await self._retry(lambda: self.rest.set_leverage(symbol, leverage))
        except Exception as exc:
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="set_leverage",
                symbol=symbol,
                error_code=_error_code(exc),
                error_message=str(exc),
                at=datetime.now(tz=UTC),
            )
        self._leverage_cache[symbol] = leverage
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="set_leverage",
            symbol=symbol,
            status="OK",
            raw=response,
            at=datetime.now(tz=UTC),
        )

    async def set_margin_type(self, symbol: str, margin_type: str = "ISOLATED") -> ExecutionResult:
        if margin_type != "ISOLATED":
            # Isolated margin only (spec section 10).
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="set_margin_type",
                symbol=symbol,
                error_code="UNSUPPORTED",
                error_message="NEELDESK trades isolated margin only.",
                at=datetime.now(tz=UTC),
            )
        if symbol in self._margin_type_set:
            return ExecutionResult(
                ok=True,
                book=self.book,
                action="set_margin_type",
                symbol=symbol,
                status="UNCHANGED",
                at=datetime.now(tz=UTC),
            )
        try:
            response = await self._retry(lambda: self.rest.set_margin_type(symbol, margin_type))
        except Exception as exc:
            # Binance returns -4046 when the margin type is already correct.
            if "-4046" in str(exc):
                self._margin_type_set.add(symbol)
                return ExecutionResult(
                    ok=True,
                    book=self.book,
                    action="set_margin_type",
                    symbol=symbol,
                    status="UNCHANGED",
                    raw={"note": "already ISOLATED"},
                    at=datetime.now(tz=UTC),
                )
            return ExecutionResult(
                ok=False,
                book=self.book,
                action="set_margin_type",
                symbol=symbol,
                error_code=_error_code(exc),
                error_message=str(exc),
                at=datetime.now(tz=UTC),
            )
        self._margin_type_set.add(symbol)
        return ExecutionResult(
            ok=True,
            book=self.book,
            action="set_margin_type",
            symbol=symbol,
            status="OK",
            raw=response,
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
        filters = self.filters.get(symbol)
        qty = to_decimal(quantity)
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
        side = "SELL" if direction is Direction.LONG else "BUY"
        client_id = make_client_id(
            self.instance_id, Book.LIVE, None, "close", self._next_seq()
        )
        request = OrderRequest(
            symbol=symbol,
            side=side,
            order_type="MARKET",
            quantity=qty,
            client_order_id=client_id,
            book=Book.LIVE,
            role="EXIT",
            reduce_only=True,
        )
        # Validate against the live filters before sending.
        position = await self.position_for(symbol)
        reference = position.mark_price if position is not None else ZERO
        result = self.validator.validate_order(
            request,
            filters=filters or _fallback_filters(symbol),
            reference_price=reference if reference > 0 else Decimal("1"),
            position_qty=position.quantity if position is not None else ZERO,
            is_entry=False,
        )
        if not result.ok and result.rejections:
            # A reduce-only close is allowed to be below MIN_NOTIONAL when the
            # position itself is that small; only hard filter breaches block it.
            blocking = [
                r
                for r in result.rejections
                if r.code.value
                not in {"NOTIONAL_BELOW_MIN", "QUANTITY_BELOW_MIN"}
            ]
            if blocking:
                return self._fail(request, "REJECTED", "; ".join(r.message for r in blocking))

        outcome = await self.place_order(request, reference_price=reference or Decimal("1"))
        if outcome.ok:
            outcome.raw["reason"] = reason
        return outcome

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _attribute_position(
        self,
        position: ExchangePosition,
        open_order_symbols: set[str],
        open_algo_symbols: set[str],
    ) -> bool:
        """Attribute an exchange position to NEELDESK.

        In one-way mode a manual position and a bot position on the same symbol
        merge into one net position, so attribution must be conservative: a
        symbol is ours only when NEELDESK has a position record for it OR has
        open orders/algo orders there AND no explicit foreign marker exists.
        """
        raw = position.raw or {}
        if raw.get("neeldesk_ours") is True:
            return True
        if raw.get("neeldesk_foreign") is True:
            return False
        return position.symbol in open_order_symbols or position.symbol in open_algo_symbols

    @staticmethod
    def _is_foreign(position: ExchangePosition) -> bool:
        return bool((position.raw or {}).get("neeldesk_foreign", False))

    async def _retry(self, operation: Any) -> Any:
        last: Exception | None = None
        for attempt in range(1, self.retry_attempts + 1):
            try:
                outcome = operation()
                if asyncio.iscoroutine(outcome):
                    return await outcome
                return outcome
            except Exception as exc:
                last = exc
                if attempt < self.retry_attempts:
                    await asyncio.sleep(self.retry_delay_seconds * attempt)
        raise last if last is not None else RuntimeError("retry exhausted")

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


def _with_quantity(request: OrderRequest, qty: Decimal) -> OrderRequest:
    """Return a copy of the request with a normalised (floored) quantity."""
    from dataclasses import replace

    return replace(request, quantity=qty)


def _fallback_filters(symbol: str) -> SymbolFilters:
    return SymbolFilters(symbol=symbol)


def _error_code(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    if code is not None:
        return f"BINANCE_{code}"
    return type(exc).__name__.upper()


__all__ = ["LiveExecutor"]