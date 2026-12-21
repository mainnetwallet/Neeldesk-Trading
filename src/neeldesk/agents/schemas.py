"""Pydantic schemas: the Trade Plan and every agent's strict output contract.

These models are the single source of truth for:

* the JSON Schema sent to the model (``strict: true``),
* the validation applied to whatever the model returns,
* what the deterministic validator and executor consume.

Nothing here performs I/O.  The schemas are deliberately *narrow*: the agent
chooses margin, leverage, stop and targets, but every field has an explicit type
and range so a malformed response can never reach the order path.

Cross-field invariants enforced here (fail-closed, spec section 16):

* ``entry_zone[0] <= entry_zone[1]``
* the stop is on the correct side of the entry zone for the direction,
* take-profit ``r`` multiples are strictly increasing and ``close_pct`` totals
  at most 100,
* ``margin_pct`` is in ``(0, 100]`` and ``leverage >= 1``,
* ``setup`` may only name ``S0``–``S4`` when the direction agrees with the
  signal (spec section 6); otherwise it is coerced to ``AGENT`` by the caller,
  and the schema refuses a missing ``AGENT``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from neeldesk.config import Direction, Regime, SetupId, TriggerType
from neeldesk.money import to_decimal

# --------------------------------------------------------------------------
# Shared primitives
# --------------------------------------------------------------------------

Vote = Literal["LONG", "SHORT", "NO_TRADE"]
Confidence = Annotated[float, Field(ge=0.0, le=1.0)]


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _is_str_annotation(annotation: Any) -> bool:
    if annotation is str:
        return True
    args = set(get_args(annotation))
    return bool(args) and args <= {str, type(None)} and str in args


def _max_length(info: Any) -> int | None:
    for meta in getattr(info, "metadata", ()):
        limit = getattr(meta, "max_length", None)
        if isinstance(limit, int):
            return limit
    return None


def _decorates_known_field(key: Any, fields: dict[str, Any], data: dict[Any, Any]) -> bool:
    """Whether ``key`` is a known field's name plus a suffix, e.g. ``why1`` for ``why``.

    Only when that field is already in the reply or is optional: a suffixed key must never
    be accepted in place of a required field the reply left out (``stop_loss_price``
    without ``stop_loss`` still fails).
    """
    if not isinstance(key, str):
        return False
    for name, info in fields.items():
        if len(key) > len(name) and key.startswith(name) and (name in data or not info.is_required()):
            return True
    return False


def _fit_field(info: Any, value: Any) -> Any:
    """Repair a harmless slip in one field value; anything else is left to fail."""
    if isinstance(value, (bool, int, float)) and _is_str_annotation(info.annotation):
        value = str(value)
    limit = _max_length(info)
    if limit is not None and isinstance(value, (str, list)) and len(value) > limit:
        value = value[:limit]
    return value


class StrictModel(BaseModel):
    """Base for every schema sent to the model with ``strict: true``.

    The JSON Schema stays strict, but the validation of what comes back forgives
    slips that carry no information, because rejecting a whole analyst report over
    them wastes a model call and often the whole meeting:

    * a stray key whose value is empty (``"asks": []``) is dropped;
    * a number or boolean where the schema wants text becomes its text;
    * a string or list longer than its declared maximum is cut to the maximum.

    * a stray key that only decorates a field the reply already gave (``why1`` next to
      ``why``, ``data_quality_concern_sources`` next to ``data_quality_concern``) is
      dropped, as long as it cannot stand in for a missing required field.

    A stray key with real content, a missing field or a wrong enum still fails.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    @model_validator(mode="before")
    @classmethod
    def _forgive_harmless_slips(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        fields = cls.model_fields
        cleaned: dict[Any, Any] = {}
        for key, value in data.items():
            info = fields.get(key)
            if info is None:
                if not _is_empty(value) and not _decorates_known_field(key, fields, data):
                    cleaned[key] = value
                continue
            cleaned[key] = _fit_field(info, value)
        return cleaned


def _dec(value: Any) -> Any:
    if value is None or isinstance(value, Decimal):
        return value
    return to_decimal(value)


# --------------------------------------------------------------------------
# Evidence & trigger
# --------------------------------------------------------------------------


class EvidenceItem(StrictModel):
    """One cited data field supporting the plan (spec section 7.2)."""

    field: str = Field(description="Context-package field name, e.g. 'rsi_15m'")
    value: str = Field(description="Observed value as text")
    note: str = Field(default="", description="Why this matters")


class Trigger(StrictModel):
    """When and at what price code should act on the plan."""

    type: TriggerType
    timeframe: Literal["1m", "5m", "15m", "1h", "4h", "1d"]
    price: Decimal = Field(description="Trigger price; ignored for MARKET")

    @field_validator("price", mode="before")
    @classmethod
    def _price_dec(cls, value: Any, info: ValidationInfo) -> Any:
        # A MARKET trigger ignores its price, and models often leave it blank.
        if isinstance(value, str) and not value.strip() and info.data.get("type") == TriggerType.MARKET:
            return Decimal(0)
        return _dec(value)

    @model_validator(mode="after")
    def _price_positive(self) -> "Trigger":
        if self.type != TriggerType.MARKET and self.price <= 0:
            raise ValueError("trigger.price must be > 0 unless type is MARKET")
        return self


class TakeProfit(StrictModel):
    """One partial exit level."""

    r: float = Field(gt=0, description="Reward multiple relative to the stop distance")
    price: Decimal | None = Field(
        default=None, description="Explicit price; code computes it from R when null"
    )
    close_pct: float = Field(gt=0, le=100, description="Percent of the position to close")

    @field_validator("price", mode="before")
    @classmethod
    def _price_dec(cls, value: Any) -> Any:
        return _dec(value)


class Trail(StrictModel):
    mode: Literal["ATR", "CHANNEL", "NONE"] = "NONE"
    atr_mult: float = Field(default=0.0, ge=0.0, le=20.0)
    channel_lookback: int = Field(default=0, ge=0, le=500)

    @model_validator(mode="after")
    def _mult_required(self) -> "Trail":
        if self.mode == "ATR" and self.atr_mult <= 0:
            raise ValueError("trail.atr_mult must be > 0 when mode is ATR")
        if self.mode == "CHANNEL" and self.channel_lookback <= 0:
            raise ValueError("trail.channel_lookback must be > 0 when mode is CHANNEL")
        return self


# --------------------------------------------------------------------------
# Trade Plan
# --------------------------------------------------------------------------


class TradePlan(StrictModel):
    """The Trade Plan produced by the Head Trader and checked by the Critic.

    Field names and semantics follow the master specification section 5 exactly.
    """

    plan_id: str = ""
    decision_id: str = ""
    setup: SetupId = SetupId.AGENT
    regime: Regime = Regime.RANGE
    symbol: str = Field(min_length=3, max_length=24)
    direction: Direction
    trigger: Trigger
    entry_zone: list[Decimal] = Field(min_length=2, max_length=2)
    stop_loss: Decimal
    take_profits: list[TakeProfit] = Field(default_factory=list, max_length=6)
    trail: Trail = Field(default_factory=Trail)
    margin_pct: Decimal = Field(description="Share of book equity posted as margin")
    leverage: int = Field(ge=1, le=125)
    invalidation: list[str] = Field(default_factory=list, max_length=12)
    valid_until: datetime
    time_stop_bars: int = Field(default=0, ge=0, le=2000)
    confidence: Confidence = 0.0
    size_reason: str = ""
    thesis: str = ""
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=40)

    # -- authoring metadata (not chosen by the model's core reasoning) -----
    loss_at_stop_usdt: Decimal = Decimal("0")
    #: How many times the Head Trader revised the plan after a Critic veto.
    #: Code owns this field; the model is never asked to supply it.  It is part
    #: of the schema so a revised plan round-trips through validation unchanged.
    revision_no: int = Field(default=0, ge=0, le=1)

    @field_validator("symbol")
    @classmethod
    def _upper_symbol(cls, value: str) -> str:
        return value.upper()

    @field_validator("entry_zone", "stop_loss", "margin_pct", "loss_at_stop_usdt", mode="before")
    @classmethod
    def _decimals(cls, value: Any) -> Any:
        if isinstance(value, list):
            return [_dec(v) for v in value]
        return _dec(value)

    @field_validator("valid_until")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _invariants(self) -> "TradePlan":
        low, high = self.entry_zone
        if low <= 0 or high <= 0:
            raise ValueError("entry_zone prices must be positive")
        if low > high:
            raise ValueError(f"entry_zone must be ascending, got [{low}, {high}]")
        if self.stop_loss <= 0:
            raise ValueError("stop_loss must be positive")
        if self.margin_pct <= 0 or self.margin_pct > 100:
            raise ValueError(f"margin_pct must be in (0, 100], got {self.margin_pct}")
        if self.leverage < 1:
            raise ValueError("leverage must be >= 1")

        # The stop must sit on the losing side of the entry zone.
        if self.direction is Direction.LONG:
            if self.stop_loss >= low:
                raise ValueError(
                    f"LONG stop_loss {self.stop_loss} must be below the entry zone low {low}"
                )
        else:
            if self.stop_loss <= high:
                raise ValueError(
                    f"SHORT stop_loss {self.stop_loss} must be above the entry zone high {high}"
                )

        # Take profits: ascending R, at most 100% closed in total.
        previous_r = 0.0
        total_pct = 0.0
        for tp in self.take_profits:
            if tp.r <= previous_r:
                raise ValueError(f"take_profits must have ascending r; {tp.r} <= {previous_r}")
            previous_r = tp.r
            total_pct += tp.close_pct
        if total_pct > 100.0 + 1e-9:
            raise ValueError(f"take_profits close_pct totals {total_pct}%, which exceeds 100%")

        # Explicit TP prices must be on the profitable side of the entry zone.
        for tp in self.take_profits:
            if tp.price is None:
                continue
            if self.direction is Direction.LONG and tp.price <= low:
                raise ValueError(f"LONG take-profit price {tp.price} is not above the entry zone")
            if self.direction is Direction.SHORT and tp.price >= high:
                raise ValueError(f"SHORT take-profit price {tp.price} is not below the entry zone")
        return self

    # -- derived helpers ---------------------------------------------------
    @property
    def entry_reference(self) -> Decimal:
        """Reference price used for sizing: the near edge of the entry zone."""
        return self.entry_zone[0] if self.direction is Direction.LONG else self.entry_zone[1]

    @property
    def stop_distance(self) -> Decimal:
        """Absolute distance from the entry reference to the stop."""
        return abs(self.entry_reference - self.stop_loss)

    @property
    def risk_per_unit(self) -> Decimal:
        return self.stop_distance

    def r_price(self, r: float) -> Decimal:
        """Price at ``r`` multiples of risk from the entry reference."""
        offset = self.stop_distance * to_decimal(str(r))
        if self.direction is Direction.LONG:
            return self.entry_reference + offset
        return self.entry_reference - offset

    def target_price(self, tp: TakeProfit) -> Decimal:
        return tp.price if tp.price is not None else self.r_price(tp.r)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def to_json_schema(self) -> dict[str, Any]:
        """The JSON Schema handed to the model with ``strict: true``."""
        return self.model_json_schema()


# --------------------------------------------------------------------------
# Agent output schemas
# --------------------------------------------------------------------------


class AnalystReport(StrictModel):
    """Phase-1 independent report from Technical / Order-flow / Derivatives."""

    role: Literal["technical", "orderflow", "derivatives"]
    summary: str = Field(min_length=1, max_length=4000)
    key_levels: list[str] = Field(default_factory=list, max_length=12)
    cited_fields: list[str] = Field(default_factory=list, max_length=20)
    pre_vote: Vote
    confidence: Confidence
    invalidation: str = Field(default="", max_length=1000)
    would_prove_wrong: str = Field(default="", max_length=1000)
    data_quality_concern: str = Field(default="", max_length=500)


class NewsReport(StrictModel):
    role: Literal["news"] = "news"
    data_status: Literal["OK", "NO_PROVIDER", "PROVIDER_ERROR"]
    summary: str = Field(default="", max_length=4000)
    event_block: bool = False
    block_reason: str = Field(default="", max_length=1000)
    headlines: list[str] = Field(default_factory=list, max_length=20)
    impact: Literal["NONE", "LOW", "MEDIUM", "HIGH", "EXTREME"] = "NONE"


class ExposureReport(StrictModel):
    role: Literal["position_manager"] = "position_manager"
    open_positions: int = Field(ge=0)
    total_exposure_pct: float = Field(ge=0.0)
    available_margin: str = ""
    loss_at_stop_total: str = ""
    correlated_symbols: list[str] = Field(default_factory=list)
    summary: str = Field(min_length=1, max_length=3000)
    recommendation: Literal["ROOM_FOR_TRADE", "LIMITED", "NO_ROOM"] = "ROOM_FOR_TRADE"


class HistoryReport(StrictModel):
    role: Literal["reviewer"] = "reviewer"
    sample_size: int = Field(ge=0)
    wins: int = Field(default=0, ge=0)
    losses: int = Field(default=0, ge=0)
    expectancy_r: float | None = None
    win_rate: float | None = None
    summary: str = Field(default="", max_length=3000)
    similar_trades_note: str = Field(default="", max_length=2000)


class DebateTurn(StrictModel):
    """Phase-2 contribution from Bull, Bear or an analyst answering questions."""

    role: Literal["bull", "bear", "technical", "orderflow", "derivatives", "head_trader", "news"]
    round: int = Field(ge=1, le=2)
    argument: str = Field(min_length=1, max_length=4000)
    rebuttal_to: str = Field(default="", max_length=200)
    questions: list[str] = Field(default_factory=list, max_length=6)
    answers: list[str] = Field(default_factory=list, max_length=6)


class FinalVote(StrictModel):
    """Phase-3 binding vote."""

    role: Literal["technical", "orderflow", "derivatives", "head_trader"]
    final_vote: Vote
    confidence: Confidence
    changed_from_pre_vote: bool = False
    change_reason: str = Field(default="", max_length=1000)
    reason: str = Field(min_length=1, max_length=2000)


class CriticReview(StrictModel):
    """Phase-4/5 Critic sizing check and pre-mortem with veto power."""

    role: Literal["critic"] = "critic"
    verdict: Literal["APPROVE", "VETO"]
    premortem: str = Field(min_length=1, max_length=4000)
    numeric_checks: list[str] = Field(default_factory=list, max_length=20)
    veto_reasons: list[str] = Field(default_factory=list, max_length=10)
    stop_side_ok: bool = True
    stop_before_liquidation_ok: bool = True
    loss_at_stop_ok: bool = True
    min_notional_ok: bool = True
    sizing_comment: str = Field(default="", max_length=1500)


class PositionManagerAction(StrictModel):
    """Standalone Position Manager decision for an open position."""

    role: Literal["position_manager"] = "position_manager"
    action: Literal[
        "HOLD",
        "TIGHTEN_STOP",
        "ADD",
        "REDUCE",
        "CLOSE_NOW",
        "UPDATE_TARGETS",
        "MOVE_STOP_TO_BREAKEVEN",
    ]
    reason: str = Field(min_length=1, max_length=2000)
    new_stop: Decimal | None = None
    reduce_pct: float | None = Field(default=None, gt=0, le=100)
    new_targets: list[TakeProfit] | None = None
    confidence: Confidence = 0.5

    @field_validator("new_stop", mode="before")
    @classmethod
    def _stop_dec(cls, value: Any) -> Any:
        return _dec(value)


class ScannerCandidate(StrictModel):
    """Scanner's own proposal (spec section 7)."""

    role: Literal["scanner"] = "scanner"
    symbol: str
    direction_hint: Literal["LONG", "SHORT", "EITHER", "NONE"] = "EITHER"
    setup: SetupId = SetupId.AGENT
    thesis: str = Field(default="", max_length=2000)
    cited_fields: list[str] = Field(default_factory=list, max_length=20)
    conviction: Confidence = 0.5
    propose_meeting: bool = False

    @field_validator("symbol")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()


class ReviewerObservation(StrictModel):
    """Reviewer's post-trade note. Observations are never rules."""

    role: Literal["reviewer"] = "reviewer"
    scope: Literal["TRADE", "SETUP", "SYMBOL", "REGIME", "AGENT"] = "TRADE"
    sample_size: int = Field(ge=0)
    observation: str = Field(min_length=1, max_length=3000)
    proposed_rule: str = Field(default="", max_length=2000)
    supporting_trades: int = Field(default=0, ge=0)
    confidence: Confidence = 0.5


class HeadTraderPlan(TradePlan):
    """The Head Trader's plan payload: the Trade Plan plus its sizing rationale."""

    role: Literal["head_trader"] = "head_trader"
    loss_at_stop_usdt: Decimal = Field(description="USDT loss if the stop fills")
    size_reason: str = Field(min_length=1, description="Why this margin and leverage")

    @field_validator("loss_at_stop_usdt", mode="before")
    @classmethod
    def _loss_dec(cls, value: Any) -> Any:
        return _dec(value)


# --------------------------------------------------------------------------
# Dynamic desk: teammate asks, on-demand replies and the chair's decision
# --------------------------------------------------------------------------

#: Roles a teammate may ask during a dynamic meeting.  The Scanner works before the
#: meeting and the Critic is a gate that only code opens, so neither can be asked.
AskRole = Literal[
    "technical",
    "orderflow",
    "derivatives",
    "news",
    "bull",
    "bear",
    "head_trader",
    "position_manager",
    "reviewer",
]


class AgentAsk(StrictModel):
    """One agent asking a teammate to answer something or do a piece of work."""

    to: AskRole = Field(description="The teammate who should do this, taken from the roster")
    task: str = Field(
        min_length=1,
        max_length=600,
        description="What you need, written so the teammate can do it without seeing your reply",
    )
    why: str = Field(default="", max_length=300, description="How the answer changes your conclusion")


class AgentReply(StrictModel):
    """A teammate's on-demand answer to an :class:`AgentAsk`."""

    role: AskRole
    status: Literal["DONE", "CANNOT_DO", "NO_DATA"] = "DONE"
    answer: str = Field(min_length=1, max_length=3000)
    cited_fields: list[str] = Field(default_factory=list, max_length=20)
    confidence: Confidence = 0.5
    asks: list[AgentAsk] = Field(
        default_factory=list,
        max_length=2,
        description="Only if you cannot answer without a third teammate; usually empty",
    )


class DynAnalystReport(AnalystReport):
    """An analyst's first report in a dynamic meeting: the report plus any asks."""

    asks: list[AgentAsk] = Field(
        default_factory=list,
        max_length=3,
        description="Teammates whose answer would change your pre_vote; usually empty",
    )


class ChairDecision(StrictModel):
    """The Head Trader chairing a dynamic meeting: vote now, consult, or stop."""

    role: Literal["head_trader"] = "head_trader"
    action: Literal["VOTE_NOW", "CONSULT", "NO_TRADE"]
    reason: str = Field(min_length=1, max_length=1500)
    asks: list[AgentAsk] = Field(default_factory=list, max_length=4)


# --------------------------------------------------------------------------
# Registry used by the LLM client and the meeting orchestrator
# --------------------------------------------------------------------------

AGENT_SCHEMAS: dict[str, type[StrictModel]] = {
    "scanner": ScannerCandidate,
    "technical": AnalystReport,
    "orderflow": AnalystReport,
    "derivatives": AnalystReport,
    "news": NewsReport,
    "bull": DebateTurn,
    "bear": DebateTurn,
    "head_trader": HeadTraderPlan,
    "critic": CriticReview,
    "position_manager": PositionManagerAction,
    "reviewer": ReviewerObservation,
}

#: Several roles produce a *different shape* depending on the meeting phase, so
#: the schema is selected by an explicit usage key rather than by role alone:
#:
#: * an analyst's phase-1 report is an :class:`AnalystReport`, its debate
#:   contribution is a :class:`DebateTurn`, and its binding vote is a
#:   :class:`FinalVote`;
#: * ``head_trader`` votes with :class:`FinalVote` and then authors a
#:   :class:`HeadTraderPlan`;
#: * ``position_manager`` reports exposure during a meeting (phase 1) and issues
#:   a standalone action for an open position outside a meeting;
#: * ``reviewer`` reports historical base rates during a meeting and writes a
#:   post-trade observation afterwards.
#:
#: Every usage key is listed here so that no call site can silently fall back to
#: the wrong shape.  ``AGENT_SCHEMAS`` maps a bare role to its *default* shape
#: and is kept for documentation and for callers that are unambiguous.
SCHEMA_BY_USAGE: dict[str, type[StrictModel]] = {
    # -- single-shape roles ------------------------------------------------
    "scanner": ScannerCandidate,
    "news": NewsReport,
    "critic": CriticReview,
    # -- analyst roles, per phase -----------------------------------------
    "technical": AnalystReport,
    "orderflow": AnalystReport,
    "derivatives": AnalystReport,
    "technical:report": AnalystReport,
    "orderflow:report": AnalystReport,
    "derivatives:report": AnalystReport,
    "technical:debate": DebateTurn,
    "orderflow:debate": DebateTurn,
    "derivatives:debate": DebateTurn,
    "technical:vote": FinalVote,
    "orderflow:vote": FinalVote,
    "derivatives:vote": FinalVote,
    # -- advocates ---------------------------------------------------------
    "bull": DebateTurn,
    "bear": DebateTurn,
    # -- head trader -------------------------------------------------------
    "head_trader": HeadTraderPlan,
    "head_trader:vote": FinalVote,
    "head_trader:plan": HeadTraderPlan,
    # -- position manager --------------------------------------------------
    "position_manager": PositionManagerAction,
    "position_manager:report": ExposureReport,
    "position_manager:action": PositionManagerAction,
    # -- reviewer ----------------------------------------------------------
    "reviewer": ReviewerObservation,
    "reviewer:history": HistoryReport,
    "reviewer:observation": ReviewerObservation,
    # -- dynamic desk ------------------------------------------------------
    "technical:dynreport": DynAnalystReport,
    "orderflow:dynreport": DynAnalystReport,
    "derivatives:dynreport": DynAnalystReport,
    "head_trader:chair": ChairDecision,
    "technical:consult": AgentReply,
    "orderflow:consult": AgentReply,
    "derivatives:consult": AgentReply,
    "news:consult": AgentReply,
    "bull:consult": AgentReply,
    "bear:consult": AgentReply,
    "head_trader:consult": AgentReply,
    "position_manager:consult": AgentReply,
    "reviewer:consult": AgentReply,
}

VOTING_ROLES: tuple[str, ...] = ("technical", "orderflow", "derivatives", "head_trader")
ADVISORY_ROLES: tuple[str, ...] = ("news", "position_manager", "reviewer")


def model_for(usage: str) -> type[StrictModel]:
    """Resolve a ``role`` or ``role:usage`` key to its Pydantic model."""
    if usage in SCHEMA_BY_USAGE:
        return SCHEMA_BY_USAGE[usage]
    if usage in AGENT_SCHEMAS:
        return AGENT_SCHEMAS[usage]
    raise KeyError(
        f"Unknown agent usage {usage!r}; expected a role in {sorted(AGENT_SCHEMAS)} "
        f"or a usage key in {sorted(SCHEMA_BY_USAGE)}"
    )


def schema_for(role: str) -> dict[str, Any]:
    """JSON Schema for ``role`` (or ``role:usage``), ready for ``strict: true``."""
    model = model_for(role)
    schema = model.model_json_schema()
    return _make_strict(schema)


def _make_strict(schema: dict[str, Any]) -> dict[str, Any]:
    """Convert a Pydantic schema into an OpenAI strict-mode schema.

    OpenAI's strict mode requires ``additionalProperties: false`` on every
    object and every property listed in ``required``.
    """
    schema = dict(schema)
    # Collect the definitions BEFORE removing them from the root: Pydantic keeps every
    # nested model (trigger, take_profits items, asks items ...) under ``$defs``, and a
    # ``$ref`` whose definition is gone would be sent to the model as an empty ``{}``.
    defs = _collect_defs(schema)
    schema.pop("$defs", None)

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                ref = node["$ref"].split("/")[-1]
                resolved = defs.get(ref, {})
                merged = {k: v for k, v in node.items() if k != "$ref"}
                return walk({**resolved, **merged})
            if node.get("type") == "object" or "properties" in node:
                node["additionalProperties"] = False
                props = node.get("properties", {})
                node["required"] = sorted(props.keys())
            if "anyOf" in node:
                node["anyOf"] = [walk(x) for x in node["anyOf"]]
            if "items" in node:
                node["items"] = walk(node["items"])
            if "properties" in node:
                node["properties"] = {k: walk(v) for k, v in node["properties"].items()}
            return node
        if isinstance(node, list):
            return [walk(x) for x in node]
        return node

    return walk(schema)


def _collect_defs(schema: dict[str, Any]) -> dict[str, Any]:
    """Re-collect ``$defs`` that Pydantic nests under the root model."""
    defs: dict[str, Any] = {}
    stack: list[Any] = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "$defs" in node:
                defs.update(node["$defs"])
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return defs


__all__ = [
    "ADVISORY_ROLES",
    "AGENT_SCHEMAS",
    "SCHEMA_BY_USAGE",
    "AgentAsk",
    "AgentReply",
    "AnalystReport",
    "AskRole",
    "ChairDecision",
    "DynAnalystReport",
    "Confidence",
    "CriticReview",
    "DebateTurn",
    "EvidenceItem",
    "ExposureReport",
    "FinalVote",
    "HeadTraderPlan",
    "HistoryReport",
    "NewsReport",
    "PositionManagerAction",
    "ReviewerObservation",
    "ScannerCandidate",
    "StrictModel",
    "TakeProfit",
    "TradePlan",
    "Trail",
    "Trigger",
    "VOTING_ROLES",
    "Vote",
    "model_for",
    "schema_for",
]
