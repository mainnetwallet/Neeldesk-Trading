"""The trade meeting orchestrator.

Implements the five-stage protocol from ``AGENTS.md`` section 3 exactly:

1. **Independent reports and pre-votes** — analysts, News, Position Manager and
   Reviewer run in parallel and cannot see each other.
2. **Discussion** — Bull and Bear steel-man both sides; the Head Trader asks
   questions; analysts reply.  Maximum two rounds, to avoid groupthink.
3. **Final vote** — Technical, Order-flow, Derivatives and Head Trader each cast
   a binding vote, with every pre-vote→final-vote change recorded.
4. **Decision** — at least 3 of 4 in one direction **including the Head Trader**;
   the Head Trader then authors the plan with `margin_pct`, leverage, the stop,
   the targets and the exact loss at the stop.
5. **Pre-mortem** — the Critic verifies every number and may veto; one revision
   is allowed and a second veto ends the meeting as NO_TRADE.

Fail-closed rules (spec section 7.1 and 16):

* a missing voter, a missing Head Trader or a missing Critic means NO_TRADE;
* a configured-but-failing news provider means NO_TRADE (no provider is fine);
* a missed deadline means NO_TRADE;
* the plan is re-validated against live price, the entry zone, the spread and data
  age before it is accepted; a stale plan expires.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

from neeldesk.agents.activity import AgentActivityTracker
from neeldesk.agents.llm import LLMError, LLMUnavailable, OpenAIClient
from neeldesk.agents.policy import LIVE, PAPER, MeetingPolicy, abstentions
from neeldesk.agents.prompts import PROMPT_VERSION, build_system_prompt
from neeldesk.agents.schemas import (
    AGENT_SCHEMAS,
    AnalystReport,
    CriticReview,
    DebateTurn,
    ExposureReport,
    FinalVote,
    HeadTraderPlan,
    HistoryReport,
    NewsReport,
    StrictModel,
    TradePlan,
    VOTING_ROLES,
    model_for,
    schema_for,
)
from neeldesk.agents.session import AgentSession, RetryPolicy
from neeldesk.config import Direction
from neeldesk.execution.validator import OrderValidator, RejectCode, ValidationResult
from neeldesk.money import to_decimal

logger = logging.getLogger("neeldesk.agents.meeting")


class MeetingStatus(str, Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    NO_TRADE = "NO_TRADE"
    REJECTED = "REJECTED"
    TIMED_OUT = "TIMED_OUT"
    FAILED = "FAILED"
    INVALIDATED = "INVALIDATED"


class MeetingPhase(str, Enum):
    REPORTS = "REPORTS"
    DISCUSSION = "DISCUSSION"
    VOTE = "VOTE"
    PLAN = "PLAN"
    PREMORTEM = "PREMORTEM"
    #: A teammate was asked something on demand (dynamic meetings).
    CONSULT = "CONSULT"
    DONE = "DONE"


@dataclass(slots=True)
class TranscriptEntry:
    """One line of the shared meeting transcript."""

    seq: int
    role: str
    phase: str
    round_no: int
    at: datetime
    summary: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "role": self.role,
            "phase": self.phase,
            "round": self.round_no,
            "at": self.at.isoformat(),
            "summary": self.summary,
            "payload": self.payload,
        }


@dataclass(slots=True)
class MeetingRequest:
    """Everything the meeting needs to start."""

    meeting_id: str
    decision_id: str
    symbol: str
    setup: str
    regime: str
    trigger_kind: str
    trigger_timeframe: str
    trigger_candle_open: datetime | None
    context: dict[str, Any]
    deadline_at: datetime
    #: Nearest-trigger priority for the model queue.
    priority: float = 0.0
    chart_image: str | None = None
    #: ``LIVE`` whenever the LIVE book could take the plan.  The default is the strict one.
    trading_mode: str = LIVE


@dataclass(slots=True)
class MeetingOutcome:
    """The result of a meeting."""

    meeting_id: str
    decision_id: str
    status: MeetingStatus
    decision: str = "NO_TRADE"
    reason: str = ""
    plan: TradePlan | None = None
    validation: ValidationResult | None = None
    votes: list[dict[str, Any]] = field(default_factory=list)
    pre_votes: list[dict[str, Any]] = field(default_factory=list)
    transcript: list[TranscriptEntry] = field(default_factory=list)
    critic_verdict: str | None = None
    critic_premortem: str = ""
    revisions: int = 0
    news_status: str = "UNKNOWN"
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal = Decimal("0")
    elapsed_seconds: float = 0.0
    error: str | None = None
    #: Model calls this meeting made (dynamic meetings count every one).
    llm_calls: int = 0
    #: Steps the meeting skipped because they could not change the outcome.
    skipped: list[str] = field(default_factory=list)
    trading_mode: str = LIVE
    #: Set when the exploratory PAPER policy was used: code never places this plan on LIVE.
    paper_only: bool = False

    @property
    def produced_plan(self) -> bool:
        return self.status is MeetingStatus.COMPLETED and self.plan is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "meeting_id": self.meeting_id,
            "decision_id": self.decision_id,
            "status": self.status.value,
            "decision": self.decision,
            "reason": self.reason,
            "plan": self.plan.to_dict() if self.plan else None,
            "validation": self.validation.to_dict() if self.validation else None,
            "votes": self.votes,
            "pre_votes": self.pre_votes,
            "transcript": [t.to_dict() for t in self.transcript],
            "critic_verdict": self.critic_verdict,
            "critic_premortem": self.critic_premortem,
            "revisions": self.revisions,
            "news_status": self.news_status,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": str(self.cost_usd),
            "elapsed_seconds": self.elapsed_seconds,
            "error": self.error,
            "llm_calls": self.llm_calls,
            "skipped": list(self.skipped),
            "trading_mode": self.trading_mode,
            "paper_only": self.paper_only,
        }


class MeetingRunner:
    """Runs one trade meeting end to end."""

    def __init__(
        self,
        client: OpenAIClient,
        *,
        validator: OrderValidator | None = None,
        max_debate_rounds: int = 2,
        min_voters: int = 3,
        news_provider_configured: bool = False,
        activity: AgentActivityTracker | None = None,
        retry_policy: RetryPolicy | None = None,
        paper_policy: str = "strict",
        paper_min_voters: int = 2,
    ) -> None:
        self.client = client
        #: Optional live "who is doing what" feed for the dashboard's Agents page.
        self.activity = activity
        #: How hard a failed agent call is retried, and how much each agent remembers.
        self.retry_policy = retry_policy or RetryPolicy()
        #: One conversation per (meeting, agent); an agent keeps its context across
        #: every stage it takes part in.  Sessions never cross agents, so the Stage 1
        #: isolation rule still holds.
        self._sessions: dict[tuple[str, str], AgentSession] = {}
        #: Per-meeting state.  Meetings run concurrently on one coordinator, so the symbol
        #: and the transcript counter must be keyed by meeting id; a single shared
        #: attribute made one meeting's activity appear under another meeting's symbol.
        self._symbols: dict[str, str] = {}
        self._seqs: dict[str, int] = {}
        self.validator = validator or OrderValidator()
        self.max_debate_rounds = max(1, min(int(max_debate_rounds), 2))
        self.min_voters = min(4, max(1, int(min_voters)))
        self.paper_explore = paper_policy == "explore"
        self.paper_min_voters = min(self.min_voters, max(2, int(paper_min_voters)))
        #: meeting id -> the rules that meeting runs under.
        self._policies: dict[str, MeetingPolicy] = {}
        self.news_provider_configured = news_provider_configured

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    async def run(self, request: MeetingRequest) -> MeetingOutcome:
        started = time.monotonic()
        outcome = MeetingOutcome(
            meeting_id=request.meeting_id,
            decision_id=request.decision_id,
            status=MeetingStatus.RUNNING,
        )
        self._seqs[request.meeting_id] = 0
        self._symbols[request.meeting_id] = request.symbol
        policy = self._build_policy(request)
        self._policies[request.meeting_id] = policy
        outcome.trading_mode = policy.mode
        outcome.paper_only = policy.exploratory
        try:
            await self._run_stages(request, outcome)
        except asyncio.TimeoutError:
            outcome.status = MeetingStatus.TIMED_OUT
            outcome.reason = "the meeting exceeded its deadline and produced no plan"
            logger.warning("Meeting %s timed out", request.meeting_id)
        except LLMUnavailable as exc:
            outcome.status = MeetingStatus.FAILED
            outcome.reason = f"the model was unavailable: {exc}"
        except LLMError as exc:
            outcome.status = MeetingStatus.FAILED
            outcome.reason = f"a model call failed: {exc}"
        except Exception as exc:  # pragma: no cover - defensive
            outcome.status = MeetingStatus.FAILED
            outcome.reason = f"unexpected meeting failure: {type(exc).__name__}: {exc}"
            logger.exception("Meeting %s failed unexpectedly", request.meeting_id)
        finally:
            outcome.elapsed_seconds = round(time.monotonic() - started, 2)
            if outcome.status is MeetingStatus.RUNNING:
                outcome.status = MeetingStatus.COMPLETED
            # The agents' memory belongs to this meeting only.
            for key in [k for k in self._sessions if k[0] == request.meeting_id]:
                del self._sessions[key]
            self._symbols.pop(request.meeting_id, None)
            self._seqs.pop(request.meeting_id, None)
            self._policies.pop(request.meeting_id, None)
        return outcome

    def _build_policy(self, request: MeetingRequest) -> MeetingPolicy:
        """Decide the rules for this meeting.  Anything that is not clearly PAPER is LIVE."""
        mode = PAPER if request.trading_mode == PAPER else LIVE
        exploratory = mode == PAPER and self.paper_explore
        return MeetingPolicy(
            mode=mode,
            exploratory=exploratory,
            quorum=self.paper_min_voters if exploratory else self.min_voters,
            abstaining=frozenset(abstentions(request.context)) if exploratory else frozenset(),
        )

    def _quorum(self, meeting_id: str) -> int:
        policy = self._policies.get(meeting_id)
        return policy.quorum if policy else self.min_voters

    def _abstaining(self, meeting_id: str) -> frozenset[str]:
        policy = self._policies.get(meeting_id)
        return policy.abstaining if policy else frozenset()

    def _record_abstentions(self, request: MeetingRequest, outcome: MeetingOutcome) -> None:
        reasons = abstentions(request.context)
        for role in sorted(self._abstaining(request.meeting_id)):
            text = f"abstains: {reasons.get(role, 'no data')}"
            self._add(outcome, role, MeetingPhase.REPORTS, 0, text, {"abstained": True})
            outcome.skipped.append(f"{role} {text}")

    # ------------------------------------------------------------------
    # Stages
    # ------------------------------------------------------------------

    async def _run_stages(self, request: MeetingRequest, outcome: MeetingOutcome) -> None:
        # Deadline handling (spec section 5): a meeting that misses its deadline
        # produces no plan.  A deadline that has *already* passed is therefore an
        # immediate timeout — it must never be clamped to a small positive value
        # and allowed to run, because the resulting plan would be based on a
        # trigger that fired before the meeting even started.
        remaining = (request.deadline_at - datetime.now(tz=UTC)).total_seconds()
        if remaining <= 0:
            outcome.status = MeetingStatus.TIMED_OUT
            outcome.reason = (
                "the meeting deadline had already passed before it started; no plan is produced"
            )
            self._add(
                outcome,
                "code",
                MeetingPhase.REPORTS,
                0,
                "deadline already passed at start; the meeting produced no plan",
            )
            return
        timeout = remaining

        async def stages() -> None:
            # -- Stage 1: independent reports ---------------------------
            reports = await self._stage_reports(request, outcome)
            if reports is None:
                return
            analysts, news, exposure, history = reports

            if news is not None and news.data_status == "PROVIDER_ERROR":
                outcome.status = MeetingStatus.REJECTED
                outcome.reason = (
                    "the news provider is configured but failing; the desk fails closed "
                    "rather than trading without known event risk"
                )
                return
            if news is not None and news.event_block:
                outcome.status = MeetingStatus.REJECTED
                outcome.decision = "NO_TRADE"
                outcome.reason = f"blocked by event risk: {news.block_reason or 'unspecified'}"
                return

            # -- Stage 2: debate ---------------------------------------
            debate = await self._stage_debate(request, outcome, analysts, history)

            # -- Stage 3: final votes ----------------------------------
            votes, head_vote = await self._stage_votes(request, outcome, analysts, debate)
            if votes is None:
                return

            quorum = self._quorum(request.meeting_id)
            decision = self._tally(votes, head_vote, quorum)
            outcome.votes = [v.model_dump(mode="json") for v in votes]
            outcome.decision = decision
            if decision == "NO_TRADE":
                outcome.status = MeetingStatus.NO_TRADE
                outcome.reason = self._no_trade_reason(votes, head_vote, quorum)
                self._add(
                    outcome,
                    "code",
                    MeetingPhase.VOTE,
                    0,
                    f"quorum not reached: {outcome.reason}",
                    {"votes": {v.role: v.final_vote for v in votes}},
                )
                return

            # -- Stage 4: plan -----------------------------------------
            plan = await self._stage_plan(request, outcome, decision, analysts, exposure)
            if plan is None:
                return

            # -- Stage 5: pre-mortem with one revision ------------------
            approved = await self._stage_premortem(request, outcome, plan)
            if not approved:
                # ``_stage_premortem`` already sets the specific status: FAILED
                # when the Critic never responded, REJECTED when it vetoed or when
                # deterministic validation refused the plan.  Only fall back to
                # REJECTED if nothing more specific was recorded, so an operator
                # can tell "the desk said no" from "the desk could not decide".
                if outcome.status is MeetingStatus.RUNNING:
                    outcome.status = MeetingStatus.REJECTED
                outcome.plan = None
                return
            outcome.plan = plan
            outcome.status = MeetingStatus.COMPLETED

        try:
            await asyncio.wait_for(stages(), timeout=timeout)
        except asyncio.TimeoutError:
            raise

    # -- Stage 1 -------------------------------------------------------

    async def _stage_reports(
        self, request: MeetingRequest, outcome: MeetingOutcome
    ) -> tuple[dict[str, AnalystReport], NewsReport | None, ExposureReport | None, HistoryReport | None] | None:
        context_json = json.dumps(request.context, indent=1, default=str)[:120000]
        images = [request.chart_image] if request.chart_image else []
        shared = (
            f"MEETING {request.meeting_id}\n"
            f"SYMBOL {request.symbol}\nSETUP {request.setup}\nREGIME {request.regime}\n"
            f"TRIGGER {request.trigger_kind} on {request.trigger_timeframe}\n"
            f"CANDLE {request.trigger_candle_open.isoformat() if request.trigger_candle_open else 'n/a'}\n\n"
            f"CONTEXT PACKAGE:\n{context_json}"
        )

        # ``position_manager`` and ``reviewer`` have a distinct meeting-time
        # output shape from their standalone one, so the usage key selects the
        # schema while ``role`` still names the agent in the transcript.
        usages = {
            "technical": "technical",
            "orderflow": "orderflow",
            "derivatives": "derivatives",
            "news": "news",
            "position_manager": "position_manager:report",
            "reviewer": "reviewer:history",
        }
        abstaining = self._abstaining(request.meeting_id)
        self._record_abstentions(request, outcome)
        analyst_roles = [r for r in ("technical", "orderflow", "derivatives") if r not in abstaining]
        usages = {role: usage for role, usage in usages.items() if role not in abstaining}
        tasks = {
            role: asyncio.create_task(
                self._call(
                    role=role,
                    usage=usage,
                    meeting_id=request.meeting_id,
                    user=shared,
                    priority=request.priority,
                    images=images if role in {"technical", "orderflow"} else None,
                    timeout_seconds=_remaining(request.deadline_at),
                )
            )
            for role, usage in usages.items()
        }
        results: dict[str, Any] = {}
        for role, task in tasks.items():
            try:
                results[role] = await task
            except Exception as exc:
                results[role] = exc
                logger.warning("Report for %s failed: %s", role, exc)

        analysts: dict[str, AnalystReport] = {}
        for role in ("technical", "orderflow", "derivatives"):
            value = results.get(role)
            if isinstance(value, AnalystReport):
                analysts[role] = value
                outcome.pre_votes.append(
                    {
                        "role": role,
                        "direction": value.pre_vote,
                        "confidence": value.confidence,
                        "summary": value.summary,
                    }
                )
                self._add(
                    outcome,
                    role,
                    MeetingPhase.REPORTS,
                    0,
                    value.summary,
                    {
                        "pre_vote": value.pre_vote,
                        "confidence": value.confidence,
                        "cited_fields": value.cited_fields,
                        "invalidation": value.invalidation,
                    },
                )

        # Missing analyst -> no new plan (fail closed).
        if len(analysts) < len(analyst_roles):
            outcome.status = MeetingStatus.FAILED
            missing = [r for r in analyst_roles if r not in analysts]
            outcome.reason = f"missing analyst report(s): {', '.join(missing)}"
            return None

        news: NewsReport | None = None
        value = results.get("news")
        if isinstance(value, NewsReport):
            news = value
        elif self.news_provider_configured:
            news = NewsReport(
                data_status="PROVIDER_ERROR",
                summary="the news provider is configured but the analyst call failed",
                event_block=False,
                block_reason="news analyst failure",
            )
        else:
            news = NewsReport(
                data_status="NO_PROVIDER",
                summary="no news provider is configured",
                event_block=False,
                block_reason="",
            )
        outcome.news_status = news.data_status
        self._add(
            outcome,
            "news",
            MeetingPhase.REPORTS,
            0,
            news.summary or f"no data ({news.data_status})",
            {"data_status": news.data_status, "event_block": news.event_block, "impact": news.impact},
        )

        exposure: ExposureReport | None = None
        if isinstance(results.get("position_manager"), ExposureReport):
            exposure = results["position_manager"]
            self._add(
                outcome,
                "position_manager",
                MeetingPhase.REPORTS,
                0,
                exposure.summary,
                {
                    "open_positions": exposure.open_positions,
                    "total_exposure_pct": exposure.total_exposure_pct,
                    "recommendation": exposure.recommendation,
                },
            )

        history: HistoryReport | None = None
        if isinstance(results.get("reviewer"), HistoryReport):
            history = results["reviewer"]
            self._add(
                outcome,
                "reviewer",
                MeetingPhase.REPORTS,
                0,
                history.summary or ("no history" if history.sample_size == 0 else "history available"),
                {"sample_size": history.sample_size, "expectancy_r": history.expectancy_r},
            )
        return analysts, news, exposure, history

    # -- Stage 2 -------------------------------------------------------

    async def _stage_debate(
        self,
        request: MeetingRequest,
        outcome: MeetingOutcome,
        analysts: dict[str, AnalystReport],
        history: HistoryReport | None,
    ) -> list[DebateTurn]:
        consensus = _consensus_hint(analysts)
        transcript_so_far = json.dumps(
            [t.to_dict() for t in outcome.transcript if t.phase == MeetingPhase.REPORTS.value],
            default=str,
        )[:60000]
        turns: list[DebateTurn] = []
        for round_no in range(1, self.max_debate_rounds + 1):
            base = (
                f"MEETING {request.meeting_id} • {request.symbol} • {request.setup} • {request.regime}\n"
                f"Analyst pre-vote lean: {consensus}\n"
                f"Earlier transcript:\n{transcript_so_far}\n"
            )
            if round_no == 1:
                prompts = {
                    "bull": base + "Build the strongest LONG case and attack the SHORT case.",
                    "bear": base + "Build the strongest SHORT case and attack the LONG case.",
                }
            else:
                prompts = {}
                for role in ("bull", "bear"):
                    prior = next((t for t in turns if t.role == role), None)
                    if prior is not None:
                        prompts[role] = (
                            base
                            + f"Your previous argument:\n{prior.argument}\n\n"
                            + "Rebuttal round: answer the strongest opposing point, then refine "
                            + "or withdraw your case if the data does not support it."
                        )
                for role in ("technical", "orderflow", "derivatives"):
                    if role in self._abstaining(request.meeting_id):
                        continue
                    prior = next((t for t in turns if t.role == role), None)
                    prompts[role] = (
                        base
                        + "Answer the Bull and Bear rebuttals. Concede what is right, defend what "
                        + "the data supports, and state clearly whether your view has changed."
                    )
                    if prior is not None:
                        prompts[role] += f"\n\nYour earlier contribution:\n{prior.argument}"

            tasks = {
                role: asyncio.create_task(
                    self._call(
                        role=role,
                        usage=f"{role}:debate" if role in {"technical", "orderflow", "derivatives"} else role,
                        meeting_id=request.meeting_id,
                        user=prompt,
                        priority=request.priority,
                        timeout_seconds=_remaining(request.deadline_at),
                        round_no=round_no,
                    )
                )
                for role, prompt in prompts.items()
            }
            round_turns: list[DebateTurn] = []
            for role, task in tasks.items():
                try:
                    value = await task
                except Exception as exc:
                    logger.warning("Debate turn for %s failed in round %d: %s", role, round_no, exc)
                    continue
                if isinstance(value, DebateTurn):
                    round_turns.append(value)
                    self._add(
                        outcome,
                        role,
                        MeetingPhase.DISCUSSION,
                        round_no,
                        value.argument[:600],
                        {"rebuttal_to": value.rebuttal_to, "questions": value.questions},
                    )
            turns.extend(round_turns)
            if round_no == 1 and round_turns:
                transcript_so_far = json.dumps(
                    [t.to_dict() for t in outcome.transcript], default=str
                )[:90000]
            if not round_turns:
                break
        return turns

    # -- Stage 3 -------------------------------------------------------

    async def _stage_votes(
        self,
        request: MeetingRequest,
        outcome: MeetingOutcome,
        analysts: dict[str, AnalystReport],
        debate: list[DebateTurn],
    ) -> tuple[list[FinalVote] | None, FinalVote | None]:
        transcript = json.dumps([t.to_dict() for t in outcome.transcript], default=str)[:90000]
        tasks: dict[str, Any] = {}
        voters = [r for r in VOTING_ROLES if r not in self._abstaining(request.meeting_id)]
        for role in voters:
            pre = analysts.get(role)
            prompt = (
                f"MEETING {request.meeting_id} • {request.symbol}\n"
                f"Your phase-1 pre-vote: {pre.pre_vote if pre else 'none'} "
                f"(confidence {pre.confidence if pre else 'n/a'})\n\n"
                f"Full transcript:\n{transcript}\n\n"
                "Cast your final binding vote. If it differs from your pre-vote, set "
                "changed_from_pre_vote to true and explain the change concisely."
            )
            tasks[role] = asyncio.create_task(
                self._call(
                    role=role,
                    usage=f"{role}:vote",
                    meeting_id=request.meeting_id,
                    user=prompt,
                    priority=request.priority,
                    timeout_seconds=_remaining(request.deadline_at),
                )
            )
        votes: list[FinalVote] = []
        for role, task in tasks.items():
            try:
                value = await task
            except Exception as exc:
                logger.warning("Final vote for %s failed: %s", role, exc)
                continue
            if isinstance(value, FinalVote):
                votes.append(value)
                self._add(
                    outcome,
                    role,
                    MeetingPhase.VOTE,
                    0,
                    value.reason,
                    {
                        "final_vote": value.final_vote,
                        "confidence": value.confidence,
                        "changed_from_pre_vote": value.changed_from_pre_vote,
                    },
                )

        # Fail closed: a missing voter means no trade (spec section 7.1).
        #
        # This is stricter than "the quorum was reached with whoever replied".
        # All four voters must *respond*; the 3-of-4 rule then governs agreement
        # among them.  Allowing three replies to constitute a quorum would let an
        # unreachable analyst silently become an abstention, which is exactly the
        # failure mode the spec closes off.
        missing = [role for role in voters if role not in {v.role for v in votes}]
        if missing:
            outcome.status = MeetingStatus.FAILED
            outcome.reason = (
                f"voter(s) {', '.join(missing)} returned no vote; "
                "a missing voter means no new plan"
            )
            return None, None
        head_vote = next((v for v in votes if v.role == "head_trader"), None)
        if head_vote is None:
            outcome.status = MeetingStatus.FAILED
            outcome.reason = "the Head Trader did not return a vote; no new plan"
            return None, None
        return votes, head_vote

    def _tally(self, votes: list[FinalVote], head_vote: FinalVote, quorum: int | None = None) -> str:
        """``quorum`` voters (LIVE: 3 of 4) on the Head Trader's side, and more than oppose it."""
        counts: dict[str, int] = {"LONG": 0, "SHORT": 0, "NO_TRADE": 0}
        for vote in votes:
            counts[vote.final_vote] = counts.get(vote.final_vote, 0) + 1
        if head_vote.final_vote == "NO_TRADE":
            return "NO_TRADE"
        direction = head_vote.final_vote
        opposing = counts.get("SHORT" if direction == "LONG" else "LONG", 0)
        agreeing = counts.get(direction, 0)
        if agreeing < (quorum or self.min_voters) or agreeing <= opposing:
            return "NO_TRADE"
        return direction

    @staticmethod
    def _no_trade_reason(votes: list[FinalVote], head_vote: FinalVote, quorum: int = 3) -> str:
        counts: dict[str, int] = {"LONG": 0, "SHORT": 0, "NO_TRADE": 0}
        for vote in votes:
            counts[vote.final_vote] = counts.get(vote.final_vote, 0) + 1
        if head_vote.final_vote == "NO_TRADE":
            return f"the Head Trader voted NO_TRADE ({head_vote.reason[:200]})"
        return (
            f"no direction reached {quorum} of {len(votes)} including the Head Trader "
            f"(LONG {counts.get('LONG', 0)}, SHORT {counts.get('SHORT', 0)}, "
            f"NO_TRADE {counts.get('NO_TRADE', 0)})"
        )

    # -- Stage 4 -------------------------------------------------------

    async def _stage_plan(
        self,
        request: MeetingRequest,
        outcome: MeetingOutcome,
        side: str,
        analysts: dict[str, AnalystReport],
        exposure: ExposureReport | None,
    ) -> TradePlan | None:
        transcript = json.dumps([t.to_dict() for t in outcome.transcript], default=str)[:100000]
        context_json = json.dumps(request.context, indent=1, default=str)[:100000]
        prompt = (
            f"MEETING {request.meeting_id} • {request.symbol} • {request.setup} • {request.regime}\n"
            f"The desk voted {side}. Author the Trade Plan for a {side}.\n\n"
            f"CONTEXT PACKAGE:\n{context_json}\n\n"
            f"TRANSCRIPT:\n{transcript}\n\n"
            "Set plan_id to an empty string; code assigns it. Set decision_id to an empty "
            "string; code assigns it. The symbol must be exactly "
            f"{request.symbol}."
        )
        try:
            plan_payload = await self._call(
                role="head_trader",
                usage="head_trader:plan",
                meeting_id=request.meeting_id,
                user=prompt,
                priority=request.priority,
                timeout_seconds=_remaining(request.deadline_at),
            )
        except Exception as exc:
            outcome.status = MeetingStatus.FAILED
            outcome.reason = f"the Head Trader could not author a plan: {exc}"
            return None
        if not isinstance(plan_payload, HeadTraderPlan):
            outcome.status = MeetingStatus.FAILED
            outcome.reason = "the Head Trader returned no plan"
            return None

        plan = TradePlan.model_validate(plan_payload.model_dump(exclude={"role"}))
        plan.plan_id = request.meeting_id.replace("mtg_", "plan_")
        plan.decision_id = request.decision_id
        plan.symbol = request.symbol.upper()

        # Code owns the setup label (spec section 6): a signal name is only kept
        # when the trade follows that signal's direction.
        signal_direction = str(request.context.get("signal_direction") or "")
        if plan.setup.value != "AGENT" and signal_direction and plan.direction.value != signal_direction:
            self._add(
                outcome,
                "code",
                MeetingPhase.PLAN,
                0,
                f"plan direction {plan.direction.value} differs from the {plan.setup.value} signal "
                f"({signal_direction}); the setup label is relabelled AGENT",
            )
            plan.setup = plan.setup.__class__.AGENT

        self._add(
            outcome,
            "head_trader",
            MeetingPhase.PLAN,
            0,
            plan.thesis[:600] or plan.size_reason[:600],
            {
                "direction": plan.direction.value,
                "entry_zone": [str(x) for x in plan.entry_zone],
                "stop_loss": str(plan.stop_loss),
                "margin_pct": str(plan.margin_pct),
                "leverage": plan.leverage,
                "loss_at_stop_usdt": str(plan.loss_at_stop_usdt),
                "size_reason": plan.size_reason,
            },
        )
        return plan

    # -- Stage 5 -------------------------------------------------------

    async def _stage_premortem(
        self, request: MeetingRequest, outcome: MeetingOutcome, plan: TradePlan
    ) -> bool:
        """Run the Critic; allow exactly one revision; a second veto kills it."""
        for revision in range(0, 2):
            prompt = self._premortem_prompt(request, outcome, plan, revision)
            try:
                review = await self._call(
                    role="critic",
                    meeting_id=request.meeting_id,
                    user=prompt,
                    priority=request.priority,
                    timeout_seconds=_remaining(request.deadline_at),
                )
            except Exception as exc:
                outcome.status = MeetingStatus.FAILED
                outcome.reason = (
                    f"the Critic did not respond, which means there is no pre-mortem and "
                    f"therefore no plan: {exc}"
                )
                return False
            if not isinstance(review, CriticReview):
                outcome.status = MeetingStatus.FAILED
                outcome.reason = (
                    "the Critic returned no verdict, which means there is no pre-mortem and "
                    "therefore no plan"
                )
                return False

            outcome.critic_verdict = review.verdict
            outcome.critic_premortem = review.premortem
            self._add(
                outcome,
                "critic",
                MeetingPhase.PREMORTEM,
                revision,
                review.premortem[:800],
                {
                    "verdict": review.verdict,
                    "veto_reasons": review.veto_reasons,
                    "numeric_checks": review.numeric_checks,
                },
            )

            # A positive verdict still has to survive deterministic validation.
            if review.verdict == "APPROVE":
                validation = self._validate(request, plan)
                outcome.validation = validation
                if validation.ok:
                    return True
                outcome.reason = f"deterministic validation rejected the plan: {validation.reason}"
                self._add(
                    outcome,
                    "code",
                    MeetingPhase.PREMORTEM,
                    revision,
                    outcome.reason,
                    {"rejections": [r.to_dict() for r in validation.rejections]},
                )
                return False

            # VETO: exactly one revision is allowed.
            if revision >= 1:
                outcome.status = MeetingStatus.REJECTED
                outcome.reason = (
                    "the Critic vetoed the plan twice; the meeting ends as NO_TRADE"
                )
                return False

            revised = await self._revise_plan(request, outcome, plan, review)
            if revised is None:
                outcome.status = MeetingStatus.REJECTED
                outcome.reason = "the Head Trader could not revise the plan after the veto"
                return False
            plan = revised
            outcome.revisions = 1
        return False

    def _premortem_prompt(
        self, request: MeetingRequest, outcome: MeetingOutcome, plan: TradePlan, revision: int
    ) -> str:
        context_json = json.dumps(request.context, indent=1, default=str)[:100000]
        plan_json = json.dumps(plan.to_dict(), indent=1, default=str)
        prefix = (
            f"MEETING {request.meeting_id} • {request.symbol}\n"
            f"CONTEXT PACKAGE:\n{context_json}\n\n"
            f"PROPOSED PLAN:\n{plan_json}\n\n"
        )
        if revision == 0:
            return (
                prefix
                + "Write the pre-mortem, verify every number, and return your verdict. "
                "This is the first and only revision opportunity if you veto."
            )
        return (
            prefix
            + "This is the REVISED plan after your veto. Verify it again and return your "
            "verdict. A second veto ends the meeting as NO_TRADE."
        )

    async def _revise_plan(
        self,
        request: MeetingRequest,
        outcome: MeetingOutcome,
        plan: TradePlan,
        review: CriticReview,
    ) -> TradePlan | None:
        prompt = (
            f"MEETING {request.meeting_id} • {request.symbol}\n"
            f"The Critic vetoed your plan.\n\n"
            f"VETO REASONS:\n" + "\n".join(f"- {r}" for r in review.veto_reasons) + "\n\n"
            f"PRE-MORTEM:\n{review.premortem}\n\n"
            f"YOUR PLAN:\n{json.dumps(plan.to_dict(), indent=1, default=str)}\n\n"
            "Revise the plan to address every reason. You may shrink size, change levels, or "
            "answer NO_TRADE by returning a plan whose confidence is 0 and whose margin_pct is "
            "as small as the schema allows only if no valid trade exists — but prefer a "
            "genuinely corrected plan. Never widen a stop."
        )
        try:
            revised_payload = await self._call(
                role="head_trader",
                usage="head_trader:plan",
                meeting_id=request.meeting_id,
                user=prompt,
                priority=request.priority,
                timeout_seconds=_remaining(request.deadline_at),
                dedupe_suffix=f"revision{outcome.revisions}",
            )
        except Exception:
            return None
        if not isinstance(revised_payload, HeadTraderPlan):
            return None
        revised = TradePlan.model_validate(revised_payload.model_dump(exclude={"role"}))
        revised.plan_id = plan.plan_id
        revised.decision_id = plan.decision_id
        revised.symbol = plan.symbol
        revised.setup = plan.setup
        revised.revision_no = 1
        self._add(
            outcome,
            "head_trader",
            MeetingPhase.PLAN,
            1,
            revised.size_reason[:600],
            {
                "revision": 1,
                "margin_pct": str(revised.margin_pct),
                "leverage": revised.leverage,
                "stop_loss": str(revised.stop_loss),
            },
        )
        return revised

    def _validate(self, request: MeetingRequest, plan: TradePlan) -> ValidationResult:
        """Deterministic validation against the live context snapshot."""
        ctx = request.context
        filters = ctx.get("filters")
        try:
            from neeldesk.exchange.models import SymbolFilters

            symbol_filters = (
                filters
                if isinstance(filters, SymbolFilters)
                else SymbolFilters.from_exchange_info(filters)
                if isinstance(filters, dict)
                else SymbolFilters(symbol=plan.symbol)
            )
        except Exception:  # pragma: no cover - defensive
            symbol_filters = SymbolFilters(symbol=plan.symbol)
        return self.validator.validate_plan(
            plan,
            filters=symbol_filters,
            book=_book_of(ctx),
            equity=to_decimal(ctx.get("equity", "0")),
            available_margin=to_decimal(ctx.get("available_margin", "0")),
            reference_price=to_decimal(ctx.get("last_price", "0")),
            data_age_seconds=ctx.get("data_age_seconds"),
            spread_bps=to_decimal(ctx.get("spread_bps", "0")),
            leverage_bracket_max=ctx.get("leverage_bracket_max"),
            has_open_position=bool(ctx.get("has_open_position")),
            has_open_plan=bool(ctx.get("has_open_plan")),
            symbol_is_foreign=bool(ctx.get("symbol_is_foreign")),
            kill_switch_active=bool(ctx.get("kill_switch_active")),
            foreign_instance_detected=bool(ctx.get("foreign_instance_detected")),
            book_enabled=bool(ctx.get("book_enabled", True)),
            live_allowed=bool(ctx.get("live_allowed", True)),
            preflight_valid=bool(ctx.get("preflight_valid", True)),
            protection_ok=bool(ctx.get("protection_ok", True)),
        )

    # ------------------------------------------------------------------
    # Model call helper
    # ------------------------------------------------------------------

    async def _call(
        self,
        *,
        role: str,
        meeting_id: str,
        user: str,
        priority: float,
        images: list[str] | None = None,
        timeout_seconds: float | None = None,
        round_no: int = 0,
        dedupe_suffix: str = "",
        usage: str | None = None,
    ) -> StrictModel:
        key = usage or role
        model_cls = model_for(key)
        schema = schema_for(key)
        dedupe = f"{meeting_id}:{role}:{round_no}:{dedupe_suffix}" if dedupe_suffix else None
        activity = self.activity
        symbol = self._symbols.get(meeting_id)
        session = self._session_for(meeting_id, role)
        if activity is not None:
            task = key.replace("_", " ").replace(":", " / ")
            activity.started(
                role,
                task=f"{task} on {symbol}" if symbol else task,
                symbol=symbol,
                meeting_id=meeting_id,
            )
        try:
            # The session retries failed calls, asks the model to fix an unusable
            # reply inside the same conversation, validates the payload against the
            # role's schema (filling the cosmetic ``role`` field the model may omit),
            # and remembers the exchange for this agent's later stages.
            answer = await session.ask(
                user,
                model_cls=model_cls,
                schema=schema,
                schema_name=key.replace(":", "_"),
                priority=priority,
                images=images,
                dedupe_key=dedupe,
                timeout_seconds=timeout_seconds,
            )
        except BaseException as exc:
            if activity is not None:
                activity.failed(
                    role,
                    error=f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__,
                    symbol=symbol,
                    meeting_id=meeting_id,
                )
            raise
        if activity is not None:
            suffix = ""
            if answer.retries or answer.repairs:
                suffix = f" after {answer.retries} retr{'y' if answer.retries == 1 else 'ies'}"
                if answer.repairs:
                    suffix += f" and {answer.repairs} fix-up turn{'s' if answer.repairs != 1 else ''}"
            activity.finished(
                role,
                summary=f"Answered {key.replace('_', ' ').replace(':', ' / ')}"
                + (f" on {symbol}" if symbol else "")
                + suffix,
                symbol=symbol,
                meeting_id=meeting_id,
                tokens_in=answer.tokens_in,
                tokens_out=answer.tokens_out,
            )
        return answer.value

    def _system_prompt(self, role: str) -> str:
        """The system prompt for ``role``.  Subclasses add roster and teamwork rules."""
        return build_system_prompt(role)

    def _mode_suffix(self, meeting_id: str) -> str:
        """Every agent is told whether the meeting trades PAPER or LIVE."""
        policy = self._policies.get(meeting_id)
        return f"\n\n{policy.brief}" if policy else ""

    def _session_for(self, meeting_id: str, role: str) -> AgentSession:
        """The agent's conversation for this meeting, created on first use."""
        key = (meeting_id, role)
        session = self._sessions.get(key)
        if session is None:
            symbol = self._symbols.get(meeting_id)

            def on_event(kind: str, data: dict[str, Any]) -> None:
                if self.activity is None:
                    return
                if kind == "retry":
                    text = (
                        f"Retrying in {data['delay']}s (attempt {data['attempt']}/"
                        f"{data['max_attempts']}): {data['error']}"
                    )
                elif kind == "repair":
                    text = f"Reply rejected, asking for a fix ({data['attempt']}/{data['max']}): {data['problem']}"
                else:
                    text = f"Memory reset: {data.get('reason', kind)}"
                self.activity.note(role, text, symbol=symbol, meeting_id=meeting_id)

            session = AgentSession(
                self.client,
                role=role,
                meeting_id=meeting_id,
                system=self._system_prompt(role) + self._mode_suffix(meeting_id),
                policy=self.retry_policy,
                on_event=on_event,
            )
            self._sessions[key] = session
        return session

    def _add(
        self,
        outcome: MeetingOutcome,
        role: str,
        phase: MeetingPhase,
        round_no: int,
        summary: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        meeting_id = outcome.meeting_id
        seq = self._seqs.get(meeting_id, 0) + 1
        self._seqs[meeting_id] = seq
        if self.activity is not None and summary:
            self.activity.note(role, summary, symbol=self._symbols.get(meeting_id), meeting_id=meeting_id)
        outcome.transcript.append(
            TranscriptEntry(
                seq=seq,
                role=role,
                phase=phase.value if isinstance(phase, MeetingPhase) else str(phase),
                round_no=round_no,
                at=datetime.now(tz=UTC),
                summary=summary,
                payload=_jsonable(payload or {}),
            )
        )


def _remaining(deadline_at: datetime) -> float:
    return max(1.0, (deadline_at - datetime.now(tz=UTC)).total_seconds())


def _consensus_hint(analysts: dict[str, AnalystReport]) -> str:
    if not analysts:
        return "no analyst pre-votes"
    counts: dict[str, int] = {}
    for report in analysts.values():
        counts[report.pre_vote] = counts.get(report.pre_vote, 0) + 1
    return ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))


def _book_of(context: dict[str, Any]):
    from neeldesk.config import Book

    raw = str(context.get("book", "PAPER")).upper()
    return Book.LIVE if raw == "LIVE" else Book.PAPER


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    return value


__all__ = [
    "MeetingOutcome",
    "MeetingPhase",
    "MeetingRequest",
    "MeetingRunner",
    "MeetingStatus",
    "TranscriptEntry",
]
