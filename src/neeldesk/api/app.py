"""FastAPI application: the dashboard API and the local control endpoint.

Implements the frozen contract in ``docs/API_CONTRACT.md``.  Everything the UI
shows comes from here, and every money value is a decimal string (never a float).

Two details that matter for correctness and safety:

* **Local control endpoint.**  ``POST /api/internal/control/stop`` authenticates
  with the runtime token written by :class:`neeldesk.lock.InstanceLock`.  That is
  how ``neeldesk stop`` shuts the process down gracefully on Windows, where POSIX
  signals are unavailable (DECISIONS.md D-04).
* **LIVE gate.**  ``POST /api/books/LIVE/toggle`` refuses unless ``ALLOW_LIVE`` is
  true, a passing ``preflight`` from the last 24 hours matches the running config
  hash, and the caller re-authenticated recently.  The refusal lists every failed
  check so the UI can explain exactly what is missing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from neeldesk.api.auth import SESSION_COOKIE, AuthManager, build_auth_manager
from neeldesk.config import Book, NeeldeskEnv, Settings
from neeldesk.exchange.rest import BinanceAPIError, BinanceError
from neeldesk.logging_setup import get_log_bus
from neeldesk.money import as_str, to_decimal
from neeldesk.version import CODE_VERSION

logger = logging.getLogger("neeldesk.api")

#: Set by the CLI so the app can shut the process down cleanly.
STOP_CALLBACK: Callable[[], Awaitable[None]] | None = None


# --------------------------------------------------------------------------
# Request bodies
# --------------------------------------------------------------------------


class LoginBody(BaseModel):
    username: str = ""
    password: str = ""


class ReauthBody(BaseModel):
    password: str = ""


class ToggleBody(BaseModel):
    enabled: bool
    confirm: bool = False


class ModeBody(BaseModel):
    mode: str


class KillBody(BaseModel):
    confirm: bool = False
    scope: str = "ALL"


class SettingsBody(BaseModel):
    values: dict[str, str] = Field(default_factory=dict)


class BacktestBody(BaseModel):
    setups: list[str] = Field(default_factory=lambda: ["S0"])
    symbols: list[str] = Field(default_factory=lambda: ["BTCUSDT"])
    start_date: str
    end_date: str
    train_days: int = 180
    validation_days: int = 60
    test_days: int = 60
    step_days: int = 60
    slippage_model: str = "PROXY_SLIPPAGE"
    risk_pct: float = 0.5
    balance: str = "10000"


# --------------------------------------------------------------------------
# Application factory
# --------------------------------------------------------------------------


FEED_NAMES = ("public", "market", "private", "rest")


def contract_feeds(snapshot: dict[str, Any] | None, runtime: Any = None) -> dict[str, dict[str, Any]]:
    """Flat ``{public, market, private, rest}`` map required by ``GET /api/status``.

    The WebSocket manager nests its categories under ``snapshot["feeds"]`` and has no
    ``rest`` entry; the dashboard reads ``feeds[name].connected`` for all four names, so
    every name is always present with the four contract fields.
    """
    raw = snapshot or {}
    nested = raw.get("feeds") if isinstance(raw.get("feeds"), dict) else raw
    feeds: dict[str, dict[str, Any]] = {}
    for name in FEED_NAMES:
        item = nested.get(name) if isinstance(nested, dict) else None
        item = item if isinstance(item, dict) else {}
        feeds[name] = {
            "connected": bool(item.get("connected", False)),
            "latency_ms": item.get("latency_ms") or 0,
            "age_seconds": item.get("age_seconds"),
            "stale": bool(item.get("stale", name != "rest")),
        }
    if not (isinstance(nested, dict) and isinstance(nested.get("rest"), dict)):
        health = getattr(runtime, "health", None)
        feeds["rest"] = {
            "connected": bool(getattr(health, "reconcile_ok", False)),
            "latency_ms": 0,
            "age_seconds": 0.0,
            "stale": False,
        }
    return feeds


def create_app(
    settings: Settings,
    *,
    services: dict[str, Any] | None = None,
    frontend_dir: Path | None = None,
    auth: AuthManager | None = None,
    control_token: str | None = None,
) -> FastAPI:
    """Build the FastAPI app.

    ``services`` carries the live engine objects (executors, fast loop, kill
    switch, meeting runner, backtester, ...).  Every route degrades to a clear
    ``503`` rather than a traceback when a service is missing, so the dashboard is
    usable while the engine is still starting.
    """
    services = services or {}

    # The CLI constructs this app *before* the engine runtime, so the runtime
    # publishes itself process-wide (see neeldesk.engine.app.set_active_runtime)
    # and we resolve it lazily on first use.  Services passed explicitly always
    # win, which is what the tests rely on.
    def resolve_services() -> dict[str, Any]:
        explicit: dict[str, Any] = state["services"]
        # Tests (and embedders) that pass their own executors always win.
        if "executors" in explicit:
            return explicit
        try:
            from neeldesk.engine.app import get_active_runtime

            runtime = get_active_runtime()
        except Exception:  # pragma: no cover - engine not installed
            return explicit
        if runtime is None:
            return explicit
        # ``neeldesk start`` passes plumbing (stop callback, DB engine, lock) as ``services``,
        # so the dict is never empty. The runtime's providers must still be merged in, and
        # recomputed per call because the runtime builds its executors during ``start()``,
        # after the first request may already have arrived.
        merged = {**runtime.services(), "kill_switch": runtime.kill_switch}
        merged.update(explicit)
        return merged

    state = {
        "settings": settings,
        "services": services,
        "auth": auth or build_auth_manager(settings),
        "control_token": control_token,
        "started_at": time.monotonic(),
        "preflight_record": services.get("preflight_record"),
        "kill_switch": services.get("kill_switch"),
        "pause": {"paused": False, "reason": ""},
        "ws_clients": set(),
    }

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ARG001
        logger.info("NEELDESK API listening on %s:%s", settings.dashboard_host, settings.dashboard_port)
        yield
        logger.info("NEELDESK API shutting down")

    app = FastAPI(
        title="NEELDESK",
        version=CODE_VERSION,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.neeldesk = state

    # ----------------------------------------------------------------------
    # Authentication middleware
    #
    # Enforced centrally rather than per-route, so a newly added endpoint cannot
    # accidentally ship unauthenticated.  Only the health probe, the auth routes
    # and the token-authenticated local control endpoint are exempt (API
    # contract section 1).
    # ----------------------------------------------------------------------
    PUBLIC_PATHS = {
        "/api/health",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/session",
    }

    @app.middleware("http")
    async def enforce_authentication(request: Request, call_next):  # type: ignore[no-untyped-def]
        path = request.url.path
        if (
            path in PUBLIC_PATHS
            or path.startswith("/api/internal/control/")
            or not path.startswith("/api/")
        ):
            return await call_next(request)
        session = state["auth"].get(request.cookies.get(SESSION_COOKIE))
        state["_current_session"] = session
        if session is None:
            return JSONResponse(
                status_code=401,
                content={"error": "unauthenticated", "message": "Sign in to use the dashboard."},
            )
        return await call_next(request)

    # ----------------------------------------------------------------------
    # Helpers
    # ----------------------------------------------------------------------

    def service(name: str) -> Any:
        return resolve_services().get(name)

    def require_service(name: str) -> Any:
        value = resolve_services().get(name)
        if value is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "service_unavailable", "message": f"{name} is not available yet"},
            )
        return value

    def session_of(request: Request):
        return state["auth"].get(request.cookies.get(SESSION_COOKIE))

    def require_auth(request: Request):
        session = session_of(request)
        if session is None:
            raise HTTPException(
                status_code=401, detail={"error": "unauthenticated", "message": "Sign in first"}
            )
        return session

    def require_reauth(request: Request):
        session = require_auth(request)
        ok, reason = state["auth"].require_reauth(session.session_id)
        if not ok:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": reason,
                    "message": (
                        "Re-authenticate to change this setting."
                        if reason == "reauth_required"
                        else "Sign in first."
                    ),
                },
            )
        return session

    def serialize(value: Any) -> Any:
        """Recursively convert domain objects into JSON-safe values.

        Money always becomes a decimal **string** (API contract section 1).
        """
        if value is None or isinstance(value, (str, int, bool)):
            return value
        if isinstance(value, Decimal):
            return as_str(value)
        if isinstance(value, float):
            return value
        if isinstance(value, datetime):
            return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, dict):
            return {str(k): serialize(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [serialize(v) for v in value]
        if hasattr(value, "to_dict"):
            return serialize(value.to_dict())
        if is_dataclass(value):
            return serialize(asdict(value))
        if hasattr(value, "model_dump"):
            return serialize(value.model_dump(mode="json"))
        return str(value)

    def kill_switch_of() -> Any:
        if state["kill_switch"] is None:
            state["kill_switch"] = resolve_services().get("kill_switch")
        return state["kill_switch"]

    def empty_book_view(book: Book) -> dict[str, Any]:
        return {
            "book": book.value,
            "enabled": False,
            "equity": "0",
            "cash": "0",
            "unrealized": "0",
            "realized_today": "0",
            "day_pnl": "0",
            "peak_equity": "0",
            "drawdown_pct": 0.0,
            "fees_paid": "0",
            "funding_paid": "0",
            "margin_used": "0",
            "available_margin": "0",
            "open_positions": 0,
            "loss_at_stop": "0",
            "exposure_pct": 0.0,
            "foreign_positions": 0,
        }

    async def book_view(book: Book) -> dict[str, Any]:
        """Live equity and exposure for one book.

        Reads the executor directly.  An earlier version looked up a
        ``book_snapshots`` cache that nothing ever populated, so every book
        reported ``enabled=false, equity=0`` even while the PAPER book was on with
        a funded balance — the dashboard looked dead while trading was live.

        A book that is absent (LIVE before its client is wired) or explicitly
        ``None`` still renders as a flat, disabled book rather than raising.
        """
        executors = service("executors")
        executor = executors.get(book) if executors else None
        if executor is None:
            return empty_book_view(book)
        try:
            snapshot = await executor.snapshot()
        except Exception as exc:
            _log_snapshot_failure(book.value, exc)
            view = empty_book_view(book)
            view["enabled"] = bool(getattr(executor, "enabled", False))
            return view
        return serialize(snapshot)

    def live_gate() -> dict[str, Any]:
        """The checks that stand between the operator and real money."""
        record = state["preflight_record"]
        preflight_ok = False
        preflight_at: str | None = None
        hash_matches = False
        preflight_detail = "preflight has never passed"
        if record is not None:
            valid, detail = record.is_valid(
                settings, validity_hours=settings.preflight_validity_hours
            )
            preflight_ok = valid
            preflight_detail = detail
            preflight_at = record.at.isoformat().replace("+00:00", "Z")
            hash_matches = record.config_hash == settings.config_hash()

        session = state.get("_current_session")
        reauth_ok = bool(session and session.reauth_ok)

        checks = [
            {
                "id": "allow_live",
                "ok": settings.allow_live,
                "detail": "ALLOW_LIVE is true" if settings.allow_live else "ALLOW_LIVE is false",
            },
            {"id": "preflight", "ok": preflight_ok, "detail": preflight_detail},
            {
                "id": "preflight_hash",
                "ok": hash_matches,
                "detail": (
                    "the configuration is unchanged since preflight"
                    if hash_matches
                    else "the configuration changed since the last passing preflight"
                ),
            },
            {
                "id": "reauth",
                "ok": reauth_ok,
                "detail": (
                    "re-authenticated recently"
                    if reauth_ok
                    else "re-authenticate to confirm"
                ),
            },
        ]
        return {
            "allow_live": settings.allow_live,
            "preflight_ok": preflight_ok,
            "preflight_at": preflight_at,
            "preflight_hash_matches": hash_matches,
            "reauth_ok": reauth_ok,
            "checks": checks,
            "paper_evidence": paper_evidence(),
        }

    def paper_evidence() -> dict[str, Any]:
        analytics = service("analytics")
        if analytics is None:
            return {
                "closed_trades": 0,
                "sample_size_ok": False,
                "expectancy_r": None,
                "win_rate": None,
                "profit_factor": None,
                "net_pnl": "0",
                "since": None,
            }
        try:
            return serialize(analytics.paper_evidence())
        except Exception:  # pragma: no cover - defensive
            return {
                "closed_trades": 0,
                "sample_size_ok": False,
                "expectancy_r": None,
                "win_rate": None,
                "profit_factor": None,
                "net_pnl": "0",
                "since": None,
            }

    # ----------------------------------------------------------------------
    # Health & auth
    # ----------------------------------------------------------------------

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "version": CODE_VERSION,
            "env": settings.neeldesk_env.value,
            "uptime_seconds": round(time.monotonic() - state["started_at"], 1),
        }

    @app.post("/api/auth/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        client = request.client.host if request.client else "unknown"
        session = state["auth"].login(body.username, body.password, client=client)
        if session is None:
            raise HTTPException(
                status_code=401,
                detail={"error": "invalid_credentials", "message": "Invalid username or password"},
            )
        response.set_cookie(
            SESSION_COOKIE,
            session.session_id,
            httponly=True,
            samesite="lax",
            secure=settings.session_https_only,
            max_age=settings.session_ttl_seconds,
            path="/",
        )
        return {"ok": True, "user": session.user, "expires_at": serialize(session.expires_at)}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response) -> dict[str, Any]:
        state["auth"].logout(request.cookies.get(SESSION_COOKIE) or "")
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/auth/session")
    async def session_info(request: Request) -> dict[str, Any]:
        session = session_of(request)
        state["_current_session"] = session
        if session is None:
            return {"authenticated": False, "user": None, "expires_at": None, "reauth_until": None}
        return {
            "authenticated": True,
            "user": session.user,
            "expires_at": serialize(session.expires_at),
            "reauth_until": serialize(session.reauth_until),
        }

    @app.post("/api/auth/reauth")
    async def reauth(body: ReauthBody, request: Request) -> dict[str, Any]:
        session = require_auth(request)
        client = request.client.host if request.client else "unknown"
        if not state["auth"].reauth(session.session_id, body.password, client=client):
            raise HTTPException(
                status_code=403,
                detail={"error": "reauth_failed", "message": "Re-authentication failed"},
            )
        state["_current_session"] = session
        return {"ok": True, "reauth_until": serialize(session.reauth_until)}

    # ----------------------------------------------------------------------
    # Status
    # ----------------------------------------------------------------------

    @app.get("/api/status")
    async def status(request: Request) -> dict[str, Any]:
        state["_current_session"] = session_of(request)
        kill_switch = kill_switch_of()
        feeds = service("feeds")
        # Build the kill-switch block explicitly: the KillSwitch object itself has
        # no ``to_dict``, so a generic serialiser would stringify it and the UI
        # would lose the state field.
        if kill_switch is None:
            kill_block: dict[str, Any] = {"state": "IDLE", "run_id": None, "since": None, "detail": None}
        else:
            last = kill_switch.last_result
            kill_block = {
                "state": kill_switch.state.value,
                "run_id": last.run_id if last else None,
                "since": serialize(last.started_at) if last else None,
                "detail": serialize(last) if last else None,
            }
        return {
            "env": settings.neeldesk_env.value,
            "instance_id": settings.instance_id,
            "code_version": CODE_VERSION,
            "execution_mode": settings.execution_mode.value,
            "server_time": serialize(datetime.now(tz=UTC)),
            "display_tz": settings.display_tz,
            "uptime_seconds": round(time.monotonic() - state["started_at"], 1),
            "allow_live": settings.allow_live,
            "live_block_reason": (
                None if settings.allow_live else "ALLOW_LIVE is false"
            ),
            "preflight": serialize(state["preflight_record"]) if state["preflight_record"] else None,
            "kill_switch": kill_block,
            "paused": state["pause"]["paused"],
            "pause_reason": state["pause"]["reason"],
            "feeds": contract_feeds(
                serialize(feeds.snapshot()) if feeds is not None and hasattr(feeds, "snapshot") else {},
                service("runtime"),
            ),
            "books": [await book_view(Book.PAPER), await book_view(Book.LIVE)],
            "alerts": serialize(
                await _maybe_await(service("alerts").recent(20))
            )
            if service("alerts")
            else [],
            "ai": serialize(service("llm").stats()) if service("llm") else {},
        }

    @app.get("/api/books")
    async def books() -> dict[str, Any]:
        return {"books": [await book_view(Book.PAPER), await book_view(Book.LIVE)]}

    @app.get("/api/live/gate")
    async def live_gate_route(request: Request) -> dict[str, Any]:
        state["_current_session"] = session_of(request)
        return live_gate()

    @app.post("/api/books/{book_name}/toggle")
    async def toggle_book(
        book_name: str, body: ToggleBody, request: Request
    ) -> dict[str, Any]:
        try:
            book = Book(book_name.upper())
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail={"error": "bad_book", "message": f"Unknown book {book_name!r}"},
            ) from None
        # Evaluate the LIVE gate *before* looking for the executor, so the operator
        # gets the actionable reason (which checks are failing) rather than a bare
        # "not ready". A LIVE book with no executor is almost always blocked by
        # ALLOW_LIVE or a missing preflight, and that is what the UI must explain.
        if book is Book.LIVE and body.enabled:
            require_reauth(request)
            gate = live_gate()
            failing = [c for c in gate["checks"] if not c["ok"]]
            if failing:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "live_gate",
                        "message": (
                            "LIVE cannot be enabled yet. The agent sizes every trade with no loss "
                            "limit, so the whole account balance is at risk."
                        ),
                        "checks": gate["checks"],
                    },
                )
            if not body.confirm:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "confirmation_required",
                        "message": (
                            "LIVE has no loss limit: the agent sizes every trade itself and the "
                            "whole account balance is at risk. Send confirm=true to proceed."
                        ),
                        "paper_evidence": gate["paper_evidence"],
                    },
                )
        elif book is Book.LIVE and not body.enabled:
            # Switching LIVE off keeps managing open positions and their stops.
            require_reauth(request)

        executors = require_service("executors")
        executor = executors.get(book)
        if executor is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "service_unavailable",
                    "message": (
                        f"The {book.value} book is not available. Set BINANCE_API_KEY and "
                        "BINANCE_API_SECRET so the exchange client can be created."
                        if book is Book.LIVE
                        else f"The {book.value} book is not ready."
                    ),
                },
            )

        await executor.set_enabled(body.enabled, actor=session_of(request).user if session_of(request) else "operator")
        state["services"].setdefault("audit", []).append(
            {
                "at": serialize(datetime.now(tz=UTC)),
                "actor": session_of(request).user if session_of(request) else "unknown",
                "action": "toggle_book",
                "book": book.value,
                "enabled": body.enabled,
            }
        )
        warning = None
        if book is Book.LIVE and body.enabled:
            warning = "no loss limit; the whole account balance is at risk"
        return {"ok": True, "book": book.value, "enabled": body.enabled, "warning": warning}

    @app.post("/api/execution-mode")
    async def set_mode(body: ModeBody, request: Request) -> dict[str, Any]:
        require_reauth(request)
        from neeldesk.config import ExecutionMode

        try:
            mode = ExecutionMode(body.mode.upper())
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail={"error": "bad_mode", "message": f"Unknown mode {body.mode!r}"},
            ) from None
        object.__setattr__(settings, "execution_mode", mode)
        return {"ok": True, "mode": mode.value}

    # ----------------------------------------------------------------------
    # Kill switch
    # ----------------------------------------------------------------------

    @app.get("/api/kill-switch")
    async def kill_status() -> dict[str, Any]:
        kill_switch = kill_switch_of()
        if kill_switch is None:
            return {"state": "IDLE", "run_id": None, "since": None, "detail": None}
        return {
            "state": kill_switch.state.value,
            "run_id": kill_switch.last_result.run_id if kill_switch.last_result else None,
            "since": serialize(kill_switch.last_result.started_at) if kill_switch.last_result else None,
            "detail": serialize(kill_switch.last_result) if kill_switch.last_result else None,
        }

    @app.post("/api/kill-switch")
    async def kill_trigger(body: KillBody, request: Request) -> dict[str, Any]:
        kill_switch = require_service("kill_switch")
        if not body.confirm:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "confirmation_required",
                    "message": (
                        "The kill switch cancels pending entries and closes every NEELDESK "
                        "position. Send confirm=true to proceed."
                    ),
                },
            )
        from neeldesk.execution.kill_switch import KillSwitchScope

        scope = KillSwitchScope.LIVE if body.scope.upper() == "LIVE" else KillSwitchScope.ALL
        actor = session_of(request).user if session_of(request) else "operator"
        result = await kill_switch.trigger(scope=scope, actor=actor)
        return {
            "ok": True,
            "run_id": result.run_id,
            "state": result.state.value,
            "detail": serialize(result),
        }

    @app.post("/api/kill-switch/reset")
    async def kill_reset(request: Request) -> dict[str, Any]:
        require_reauth(request)
        kill_switch = require_service("kill_switch")
        await kill_switch.reset(actor=session_of(request).user if session_of(request) else "operator")
        return {"ok": True, "state": kill_switch.state.value}

    # ----------------------------------------------------------------------
    # Market data
    # ----------------------------------------------------------------------

    @app.get("/api/market/strip")
    async def market_strip() -> dict[str, Any]:
        provider = service("market_strip")
        if provider is None:
            return {"as_of": serialize(datetime.now(tz=UTC)), "items": []}
        return serialize(await _maybe_await(provider()))

    @app.get("/api/chart/{symbol}")
    async def chart(
        symbol: str, timeframe: str = "15m", limit: int = 300, before: str | None = None
    ) -> dict[str, Any]:
        provider = service("chart_provider")
        if provider is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "service_unavailable", "message": "Market data is not available yet"},
            )
        if before is None:
            payload = await _maybe_await(provider(symbol.upper(), timeframe, limit))
        else:
            # Older history for scroll-back: candles strictly before this ISO-8601 timestamp.
            try:
                before_dt = datetime.fromisoformat(before.replace("Z", "+00:00"))
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail={"error": "bad_request", "message": "before must be an ISO-8601 timestamp"},
                ) from None
            if before_dt.tzinfo is None:
                before_dt = before_dt.replace(tzinfo=UTC)
            payload = await _maybe_await(provider(symbol.upper(), timeframe, limit, before_dt))
        if payload is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "no_data", "message": f"No candles for {symbol}"},
            )
        return serialize(payload)

    @app.get("/api/depth/{symbol}")
    async def depth(symbol: str, limit: int = 20) -> dict[str, Any]:
        provider = service("depth_provider")
        if provider is None:
            raise HTTPException(status_code=503, detail={"error": "service_unavailable", "message": "No depth feed"})
        return serialize(await _maybe_await(provider(symbol.upper(), limit)))

    @app.get("/api/tape/{symbol}")
    async def tape(symbol: str, limit: int = 50) -> dict[str, Any]:
        provider = service("tape_provider")
        if provider is None:
            raise HTTPException(status_code=503, detail={"error": "service_unavailable", "message": "No tape feed"})
        return serialize(await _maybe_await(provider(symbol.upper(), limit)))

    @app.get("/api/scanner")
    async def scanner() -> dict[str, Any]:
        provider = service("scanner")
        if provider is None:
            return {"as_of": serialize(datetime.now(tz=UTC)), "universe_size": 0, "items": []}
        return serialize(await _maybe_await(provider()))

    @app.get("/api/strategy-matrix")
    async def strategy_matrix() -> dict[str, Any]:
        provider = service("strategy_matrix")
        if provider is None:
            return {"rows": []}
        return serialize(await _maybe_await(provider()))

    # ----------------------------------------------------------------------
    # Plans, positions, orders, fills
    # ----------------------------------------------------------------------

    @app.get("/api/plans")
    async def plans(status: str = "active", book: str | None = None) -> dict[str, Any]:
        provider = service("plans_provider")
        if provider is None:
            return {"plans": []}
        return serialize(await _maybe_await(provider(status, book)))

    @app.get("/api/positions")
    async def positions(book: str = "ALL", open: bool = True) -> dict[str, Any]:
        provider = service("positions_provider")
        if provider is None:
            return {"positions": [], "totals": {}}
        return serialize(await _maybe_await(provider(book, open)))

    @app.get("/api/orders")
    async def orders(book: str = "ALL", status: str = "open") -> dict[str, Any]:
        provider = service("orders_provider")
        if provider is None:
            return {"orders": []}
        return serialize(await _maybe_await(provider(book, status)))

    @app.get("/api/algo-orders")
    async def algo_orders(book: str = "ALL") -> dict[str, Any]:
        provider = service("algo_orders_provider")
        if provider is None:
            return {"algo_orders": []}
        return serialize(await _maybe_await(provider(book)))

    @app.get("/api/fills")
    async def fills(book: str = "ALL", limit: int = 100) -> dict[str, Any]:
        provider = service("fills_provider")
        if provider is None:
            return {"fills": []}
        return serialize(await _maybe_await(provider(book, limit)))

    @app.get("/api/execution-feed")
    async def execution_feed(limit: int = 60) -> dict[str, Any]:
        provider = service("execution_feed")
        if provider is None:
            return {"events": []}
        return serialize(await _maybe_await(provider(limit)))

    # ----------------------------------------------------------------------
    # Agents (live activity)
    # ----------------------------------------------------------------------

    @app.get("/api/agents")
    async def agents(limit: int = 100) -> dict[str, Any]:
        provider = service("agents_provider")
        if provider is None:
            return {"as_of": serialize(datetime.now(tz=UTC)), "working": 0, "agents": [], "events": []}
        return serialize(await _maybe_await(provider(limit)))

    # ----------------------------------------------------------------------
    # Meetings & journal
    # ----------------------------------------------------------------------

    @app.get("/api/meetings")
    async def meetings(limit: int = 50, status: str = "") -> dict[str, Any]:
        provider = service("meetings_provider")
        if provider is None:
            return {"meetings": []}
        return serialize(await _maybe_await(provider(limit, status)))

    @app.get("/api/meetings/{meeting_id}")
    async def meeting_detail(meeting_id: str) -> dict[str, Any]:
        provider = service("meeting_provider")
        if provider is None:
            raise HTTPException(status_code=503, detail={"error": "service_unavailable", "message": "No meetings yet"})
        payload = await _maybe_await(provider(meeting_id))
        if payload is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Unknown meeting"})
        return serialize(payload)

    @app.get("/api/journal")
    async def journal(limit: int = 100) -> dict[str, Any]:
        provider = service("journal_provider")
        if provider is None:
            return {"trades": []}
        return serialize(await _maybe_await(provider(limit)))

    # ----------------------------------------------------------------------
    # Performance & playbook
    # ----------------------------------------------------------------------

    @app.get("/api/performance")
    async def performance(window: str = "all") -> dict[str, Any]:
        provider = service("performance_provider")
        if provider is None:
            return {
                "window": window,
                "series": {"equity": [], "drawdown": []},
                "books": [],
                "by_setup": [],
                "by_symbol": [],
                "by_regime": [],
                "versus_shadow": {},
                "versus_buy_hold": {},
            }
        return serialize(await _maybe_await(provider(window)))

    @app.get("/api/playbook")
    async def playbook() -> dict[str, Any]:
        provider = service("playbook_provider")
        if provider is None:
            return {"setups": [], "challenger_rules": [], "review_observations": [], "agent_scores": []}
        return serialize(await _maybe_await(provider()))

    @app.get("/api/backtest/runs")
    async def backtest_runs() -> dict[str, Any]:
        provider = service("backtest_runs_provider")
        if provider is None:
            return {"runs": []}
        return serialize(await _maybe_await(provider()))

    @app.post("/api/backtest/run")
    async def backtest_run(body: BacktestBody) -> dict[str, Any]:
        runner = require_service("backtest_runner")
        run_id = await _maybe_await(runner(body.model_dump()))
        return JSONResponse(status_code=202, content=serialize({"run_id": run_id, "status": "QUEUED"}))

    @app.get("/api/backtest/runs/{run_id}")
    async def backtest_run_detail(run_id: str) -> dict[str, Any]:
        provider = require_service("backtest_run_provider")
        payload = await _maybe_await(provider(run_id))
        if payload is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Unknown run"})
        return serialize(payload)

    # ----------------------------------------------------------------------
    # Settings, logs, alerts
    # ----------------------------------------------------------------------

    SECRET_KEYS = {
        "BINANCE_API_KEY",
        "BINANCE_API_SECRET",
        "OPENAI_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "DASHBOARD_ADMIN_PASSWORD",
        "DASHBOARD_PASSWORD_HASH",
        "SESSION_SECRET_KEY",
        "NEWS_API_KEY",
        "BACKUP_ENCRYPTION_PASSPHRASE",
    }
    READ_ONLY_KEYS = {"NEELDESK_ENV", "INSTANCE_ID", "DATABASE_URL", "CODE_VERSION"}

    @app.get("/api/settings")
    async def get_settings_route() -> dict[str, Any]:
        values: dict[str, str] = {}
        for name, field in Settings.model_fields.items():
            key = (field.alias or name).upper()
            raw = getattr(settings, name, None)
            if key in SECRET_KEYS:
                values[key] = "***" if raw else ""
            else:
                values[key] = str(raw)
        return {
            "env": settings.neeldesk_env.value,
            "values": values,
            "secret_keys": sorted(SECRET_KEYS),
            "read_only_keys": sorted(READ_ONLY_KEYS),
            "config_hash": settings.config_hash(),
        }

    @app.put("/api/settings")
    async def put_settings(body: SettingsBody, request: Request) -> dict[str, Any]:
        require_reauth(request)
        changed: list[str] = []
        rejected: list[str] = []
        for key, value in body.values.items():
            upper = key.upper()
            if upper in READ_ONLY_KEYS or upper in SECRET_KEYS:
                rejected.append(upper)
                continue
            field = next(
                (f for f in Settings.model_fields.values() if (f.alias or "").upper() == upper),
                None,
            )
            if field is None:
                rejected.append(upper)
                continue
            try:
                import os

                os.environ[upper] = value
                changed.append(upper)
            except Exception:  # pragma: no cover - defensive
                rejected.append(upper)
        from neeldesk.config import reload_settings

        new_settings = reload_settings()
        invalidated = new_settings.config_hash() != settings.config_hash()
        return {
            "ok": True,
            "changed": changed,
            "rejected": rejected,
            "config_hash": new_settings.config_hash(),
            "preflight_invalidated": invalidated,
        }

    @app.get("/api/logs")
    async def logs(limit: int = 200, level: str = "") -> dict[str, Any]:
        entries = get_log_bus().history(limit)
        if level:
            wanted = level.upper()
            entries = [e for e in entries if e.get("level") == wanted]
        return {"entries": entries}

    @app.get("/api/alerts")
    async def alerts(limit: int = 100) -> dict[str, Any]:
        provider = service("alerts")
        if provider is None:
            return {"alerts": []}
        return serialize({"alerts": await _maybe_await(provider.recent(limit))})

    @app.post("/api/alerts/{alert_id}/ack")
    async def ack_alert(alert_id: int) -> dict[str, Any]:
        provider = service("alerts")
        if provider is None:
            raise HTTPException(status_code=503, detail={"error": "service_unavailable", "message": "No alert store"})
        await _maybe_await(provider.acknowledge(alert_id))
        return {"ok": True}

    # ----------------------------------------------------------------------
    # Local control endpoint (graceful stop without POSIX signals)
    # ----------------------------------------------------------------------

    @app.post("/api/internal/control/stop")
    async def control_stop(request: Request) -> dict[str, Any]:
        expected = state.get("control_token")
        if not expected:
            raise HTTPException(
                status_code=503,
                detail={"error": "no_control_token", "message": "The control token is not configured"},
            )
        header = request.headers.get("authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else ""
        if not token or not _constant_time_equals(token, expected):
            logger.warning("Rejected an unauthorised stop request")
            raise HTTPException(
                status_code=403,
                detail={"error": "forbidden", "message": "Invalid control token"},
            )
        logger.warning("Graceful stop requested through the local control endpoint")
        callback = state["services"].get("stop_callback") or STOP_CALLBACK
        if callback is not None:
            asyncio.create_task(_maybe_await(callback()))
        return {"ok": True, "message": "Shutdown initiated"}

    # ----------------------------------------------------------------------
    # Live WebSocket
    # ----------------------------------------------------------------------

    @app.websocket("/ws/live")
    async def live_socket(websocket: WebSocket) -> None:
        session = state["auth"].get(websocket.cookies.get(SESSION_COOKIE))
        if session is None:
            await websocket.close(code=4401, reason="unauthenticated")
            return
        await websocket.accept()
        state["ws_clients"].add(websocket)
        subscriptions: set[str] = set()
        try:
            broadcaster = service("ws_broadcaster")
            if broadcaster is not None:
                await _maybe_await(broadcaster(websocket, subscriptions))
            else:  # pragma: no cover - no engine attached
                while True:
                    raw = await websocket.receive_text()
                    try:
                        message = json.loads(raw)
                    except json.JSONDecodeError:
                        await websocket.send_json(
                            {"type": "error", "data": {"code": "bad_json", "message": "Invalid JSON"}}
                        )
                        continue
                    if message.get("type") == "ping":
                        await websocket.send_json(
                            {"type": "pong", "data": {"server_time": serialize(datetime.now(tz=UTC))}}
                        )
                    elif message.get("type") == "subscribe":
                        subscriptions.update(message.get("channels") or [])
                        await websocket.send_json(
                            {"type": "subscribed", "data": {"channels": sorted(subscriptions)}}
                        )
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("Live WebSocket failed")
        finally:
            state["ws_clients"].discard(websocket)

    # ----------------------------------------------------------------------
    # Static frontend
    # ----------------------------------------------------------------------

    directory = frontend_dir or Path("frontend/dist")
    if directory.is_dir():
        assets = directory / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        @app.get("/")
        async def index() -> FileResponse:
            return FileResponse(str(directory / "index.html"))

        @app.get("/{full_path:path}")
        async def spa(full_path: str) -> FileResponse:
            if full_path.startswith("api/") or full_path.startswith("ws/"):
                raise HTTPException(status_code=404, detail={"error": "not_found", "message": "Unknown route"})
            candidate = directory / full_path
            if candidate.is_file():
                return FileResponse(str(candidate))
            return FileResponse(str(directory / "index.html"))
    else:
        @app.get("/")
        async def index_missing() -> JSONResponse:
            return JSONResponse(
                {
                    "error": "frontend_not_built",
                    "message": (
                        "The dashboard has not been built. Run `neeldesk setup` (which builds it) "
                        "or `npm run build` inside frontend/."
                    ),
                }
            )

    # ----------------------------------------------------------------------
    # Error handling: always the contract's {error, message} shape
    # ----------------------------------------------------------------------

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:  # noqa: ARG001
        detail = exc.detail
        if isinstance(detail, dict):
            payload = detail
        else:
            payload = {"error": "http_error", "message": str(detail)}
        return JSONResponse(status_code=exc.status_code, content=serialize(payload))

    # Binance error codes that mean "the configured API key/secret is wrong",
    # not "something broke": -2014 bad key format, -2015 rejected key/IP/permissions,
    # -1022 bad signature.
    credential_codes = {-2014, -2015, -1022}

    @app.exception_handler(BinanceError)
    async def exchange_error(request: Request, exc: BinanceError) -> JSONResponse:  # noqa: ARG001
        """An exchange failure is a 502 with a readable message, not a 500 traceback."""
        logger.warning("Exchange request failed (%s): %s", request.url.path, exc)
        message = "The exchange request failed."
        if isinstance(exc, BinanceAPIError) and exc.code in credential_codes:
            message = (
                f"Binance rejected the API credentials (code {exc.code}: {exc.msg}). "
                "Check BINANCE_API_KEY / BINANCE_API_SECRET in .env and restart."
            )
        elif isinstance(exc, BinanceAPIError):
            message = f"Binance returned an error (code {exc.code}: {exc.msg})."
        return JSONResponse(
            status_code=502,
            content={"error": "exchange_error", "message": message},
        )

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
        logger.exception("Unhandled API error")
        return JSONResponse(
            status_code=500,
            content={
                "error": "internal_error",
                "message": "An internal error occurred; see the logs for details.",
            },
        )

    return app


_SNAPSHOT_LOG_EVERY_SECONDS = 300.0
_snapshot_log_seen: dict[tuple[str, str], float] = {}


def _log_snapshot_failure(book: str, exc: Exception) -> None:
    """Warn about a failing book snapshot once per cause per few minutes.

    The dashboard polls every few seconds, so an unchanged failure (a bad key, an
    unreachable exchange) would otherwise repeat the same line endlessly.
    """
    key = (book, str(exc))
    now = time.monotonic()
    last = _snapshot_log_seen.get(key)
    if last is not None and now - last < _SNAPSHOT_LOG_EVERY_SECONDS:
        logger.debug("Snapshot still failing for the %s book: %s", book, exc)
        return
    _snapshot_log_seen[key] = now
    logger.warning(
        "Snapshot failed for the %s book: %s (repeats are hidden for %d min)",
        book, exc, int(_SNAPSHOT_LOG_EVERY_SECONDS // 60),
    )


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        return await value
    return value


def _constant_time_equals(a: str, b: str) -> bool:
    import hmac

    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


__all__ = ["create_app", "STOP_CALLBACK"]
