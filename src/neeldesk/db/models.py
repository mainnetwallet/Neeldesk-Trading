"""ORM models for NEELDESK.

The schema is intentionally explicit and portable: every table works on
PostgreSQL 15+ (with or without TimescaleDB) and on SQLite (used by unit tests).
Money is stored as ``Numeric(28, 10)`` so SQLAlchemy hands back :class:`Decimal`;
there is no float arithmetic on prices anywhere in the codebase.

Key modelling decisions
-----------------------
* A **decision** is the root aggregate: ``decision_id`` ties the meeting, the
  plan, every agent run, every vote and the resulting orders/fills together
  (spec section 7.2).
* A **plan** is book-agnostic; its per-book lifecycle lives in ``plan_books``,
  keyed by ``(plan_id, book)``.  This is what makes MIRROR mode safe: a LIVE
  rejection never mutates the PAPER plan (spec section 2).
* **FOREIGN** rows are never written: foreign positions/orders are surfaced
  from the exchange on demand and cached in ``reconcile_snapshots`` only as an
  audit trail, never as something the engine may act on.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

MONEY = Numeric(28, 10)
PRICE = Numeric(28, 10)


def utcnow() -> datetime:
    return datetime.now(tz=UTC)


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex
    return f"{prefix}{raw}" if prefix else raw


def enum_column(enum_cls: Any, **kwargs: Any) -> SAEnum:
    """Store enums by value as VARCHAR so migrations never need a DB type."""
    return SAEnum(
        enum_cls,
        native_enum=False,
        values_callable=lambda e: [m.value for m in e],
        length=32,
        validate_strings=True,
        **kwargs,
    )


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[str]: JSON}


# --------------------------------------------------------------------------
# Books, system state, audit
# --------------------------------------------------------------------------


class BookRow(Base):
    """Per-book switches and equity. A fresh database starts PAPER-on, LIVE-off."""

    __tablename__ = "books"

    book: Mapped[str] = mapped_column(String(8), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    start_balance: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    cash_balance: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    realized_pnl: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"), nullable=False)
    fees_paid: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"), nullable=False)
    funding_paid: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"), nullable=False)
    peak_equity: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"), nullable=False)
    live_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    live_confirmed_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class SystemState(Base):
    """Single-row key/value store for durable engine state.

    Examples: ``live_enabled`` after restart, ``kill_switch_state``,
    ``preflight_last_passed_at`` / ``preflight_config_hash``, migration version.
    """

    __tablename__ = "system_state"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class ConfigAudit(Base):
    """Every configuration override and every switch flip, append-only."""

    __tablename__ = "config_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    old_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    context: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class PreflightRun(Base):
    """Outcome of a read-only ``preflight`` run, including the safety self-test."""

    __tablename__ = "preflight_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    env: Mapped[str] = mapped_column(String(16), nullable=False)
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    self_test: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (Index("ix_preflight_run_at", "run_at"),)


class Alert(Base):
    """Operator-facing alert; CRITICAL alerts also go to Telegram."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    book: Mapped[str | None] = mapped_column(String(8))
    context: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_alert_at", "at"),)


# --------------------------------------------------------------------------
# Market data
# --------------------------------------------------------------------------


class Candle(Base):
    """OHLCV candle. Hypertable on TimescaleDB, plain table otherwise."""

    __tablename__ = "candles"

    symbol: Mapped[str] = mapped_column(String(24), primary_key=True)
    timeframe: Mapped[str] = mapped_column(String(8), primary_key=True)
    open_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    close_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    open: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    high: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    low: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    close: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    volume: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    quote_volume: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    trades: Mapped[int] = mapped_column(Integer, default=0)
    taker_buy_volume: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    taker_buy_quote_volume: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    closed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class FundingRate(Base):
    """Realised funding at a symbol's actual settlement timestamp."""

    __tablename__ = "funding_rates"

    symbol: Mapped[str] = mapped_column(String(24), primary_key=True)
    funding_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    funding_rate: Mapped[Decimal] = mapped_column(Numeric(20, 12), nullable=False)
    mark_price: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    interval_hours: Mapped[int] = mapped_column(Integer, default=8)


class SymbolMeta(Base):
    """Cached ``exchangeInfo`` entry plus the derived minimum-order numbers."""

    __tablename__ = "symbol_meta"

    symbol: Mapped[str] = mapped_column(String(24), primary_key=True)
    base_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    quote_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    contract_type: Mapped[str] = mapped_column(String(24), default="PERPETUAL")
    price_precision: Mapped[int] = mapped_column(Integer, default=2)
    quantity_precision: Mapped[int] = mapped_column(Integer, default=3)
    tick_size: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    step_size: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    min_qty: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    max_qty: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    min_notional: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    market_min_qty: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    market_min_notional: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    max_leverage: Mapped[int] = mapped_column(Integer, default=125)
    onboard_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refreshed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    raw_filters: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class NewsItem(Base):
    """Cached headline from the configured news provider."""

    __tablename__ = "news_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    symbols: Mapped[list[str]] = mapped_column(JSON, default=list)
    summary: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (UniqueConstraint("source", "title", name="uq_news_source_title"),)


# --------------------------------------------------------------------------
# Decisions, meetings, agents
# --------------------------------------------------------------------------


class Decision(Base):
    """Root aggregate for one trading decision (spec section 7.2)."""

    __tablename__ = "decisions"

    decision_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    setup: Mapped[str] = mapped_column(String(8), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), default="PENDING", nullable=False)
    meeting_id: Mapped[str | None] = mapped_column(String(64))
    plan_id: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Meeting(Base):
    """One trade meeting: trigger, transcript, votes, decision and plan link."""

    __tablename__ = "meetings"

    meeting_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    decision_id: Mapped[str] = mapped_column(String(64), ForeignKey("decisions.decision_id"))
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    setup: Mapped[str] = mapped_column(String(8), nullable=False)
    regime: Mapped[str] = mapped_column(String(16), nullable=False)
    trigger_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_timeframe: Mapped[str] = mapped_column(String(8), default="15m", nullable=False)
    trigger_candle_open: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24), default="RUNNING", nullable=False)
    decision: Mapped[str | None] = mapped_column(String(16))
    decision_reason: Mapped[str | None] = mapped_column(Text)
    plan_id: Mapped[str | None] = mapped_column(String(64))
    news_status: Mapped[str] = mapped_column(String(24), default="UNKNOWN", nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    transcript: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    context_snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    token_cost_usd: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (
        Index("ix_meeting_symbol_started", "symbol", "started_at"),
        Index("ix_meeting_status", "status"),
    )


class AgentRun(Base):
    """One LLM call for one agent role, with usage, cost and latency."""

    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ar_"))
    meeting_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("meetings.meeting_id"))
    decision_id: Mapped[str | None] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    round_no: Mapped[int] = mapped_column(Integer, default=0)
    prompt_version: Mapped[str] = mapped_column(String(16), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    reasoning_effort: Mapped[str | None] = mapped_column(String(16))
    api_surface: Mapped[str | None] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    parsed: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    raw_text: Mapped[str | None] = mapped_column(Text)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (Index("ix_agent_run_meeting", "meeting_id"),)


class Vote(Base):
    """A binding or non-binding vote, pre-vote or final."""

    __tablename__ = "votes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    meeting_id: Mapped[str] = mapped_column(String(64), ForeignKey("meetings.meeting_id"))
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    phase: Mapped[str] = mapped_column(String(16), nullable=False)  # PRE | FINAL | BLOCK
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    changed_from_pre_vote: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("meeting_id", "role", "phase", name="uq_vote_meeting_role_phase"),
    )


# --------------------------------------------------------------------------
# Plans and their per-book lifecycle
# --------------------------------------------------------------------------


class Plan(Base):
    """The Trade Plan authored by the Head Trader and checked by the Critic."""

    __tablename__ = "plans"

    plan_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("plan_"))
    decision_id: Mapped[str] = mapped_column(String(64), ForeignKey("decisions.decision_id"))
    meeting_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("meetings.meeting_id"))
    setup: Mapped[str] = mapped_column(String(8), nullable=False)
    regime: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    trigger: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    entry_zone: Mapped[list[float]] = mapped_column(JSON, nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    take_profits: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    trail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    margin_pct: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    leverage: Mapped[int] = mapped_column(Integer, nullable=False)
    invalidation: Mapped[list[str]] = mapped_column(JSON, default=list)
    valid_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    time_stop_bars: Mapped[int] = mapped_column(Integer, default=0)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    size_reason: Mapped[str] = mapped_column(Text, default="")
    thesis: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    loss_at_stop_usdt: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    critic_verdict: Mapped[str | None] = mapped_column(String(16))
    critic_premortem: Mapped[str | None] = mapped_column(Text)
    revision_no: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(24), default="DETECTED", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    __table_args__ = (
        Index("ix_plan_symbol_status", "symbol", "status"),
        Index("ix_plan_valid_until", "valid_until"),
    )


class PlanBook(Base):
    """Per-book state machine instance for a plan (spec section 2 & 5)."""

    __tablename__ = "plan_books"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plan_id: Mapped[str] = mapped_column(String(64), ForeignKey("plans.plan_id"))
    book: Mapped[str] = mapped_column(String(8), nullable=False)
    state: Mapped[str] = mapped_column(String(24), default="ARMED", nullable=False)
    state_reason: Mapped[str | None] = mapped_column(Text)
    entry_client_order_id: Mapped[str | None] = mapped_column(String(64))
    qty: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    avg_entry: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    filled_qty: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    stop_client_algo_id: Mapped[str | None] = mapped_column(String(64))
    stop_price: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    protection_state: Mapped[str] = mapped_column(String(24), default="UNPROTECTED")
    divergence: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("plan_id", "book", name="uq_plan_book"),
        Index("ix_plan_book_state", "book", "state"),
    )


class OrderRow(Base):
    """Every order NEELDESK sends, on either book."""

    __tablename__ = "orders"

    order_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ord_"))
    client_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    exchange_order_id: Mapped[str | None] = mapped_column(String(64))
    book: Mapped[str] = mapped_column(String(8), nullable=False)
    plan_id: Mapped[str | None] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    position_side: Mapped[str] = mapped_column(String(8), default="BOTH")
    order_type: Mapped[str] = mapped_column(String(24), nullable=False)
    role: Mapped[str] = mapped_column(String(16), default="ENTRY")
    qty: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    price: Mapped[Decimal | None] = mapped_column(PRICE)
    stop_price: Mapped[Decimal | None] = mapped_column(PRICE)
    reduce_only: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(24), default="NEW", nullable=False)
    filled_qty: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    avg_price: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    reject_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    __table_args__ = (
        UniqueConstraint("book", "client_order_id", name="uq_order_book_client_id"),
        Index("ix_order_book_status", "book", "status"),
        Index("ix_order_symbol_created", "symbol", "created_at"),
    )


class AlgoOrderRow(Base):
    """Conditional algo orders (stops, take-profits, trailing) with idempotent IDs."""

    __tablename__ = "algo_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_algo_id: Mapped[str] = mapped_column(String(64), nullable=False)
    exchange_algo_id: Mapped[str | None] = mapped_column(String(64))
    book: Mapped[str] = mapped_column(String(8), nullable=False)
    plan_id: Mapped[str | None] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    algo_type: Mapped[str] = mapped_column(String(24), default="CONDITIONAL")
    order_type: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    position_side: Mapped[str] = mapped_column(String(8), default="BOTH")
    trigger_price: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    working_type: Mapped[str] = mapped_column(String(16), default="MARK_PRICE")
    qty: Mapped[Decimal | None] = mapped_column(MONEY)
    close_position: Mapped[bool] = mapped_column(Boolean, default=False)
    reduce_only: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(24), default="NEW", nullable=False)
    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    __table_args__ = (
        UniqueConstraint("book", "client_algo_id", name="uq_algo_book_client_id"),
        Index("ix_algo_symbol_status", "symbol", "status"),
    )


class Fill(Base):
    """A trade fill with its fee and realised PnL."""

    __tablename__ = "fills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    book: Mapped[str] = mapped_column(String(8), nullable=False)
    trade_key: Mapped[str] = mapped_column(String(96), nullable=False)
    plan_id: Mapped[str | None] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    qty: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    fee: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    fee_asset: Mapped[str] = mapped_column(String(16), default="USDT")
    realized_pnl: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    is_maker: Mapped[bool] = mapped_column(Boolean, default=False)
    role: Mapped[str] = mapped_column(String(16), default="ENTRY")
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Fill-model sensitivity (PAPER only): same trade under the other settings.
    sensitivity: Mapped[str | None] = mapped_column(String(24))
    pessimistic_pnl_delta: Mapped[Decimal | None] = mapped_column(MONEY)
    optimistic_pnl_delta: Mapped[Decimal | None] = mapped_column(MONEY)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    __table_args__ = (
        UniqueConstraint("book", "trade_key", name="uq_fill_book_trade"),
        Index("ix_fill_symbol_ts", "symbol", "ts"),
        Index("ix_fill_book_ts", "book", "ts"),
    )


class PositionRow(Base):
    """Open or closed position, one row per book+symbol+plan."""

    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    book: Mapped[str] = mapped_column(String(8), nullable=False)
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    plan_id: Mapped[str | None] = mapped_column(String(64))
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    qty: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    mark_price: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    leverage: Mapped[int] = mapped_column(Integer, default=1)
    isolated_margin: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    stop_price: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    liquidation_price: Mapped[Decimal] = mapped_column(PRICE, default=Decimal("0"))
    protection_state: Mapped[str] = mapped_column(String(24), default="UNPROTECTED")
    realized_pnl: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    fees_paid: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    funding_paid: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    close_reason: Mapped[str | None] = mapped_column(Text)
    is_foreign: Mapped[bool] = mapped_column(Boolean, default=False)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    __table_args__ = (
        Index("ix_position_book_open", "book", "closed_at"),
        Index("ix_position_symbol", "symbol"),
    )


class MarginReservation(Base):
    """Persisted margin + fee reservation; released on fill, cancel or expiry."""

    __tablename__ = "margin_reservations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("res_"))
    book: Mapped[str] = mapped_column(String(8), nullable=False)
    plan_id: Mapped[str | None] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    fee_estimate: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    status: Mapped[str] = mapped_column(String(16), default="HELD", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_reservation_book_status", "book", "status"),)


# --------------------------------------------------------------------------
# Kill switch, equity snapshots, reconciliation audit
# --------------------------------------------------------------------------


class KillSwitchRun(Base):
    """One kill-switch execution, resumable across restarts."""

    __tablename__ = "kill_switch_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ks_"))
    triggered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    triggered_by: Mapped[str] = mapped_column(String(64), default="operator")
    state: Mapped[str] = mapped_column(String(24), default="CLOSING", nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class EquitySnapshot(Base):
    """Periodic equity point per book, feeding the intraday equity curve."""

    __tablename__ = "equity_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    book: Mapped[str] = mapped_column(String(8), nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    equity: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    cash: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    realized: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    unrealized: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    drawdown_pct: Mapped[float] = mapped_column(Float, default=0.0)

    __table_args__ = (Index("ix_equity_book_ts", "book", "ts"),)


class ReconcileSnapshot(Base):
    """Audit trail of what reconciliation saw on the exchange, per run."""

    __tablename__ = "reconcile_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    book: Mapped[str] = mapped_column(String(8), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    classification: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    actions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(Text)


# --------------------------------------------------------------------------
# Measurement: shadow book, backtests, reviews
# --------------------------------------------------------------------------


class ShadowTrade(Base):
    """Code-only benchmark trade (S0–S4) on its own BENCHMARK_BALANCE book."""

    __tablename__ = "shadow_trades"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("sh_"))
    setup: Mapped[str] = mapped_column(String(8), nullable=False)
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    regime: Mapped[str] = mapped_column(String(16), default="UNKNOWN")
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    stop_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    initial_stop: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    targets: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    trail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    qty: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    risk_usdt: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    exit_price: Mapped[Decimal | None] = mapped_column(PRICE)
    realized_pnl: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    fees: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    funding: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    r_multiple: Mapped[float | None] = mapped_column(Float)
    state: Mapped[str] = mapped_column(String(24), default="OPEN", nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)


class RejectedPlanOutcome(Base):
    """What *would* have happened to a rejected or expired plan."""

    __tablename__ = "rejected_plan_outcomes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plan_id: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    rejected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    horizon_hours: Mapped[int] = mapped_column(Integer, default=24)
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hypothetical_r: Mapped[float | None] = mapped_column(Float)
    would_have_hit_stop: Mapped[bool | None] = mapped_column(Boolean)
    would_have_hit_target: Mapped[bool | None] = mapped_column(Boolean)

    __table_args__ = (Index("ix_rejected_symbol", "symbol"),)


class AgentScore(Base):
    """Rolling vote-accuracy and confidence-calibration stats per agent role."""

    __tablename__ = "agent_scores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    trades: Mapped[int] = mapped_column(Integer, default=0)
    correct: Mapped[int] = mapped_column(Integer, default=0)
    brier_sum: Mapped[float] = mapped_column(Float, default=0.0)
    confidence_bucket: Mapped[str] = mapped_column(String(16), default="ALL")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        UniqueConstraint("role", "bucket_start", "confidence_bucket", name="uq_agent_score"),
    )


class ReviewObservation(Base):
    """Reviewer output. Observations are never rules (spec section 9)."""

    __tablename__ = "review_observations"

    id: Mapped[int] = mapped_column(String(64), primary_key=True, default=lambda: new_id("rv_"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    scope: Mapped[str] = mapped_column(String(32), default="TRADE")
    plan_id: Mapped[str | None] = mapped_column(String(64))
    symbol: Mapped[str | None] = mapped_column(String(24))
    setup: Mapped[str | None] = mapped_column(String(8))
    sample_size: Mapped[int] = mapped_column(Integer, default=0)
    observation: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class ChallengerRule(Base):
    """A versioned candidate rule change run only in PAPER, with rollback."""

    __tablename__ = "challenger_rules"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ch_"))
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    status: Mapped[str] = mapped_column(String(24), default="PAPER_CHALLENGER")
    description: Mapped[str] = mapped_column(Text, nullable=False)
    diff: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    supporting_trades: Mapped[int] = mapped_column(Integer, default=0)
    baseline_stats: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    challenger_stats: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rolled_back_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("version", name="uq_challenger_version"),)


class BacktestRun(Base):
    """One walk-forward backtest run and its aggregate statistics."""

    __tablename__ = "backtest_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("bt_"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24), default="QUEUED")
    setups: Mapped[list[str]] = mapped_column(JSON, default=list)
    symbols: Mapped[list[str]] = mapped_column(JSON, default=list)
    start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    slippage_model: Mapped[str] = mapped_column(String(24), default="PROXY_SLIPPAGE")
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    results: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)


class BacktestTrade(Base):
    """A single trade produced by a backtest, kept for auditability."""

    __tablename__ = "backtest_trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), ForeignKey("backtest_runs.id"))
    setup: Mapped[str] = mapped_column(String(8), nullable=False)
    symbol: Mapped[str] = mapped_column(String(24), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    exit_price: Mapped[Decimal | None] = mapped_column(PRICE)
    qty: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    pnl: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    fees: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    funding: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    r_multiple: Mapped[float] = mapped_column(Float, default=0.0)
    window: Mapped[str] = mapped_column(String(16), default="TEST")
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


__all__ = [
    "AgentRun",
    "AgentScore",
    "Alert",
    "AlgoOrderRow",
    "BacktestRun",
    "BacktestTrade",
    "Base",
    "BookRow",
    "Candle",
    "ChallengerRule",
    "ConfigAudit",
    "Decision",
    "EquitySnapshot",
    "Fill",
    "FundingRate",
    "KillSwitchRun",
    "MarginReservation",
    "Meeting",
    "NewsItem",
    "OrderRow",
    "Plan",
    "PlanBook",
    "PositionRow",
    "PreflightRun",
    "ReconcileSnapshot",
    "RejectedPlanOutcome",
    "ReviewObservation",
    "ShadowTrade",
    "SymbolMeta",
    "SystemState",
    "Vote",
    "enum_column",
    "new_id",
    "utcnow",
]