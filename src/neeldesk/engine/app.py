"""The engine runtime: wires every component together and runs the live system.

``neeldesk start`` imports this module and looks for ``create_runtime(settings,
engine)`` with an awaitable ``run()`` (see ``neeldesk.cli._build_engine_runtime``).
That makes this file the single place where the whole system is assembled:

* the PAPER executor (always) and the LIVE executor (only when its client is wired);
* the fast loop, the margin manager, the protection controller and the kill switch;
* the exchange REST client and the three routed WebSocket connections;
* the OpenAI client and the trade-meeting runner;
* the background jobs: candle ingestion, funding accrual, the 15m close hook,
  equity snapshots and the slow-loop scanner pass;
* the read-model providers the dashboard reads.

Safety rules enforced here, not left to callers:

* **Reconcile before any new entry.**  ``run()`` performs reconciliation first and
  only starts the fast loop once it has finished (spec section 2).
* **No LIVE book without its client.**  If the exchange client cannot be built,
  LIVE is simply absent rather than silently simulated.
* **A failure in any background job never takes down the API.**  Every job is
  isolated; the dashboard stays reachable so an operator can see what happened.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from neeldesk.agents.activity import AgentActivityTracker
from neeldesk.execution.risk_governor import RiskGovernor, RiskLimits
from neeldesk.config import Book, Direction, NeeldeskEnv, Settings
from neeldesk.db import DatabaseInfo, probe_database, session_factory
from neeldesk.engine.loop import FastLoop
from neeldesk.events import Event, EventBus, EventKind, event_key
from neeldesk.exchange.models import SymbolFilters
from neeldesk.exchange.rest import BinanceError
from neeldesk.execution.base import Executor
from neeldesk.execution.kill_switch import KillSwitch, KillSwitchState
from neeldesk.execution.margin import MarginManager
from neeldesk.data.indicators import Bar
from neeldesk.execution.fills import BookLevel, OrderBookSnapshot, TradePrint
from neeldesk.execution.paper import PaperExecutor
from neeldesk.execution.protection import ProtectionController
from neeldesk.execution.reconcile import Reconciler
from neeldesk.execution.validator import OrderValidator
from neeldesk.money import ZERO, to_decimal

logger = logging.getLogger("neeldesk.engine.runtime")

#: A scanner meeting needs at least this many finished 15m candles to have anything to analyse.
SCANNER_MIN_CLOSED_BARS_15M = 1
#: The same "book unavailable" warning is logged at most this often.
UNAVAILABLE_LOG_INTERVAL_SECONDS = 300.0

#: A symbol's derivatives snapshot is reused for this long, so back-to-back meetings and
#: the analysts' repeated calls do not hammer the public REST endpoints.
_DERIVATIVES_TTL_SECONDS = 60.0
#: After a total outage retry sooner, but not on every single meeting.
_DERIVATIVES_RETRY_SECONDS = 20.0
#: The REST client retries a connect timeout (10s each), so a call needs room for one retry.
_DERIVATIVES_CALL_TIMEOUT_SECONDS = 20.0
#: Requests served from /futures/data/*, which the demo/testnet host answers with a non-JSON page.
_FUTURES_DATA_REQUESTS = (
    "open_interest_hist",
    "global_long_short_accounts",
    "top_long_short_positions",
    "taker_buy_sell",
)

#: Process-wide runtime instance.
#:
#: ``neeldesk.cli`` constructs the FastAPI app and the engine runtime in that
#: order, so the runtime cannot be handed to ``create_app`` as a constructor
#: argument.  Publishing it here lets the API resolve it on first request
#: instead, without either side needing to know the other's construction order.
_ACTIVE_RUNTIME: "EngineRuntime | None" = None


def get_active_runtime() -> "EngineRuntime | None":
    """Return the running runtime, if one has been created in this process."""
    return _ACTIVE_RUNTIME


def set_active_runtime(runtime: "EngineRuntime | None") -> None:
    """Publish (or clear) the process-wide runtime."""
    global _ACTIVE_RUNTIME
    _ACTIVE_RUNTIME = runtime


@dataclass(slots=True)
class RuntimeHealth:
    """What the runtime knows about itself, for ``/api/status`` and logs."""

    started_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    reconciled: bool = False
    reconcile_ok: bool = False
    symbols_loaded: int = 0
    jobs: dict[str, str] = field(default_factory=dict)
    last_error: str | None = None
    #: ``exchange``: the configured endpoints.  ``mainnet-public``: real read-only market data.
    market_data_source: str = "exchange"

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at.isoformat(),
            "reconciled": self.reconciled,
            "reconcile_ok": self.reconcile_ok,
            "symbols_loaded": self.symbols_loaded,
            "jobs": dict(self.jobs),
            "last_error": self.last_error,
            "market_data_source": self.market_data_source,
        }


class EngineRuntime:
    """Owns every long-lived component and their background jobs."""

    def __init__(self, settings: Settings, db_engine: Any) -> None:
        self.settings = settings
        self.db = db_engine
        self.sessions = session_factory(db_engine) if db_engine is not None else None
        self.health = RuntimeHealth()
        self.bus = EventBus()
        self.stopping = asyncio.Event()

        self.validator = OrderValidator(
            max_data_age_seconds=settings.max_data_age_seconds,
            max_spread_bps=settings.max_spread_bps,
            margin_buffer_pct=settings.margin_fee_buffer_pct,
            stop_retry_attempts=settings.stop_retry_attempts,
        )
        self.margin = MarginManager(fee_buffer_pct=settings.margin_fee_buffer_pct)
        self.protection = ProtectionController(
            instance_id=settings.instance_id,
            stop_retry_attempts=settings.stop_retry_attempts,
            alert=self._alert,
        )
        self.filters: dict[str, SymbolFilters] = {}
        #: symbol -> (monotonic expiry, derivatives snapshot) for the meeting context.
        self._derivatives_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        #: Live "which agent is doing what" feed behind the dashboard's Agents page.
        self.agent_activity = AgentActivityTracker()
        self.risk = RiskGovernor(RiskLimits.from_settings(self.settings))
        self.executors: dict[Book, Executor] = {}
        self.rest: Any | None = None
        #: Read-only client for real public market data (demo PAPER); ``None`` when not in use.
        self._public_rest: Any | None = None
        self.ws: Any | None = None
        self.llm: Any | None = None
        self.meetings: Any | None = None
        self.reconciler = Reconciler(
            instance_id=settings.instance_id,
            known_plan_ids=self._known_plan_ids,
            known_symbols=self._known_symbols,
            alert=self._alert,
        )
        self.kill_switch = KillSwitch(
            resolve_books=self._resolve_books,
            instance_id=settings.instance_id,
            retry_seconds=settings.kill_switch_retry_seconds,
            cancel_plans=self._cancel_all_plans,
            alert=self._alert,
            persist=self._persist_kill_state,
        )
        self.loop: FastLoop | None = None
        self.alerts: list[dict[str, Any]] = []
        self.equity_points: dict[Book, list[dict[str, Any]]] = {Book.PAPER: [], Book.LIVE: []}
        self.fills: list[dict[str, Any]] = []
        #: In-memory candle history, keyed by ``(symbol, timeframe)``.
        self._candles: dict[tuple[str, str], list[Any]] = {}
        #: Last REST backfill time per ``(symbol, timeframe)`` (monotonic seconds).
        self._backfilled_at: dict[tuple[str, str], float] = {}
        self._backfill_locks: dict[tuple[str, str], asyncio.Lock] = {}
        #: Scanner state: last meeting start per symbol and the running meeting tasks.
        self._last_scan_meeting: dict[str, float] = {}
        #: Last time each "book unavailable" warning was logged (see _log_book_unavailable).
        self._unavailable_logged: dict[tuple[str, str, str], float] = {}
        self._meeting_tasks: set[asyncio.Task[None]] = set()
        #: Symbols with a meeting running right now (one meeting per symbol at a time).
        self._meeting_symbols: set[str] = set()
        #: Highest leverage the exchange bracket allows, per symbol.
        self._bracket_max: dict[str, int] = {}
        #: Optional Telegram bot, wired by the CLI when a token is configured.
        self.telegram: Any | None = None
        self._jobs: list[asyncio.Task[None]] = []
        self._started = False
        self.loop_task: asyncio.Task[None] | None = None

    @property
    def data_rest(self) -> Any | None:
        """The client market data is read from.  Orders and account calls never use it."""
        return self._public_rest if self._public_rest is not None else self.rest

    # ------------------------------------------------------------------
    # Assembly
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Build every component, reconcile, then run until stopped."""
        if self._started:
            return
        self._started = True
        logger.info(
            "Engine starting env=%s instance=%s mode=%s",
            self.settings.neeldesk_env.value,
            self.settings.instance_id,
            self.settings.execution_mode.value,
        )

        self._build_executors()
        await self._use_public_market_data()
        await self._load_symbol_filters()
        await self._restore_kill_state()
        self._build_loop()
        await self._reconcile_first()

        self.loop_task = asyncio.create_task(self._run_loop(), name="neeldesk-fast-loop")
        self._jobs.append(asyncio.create_task(self._job_equity_snapshot(), name="job-equity"))
        self._jobs.append(asyncio.create_task(self._job_funding(), name="job-funding"))
        self._jobs.append(asyncio.create_task(self._job_candle_close(), name="job-candles"))
        self._jobs.append(asyncio.create_task(self._job_backfill(), name="job-backfill"))
        if self.settings.agent_scan_enabled:
            self._jobs.append(asyncio.create_task(self._job_scanner(), name="job-scanner"))
        self._jobs.append(asyncio.create_task(self._job_reconcile(), name="job-reconcile"))

        if self.ws is not None:
            self._jobs.append(asyncio.create_task(self._job_websockets(), name="job-websockets"))
        if self.data_rest is not None:
            self._jobs.append(asyncio.create_task(self._job_filter_refresh(), name="job-filters"))

        self.health.jobs = {job.get_name(): "running" for job in self._jobs}
        logger.info("Engine running: %d background job(s)", len(self._jobs))

        try:
            await self.stopping.wait()
        finally:
            await self.stop()

    async def stop(self) -> None:
        """Stop every job and connection gracefully."""
        logger.info("Engine stopping")
        self.stopping.set()
        for job in self._jobs:
            job.cancel()
        for job in self._jobs:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job
        self._jobs.clear()
        if self.loop is not None:
            await self.loop.stop()
        if self.ws is not None:
            with contextlib.suppress(Exception):
                await self.ws.stop()
        if self.llm is not None:
            with contextlib.suppress(Exception):
                await self.llm.aclose()
        for client in (self._public_rest, self.rest):
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.aclose()
        logger.info("Engine stopped")

    # -- component construction ----------------------------------------

    def _build_executors(self) -> None:
        """PAPER always; LIVE only when its exchange client can be built."""
        paper = PaperExecutor(
            start_balance=self.settings.paper_start_balance,
            latency_ms=self.settings.paper_latency_ms,
            maker_fee_rate=self.settings.paper_maker_fee_rate,
            taker_fee_rate=self.settings.paper_taker_fee_rate,
            queue_factor=self.settings.paper_queue_factor,
            validator=self.validator,
            fill_hook=self._record_paper_fill,
        )
        paper._enabled = bool(self.settings.paper_enabled)
        self.executors[Book.PAPER] = paper
        logger.info(
            "PAPER book ready (balance %s, %s)",
            self.settings.paper_start_balance,
            "on" if self.settings.paper_enabled else "off",
        )

        try:
            from neeldesk.exchange.rest import BinanceFuturesRest
        except Exception as exc:  # pragma: no cover - import guard
            logger.warning("LIVE unavailable: the exchange client could not be imported (%s)", exc)
            return

        # A LIVE book without credentials is worse than no LIVE book: every signed
        # call raises, reconciliation logs an error on each pass, and the operator
        # sees a book that looks wired but can never work.  Refuse to create it and
        # say exactly what is missing.
        if not self.settings.binance_api_key or not self.settings.binance_api_secret:
            logger.warning(
                "LIVE book not created: BINANCE_API_KEY and BINANCE_API_SECRET must both be "
                "set. PAPER is unaffected and will run normally."
            )
            return
        key = self.settings.binance_api_key
        if len(key) != 64 or not key.isalnum():
            # Never log the key itself, only its shape.  Binance's own documentation shows
            # 64-character alphanumeric API keys; a truncated, padded or mistyped key is
            # answered with -2014 "API-key format invalid" on every signed call.
            logger.warning(
                "BINANCE_API_KEY is %d characters%s; keys in Binance's documentation are 64 "
                "alphanumeric characters. A truncated or mistyped key is answered with -2014 "
                "'API-key format invalid'. Re-copy the whole key into .env.",
                len(key),
                "" if key.isalnum() else " and contains non-alphanumeric characters",
            )
        try:
            self.rest = BinanceFuturesRest(self.settings)
        except Exception as exc:
            logger.error("LIVE unavailable: could not construct the REST client (%s)", exc)
            self.rest = None
            return

        try:
            from neeldesk.exchange.ws import RoutedWebSocketManager

            self.ws = RoutedWebSocketManager(self.settings, bus=self.bus, rest=self.rest)
        except Exception as exc:
            logger.warning("Market data WebSockets unavailable (%s)", exc)
            self.ws = None

        try:
            from neeldesk.execution.live import LiveExecutor

            live = LiveExecutor(
                rest=self.rest,
                instance_id=self.settings.instance_id,
                enabled=False,  # never enabled at construction
                validator=self.validator,
                filters=self.filters,
            )
            self.executors[Book.LIVE] = live
            logger.info(
                "LIVE book ready but OFF (ALLOW_LIVE=%s)", self.settings.allow_live
            )
        except Exception as exc:
            logger.warning("LIVE executor unavailable (%s)", exc)

    async def _use_public_market_data(self) -> None:
        """Demo PAPER: read the real market through a client that cannot send orders.

        Checked once at start-up.  If the public hosts are unreachable (blocked network or
        region) the demo exchange's data is used instead, and the log says so.
        """
        if not self.settings.wants_public_market_data:
            return
        rest: Any | None = None
        try:
            from neeldesk.exchange.public_data import PublicDataGuard, public_data_settings
            from neeldesk.exchange.rest import BinanceFuturesRest
            from neeldesk.exchange.ws import RoutedWebSocketManager

            public = public_data_settings(self.settings)
            guard = PublicDataGuard()
            rest = BinanceFuturesRest(public, guard=guard)
            await asyncio.wait_for(rest.get_server_time(), timeout=45.0)
            ws = RoutedWebSocketManager(public, guard=guard, bus=self.bus, rest=rest)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Real market data is unreachable (%s: %s); using the %s exchange's own data. "
                "Its book is thin, so expect fewer trades.",
                type(exc).__name__, str(exc) or "no detail", self.settings.neeldesk_env.value,
            )
            if rest is not None:
                with contextlib.suppress(Exception):
                    await rest.aclose()
            return
        self._public_rest = rest
        self.ws = ws
        self.health.market_data_source = "mainnet-public"
        logger.info(
            "Market data: real Binance public endpoints (read-only). PAPER fills are simulated; "
            "no order can be sent through this client."
        )

    async def _load_symbol_filters(self) -> None:
        """Load ``exchangeInfo`` and the leverage brackets, cached for validation."""
        if self._public_rest is not None and self.rest is not None:
            # The account client still needs the clock offset for its signed requests.
            try:
                await self.rest.sync_time()
            except Exception as exc:
                logger.warning("Could not sync time with the exchange account endpoint: %s", exc)
        if self.data_rest is None:
            # Offline: derive a minimal filter set from the reference snapshot so the
            # PAPER book can still be exercised without an exchange connection.
            from neeldesk.config import REFERENCE_MIN_ORDER_SNAPSHOT

            for symbol, (min_qty, min_notional) in REFERENCE_MIN_ORDER_SNAPSHOT.items():
                self.filters[symbol] = SymbolFilters(
                    symbol=symbol,
                    min_qty=min_qty,
                    min_notional=min_notional,
                    tick_size=Decimal("0.1"),
                    step_size=min_qty,
                )
            self.health.symbols_loaded = len(self.filters)
            logger.warning(
                "No exchange connection: %d reference filter(s) loaded for offline PAPER use",
                len(self.filters),
            )
            return
        try:
            await self.data_rest.sync_time()
            info = await self.data_rest.get_exchange_info()
            if isinstance(info, dict):
                loaded = {
                    symbol: spec
                    for symbol, spec in info.items()
                    if getattr(spec, "is_tradable", False)
                }
                if loaded:
                    # In place: the fast loop and the LIVE executor hold this same dict object.
                    self.filters.clear()
                    self.filters.update(loaded)
            self.health.symbols_loaded = len(self.filters)
            logger.info("Loaded %d tradable symbol filter(s)", len(self.filters))
        except Exception as exc:
            self.health.last_error = f"exchangeInfo failed: {exc}"
            logger.error("Could not load exchange filters: %s", exc)

    def _build_loop(self) -> None:
        self.loop = FastLoop(
            bus=self.bus,
            settings=self.settings,
            validator=self.validator,
            margin=self.margin,
            protection=self.protection,
            executors=self.executors,
            filters=self.filters,
            instance_id=self.settings.instance_id,
            kill_switch=self.kill_switch,
            persist_plan=self._persist_plan,
            alert=self._alert,
            risk=self.risk,
        )
        self.loop.setup_detector = self._detect_setups
        self.loop.market_hook = self._on_market_event
        self.loop.meeting_hook = self._start_meeting
        self._build_ai()

    def _build_ai(self) -> None:
        """Construct the model client and the meeting runner."""
        try:
            from neeldesk.agents.llm import OpenAIClient
            from neeldesk.agents.meeting import MeetingRunner
            from neeldesk.agents.session import RetryPolicy
        except Exception as exc:  # pragma: no cover - import guard
            logger.warning("AI meeting layer unavailable (%s)", exc)
            return
        if not self.settings.openai_api_key:
            logger.warning("OPENAI_API_KEY is not set: meetings cannot run, so no AI trades")
            return
        try:
            self.llm = OpenAIClient(self.settings)
            common = dict(
                validator=self.validator,
                news_provider_configured=self.settings.news_configured,
                activity=self.agent_activity,
                retry_policy=RetryPolicy.from_settings(self.settings),
                paper_policy=self.settings.paper_meeting_policy,
                paper_min_voters=self.settings.paper_min_voters,
            )
            if self.settings.meeting_mode == "dynamic":
                from neeldesk.agents.dynamic import DynamicMeetingRunner

                self.meetings = DynamicMeetingRunner(
                    self.llm,
                    max_parallel=self.settings.meeting_max_parallel,
                    max_calls=self.settings.meeting_max_calls,
                    max_ask_depth=self.settings.meeting_max_ask_depth,
                    ask_timeout_seconds=self.settings.meeting_ask_timeout_seconds,
                    max_chair_rounds=self.settings.meeting_chair_rounds,
                    early_exit_no_trade=self.settings.meeting_early_exit,
                    disabled_roles=self.settings.meeting_disabled_agent_list,
                    **common,
                )
            else:
                self.meetings = MeetingRunner(self.llm, **common)
            logger.info(
                "AI meeting layer ready (model %s, %s meetings)",
                self.settings.openai_model,
                self.settings.meeting_mode,
            )
        except Exception as exc:
            logger.error("Could not construct the AI meeting layer: %s", exc)
            self.llm = None
            self.meetings = None

    # -- startup ordering ----------------------------------------------

    async def _restore_kill_state(self) -> None:
        """Restore a persisted kill-switch state so a failure survives a restart."""
        if self.sessions is None:
            return
        try:
            from sqlalchemy import text

            async with self.sessions() as session:
                row = await session.execute(
                    text("SELECT value FROM system_state WHERE key = 'kill_switch_state'")
                )
                value = row.scalar()
            if value and value != KillSwitchState.IDLE.value:
                self.kill_switch.restore(KillSwitchState(str(value)))
                logger.critical("Restored kill-switch state %s from the database", value)
        except Exception as exc:
            logger.warning("Could not restore the kill-switch state: %s", exc)

    async def _reconcile_first(self) -> None:
        """Spec section 2: reconcile before any new entry is allowed."""
        unverified: list[str] = []
        for book, executor in self.executors.items():
            if book is Book.LIVE and not self.settings.allow_live:
                # Still reconcile: open LIVE positions must keep being protected.
                logger.info("Reconciling the LIVE book (read-only while ALLOW_LIVE is false)")
            # A failure reconciling one book must not abort the other, and must not
            # leave the engine thinking reconciliation never happened: the PAPER
            # book has to be usable even when the exchange is unreachable.
            try:
                report = await self.reconciler.reconcile(executor, book)
            except Exception as exc:
                logger.error("Reconciliation failed for the %s book: %s", book.value, exc)
                self.health.last_error = f"{book.value} reconcile: {exc}"
                unverified.append(book.value)
                continue
            if not report.ok:
                unverified.append(book.value)
            self.health.reconcile_ok = self.health.reconcile_ok or report.ok
            if self.loop is not None:
                self.loop.register_foreign_symbols(self.reconciler.foreign_symbols[book])
            # Re-protect anything the exchange shows without a stop.
            for symbol in report.needs_protection:
                filters = self.filters.get(symbol)
                position = await executor.position_for(symbol)
                if filters is None or position is None or position.is_flat:
                    continue
                direction = position.side
                if direction is None:
                    continue
                logger.critical("Re-protecting %s on %s after reconciliation", symbol, book.value)
                await self.protection.protect(
                    executor=executor,
                    book=book,
                    symbol=symbol,
                    filters=filters,
                    stop_price=position.entry_price,
                    direction=direction,
                    plan_id=None,
                    reference_price=position.mark_price,
                )
        self.health.reconciled = True
        if unverified:
            logger.warning(
                "Reconciliation finished, but the %s book could not be verified against the exchange; "
                "the fast loop may now take new entries on the other book(s)",
                "/".join(unverified),
            )
        else:
            logger.info("Reconciliation complete; the fast loop may now take new entries")

    # ------------------------------------------------------------------
    # Background jobs
    # ------------------------------------------------------------------

    async def _run_loop(self) -> None:
        assert self.loop is not None
        try:
            await self.loop.start()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("The fast loop stopped unexpectedly")

    async def _job_websockets(self) -> None:
        """Keep the routed market-data connections alive and feed the bus."""
        assert self.ws is not None
        try:
            # With no symbols there is nothing to subscribe to, and ws.start() would spawn no
            # connection at all: wait for the filter retry job to load the universe first.
            while not self.filters and not self.stopping.is_set():
                await asyncio.sleep(5)
            # subscribe() is synchronous (awaiting its list result raised a TypeError that
            # suppress() hid) and must run BEFORE start(): start() only spawns a connection
            # task for categories that already hold streams.
            for symbol in list(self.filters)[: self.settings.universe_size]:
                with contextlib.suppress(Exception):
                    self.ws.subscribe("public", [f"{symbol.lower()}@bookTicker"])
                with contextlib.suppress(Exception):
                    self.ws.subscribe(
                        "market",
                        [
                            f"{symbol.lower()}@markPrice@1s",
                            f"{symbol.lower()}@kline_15m",
                            f"{symbol.lower()}@aggTrade",
                        ],
                    )
            await self.ws.start()
            while not self.stopping.is_set():
                await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("WebSocket job failed; market data may be stale")

    async def _job_candle_close(self) -> None:
        """Drive 15m candle-close handling for the PAPER book.

        The fast loop only acts on *closed* candles (spec section 5).  When a
        WebSocket feed is available its ``kline`` events carry the closed flag;
        this job is the fallback that guarantees a close event is produced even
        without a live feed, so setups and time stops keep working.
        """
        interval = 15 * 60
        while not self.stopping.is_set():
            now = time.time()
            await asyncio.sleep(max(5.0, interval - (now % interval)))
            if self.stopping.is_set():
                return
            for symbol in list(self.filters):
                mark = self.loop.marks.get(symbol) if self.loop else None
                if mark is None:
                    continue
                self.bus.publish(
                    Event(
                        kind=EventKind.CANDLE_CLOSED,
                        symbol=symbol,
                        payload={"timeframe": "15m", "close": str(mark)},
                        key=event_key("close15m", symbol, int(time.time() // interval)),
                        source="internal",
                    )
                )

    async def _job_funding(self) -> None:
        """Accrue PAPER funding at each symbol's real settlement timestamps."""
        paper = self.executors.get(Book.PAPER)
        if paper is None:
            return
        while not self.stopping.is_set():
            await asyncio.sleep(60)
            if self.data_rest is None or not getattr(paper, "open_positions", None):
                continue
            for symbol in list(paper.open_positions):
                try:
                    mark = self.loop.marks.get(symbol) if self.loop else None
                    if mark is None:
                        continue
                    rate = await self.data_rest.get_funding_rate(symbol)
                    await paper.apply_funding(
                        symbol, funding_rate=to_decimal(rate), mark_price=mark
                    )
                    if self.loop:
                        self.loop.stats.funding_events += 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Funding accrual skipped for %s: %s", symbol, exc)

    async def _job_equity_snapshot(self) -> None:
        """Record an equity point per book so the intraday curve has data."""
        while not self.stopping.is_set():
            await asyncio.sleep(30)
            for book, executor in self.executors.items():
                try:
                    snapshot = await executor.snapshot()
                    self.equity_points[book].append(
                        {
                            "ts": datetime.now(tz=UTC).isoformat(),
                            "value": format(snapshot.equity, "f"),
                            "unrealized": format(snapshot.unrealized, "f"),
                            "realized": format(snapshot.realized_today, "f"),
                            "drawdown_pct": snapshot.drawdown_pct,
                        }
                    )
                    if len(self.equity_points[book]) > 5000:
                        del self.equity_points[book][:2500]
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Equity snapshot skipped for %s: %s", book.value, exc)

    async def _job_reconcile(self) -> None:
        """Periodic reconciliation so drift is caught without a restart."""
        while not self.stopping.is_set():
            await asyncio.sleep(300)
            for book, executor in self.executors.items():
                try:
                    report = await self.reconciler.reconcile(executor, book)
                    if self.loop is not None:
                        self.loop.register_foreign_symbols(
                            self.reconciler.foreign_symbols[book]
                        )
                    for symbol in report.needs_protection:
                        filters = self.filters.get(symbol)
                        position = await executor.position_for(symbol)
                        if filters is None or position is None or position.is_flat:
                            continue
                        direction = position.side
                        if direction is None:
                            continue
                        logger.critical("Periodic reconciliation: re-protecting %s", symbol)
                        await self.protection.protect(
                            executor=executor,
                            book=book,
                            symbol=symbol,
                            filters=filters,
                            stop_price=position.entry_price,
                            direction=direction,
                            plan_id=None,
                            reference_price=position.mark_price,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Periodic reconciliation failed for %s: %s", book.value, exc)

    async def _job_filter_refresh(self) -> None:
        """Refresh exchange filters at least daily (spec section 8.1).

        While the set is empty (REST was unreachable at start-up) retry every 30 seconds, so the
        desk recovers by itself as soon as the exchange becomes reachable.
        """
        while not self.stopping.is_set():
            await asyncio.sleep(30 if not self.filters else 6 * 3600)
            if self.stopping.is_set():
                return
            try:
                await self._load_symbol_filters()
                for executor in self.executors.values():
                    for symbol, spec in self.filters.items():
                        if hasattr(executor, "register_filters"):
                            executor.register_filters(spec)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Filter refresh failed: %s", exc)

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    async def _detect_setups(self, symbol: str, timeframe: str, payload: dict[str, Any]) -> list[Any]:
        """Run the deterministic setup detectors on a closed candle.

        Returns setup signals as *ideas*.  The AI books may trade them, trade
        against them, or ignore them; the code-only shadow book follows them
        literally (spec section 6).
        """
        if timeframe != "15m" or self.loop is None:
            return []
        try:
            from neeldesk.strategies.setups import detect_s1
        except Exception:
            return []
        bars = self._bars_for(symbol, timeframe)
        if len(bars) < 30:
            return []
        try:
            from neeldesk.data.indicators import atr as atr_series
            from neeldesk.data.indicators import ema as ema_series
            from neeldesk.data.regime import classify_regime

            closes = [b.close for b in bars]
            ema20 = ema_series(closes, 20)
            atr_values = atr_series(bars, 14)
            atr_now = next((v for v in reversed(atr_values) if v is not None), ZERO)
            regime = classify_regime(bars, bars)
            signal = detect_s1(
                symbol=symbol,
                bars_15m=bars,
                bars_1h=bars,
                bars_4h=bars,
                ema20_15m=ema20,
                atr_15m=atr_now,
                regime_4h=regime.regime,
                regime_1h=regime.regime,
            )
            return [signal] if signal is not None else []
        except Exception:
            logger.exception("Setup detection failed for %s", symbol)
            return []

    def _bars_for(self, symbol: str, timeframe: str) -> list[Any]:
        """In-memory candle history for a symbol and timeframe."""
        return list(self._candles.get((symbol, timeframe), []))

    def _closed_bar_count(self, symbol: str, timeframe: str) -> int:
        """Number of finished candles (the still-forming bar of a live stream does not count)."""
        return sum(1 for bar in self._candles.get((symbol, timeframe), []) if getattr(bar, "closed", True))

    def _log_book_unavailable(self, what: str, book: Book, exc: BaseException) -> None:
        """Warn that a book was skipped, but at most once per 5 minutes per distinct error.

        A LIVE book with a rejected key or no route to the exchange fails on every poll; the
        same warning every few seconds buries the lines that matter.
        """
        key = (what, book.value, str(exc))
        now = time.monotonic()
        last = self._unavailable_logged.get(key)
        if last is not None and now - last < UNAVAILABLE_LOG_INTERVAL_SECONDS:
            logger.debug("%s: skipping the %s book, exchange unavailable: %s", what, book.value, exc)
            return
        self._unavailable_logged[key] = now
        logger.warning("%s: skipping the %s book, exchange unavailable: %s", what, book.value, exc)

    async def _start_meeting(self, signal: Any, _plan: Any) -> None:
        """Start a trade meeting for a detected setup, one at a time per symbol.

        The scanner and the setup detector both start meetings, so the same symbol could
        be discussed twice at once, doubling the model cost for one decision.
        """
        symbol = str(signal.get("symbol", ""))
        if symbol and symbol in self._meeting_symbols:
            logger.info("Meeting for %s skipped: one is already running for that symbol", symbol)
            return
        if symbol:
            self._meeting_symbols.add(symbol)
        try:
            await self._start_meeting_unguarded(signal, _plan)
        finally:
            self._meeting_symbols.discard(symbol)

    async def _start_meeting_unguarded(self, signal: Any, _plan: Any) -> None:
        """Run a trade meeting for a detected setup, respecting the deadline."""
        if self.meetings is None or self.loop is None:
            logger.info("No AI meeting layer; the signal for %s is recorded only", signal.get("symbol"))
            return
        symbol = str(signal.get("symbol", ""))
        if not symbol:
            return
        blocked = await self.loop.entries_blocked()
        if blocked is not None:
            logger.info("Meeting for %s skipped, no book may open a position: %s", symbol, blocked.reason)
            return
        context = await self._build_context(symbol, signal)
        if context is None:
            return
        trading_mode = self._trading_mode()
        context["trading_mode"] = trading_mode
        from neeldesk.agents.meeting import MeetingRequest

        deadline = datetime.now(tz=UTC) + timedelta(seconds=self.settings.meeting_deadline_seconds)
        request = MeetingRequest(
            meeting_id=f"mtg_{int(time.time() * 1000)}_{symbol.lower()}",
            decision_id=f"dec_{int(time.time() * 1000)}_{symbol.lower()}",
            symbol=symbol,
            setup=str(signal.get("setup", "AGENT")),
            regime=str(signal.get("regime", "RANGE")),
            trigger_kind="SETUP_SIGNAL",
            trigger_timeframe=str(signal.get("trigger_timeframe", "15m")),
            trigger_candle_open=datetime.now(tz=UTC),
            context=context,
            deadline_at=deadline,
            priority=deadline.timestamp(),
            chart_image=None,
            trading_mode=trading_mode,
        )
        try:
            outcome = await self.meetings.run(request)
        except Exception:
            logger.exception("Meeting for %s failed", symbol)
            return
        self.bus.publish(
            Event(
                kind=EventKind.MEETING_RESULT,
                symbol=symbol,
                payload={
                    "meeting_id": request.meeting_id,
                    "plan": outcome.plan.to_dict() if outcome.plan else None,
                    "reason": outcome.reason,
                    "status": outcome.status.value,
                    "paper_only": outcome.paper_only,
                },
                key=event_key("meeting", request.meeting_id),
                source="internal",
            )
        )

    def _trading_mode(self) -> str:
        """``LIVE`` as soon as the LIVE book is switched on: one decision serves both books."""
        live = self.executors.get(Book.LIVE)
        return Book.LIVE.value if live is not None and live.enabled else Book.PAPER.value

    async def _build_context(self, symbol: str, signal: dict[str, Any]) -> dict[str, Any] | None:
        """Assemble the timestamped context package for a meeting."""
        if self.loop is None:
            return None
        filters = self.filters.get(symbol)
        executor = self.executors.get(Book.PAPER)
        if filters is None or executor is None:
            return None
        snapshot = await executor.snapshot()
        mark = self.loop.marks.get(symbol)
        if mark is None:
            return None
        return {
            "symbol": symbol,
            "last_price": str(mark),
            "equity": format(snapshot.equity, "f"),
            "available_margin": format(
                self.margin.available(Book.PAPER, snapshot.available_margin), "f"
            ),
            "data_age_seconds": self.loop.data_age.get(symbol),
            "spread_bps": str(self.loop.spreads.get(symbol, ZERO)),
            "filters": filters.to_dict(),
            "signal_direction": str(signal.get("direction", "")),
            "book": Book.PAPER.value,
            "has_open_position": bool(snapshot.open_positions),
            "has_open_plan": symbol in self.loop.active_by_symbol,
            "symbol_is_foreign": symbol in self.reconciler.foreign_symbols[Book.PAPER],
            "kill_switch_active": self.kill_switch.active,
            "foreign_instance_detected": self.reconciler.foreign_instance_detected[Book.PAPER],
            "book_enabled": snapshot.enabled,
            "protection_ok": self.protection.allows_new_entry(Book.PAPER),
            "leverage_bracket_max": self._bracket_max.get(symbol),
            "setup": signal,
            **self._market_summary(symbol),
            **(await self._higher_timeframe_summary(symbol)),
            **self._orderflow_summary(symbol),
            **(await self._derivatives_summary(symbol)),
            **self._direction_context(signal),
        }

    def _market_summary(self, symbol: str) -> dict[str, Any]:
        """Recent 15m candles and simple stats so the analysts have something to read."""
        bars = self._bars_for(symbol, "15m")
        out: dict[str, Any] = {"bars_15m_available": len(bars)}
        if not bars:
            out["data_note"] = "No candle history is available yet; judge from price, spread and book only."
            return out
        recent = bars[-48:]
        out["candles_15m"] = [
            {
                "t": b.time.isoformat(),
                "o": format(b.open, "f"),
                "h": format(b.high, "f"),
                "l": format(b.low, "f"),
                "c": format(b.close, "f"),
                "v": format(b.volume, "f"),
                "closed": b.closed,
            }
            for b in recent
        ]
        last = bars[-1].close
        for label, back in (("change_pct_1h", 4), ("change_pct_4h", 16)):
            if len(bars) > back and bars[-1 - back].close > ZERO:
                out[label] = round(float((last - bars[-1 - back].close) / bars[-1 - back].close * 100), 3)
        try:
            from neeldesk.data.indicators import atr as atr_series
            from neeldesk.data.indicators import ema as ema_series

            if len(bars) >= 20:
                ema20 = next((v for v in reversed(ema_series([b.close for b in bars], 20)) if v is not None), None)
                out["ema20_15m"] = format(ema20, "f") if ema20 is not None else None
            if len(bars) >= 15:
                atr14 = next((v for v in reversed(atr_series(bars, 14)) if v is not None), None)
                out["atr14_15m"] = format(atr14, "f") if atr14 is not None else None
        except Exception:
            logger.debug("Indicator summary failed for %s", symbol, exc_info=True)
        if len(bars) < 30:
            out["data_note"] = f"Only {len(bars)} 15m candles of history are available."
        return out

    async def _ensure_history(self, symbol: str, timeframe: str, *, min_bars: int, limit: int) -> list[Any]:
        """Candle history for a timeframe the WebSocket does not stream (REST, refreshed ~10 min)."""
        lock = self._backfill_locks.setdefault((symbol, timeframe), asyncio.Lock())
        async with lock:
            bars = self._bars_for(symbol, timeframe)
            last = self._backfilled_at.get((symbol, timeframe))
            age = None if last is None else time.monotonic() - last
            if (len(bars) < min_bars and (age is None or age > 30)) or (age is not None and age > 600):
                await self._backfill_candles(symbol, timeframe, limit=limit)
            return self._bars_for(symbol, timeframe)

    async def _higher_timeframe_summary(self, symbol: str) -> dict[str, Any]:
        """1h and 4h candles (compact rows) plus EMA20/ATR14, so the analysts can read the bigger picture."""
        out: dict[str, Any] = {}
        notes: list[str] = []
        spec = (("1h", 24), ("4h", 20))
        results = await asyncio.gather(
            *(self._ensure_history(symbol, tf, min_bars=30, limit=120) for tf, _n in spec),
            return_exceptions=True,
        )
        for (tf, rows), bars in zip(spec, results, strict=True):
            if isinstance(bars, BaseException) or not bars:
                notes.append(f"No {tf} candle history is available (REST unreachable or empty).")
                continue
            out[f"candles_{tf}"] = [
                [b.time.isoformat(), format(b.open, "f"), format(b.high, "f"), format(b.low, "f"),
                 format(b.close, "f"), format(b.volume, "f")]
                for b in bars[-rows:]
            ]
            try:
                from neeldesk.data.indicators import atr as atr_series
                from neeldesk.data.indicators import ema as ema_series

                if len(bars) >= 20:
                    ema20 = next((v for v in reversed(ema_series([b.close for b in bars], 20)) if v is not None), None)
                    out[f"ema20_{tf}"] = format(ema20, "f") if ema20 is not None else None
                if len(bars) >= 15:
                    atr14 = next((v for v in reversed(atr_series(bars, 14)) if v is not None), None)
                    out[f"atr14_{tf}"] = format(atr14, "f") if atr14 is not None else None
            except Exception:
                logger.debug("%s indicator summary failed for %s", tf, symbol, exc_info=True)
        if out:
            out["candle_columns"] = "[time, open, high, low, close, volume]; the last row may still be forming"
        if notes:
            out["higher_timeframe_note"] = " ".join(notes)
        return out

    @staticmethod
    def _direction_context(signal: dict[str, Any]) -> dict[str, Any]:
        """Say so when a meeting has no preset direction (scanner-opened, setup ``AGENT``)."""
        if str(signal.get("direction") or ""):
            return {}
        return {
            "signal_direction_note": (
                "This meeting was opened by the scanner with no preset direction (setup AGENT). "
                "Evaluate LONG, SHORT and NO_TRADE on the supplied data. An empty signal_direction "
                "only means no rule-based setup fired; it is not by itself a reason to answer NO_TRADE."
            )
        }

    def _futures_data_supported(self) -> bool:
        """Whether the market-data host serves ``/futures/data/*``."""
        if self._public_rest is not None:
            return True
        return self.settings.neeldesk_env not in {NeeldeskEnv.DEMO, NeeldeskEnv.TESTNET}

    def _orderflow_summary(self, symbol: str) -> dict[str, Any]:
        """Top of book and aggressive-trade statistics for the Order-Flow Analyst.

        Built from what the engine really streams: the best bid/ask (``bookTicker``) and the
        ``aggTrade`` tape.  What it does not have is said so explicitly.
        """
        paper = self.executors.get(Book.PAPER)
        book = getattr(paper, "books", {}).get(symbol) if paper is not None else None
        prints = list(getattr(paper, "prints", {}).get(symbol, [])) if paper is not None else []
        out: dict[str, Any] = {}

        if book is not None and book.bids and book.asks:
            bid, ask = book.bids[0], book.asks[0]
            total = bid.qty + ask.qty
            out["book"] = {
                "as_of": book.at.isoformat(),
                "best_bid": format(bid.price, "f"),
                "best_bid_qty": format(bid.qty, "f"),
                "best_ask": format(ask.price, "f"),
                "best_ask_qty": format(ask.qty, "f"),
                "spread_bps": str(self.loop.spreads.get(symbol, ZERO)) if self.loop else None,
                "top_of_book_imbalance": round(float((bid.qty - ask.qty) / total), 3) if total > ZERO else None,
                "levels_available": 1,
            }

        def stats(rows: list[Any]) -> dict[str, Any]:
            buy = sum((p.qty for p in rows if p.aggressor == "BUY"), ZERO)
            sell = sum((p.qty for p in rows if p.aggressor == "SELL"), ZERO)
            volume = buy + sell
            result: dict[str, Any] = {
                "trades": len(rows),
                "buy_qty": format(buy, "f"),
                "sell_qty": format(sell, "f"),
                "delta_qty": format(buy - sell, "f"),
            }
            if volume > ZERO:
                result["delta_pct_of_volume"] = round(float((buy - sell) / volume * 100), 2)
                result["vwap"] = format(sum((p.price * p.qty for p in rows), ZERO) / volume, "f")
            if rows[0].price > ZERO:
                result["price_change_pct"] = round(float((rows[-1].price - rows[0].price) / rows[0].price * 100), 4)
            biggest = max(rows, key=lambda p: p.qty)
            result["largest_print"] = {
                "qty": format(biggest.qty, "f"), "price": format(biggest.price, "f"), "side": biggest.aggressor,
            }
            return result

        if prints:
            now = datetime.now(tz=UTC)
            windows: dict[str, Any] = {}
            for label, seconds in (("1m", 60), ("5m", 300)):
                rows = [p for p in prints if (now - p.at).total_seconds() <= seconds]
                if rows:
                    windows[label] = stats(rows)
            windows["all_buffered"] = stats(prints)
            out["tape"] = {
                "prints_buffered": len(prints),
                "span_seconds": round((prints[-1].at - prints[0].at).total_seconds(), 1),
                "last_print_age_seconds": round((now - prints[-1].at).total_seconds(), 1),
                "quantities_are": "base-asset units; delta = aggressive buys minus aggressive sells",
                "windows": windows,
            }

        out["status"] = "OK" if ("book" in out and "tape" in out) else ("PARTIAL" if out else "NO_DATA")
        if self._public_rest is None and self.settings.neeldesk_env in {NeeldeskEnv.DEMO, NeeldeskEnv.TESTNET}:
            out["venue_note"] = (
                "This is the demo exchange's book and tape. Its size is not representative of the "
                "real market, so thinness here is not a market signal."
            )
        out["limits"] = [
            "Only the best bid/ask is streamed, so there is no L2 depth ladder.",
            "No forceOrder liquidation stream is subscribed, so liquidation prints are not available.",
            "The tape covers only the prints buffered since this engine connected.",
        ]
        return {"orderflow": out}

    async def _derivatives_summary(self, symbol: str) -> dict[str, Any]:
        """Funding, open interest, positioning ratios and basis for the Derivatives Analyst.

        Every endpoint is fetched independently with its own timeout, so one failing or
        unsupported endpoint (for example ``/futures/data/*`` on the demo host) costs only its
        own fields.  The result always carries an explicit ``status`` (``OK`` / ``PARTIAL`` /
        ``NO_DATA``) and the reason for anything missing, so the analyst can tell a data
        outage from a genuine view of the market.
        """
        now = time.monotonic()
        cached = self._derivatives_cache.get(symbol)
        if cached is not None and now < cached[0]:
            return {"derivatives": dict(cached[1])}

        rest = self.data_rest
        if rest is None:
            snap: dict[str, Any] = {
                "status": "NO_DATA",
                "missing": ["all"],
                "note": "No exchange REST client is available, so no derivatives data was fetched. "
                "This is a data outage, not a market signal.",
            }
            return {"derivatives": snap}

        requests: dict[str, tuple[str, tuple[Any, ...], dict[str, Any]]] = {
            "premium_index": ("get_premium_index", (symbol,), {}),
            "funding_history": ("get_funding_rate", (symbol,), {"limit": 100}),
            "open_interest": ("get_open_interest", (symbol,), {}),
            "open_interest_hist": ("get_open_interest_hist", (symbol, "15m"), {"limit": 8}),
            "global_long_short_accounts": (
                "get_global_long_short_account_ratio", (symbol, "15m"), {"limit": 4},
            ),
            "top_long_short_positions": (
                "get_top_long_short_position_ratio", (symbol, "15m"), {"limit": 4},
            ),
            "taker_buy_sell": ("get_taker_long_short_ratio", (symbol, "15m"), {"limit": 4}),
        }
        unsupported: list[str] = []
        if not self._futures_data_supported():
            for name in _FUTURES_DATA_REQUESTS:
                if requests.pop(name, None) is not None:
                    unsupported.append(name)
        fetched = await asyncio.gather(
            *(self._derivatives_call(rest, name, *spec) for name, spec in requests.items())
        )
        data = {name: value for name, value, _err in fetched if _err is None}
        errors = {name: err for name, _value, err in fetched if err is not None}

        snap = {"fetched_at": datetime.now(tz=UTC).isoformat(), "source": "binance_futures_rest"}

        def dec(value: Any) -> Decimal | None:
            try:
                return to_decimal(value) if value is not None and value != "" else None
            except Exception:
                return None

        def oldest_first(rows: Any) -> list[dict[str, Any]]:
            items = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
            return sorted(items, key=lambda r: int(r.get("timestamp") or r.get("fundingTime") or 0))

        premium = data.get("premium_index")
        if isinstance(premium, list):
            premium = next((p for p in premium if str(p.get("symbol", "")).upper() == symbol), None)
        funding_now: Decimal | None = None
        if isinstance(premium, dict):
            mark, index = dec(premium.get("markPrice")), dec(premium.get("indexPrice"))
            funding_now = dec(premium.get("lastFundingRate"))
            if mark is not None:
                snap["mark_price"] = format(mark, "f")
            if index is not None:
                snap["index_price"] = format(index, "f")
            if mark is not None and index is not None and index > ZERO:
                snap["basis_bps"] = round(float((mark - index) / index * 10000), 3)
            if funding_now is not None:
                snap["funding_rate"] = format(funding_now, "f")
            next_ms = premium.get("nextFundingTime")
            if next_ms:
                with contextlib.suppress(Exception):
                    snap["next_funding_time"] = datetime.fromtimestamp(
                        int(next_ms) / 1000, tz=UTC
                    ).isoformat()

        history = [dec(r.get("fundingRate")) for r in oldest_first(data.get("funding_history"))]
        history = [h for h in history if h is not None]
        if history:
            current = funding_now if funding_now is not None else history[-1]
            snap["funding_rate_last_settled"] = format(history[-1], "f")
            snap["funding_percentile"] = round(
                sum(1 for h in history if h <= current) / len(history) * 100, 1
            )
            snap["funding_percentile_samples"] = len(history)
            if funding_now is None:
                snap["funding_rate"] = format(history[-1], "f")

        oi = data.get("open_interest")
        if isinstance(oi, dict) and dec(oi.get("openInterest")) is not None:
            snap["open_interest"] = format(dec(oi["openInterest"]), "f")
        oi_rows = oldest_first(data.get("open_interest_hist"))
        if len(oi_rows) >= 2:
            first, last = dec(oi_rows[0].get("sumOpenInterest")), dec(oi_rows[-1].get("sumOpenInterest"))
            if first is not None and last is not None and first > ZERO:
                snap["open_interest_change_pct"] = round(float((last - first) / first * 100), 3)
                snap["open_interest_change_window"] = f"{len(oi_rows)} x 15m bars"

        def ratio_block(key: str, prefix: str, value_field: str, extra: tuple[tuple[str, str], ...]) -> None:
            rows = oldest_first(data.get(key))
            if not rows:
                return
            latest = rows[-1]
            if dec(latest.get(value_field)) is not None:
                snap[f"{prefix}_ratio"] = format(dec(latest[value_field]), "f")
            for source, label in extra:
                if dec(latest.get(source)) is not None:
                    snap[f"{prefix}_{label}"] = format(dec(latest[source]), "f")
            oldest = dec(rows[0].get(value_field))
            if len(rows) >= 2 and oldest is not None:
                snap[f"{prefix}_ratio_oldest_in_window"] = format(oldest, "f")

        ratio_block(
            "global_long_short_accounts", "global_long_short_account", "longShortRatio",
            (("longAccount", "long_share"), ("shortAccount", "short_share")),
        )
        ratio_block(
            "top_long_short_positions", "top_trader_long_short_position", "longShortRatio",
            (("longAccount", "long_share"), ("shortAccount", "short_share")),
        )
        ratio_block(
            "taker_buy_sell", "taker_buy_sell", "buySellRatio",
            (("buyVol", "buy_volume"), ("sellVol", "sell_volume")),
        )

        useful = {k for k in snap if k not in {"fetched_at", "source"}}
        core_ok = "funding_rate" in snap and "open_interest" in snap
        if not useful:
            snap["status"] = "NO_DATA"
        elif core_ok and not errors:
            snap["status"] = "OK"
        else:
            snap["status"] = "PARTIAL"
        if errors:
            snap["missing"] = sorted(errors)
            snap["errors"] = errors
        if snap["status"] == "NO_DATA":
            snap["note"] = (
                "Every derivatives endpoint failed. This is a data outage, not a market signal: "
                "report NO_DATA rather than reading it as a bearish or bullish view."
            )
        elif snap["status"] == "PARTIAL":
            snap["note"] = "Some derivatives fields are missing (see 'missing'); use only the fields present."
        if unsupported:
            snap["unsupported_on_this_host"] = unsupported
            if snap["status"] == "OK":
                snap["note"] = (
                    "The demo/testnet host does not serve /futures/data/*, so open-interest history, "
                    "long/short ratios and the taker ratio are unavailable here. That is a limit of the "
                    "environment, not a market signal: judge from funding, open interest and basis."
                )
        snap["liquidations_note"] = "Recent forceOrder liquidation prints are not part of this snapshot."

        if snap["status"] != "OK":
            logger.warning(
                "Derivatives data for %s is %s: %s", symbol, snap["status"], errors or "no usable fields"
            )
        ttl = _DERIVATIVES_RETRY_SECONDS if snap["status"] == "NO_DATA" else _DERIVATIVES_TTL_SECONDS
        self._derivatives_cache[symbol] = (now + ttl, dict(snap))
        return {"derivatives": snap}

    @staticmethod
    async def _derivatives_call(
        rest: Any, name: str, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[str, Any, str | None]:
        """One REST call with a timeout; never raises (except on cancellation)."""
        try:
            value = await asyncio.wait_for(
                getattr(rest, method)(*args, **kwargs), timeout=_DERIVATIVES_CALL_TIMEOUT_SECONDS
            )
            return name, value, None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return name, None, f"{type(exc).__name__}: {exc}"[:200]

    async def _alert(
        self,
        level: str,
        code: str,
        message: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Record an alert and forward it to Telegram when one is configured.

        ``detail`` is optional because callers differ: the kill switch and the
        reconciler pass a payload, while some internal paths have nothing extra to
        add.  Making it required turned those calls into ``TypeError`` at exactly
        the moment an emergency alert was being raised.
        """
        detail = detail or {}
        entry = {
            # ``id`` is required by the dashboard (ack/dedupe) and by ``acknowledge``.
            "id": (int(self.alerts[-1].get("id", 0)) + 1) if self.alerts else 1,
            "book": None,
            "at": datetime.now(tz=UTC).isoformat(),
            "level": level,
            "code": code,
            "message": message,
            "detail": detail,
        }
        self.alerts.append(entry)
        if len(self.alerts) > 1000:
            del self.alerts[:500]
        log = logger.critical if level.upper() == "CRITICAL" else logger.warning
        log("ALERT [%s] %s: %s", level, code, message)
        if self.telegram is not None:
            with contextlib.suppress(Exception):
                await self.telegram.alert(level, code, message, detail)

    async def _record_paper_fill(self, fill: Any) -> None:
        paper = self.executors.get(Book.PAPER)
        if paper is not None:
            # Score each finished PAPER trade for the loss-streak pause (fees included).
            self.risk.record_fill(
                Book.PAPER,
                fill.symbol,
                realized_pnl=fill.realized_pnl,
                fee=fill.fee,
                position_flat=fill.symbol not in getattr(paper, "open_positions", {}),
            )
        self.fills.append(fill.to_dict())
        if len(self.fills) > 5000:
            del self.fills[:2500]

    async def _persist_plan(self, plan: Any) -> None:
        """Persist a plan transition (best effort; the exchange remains the truth)."""
        logger.debug("Plan %s is now %s", plan.plan_id, plan.state.value)

    async def _persist_kill_state(self, state: KillSwitchState, _result: Any) -> None:
        if self.sessions is None:
            return
        try:
            from sqlalchemy import text

            async with self.sessions() as session:
                await session.execute(
                    text(
                        "UPDATE system_state SET value = :v, updated_at = :t "
                        "WHERE key = 'kill_switch_state'"
                    ),
                    {"v": state.value, "t": datetime.now(tz=UTC)},
                )
                await session.commit()
        except Exception as exc:
            logger.warning("Could not persist the kill-switch state: %s", exc)

    async def _cancel_all_plans(self) -> int:
        if self.loop is None:
            return 0
        cancelled = 0
        for plan_id in list(self.loop.plans):
            await self.loop._cancel_plan(plan_id, "kill switch")
            cancelled += 1
        return cancelled

    def _resolve_books(self) -> list[Executor]:
        return list(self.executors.values())

    def _known_plan_ids(self) -> list[str]:
        return list(self.loop.plans) if self.loop else []

    def _known_symbols(self) -> list[str]:
        return list(self.filters)

    # ------------------------------------------------------------------
    # Read models for the dashboard
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Slow-loop scanner: proposes candidates and starts the agent meetings
    # ------------------------------------------------------------------

    def _scan_candidates(self) -> list[tuple[float, str]]:
        """Rank the universe for a scanner pass (works from WS data alone)."""
        assert self.loop is not None
        paper = self.executors.get(Book.PAPER)
        now = time.monotonic()
        cooldown = self.settings.agent_scan_cooldown_minutes * 60
        max_spread = float(self.settings.max_spread_bps)
        ranked: list[tuple[float, str]] = []
        for symbol in list(self.filters)[: self.settings.universe_size]:
            mark = self.loop.marks.get(symbol)
            if mark is None or mark <= ZERO:
                continue
            if symbol in self.loop.active_by_symbol:
                continue
            if paper is not None and symbol in getattr(paper, "open_positions", {}):
                continue
            if now - self._last_scan_meeting.get(symbol, -1e12) < cooldown:
                continue
            spread = float(self.loop.spreads.get(symbol, ZERO))
            if spread > max_spread:
                continue
            if self.loop.data_age.get(symbol, 0.0) > max(60, self.settings.max_data_age_seconds * 4):
                continue
            bars = self._bars_for(symbol, "15m")
            move = 0.0
            if len(bars) >= 2:
                ref = bars[-5].close if len(bars) >= 5 else bars[0].close
                if ref > ZERO:
                    move = abs(float((mark - ref) / ref * 100))
            # Momentum first; among equals prefer the tighter spread (liquidity).
            ranked.append((move + 0.5 / (1.0 + spread), symbol))
        ranked.sort(reverse=True)
        return ranked

    async def _scanner_pass(self) -> int:
        """One scanner pass; returns the number of meetings started."""
        if self.meetings is None or self.loop is None:
            logger.info("Scanner pass skipped: the AI meeting layer is not available")
            return 0
        paper = self.executors.get(Book.PAPER)
        if paper is None or not paper.enabled:
            logger.info("Scanner pass skipped: the PAPER book is stopped")
            return 0
        if self.kill_switch.active:
            logger.info("Scanner pass skipped: the kill switch is active")
            return 0
        blocked = await self.loop.entries_blocked()
        if blocked is not None:
            logger.info("Scanner pass skipped: %s", blocked.reason)
            return 0
        self._meeting_tasks = {t for t in self._meeting_tasks if not t.done()}
        room = self.settings.agent_scan_max_concurrent - len(self._meeting_tasks)
        if room <= 0:
            logger.info("Scanner pass skipped: %d meeting(s) still running", len(self._meeting_tasks))
            return 0
        ranked = self._scan_candidates()
        picks = [symbol for _, symbol in ranked[: min(room, self.settings.agent_scan_max_candidates)]]
        if not picks:
            logger.info("Scanner pass: no eligible candidate (waiting for market data)")
            return 0
        logger.info("Scanner pass: starting agent meetings for %s", ", ".join(picks))
        for symbol in picks:
            self._last_scan_meeting[symbol] = time.monotonic()
            task = asyncio.create_task(self._scanner_meeting(symbol), name=f"meeting-{symbol}")
            self._meeting_tasks.add(task)
        return len(picks)

    async def _scanner_meeting(self, symbol: str) -> None:
        try:
            if len(self._bars_for(symbol, "15m")) < 30:
                await self._backfill_candles(symbol, "15m")
            if self._closed_bar_count(symbol, "15m") < SCANNER_MIN_CLOSED_BARS_15M:
                # REST backfill failed and the WebSocket has only delivered the still-forming
                # bar: every analyst would answer "history too thin" and the meeting would
                # burn model calls for nothing.  Fail closed, and let the next pass retry.
                logger.warning(
                    "Scanner meeting for %s skipped: no closed 15m candle yet (REST backfill "
                    "unavailable, WebSocket has only the forming bar)",
                    symbol,
                )
                self._last_scan_meeting.pop(symbol, None)
                return
            signal = {
                "symbol": symbol,
                "setup": "AGENT",
                "direction": "",
                "regime": "RANGE",
                "trigger_timeframe": "15m",
                "source": "scanner",
            }
            await self._start_meeting(signal, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scanner meeting for %s failed", symbol)

    async def _job_scanner(self) -> None:
        """Warm up, then scan once at start-up and again after every 15m close."""
        interval = 15 * 60
        try:
            await asyncio.sleep(30)
            while not self.stopping.is_set():
                try:
                    await self._scanner_pass()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Scanner pass failed")
                now = time.time()
                await asyncio.sleep(max(15.0, interval - (now % interval) + 10.0))
        except asyncio.CancelledError:
            raise

    def _on_market_event(self, event: Event) -> None:
        """Feed the PAPER books, the tape and the candle history from raw WS frames."""
        symbol = event.symbol
        payload = event.payload
        if not symbol:
            return
        paper = self.executors.get(Book.PAPER)
        if event.kind is EventKind.BOOK_TICKER:
            if paper is not None and hasattr(paper, "update_book") and "b" in payload and "a" in payload:
                paper.update_book(
                    OrderBookSnapshot(
                        symbol=symbol,
                        bids=[BookLevel(price=to_decimal(payload["b"]), qty=to_decimal(payload.get("B", "0")))],
                        asks=[BookLevel(price=to_decimal(payload["a"]), qty=to_decimal(payload.get("A", "0")))],
                        at=event.at,
                    )
                )
        elif event.kind is EventKind.AGG_TRADE:
            if paper is not None and hasattr(paper, "add_print") and "p" in payload and "q" in payload:
                trade_at = event.at
                if payload.get("T") is not None:
                    trade_at = datetime.fromtimestamp(int(payload["T"]) / 1000, tz=UTC)
                paper.add_print(
                    symbol,
                    TradePrint(
                        price=to_decimal(payload["p"]),
                        qty=to_decimal(payload["q"]),
                        at=trade_at,
                        is_buyer_maker=bool(payload.get("m", False)),
                    ),
                )
        elif event.kind is EventKind.KLINE:
            kline = payload.get("k")
            if isinstance(kline, dict) and kline.get("t") is not None:
                self.ingest_candle(
                    symbol,
                    str(kline.get("i") or "15m"),
                    Bar(
                        time=datetime.fromtimestamp(int(kline["t"]) / 1000, tz=UTC),
                        open=to_decimal(kline["o"]),
                        high=to_decimal(kline["h"]),
                        low=to_decimal(kline["l"]),
                        close=to_decimal(kline["c"]),
                        volume=to_decimal(kline["v"]),
                        quote_volume=to_decimal(kline.get("q", "0")),
                        trades=int(kline.get("n", 0) or 0),
                        closed=bool(kline.get("x", False)),
                    ),
                )

    async def _backfill_candles(self, symbol: str, timeframe: str, limit: int = 300) -> int:
        """Load recent klines over REST into the in-memory history (best effort)."""
        if self.data_rest is None:
            return 0
        key = (symbol, timeframe)
        self._backfilled_at[key] = time.monotonic()
        try:
            rows = await asyncio.wait_for(
                self.data_rest.get_klines(symbol, timeframe, limit=limit), timeout=20.0
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Timeouts stringify to "" (e.g. ConnectTimeout('')): name the type so the line says something.
            logger.warning(
                "Candle backfill failed for %s %s: %s: %s",
                symbol, timeframe, type(exc).__name__, str(exc) or "no detail (usually a connect timeout)",
            )
            # Retry sooner than after a success: only the 15m history is kept live over WS.
            self._backfilled_at[key] = time.monotonic() - 240
            return 0
        for row in rows:
            self.ingest_candle(
                symbol,
                timeframe,
                Bar(
                    time=row.open_time,
                    open=row.open,
                    high=row.high,
                    low=row.low,
                    close=row.close,
                    volume=row.volume,
                    quote_volume=row.quote_volume,
                    trades=row.trades,
                    closed=row.closed,
                ),
                keep=max(600, limit),
            )
        if rows and self.loop is not None and symbol not in self.loop.marks:
            self.loop.marks[symbol] = rows[-1].close
        return len(rows)

    async def _job_backfill(self) -> None:
        """Warm the 15m history so the detectors and the chart have data at start-up."""
        await asyncio.sleep(3)
        while not self.filters and not self.stopping.is_set():
            await asyncio.sleep(5)
        for symbol in list(self.filters)[: self.settings.universe_size]:
            if self.stopping.is_set():
                return
            if not self._candles.get((symbol, "15m")):
                await self._backfill_candles(symbol, "15m")
            await asyncio.sleep(0.3)

    def ingest_candle(self, symbol: str, timeframe: str, bar: Any, *, keep: int = 600) -> None:
        """Append a candle to the in-memory history used by the detectors."""
        bucket = self._candles.setdefault((symbol, timeframe), [])
        if bucket and bucket[-1].time == bar.time:
            bucket[-1] = bar
        elif not bucket or bar.time > bucket[-1].time:
            bucket.append(bar)
        else:
            for index in range(len(bucket) - 1, -1, -1):
                if bucket[index].time == bar.time:
                    bucket[index] = bar
                    break
                if bucket[index].time < bar.time:
                    bucket.insert(index + 1, bar)
                    break
            else:
                bucket.insert(0, bar)
        if len(bucket) > keep:
            del bucket[:-keep]

    def services(self) -> dict[str, Any]:
        """The provider map the FastAPI app reads (see docs/API_CONTRACT.md)."""
        return {
            "executors": self.executors,
            "kill_switch": self.kill_switch,
            "llm": self.llm,
            "alerts": self,
            "feeds": self.ws,
            "agents_provider": self.agent_activity.snapshot,
            "market_strip": self.market_strip,
            "chart_provider": self.chart_payload,
            "depth_provider": self.depth_payload,
            "tape_provider": self.tape_payload,
            "positions_provider": self.positions_payload,
            "plans_provider": self.plans_payload,
            "orders_provider": self.orders_payload,
            "algo_orders_provider": self.algo_orders_payload,
            "fills_provider": self.fills_payload,
            "execution_feed": self.execution_feed,
            "performance_provider": self.performance_payload,
            "runtime": self,
        }

    # -- alert store ----------------------------------------------------

    async def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        return list(reversed(self.alerts[-limit:]))

    async def acknowledge(self, alert_id: int) -> None:
        for entry in self.alerts:
            if entry.get("id") == alert_id:
                entry["acknowledged_at"] = datetime.now(tz=UTC).isoformat()
                return

    # -- market data ----------------------------------------------------

    async def market_strip(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        if self.loop is None:
            return {"as_of": datetime.now(tz=UTC).isoformat(), "items": items}
        for symbol in list(self.filters)[: self.settings.universe_size]:
            mark = self.loop.marks.get(symbol)
            if mark is None:
                continue
            age = self.loop.data_age.get(symbol, 0.0)
            items.append(
                {
                    "symbol": symbol,
                    "last": format(mark, "f"),
                    "change_pct_24h": None,
                    "mark_price": format(mark, "f"),
                    "funding_rate": None,
                    "quote_volume_24h": None,
                    "spread_bps": float(self.loop.spreads.get(symbol, ZERO)),
                    "quality": {
                        "as_of": datetime.now(tz=UTC).isoformat(),
                        "age_seconds": age,
                        "stale": age > self.settings.max_data_age_seconds,
                    },
                }
            )
        return {"as_of": datetime.now(tz=UTC).isoformat(), "items": items}

    async def _older_chart_payload(
        self, symbol: str, timeframe: str, limit: int, before: datetime
    ) -> dict[str, Any]:
        """Candles strictly older than ``before`` (REST), for scrolling the chart back in time."""
        page = max(1, min(limit, 1500))
        rows: list[Any] = []
        if self.data_rest is not None:
            end_ms = int(before.timestamp() * 1000) - 1
            try:
                rows = await asyncio.wait_for(
                    self.data_rest.get_klines(symbol, timeframe, limit=page, end_time=end_ms),
                    timeout=20.0,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Older candle load failed for %s %s: %s: %s",
                    symbol, timeframe, type(exc).__name__, str(exc) or "no detail (usually a connect timeout)",
                )
                rows = []
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "regime": None,
            "candles": [
                {
                    "time": r.open_time.isoformat(),
                    "open": format(r.open, "f"),
                    "high": format(r.high, "f"),
                    "low": format(r.low, "f"),
                    "close": format(r.close, "f"),
                    "volume": format(r.volume, "f"),
                }
                for r in rows
            ],
            "overlays": {"ema20": [], "ema50": [], "vwap": [], "bollinger": {}},
            "markers": [],
            "plan": None,
            "headline": None,
            "has_more": len(rows) >= page,
            "quality": {
                "as_of": datetime.now(tz=UTC).isoformat(),
                "age_seconds": 0.0,
                "stale": False,
            },
        }

    async def chart_payload(
        self, symbol: str, timeframe: str, limit: int, before: datetime | None = None
    ) -> dict[str, Any] | None:
        if before is not None:
            return await self._older_chart_payload(symbol, timeframe, limit, before)
        # Only 15m is streamed over the WebSocket; every other timeframe (and any empty
        # history) is filled over REST on demand and refreshed at most every 20 seconds.
        # One backfill at a time per series: a second request that arrives while the first is
        # still fetching waits for it instead of seeing "just backfilled, still empty" -> None.
        lock = self._backfill_locks.setdefault((symbol, timeframe), asyncio.Lock())
        async with lock:
            bars = self._bars_for(symbol, timeframe)
            last = self._backfilled_at.get((symbol, timeframe))
            age = None if last is None else time.monotonic() - last
            stale = age is None or age > (300 if timeframe == "15m" else 20)
            # A 15m history of a single live bar (the WS started before the warm-up backfill)
            # must also be filled over REST, or the chart shows one candle.
            thin = len(bars) < min(limit, 150)
            # An empty history is retried after 5 seconds, not after the 20/300 s refresh age.
            empty_retry = not bars and (age is None or age > 5)
            if empty_retry or ((thin or timeframe != "15m") and stale):
                await self._backfill_candles(symbol, timeframe, limit=max(300, min(limit, 1000)))
                bars = self._bars_for(symbol, timeframe)
        if not bars:
            return None
        bars = bars[-limit:]
        payload: dict[str, Any] = {
            "symbol": symbol,
            "timeframe": timeframe,
            "regime": None,
            "candles": [
                {
                    "time": b.time.isoformat(),
                    "open": format(b.open, "f"),
                    "high": format(b.high, "f"),
                    "low": format(b.low, "f"),
                    "close": format(b.close, "f"),
                    "volume": format(b.volume, "f"),
                }
                for b in bars
            ],
            "overlays": {"ema20": [], "ema50": [], "vwap": [], "bollinger": {}},
            "markers": [],
            "plan": None,
            "headline": None,
            "quality": {
                "as_of": datetime.now(tz=UTC).isoformat(),
                "age_seconds": self.loop.data_age.get(symbol, 0.0) if self.loop else 0.0,
                "stale": False,
            },
        }
        if self.loop is not None:
            plan_id = self.loop.active_by_symbol.get(symbol)
            plan = self.loop.plans.get(plan_id) if plan_id else None
            if plan is not None:
                payload["plan"] = plan.to_dict()
        return payload

    async def depth_payload(self, symbol: str, limit: int) -> dict[str, Any]:
        paper = self.executors.get(Book.PAPER)
        book = getattr(paper, "books", {}).get(symbol) if paper is not None else None
        if book is None:
            return {"symbol": symbol, "as_of": datetime.now(tz=UTC).isoformat(),
                    "spread": "0", "spread_bps": 0, "bids": [], "asks": []}
        return {
            "symbol": symbol,
            "as_of": book.at.isoformat(),
            "spread": format((book.best_ask or ZERO) - (book.best_bid or ZERO), "f"),
            "spread_bps": float(self.loop.spreads.get(symbol, ZERO)) if self.loop else 0.0,
            "bids": [
                {"price": format(level.price, "f"), "qty": format(level.qty, "f"), "total": format(level.qty, "f")}
                for level in book.bids[:limit]
            ],
            "asks": [
                {"price": format(level.price, "f"), "qty": format(level.qty, "f"), "total": format(level.qty, "f")}
                for level in book.asks[:limit]
            ],
        }

    async def tape_payload(self, symbol: str, limit: int) -> dict[str, Any]:
        paper = self.executors.get(Book.PAPER)
        prints = getattr(paper, "prints", {}).get(symbol, []) if paper is not None else []
        return {
            "symbol": symbol,
            "prints": [
                {
                    "ts": p.at.isoformat(),
                    "price": format(p.price, "f"),
                    "qty": format(p.qty, "f"),
                    "side": p.aggressor,
                    "is_maker": p.is_buyer_maker,
                }
                for p in prints[-limit:]
            ],
        }

    # -- positions / orders / fills -------------------------------------

    async def positions_payload(self, book: str, open_only: bool) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        totals = {"unrealized": ZERO, "realized_today": ZERO, "margin_used": ZERO,
                  "loss_at_stop": ZERO, "exposure_pct": 0.0}
        for book_key, executor in self.executors.items():
            if book != "ALL" and book_key.value != book:
                continue
            if getattr(executor, "reads_paused", False):
                continue
            try:
                book_positions = await executor.positions(include_foreign=True)
            except BinanceError as exc:
                if hasattr(executor, "note_read_failure"):
                    executor.note_read_failure(exc)
                self._log_book_unavailable("Positions", book_key, exc)
                continue
            for position in book_positions:
                if position.is_flat and open_only:
                    continue
                foreign = bool((position.raw or {}).get("neeldesk_foreign", False))
                unrealized = position.unrealized_pnl
                totals["unrealized"] += unrealized
                totals["margin_used"] += position.isolated_margin
                rows.append(
                    {
                        "id": f"{book_key.value}:{position.symbol}",
                        "book": book_key.value,
                        "symbol": position.symbol,
                        "plan_id": (position.raw or {}).get("plan_id"),
                        "side": position.side.value if position.side else "FLAT",
                        "qty": format(position.quantity, "f"),
                        "entry_price": format(position.entry_price, "f"),
                        "mark_price": format(position.mark_price, "f"),
                        "unrealized_pnl": format(unrealized, "f"),
                        "return_pct": 0.0,
                        "leverage": position.leverage,
                        "isolated_margin": format(position.isolated_margin, "f"),
                        "stop_price": None,
                        "liquidation_price": format(position.liquidation_price, "f"),
                        "protection_state": self.protection.state_for(book_key, position.symbol).value,
                        "realized_pnl": "0",
                        "fees_paid": "0",
                        "funding_paid": "0",
                        "exposure_pct": 0.0,
                        "opened_at": datetime.now(tz=UTC).isoformat(),
                        "closed_at": None,
                        "close_reason": None,
                        "is_foreign": foreign,
                        "loss_at_stop": "0",
                    }
                )
        return {
            "positions": rows,
            "totals": {k: (format(v, "f") if isinstance(v, Decimal) else v) for k, v in totals.items()},
        }

    async def plans_payload(self, status: str, book: str | None) -> dict[str, Any]:
        if self.loop is None:
            return {"plans": []}
        plans = []
        for plan in self.loop.plans.values():
            if status == "active" and plan.state.value not in {
                "DETECTED", "MEETING", "ARMED", "ENTERING", "OPEN"
            }:
                continue
            plans.append(plan.to_dict())
        return {"plans": plans}

    async def orders_payload(self, book: str, status: str) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        for book_key, executor in self.executors.items():
            if book != "ALL" and book_key.value != book:
                continue
            if getattr(executor, "reads_paused", False):
                continue
            try:
                book_orders = await executor.open_orders()
            except BinanceError as exc:
                if hasattr(executor, "note_read_failure"):
                    executor.note_read_failure(exc)
                self._log_book_unavailable("Orders", book_key, exc)
                continue
            for order in book_orders:
                rows.append(
                    {
                        "order_id": order.order_id,
                        "client_order_id": order.client_order_id,
                        "book": book_key.value,
                        "symbol": order.symbol,
                        "side": order.side,
                        "order_type": order.order_type,
                        "role": (order.raw or {}).get("role", "ENTRY"),
                        "qty": format(order.quantity, "f"),
                        "price": format(order.price, "f"),
                        "stop_price": format(order.stop_price, "f"),
                        "reduce_only": order.reduce_only,
                        "status": order.status,
                        "filled_qty": format(order.executed_qty, "f"),
                        "avg_price": format(order.avg_price, "f"),
                        "created_at": order.updated_at.isoformat() if order.updated_at else None,
                        "reject_reason": None,
                    }
                )
        return {"orders": rows}

    async def algo_orders_payload(self, book: str) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        for book_key, executor in self.executors.items():
            if book != "ALL" and book_key.value != book:
                continue
            for algo in await executor.open_algo_orders():
                rows.append(
                    {
                        "client_algo_id": algo.client_algo_id,
                        "exchange_algo_id": algo.algo_id,
                        "book": book_key.value,
                        "symbol": algo.symbol,
                        "order_type": algo.order_type,
                        "side": algo.side,
                        "trigger_price": format(algo.trigger_price, "f"),
                        "working_type": algo.working_type,
                        "qty": format(algo.quantity, "f") if algo.quantity is not None else None,
                        "close_position": algo.close_position,
                        "reduce_only": algo.reduce_only,
                        "status": algo.status,
                        "triggered_at": None,
                        "created_at": algo.book_time.isoformat() if algo.book_time else None,
                    }
                )
        return {"algo_orders": rows}

    async def fills_payload(self, book: str, limit: int) -> dict[str, Any]:
        rows = [
            f for f in self.fills if book == "ALL" or f.get("book") == book
        ]
        return {"fills": rows[-limit:]}

    async def execution_feed(self, limit: int) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        for fill in self.fills[-limit:]:
            events.append(
                {
                    "ts": fill.get("ts"),
                    "book": fill.get("book"),
                    "kind": "FILL",
                    "symbol": fill.get("symbol"),
                    "side": fill.get("side"),
                    "qty": fill.get("qty"),
                    "price": fill.get("price"),
                    "status": "FILLED",
                    "text": f"{fill.get('role', 'entry')} filled",
                }
            )
        return {"events": list(reversed(events))}

    async def performance_payload(self, window: str) -> dict[str, Any]:
        """Contract §7 shape: flat ``series`` arrays tagged with ``book`` and per-book stats."""
        cutoff: datetime | None = None
        now = datetime.now(tz=UTC)
        if window == "today":
            cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0)
        elif window in {"7d", "30d"}:
            cutoff = now - timedelta(days=int(window[:-1]))

        equity: list[dict[str, Any]] = []
        drawdown: list[dict[str, Any]] = []
        for book, points in self.equity_points.items():
            for point in points:
                if cutoff is not None:
                    try:
                        if datetime.fromisoformat(point["ts"]) < cutoff:
                            continue
                    except (KeyError, ValueError):
                        continue
                equity.append({"ts": point["ts"], "book": book.value, "value": point["value"]})
                drawdown.append(
                    {"ts": point["ts"], "book": book.value, "value": -abs(float(point.get("drawdown_pct", 0.0)))}
                )

        books: list[dict[str, Any]] = []
        for book, executor in self.executors.items():
            try:
                snap = await executor.snapshot()
            except BinanceError as exc:
                # A LIVE book with bad credentials / no route to the exchange must not
                # take the whole performance page down; PAPER still renders.
                self._log_book_unavailable("Performance", book, exc)
                continue
            books.append(
                {
                    "book": book.value,
                    "label": f"AI {book.value}",
                    "net_pnl": format(snap.day_pnl, "f"),
                    "fees": format(snap.fees_paid, "f"),
                    "funding": format(snap.funding_paid, "f"),
                    "ai_cost": "0",
                    "trades": 0,
                    "sample_size_ok": False,
                    "win_rate": None,
                    "expectancy_r": None,
                    "profit_factor": None,
                    "sharpe": None,
                    "max_drawdown_pct": snap.drawdown_pct,
                    "avg_r": None,
                }
            )
        return {
            "window": window,
            "series": {"equity": equity, "drawdown": drawdown},
            "books": books,
            "by_setup": [],
            "by_symbol": [],
            "by_regime": [],
            "versus_shadow": {
                "ai_net_pct": 0.0,
                "shadow_net_pct": 0.0,
                "verdict": "insufficient data",
                "sample_size_ok": False,
            },
            "versus_buy_hold": {
                "symbol": "BTCUSDT",
                "buy_hold_pct": 0.0,
                "ai_pct": 0.0,
                "vol_matched": False,
            },
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "health": self.health.to_dict(),
            "loop": self.loop.snapshot() if self.loop else None,
            "executors": [b.value for b in self.executors],
            "margin": self.margin.snapshot(),
            "kill_switch": self.kill_switch.state.value,
            "alerts": len(self.alerts),
        }


def create_runtime(settings: Settings, engine: Any = None) -> EngineRuntime:
    """Factory used by ``neeldesk.cli`` (``neeldesk start``).

    Also publishes the instance process-wide so the already-constructed FastAPI
    app can resolve the live services on its first request.
    """
    runtime = EngineRuntime(settings, engine)
    set_active_runtime(runtime)
    return runtime


def build_runtime(settings: Settings, engine: Any = None) -> EngineRuntime:
    """Alias kept so either factory name resolves."""
    return create_runtime(settings, engine)


__all__ = ["EngineRuntime", "RuntimeHealth", "build_runtime", "create_runtime"]
