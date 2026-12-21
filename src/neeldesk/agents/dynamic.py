"""The dynamic trade meeting: agents are called when they are needed, not on a schedule.

The classic meeting (``meeting.py``) fires every role at every stage: six reports in
parallel, ten debate calls, four votes, and so on, whether or not a call can change
anything.  This runner keeps the same *gates* and replaces the fixed schedule with
demand:

* **Cheap gates first.**  News runs first when a provider is configured (an event block
  ends the meeting before any analyst is paid for).  With no provider, News is not
  called at all - the answer is already known.
* **Limited parallelism.**  At most ``max_parallel`` model calls of one meeting are in
  flight at once, and at most ``max_calls`` are spent on optional work.
* **Everyone knows the desk.**  Every agent's system prompt carries the roster (how
  many agents there are, what each does, what to ask it) and the teamwork rules.
* **Agents ask each other.**  An analyst can ask a teammate for a check; the teammate
  does the task and the answer goes back to the asker, who then revises.  Replies may
  ask a third agent, to ``max_ask_depth`` levels.  Asking yourself, an agent that is
  waiting on you, an unavailable agent, the Scanner or the Critic is declined.
* **The Head Trader chairs.**  After the independent reports the Head Trader decides:
  vote now, consult (typically Bull and Bear when the analysts disagree, the Reviewer
  for base rates), or stop with NO_TRADE.  Bull, Bear, Reviewer and the Position
  Manager are therefore called only when someone wants them.
* **Skip what cannot matter.**  If two analysts already pre-voted NO_TRADE the meeting
  stops; if no direction can reach the quorum even with the Head Trader's vote, that
  vote is not requested.

What does **not** change, because it is code and not an agent's choice:

* the 3-of-4 quorum including the Head Trader (``_tally``);
* a missing analyst, voter, Head Trader plan or Critic means no trade;
* a configured-but-failing news provider fails closed;
* the Critic's pre-mortem and one-revision veto, the deterministic ``OrderValidator``,
  the deadline, and the fact that only the Executor touches orders.

An ask is a request for work, never an order to vote a certain way: votes are cast in
their own calls and counted by code.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Callable

from neeldesk.agents.llm import MeetingCancelledError
from neeldesk.agents.meeting import (
    MeetingOutcome,
    MeetingPhase,
    MeetingRequest,
    MeetingRunner,
    MeetingStatus,
    _remaining,
)
from neeldesk.agents.prompts import build_system_prompt, load_desk_protocol
from neeldesk.agents.roster import Roster
from neeldesk.agents.schemas import (
    AgentAsk,
    AgentReply,
    AnalystReport,
    ChairDecision,
    DynAnalystReport,
    ExposureReport,
    FinalVote,
    NewsReport,
)

logger = logging.getLogger("neeldesk.agents.dynamic")

ANALYSTS: tuple[str, ...] = ("technical", "orderflow", "derivatives")


class _BudgetSpent(Exception):
    """Raised for an optional call when the meeting's call budget is used up."""


@dataclass(frozen=True, slots=True)
class _Served:
    """What happened to one ask."""

    asker: str
    ask: AgentAsk
    reply: AgentReply | None = None
    declined: str = ""
    reused: bool = False


@dataclass(slots=True)
class _Desk:
    """Per-meeting runtime state of the dynamic desk."""

    sem: asyncio.Semaphore
    locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    calls: int = 0
    #: ``(target, task)`` -> the task answering it, so a repeated ask is answered once.
    served: dict[tuple[str, str], "asyncio.Future[_Served]"] = field(default_factory=dict)
    asked_of: Counter = field(default_factory=Counter)
    #: Roles whose conversation already holds this meeting's context package.
    has_context: set[str] = field(default_factory=set)


class DynamicMeetingRunner(MeetingRunner):
    """Runs one trade meeting on demand.  Same contract as :class:`MeetingRunner`."""

    #: Model calls kept back for the work no agent can decline: votes, the plan, the
    #: Critic and one revision.  Optional asks stop this many calls before the ceiling.
    RESERVED_CALLS = 8

    def __init__(
        self,
        client: Any,
        *,
        max_parallel: int = 2,
        max_calls: int = 20,
        max_ask_depth: int = 2,
        ask_timeout_seconds: float = 180.0,
        max_chair_rounds: int = 2,
        max_asks_per_agent: int = 3,
        early_exit_no_trade: bool = True,
        disabled_roles: tuple[str, ...] | frozenset[str] | set[str] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(client, **kwargs)
        self.max_parallel = max(1, min(int(max_parallel), 6))
        self.max_calls = max(int(max_calls), self.RESERVED_CALLS)
        self.max_ask_depth = max(0, min(int(max_ask_depth), 3))
        self.ask_timeout_seconds = max(0.05, float(ask_timeout_seconds))
        self.max_chair_rounds = max(1, min(int(max_chair_rounds), 3))
        self.max_asks_per_agent = max(1, int(max_asks_per_agent))
        self.early_exit_no_trade = bool(early_exit_no_trade)
        self._desks: dict[str, _Desk] = {}
        self.roster = Roster()
        self.set_disabled_roles(disabled_roles)

    # ------------------------------------------------------------------
    # The roster is live: change it and the next meeting sees the new desk
    # ------------------------------------------------------------------

    def set_disabled_roles(self, roles: tuple[str, ...] | frozenset[str] | set[str]) -> None:
        """Switch agents off for new meetings.  Vote/veto holders cannot be removed."""
        disabled = set(roles)
        if self.news_provider_configured:
            # A configured provider is a fail-closed gate; News must stay reachable.
            disabled.discard("news")
        self.roster = Roster(
            disabled=disabled, news_provider_configured=self.news_provider_configured
        )
        if self.roster.ignored_disable_requests:
            logger.warning(
                "Ignoring requests to switch off %s: they hold a vote or the veto, or are unknown",
                ", ".join(self.roster.ignored_disable_requests),
            )

    def _system_prompt(self, role: str) -> str:
        extra = f"{self.roster.render(role)}\n\n{load_desk_protocol()}"
        return build_system_prompt(role, extra=extra)

    # ------------------------------------------------------------------
    # Entry point: count every model call the meeting made
    # ------------------------------------------------------------------

    async def run(self, request: MeetingRequest) -> MeetingOutcome:
        try:
            outcome = await super().run(request)
        finally:
            desk = self._desks.pop(request.meeting_id, None)
        if desk is not None:
            outcome.llm_calls = desk.calls
        return outcome

    async def _call(self, *, role: str, meeting_id: str, **kwargs: Any):  # type: ignore[override]
        desk = self._desks.get(meeting_id)
        if desk is not None:
            desk.calls += 1
        return await super()._call(role=role, meeting_id=meeting_id, **kwargs)

    # ------------------------------------------------------------------
    # Stages
    # ------------------------------------------------------------------

    async def _run_stages(self, request: MeetingRequest, outcome: MeetingOutcome) -> None:
        remaining = (request.deadline_at - datetime.now(tz=UTC)).total_seconds()
        if remaining <= 0:
            outcome.status = MeetingStatus.TIMED_OUT
            outcome.reason = (
                "the meeting deadline had already passed before it started; no plan is produced"
            )
            self._add(
                outcome, "code", MeetingPhase.REPORTS, 0,
                "deadline already passed at start; the meeting produced no plan",
            )
            return
        desk = _Desk(sem=asyncio.Semaphore(self.max_parallel))
        self._desks[request.meeting_id] = desk

        async def stages() -> None:
            # 1. Cheap gate: news.  An event block ends the meeting before any analyst call.
            news = await self._dyn_news(request, outcome, desk)
            if news.data_status == "PROVIDER_ERROR":
                outcome.status = MeetingStatus.REJECTED
                outcome.reason = (
                    "the news provider is configured but failing; the desk fails closed "
                    "rather than trading without known event risk"
                )
                return
            if news.event_block:
                outcome.status = MeetingStatus.REJECTED
                outcome.decision = "NO_TRADE"
                outcome.reason = f"blocked by event risk: {news.block_reason or 'unspecified'}"
                return

            # 2. Independent reports from the three analysts (limited parallelism).
            reports = await self._dyn_reports(request, outcome, desk)
            if reports is None:
                return
            initial, analysts = reports

            # 3. Stop early when a quorum is out of reach.
            if self._early_no_trade(outcome, analysts):
                return

            # 4. The Head Trader chairs: vote now, consult teammates, or stop.
            stop_reason = await self._dyn_chair(request, outcome, desk, analysts)
            if stop_reason is not None:
                outcome.status = MeetingStatus.NO_TRADE
                outcome.decision = "NO_TRADE"
                outcome.reason = f"the Head Trader closed the meeting: {stop_reason[:300]}"
                outcome.skipped.append("votes, plan and critic: the Head Trader chose NO_TRADE")
                return

            # 5. Binding votes.
            votes, head_vote = await self._dyn_votes(request, outcome, desk, initial, analysts)
            if votes is None:
                return
            outcome.votes = [v.model_dump(mode="json") for v in votes]
            if head_vote is None:
                outcome.status = MeetingStatus.NO_TRADE
                outcome.decision = "NO_TRADE"
                outcome.reason = self._unreachable_reason(votes, self._quorum(request.meeting_id))
                self._add(
                    outcome, "code", MeetingPhase.VOTE, 0,
                    f"quorum unreachable: {outcome.reason}",
                    {"votes": {v.role: v.final_vote for v in votes}},
                )
                return
            decision = self._tally(votes, head_vote, self._quorum(request.meeting_id))
            outcome.decision = decision
            if decision == "NO_TRADE":
                outcome.status = MeetingStatus.NO_TRADE
                outcome.reason = self._no_trade_reason(
                    votes, head_vote, self._quorum(request.meeting_id)
                )
                self._add(
                    outcome, "code", MeetingPhase.VOTE, 0,
                    f"quorum not reached: {outcome.reason}",
                    {"votes": {v.role: v.final_vote for v in votes}},
                )
                return

            # 6. A trade is coming: only now is current exposure worth a call.
            exposure = await self._dyn_exposure(request, outcome, desk, decision)

            # 7. Plan and pre-mortem are the classic stages, unchanged.
            plan = await self._stage_plan(request, outcome, decision, analysts, exposure)
            if plan is None:
                return
            approved = await self._stage_premortem(request, outcome, plan)
            if not approved:
                if outcome.status is MeetingStatus.RUNNING:
                    outcome.status = MeetingStatus.REJECTED
                outcome.plan = None
                return
            outcome.plan = plan
            outcome.status = MeetingStatus.COMPLETED

        await asyncio.wait_for(stages(), timeout=remaining)

    # -- 1. news -------------------------------------------------------

    async def _dyn_news(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk
    ) -> NewsReport:
        if not self.news_provider_configured:
            news = NewsReport(
                data_status="NO_PROVIDER",
                summary="no news provider is configured",
                event_block=False,
                block_reason="",
            )
            outcome.skipped.append("news: no provider is configured, so no model call is needed")
        else:
            try:
                value = await self._dcall(
                    desk, request, role="news", usage="news",
                    build=lambda: self._shared(request), mandatory=True,
                )
                news = value if isinstance(value, NewsReport) else None
            except (asyncio.TimeoutError, asyncio.CancelledError, MeetingCancelledError):
                raise
            except Exception as exc:
                logger.warning("News analyst failed: %s", exc)
                news = None
            if news is None:
                news = NewsReport(
                    data_status="PROVIDER_ERROR",
                    summary="the news provider is configured but the analyst call failed",
                    event_block=False,
                    block_reason="news analyst failure",
                )
        outcome.news_status = news.data_status
        self._add(
            outcome, "news", MeetingPhase.REPORTS, 0,
            news.summary or f"no data ({news.data_status})",
            {"data_status": news.data_status, "event_block": news.event_block, "impact": news.impact},
        )
        return news

    # -- 2. independent reports ---------------------------------------

    async def _dyn_reports(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk
    ) -> tuple[dict[str, AnalystReport], dict[str, AnalystReport]] | None:
        images = [request.chart_image] if request.chart_image else None

        self._record_abstentions(request, outcome)
        roles = [r for r in ANALYSTS if r not in self._abstaining(request.meeting_id)]

        async def one(role: str):
            return await self._dcall(
                desk, request, role=role, usage=f"{role}:dynreport",
                build=lambda: self._shared(request, desk=desk, role=role), mandatory=True,
                images=images if role in {"technical", "orderflow"} else None,
            )

        results = await asyncio.gather(*(one(r) for r in roles), return_exceptions=True)
        first: dict[str, DynAnalystReport] = {}
        for role, value in zip(roles, results):
            if isinstance(value, (asyncio.TimeoutError, asyncio.CancelledError, MeetingCancelledError)):
                raise value
            if isinstance(value, DynAnalystReport):
                first[role] = value
            else:
                logger.warning("Report for %s failed: %s", role, value)
        if len(first) < len(roles):
            missing = [r for r in roles if r not in first]
            outcome.status = MeetingStatus.FAILED
            outcome.reason = f"missing analyst report(s): {', '.join(missing)}"
            return None

        initial: dict[str, AnalystReport] = {}
        for role in roles:
            report = first[role]
            initial[role] = report
            outcome.pre_votes.append(
                {"role": role, "direction": report.pre_vote,
                 "confidence": report.confidence, "summary": report.summary}
            )
            self._record_report(outcome, role, report)

        # An analyst that asked a teammate gets the answer and revises its report.  This
        # happens only after every independent report is in, so no analyst's first
        # report is influenced by another's.
        current: dict[str, AnalystReport] = dict(initial)
        askers = [r for r in roles if first[r].asks]
        if askers:
            revised = await asyncio.gather(
                *(self._refine_report(request, outcome, desk, r, first[r]) for r in askers),
                return_exceptions=True,
            )
            for role, value in zip(askers, revised):
                if isinstance(value, (asyncio.TimeoutError, asyncio.CancelledError, MeetingCancelledError)):
                    raise value
                if isinstance(value, AnalystReport):
                    current[role] = value
                    if value.pre_vote != first[role].pre_vote:
                        self._add(
                            outcome, role, MeetingPhase.REPORTS, 1,
                            f"revised pre-vote {first[role].pre_vote} -> {value.pre_vote} "
                            f"after teammate answers: {value.summary[:300]}",
                            {"pre_vote": value.pre_vote, "confidence": value.confidence},
                        )
                elif isinstance(value, BaseException):
                    logger.warning("Report revision for %s failed: %s", role, value)
        return initial, current

    async def _refine_report(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk,
        role: str, report: DynAnalystReport,
    ) -> AnalystReport | None:
        served = await self._serve_asks(
            request, outcome, desk, asker=role, asks=report.asks, depth=1, chain=(role,)
        )
        if not any(s.reply is not None for s in served):
            return None
        prompt = (
            "Your teammates answered what you asked:\n"
            f"{_format_served(served)}\n\n"
            "Update your report with this in mind. If nothing changed, repeat your view. "
            "Do not ask anyone else."
        )
        value = await self._dcall(
            desk, request, role=role, usage=f"{role}:report", build=lambda: prompt, mandatory=True,
        )
        return value if isinstance(value, AnalystReport) else None

    def _early_no_trade(self, outcome: MeetingOutcome, analysts: dict[str, AnalystReport]) -> bool:
        if not self.early_exit_no_trade:
            return False
        flat = [r for r, rep in analysts.items() if rep.pre_vote == "NO_TRADE"]
        quorum = self._quorum(outcome.meeting_id)
        # The Head Trader is one voter, so ``quorum - 1`` analysts must be able to join.
        if len(analysts) - len(flat) >= quorum - 1:
            return False
        outcome.status = MeetingStatus.NO_TRADE
        outcome.decision = "NO_TRADE"
        outcome.reason = (
            f"{len(flat)} of {len(analysts)} analysts pre-voted NO_TRADE ({', '.join(flat)}); "
            f"too few are left for a quorum of {quorum}, so the meeting stops here"
        )
        outcome.skipped.append("chair, debate, votes, plan and critic: analysts pre-voted NO_TRADE")
        self._add(outcome, "code", MeetingPhase.REPORTS, 0, f"early stop: {outcome.reason}")
        return True

    # -- 4. chair ------------------------------------------------------

    async def _dyn_chair(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk,
        analysts: dict[str, AnalystReport],
    ) -> str | None:
        """Return a reason to stop with NO_TRADE, or ``None`` to go on to the vote."""
        for round_no in range(1, self.max_chair_rounds + 1):
            last = round_no == self.max_chair_rounds
            optional_left = max(0, self.max_calls - self.RESERVED_CALLS - desk.calls)
            targets = [r for r in self.roster.askable_roles() if r != "head_trader"]
            transcript = json.dumps([t.to_dict() for t in outcome.transcript], default=str)[:60000]
            prompt = (
                f"MEETING {request.meeting_id} • {request.symbol} • {request.setup} • {request.regime}\n"
                f"You are chairing this meeting. Round {round_no} of {self.max_chair_rounds}.\n"
                f"Analyst pre-vote lean: {_lean(analysts)}\n"
                f"Teammates you can consult: {', '.join(targets) or 'none'}. "
                f"Optional model calls left this meeting: {optional_left}.\n\n"
                f"TRANSCRIPT SO FAR:\n{transcript}\n\n"
                "Choose one action. VOTE_NOW if the evidence is enough to cast your vote. "
                "CONSULT, with `asks`, only when a specific teammate's answer could change your "
                "vote (for example Bull and Bear when the analysts disagree, the Reviewer for "
                "base rates, the Position Manager for exposure). NO_TRADE if the desk should not "
                "trade at all. "
                + ("This is the last round: choose VOTE_NOW or NO_TRADE." if last else "")
            )
            try:
                decision = await self._dcall(
                    desk, request, role="head_trader", usage="head_trader:chair",
                    build=lambda p=prompt: p, mandatory=True, round_no=round_no,
                )
            except (asyncio.TimeoutError, asyncio.CancelledError, MeetingCancelledError):
                raise
            except Exception as exc:
                self._add(
                    outcome, "code", MeetingPhase.DISCUSSION, round_no,
                    f"the chair call failed ({exc}); going straight to the vote",
                )
                return None
            if not isinstance(decision, ChairDecision):
                return None
            self._add(
                outcome, "head_trader", MeetingPhase.DISCUSSION, round_no,
                f"{decision.action}: {decision.reason[:500]}",
                {"action": decision.action, "asks": [a.to for a in decision.asks]},
            )
            if decision.action == "NO_TRADE":
                return decision.reason
            if decision.action == "VOTE_NOW" or not decision.asks or last:
                return None
            await self._serve_asks(
                request, outcome, desk, asker="head_trader", asks=decision.asks,
                depth=1, chain=("head_trader",),
            )
        return None

    # -- 5. votes ------------------------------------------------------

    async def _dyn_votes(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk,
        initial: dict[str, AnalystReport], analysts: dict[str, AnalystReport],
    ) -> tuple[list[FinalVote] | None, FinalVote | None]:
        transcript = json.dumps([t.to_dict() for t in outcome.transcript], default=str)[:90000]

        def vote_prompt(role: str) -> str:
            first, now = initial.get(role), analysts.get(role)
            pre = f"{first.pre_vote} (confidence {first.confidence})" if first else "none"
            if first and now and now.pre_vote != first.pre_vote:
                pre += f"; revised after teammate answers to {now.pre_vote}"
            return (
                f"MEETING {request.meeting_id} • {request.symbol}\n"
                f"Your phase-1 pre-vote: {pre}\n\n"
                f"Full transcript:\n{transcript}\n\n"
                "Cast your final binding vote. If it differs from your pre-vote, set "
                "changed_from_pre_vote to true and explain the change concisely."
            )

        async def cast(role: str):
            return await self._dcall(
                desk, request, role=role, usage=f"{role}:vote",
                build=lambda: vote_prompt(role), mandatory=True,
            )

        roles = [r for r in ANALYSTS if r not in self._abstaining(request.meeting_id)]
        results = await asyncio.gather(*(cast(r) for r in roles), return_exceptions=True)
        votes: list[FinalVote] = []
        for role, value in zip(roles, results):
            if isinstance(value, (asyncio.TimeoutError, asyncio.CancelledError, MeetingCancelledError)):
                raise value
            if isinstance(value, FinalVote):
                votes.append(value)
                self._record_vote(outcome, role, value)
            else:
                logger.warning("Final vote for %s failed: %s", role, value)
        if len(votes) < len(roles):
            missing = [r for r in roles if r not in {v.role for v in votes}]
            outcome.status = MeetingStatus.FAILED
            outcome.reason = (
                f"voter(s) {', '.join(missing)} returned no vote; a missing voter means no new plan"
            )
            return None, None

        # The Head Trader's vote only matters if some direction could still reach the quorum.
        counts = Counter(v.final_vote for v in votes if v.final_vote != "NO_TRADE")
        if max(counts.values(), default=0) + 1 < self._quorum(request.meeting_id):
            outcome.skipped.append("head_trader vote: no direction could reach the quorum")
            return votes, None

        try:
            head = await self._dcall(
                desk, request, role="head_trader", usage="head_trader:vote",
                build=lambda: vote_prompt("head_trader"), mandatory=True,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError, MeetingCancelledError):
            raise
        except Exception as exc:
            logger.warning("Final vote for head_trader failed: %s", exc)
            head = None
        if not isinstance(head, FinalVote):
            outcome.status = MeetingStatus.FAILED
            outcome.reason = "the Head Trader did not return a vote; no new plan"
            return None, None
        votes.append(head)
        self._record_vote(outcome, "head_trader", head)
        return votes, head

    def _record_vote(self, outcome: MeetingOutcome, role: str, vote: FinalVote) -> None:
        self._add(
            outcome, role, MeetingPhase.VOTE, 0, vote.reason,
            {"final_vote": vote.final_vote, "confidence": vote.confidence,
             "changed_from_pre_vote": vote.changed_from_pre_vote},
        )

    def _unreachable_reason(self, votes: list[FinalVote], quorum: int) -> str:
        counts = Counter(v.final_vote for v in votes)
        return (
            f"no direction can reach a quorum of {quorum} even with the Head Trader's vote "
            f"(LONG {counts.get('LONG', 0)}, SHORT {counts.get('SHORT', 0)}, "
            f"NO_TRADE {counts.get('NO_TRADE', 0)}); the Head Trader's vote was not requested"
        )

    # -- 6. exposure ---------------------------------------------------

    async def _dyn_exposure(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk, side: str
    ) -> ExposureReport | None:
        if not self.roster.is_available("position_manager"):
            return None
        prompt = (
            f"MEETING {request.meeting_id} • {request.symbol}\n"
            f"The desk voted {side}; the Head Trader is about to author the plan. Report "
            "current exposure for adding this position: open positions, total exposure, loss "
            "if every stop fills, correlated symbols and margin left."
        )
        try:
            value = await self._dcall(
                desk, request, role="position_manager", usage="position_manager:report",
                build=lambda: self._shared(request, desk=desk, role="position_manager") + "\n\n" + prompt,
                mandatory=True,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError, MeetingCancelledError):
            raise
        except Exception as exc:
            self._add(outcome, "code", MeetingPhase.PLAN, 0, f"exposure report unavailable: {exc}")
            return None
        if not isinstance(value, ExposureReport):
            return None
        self._add(
            outcome, "position_manager", MeetingPhase.PLAN, 0, value.summary,
            {"open_positions": value.open_positions,
             "total_exposure_pct": value.total_exposure_pct,
             "recommendation": value.recommendation},
        )
        return value

    # ------------------------------------------------------------------
    # Teammate asks
    # ------------------------------------------------------------------

    async def _serve_asks(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk, *,
        asker: str, asks: list[AgentAsk], depth: int, chain: tuple[str, ...],
    ) -> list[_Served]:
        return list(
            await asyncio.gather(
                *(self._serve_one(request, outcome, desk, asker, a, depth, chain) for a in asks)
            )
        )

    async def _serve_one(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk,
        asker: str, ask: AgentAsk, depth: int, chain: tuple[str, ...],
    ) -> _Served:
        key = (ask.to, " ".join(ask.task.lower().split())[:200])
        existing = desk.served.get(key)
        if existing is not None:
            self._wait_begin(request, asker, ask.to)
            try:
                served = await existing
            finally:
                self._wait_end(asker, ask.to)
            return replace(served, asker=asker, ask=ask, reused=True)
        future: asyncio.Future[_Served] = asyncio.ensure_future(
            self._serve_new(request, outcome, desk, asker, ask, depth, chain)
        )
        desk.served[key] = future
        return await future

    async def _serve_new(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk,
        asker: str, ask: AgentAsk, depth: int, chain: tuple[str, ...],
    ) -> _Served:
        refusal = self._refusal(desk, asker, ask, chain)
        if refusal:
            self._add(
                outcome, "code", MeetingPhase.CONSULT, depth,
                f"declined {asker} -> {ask.to}: {refusal}",
                {"from": asker, "to": ask.to, "declined": refusal},
            )
            return _Served(asker=asker, ask=ask, declined=refusal)

        desk.asked_of[ask.to] += 1
        self._add(
            outcome, asker, MeetingPhase.CONSULT, depth,
            f"asks {ask.to}: {ask.task[:300]}",
            {"from": asker, "to": ask.to, "task": ask.task, "why": ask.why},
        )
        self._wait_begin(request, asker, ask.to)
        try:
            reply = await asyncio.wait_for(
                self._consult(request, outcome, desk, asker, ask, depth, chain),
                timeout=self.ask_timeout_seconds,
            )
        except asyncio.TimeoutError:
            if _remaining(request.deadline_at) <= 1.0:
                raise  # the meeting itself ran out of time, not just this teammate
            reason = (
                f"{ask.to} did not answer within {self.ask_timeout_seconds:g}s; "
                "carry on without it"
            )
            self._add(outcome, "code", MeetingPhase.CONSULT, depth, f"{asker} -> {ask.to}: {reason}")
            if self.activity is not None:
                self.activity.note(asker, f"Gave up waiting for {ask.to}: {reason}",
                                   symbol=request.symbol, meeting_id=request.meeting_id)
            return _Served(asker=asker, ask=ask, declined=reason)
        except (asyncio.CancelledError, MeetingCancelledError):
            raise
        except _BudgetSpent:
            reason = "the meeting's optional call budget is spent"
            self._add(outcome, "code", MeetingPhase.CONSULT, depth, f"declined {asker} -> {ask.to}: {reason}")
            return _Served(asker=asker, ask=ask, declined=reason)
        except Exception as exc:
            reason = f"{ask.to} could not answer ({type(exc).__name__})"
            logger.warning("Consult %s -> %s failed: %s", asker, ask.to, exc)
            self._add(outcome, "code", MeetingPhase.CONSULT, depth, f"{asker} -> {ask.to}: {reason}")
            return _Served(asker=asker, ask=ask, declined=reason)
        finally:
            self._wait_end(asker, ask.to)
        self._add(
            outcome, ask.to, MeetingPhase.CONSULT, depth, reply.answer[:600],
            {"from": asker, "to": ask.to, "answering": asker, "status": reply.status,
             "confidence": reply.confidence, "cited_fields": reply.cited_fields},
        )
        return _Served(asker=asker, ask=ask, reply=reply)

    def _wait_begin(self, request: MeetingRequest, asker: str, to: str) -> None:
        """Show on the dashboard that ``asker`` is waiting for ``to``."""
        if self.activity is not None:
            self.activity.asked(asker, to, symbol=request.symbol, meeting_id=request.meeting_id)

    def _wait_end(self, asker: str, to: str) -> None:
        if self.activity is not None:
            self.activity.answered(asker, to)

    def _refusal(self, desk: _Desk, asker: str, ask: AgentAsk, chain: tuple[str, ...]) -> str:
        ok, why = self.roster.can_ask(ask.to)
        if not ok:
            return why
        if ask.to == asker:
            return "an agent cannot ask itself"
        if ask.to in chain:
            return f"{ask.to} is already waiting on this chain of asks; answering would loop"
        if desk.asked_of[ask.to] >= self.max_asks_per_agent:
            return f"{ask.to} has already been asked {self.max_asks_per_agent} times this meeting"
        if desk.calls >= self.max_calls - self.RESERVED_CALLS:
            return "the meeting's optional call budget is spent"
        return ""

    async def _consult(
        self, request: MeetingRequest, outcome: MeetingOutcome, desk: _Desk,
        asker: str, ask: AgentAsk, depth: int, chain: tuple[str, ...],
    ) -> AgentReply:
        asker_name = (self.roster.card(asker).name if self.roster.card(asker) else asker)

        def build() -> str:
            body = (
                f"TEAMMATE ASK\nFrom: {asker} ({asker_name})\nTask: {ask.task}\n"
                + (f"Why they need it: {ask.why}\n" if ask.why else "")
                + "\nDo exactly this task and reply in your schema (status, answer, cited_fields, "
                "confidence). "
                + (
                    "Leave `asks` empty unless you truly cannot answer without a third teammate."
                    if depth < self.max_ask_depth
                    else "You cannot ask anyone further; leave `asks` empty."
                )
            )
            return self._shared(request, desk=desk, role=ask.to) + "\n\n" + body

        value = await self._dcall(
            desk, request, role=ask.to, usage=f"{ask.to}:consult", build=build,
            mandatory=False, round_no=depth,
        )
        if not isinstance(value, AgentReply):
            raise RuntimeError(f"{ask.to} returned no reply")
        reply = value
        if reply.asks and depth < self.max_ask_depth:
            sub = await self._serve_asks(
                request, outcome, desk, asker=ask.to, asks=reply.asks,
                depth=depth + 1, chain=(*chain, ask.to),
            )
            if any(s.reply is not None for s in sub):
                prompt = (
                    "Your teammates answered what you asked:\n"
                    f"{_format_served(sub)}\n\n"
                    f"Now give your final answer to {asker}'s task. Do not ask anyone else."
                )
                try:
                    final = await self._dcall(
                        desk, request, role=ask.to, usage=f"{ask.to}:consult",
                        build=lambda: prompt, mandatory=False, round_no=depth,
                    )
                    if isinstance(final, AgentReply):
                        reply = final
                except (asyncio.TimeoutError, asyncio.CancelledError, MeetingCancelledError):
                    raise
                except Exception as exc:
                    logger.warning("Final consult answer from %s failed: %s", ask.to, exc)
        return reply

    # ------------------------------------------------------------------
    # Call plumbing
    # ------------------------------------------------------------------

    async def _dcall(
        self, desk: _Desk, request: MeetingRequest, *, role: str, usage: str,
        build: Callable[[], str], mandatory: bool, images: list[str] | None = None,
        round_no: int = 0,
    ):
        """One model call: serialised per agent, limited per meeting, budgeted if optional."""
        lock = desk.locks.setdefault(role, asyncio.Lock())
        async with lock:  # an agent's conversation is one thread
            async with desk.sem:  # at most ``max_parallel`` calls in flight
                if not mandatory and desk.calls >= self.max_calls - self.RESERVED_CALLS:
                    raise _BudgetSpent()
                return await self._call(
                    role=role, usage=usage, meeting_id=request.meeting_id, user=build(),
                    priority=request.priority, images=images,
                    timeout_seconds=_remaining(request.deadline_at), round_no=round_no,
                )

    def _shared(
        self, request: MeetingRequest, *, desk: _Desk | None = None, role: str | None = None
    ) -> str:
        """The meeting header; the context package only the first time an agent sees it."""
        header = (
            f"MEETING {request.meeting_id}\n"
            f"SYMBOL {request.symbol}\nSETUP {request.setup}\nREGIME {request.regime}\n"
            f"TRIGGER {request.trigger_kind} on {request.trigger_timeframe}\n"
            f"CANDLE {request.trigger_candle_open.isoformat() if request.trigger_candle_open else 'n/a'}\n\n"
        )
        if desk is not None and role is not None:
            if role in desk.has_context:
                return header + "(You already have this meeting's context package from your first message.)"
            desk.has_context.add(role)
        context_json = json.dumps(request.context, indent=1, default=str)[:120000]
        return header + f"CONTEXT PACKAGE:\n{context_json}"

    def _record_report(self, outcome: MeetingOutcome, role: str, report: AnalystReport) -> None:
        self._add(
            outcome, role, MeetingPhase.REPORTS, 0, report.summary,
            {"pre_vote": report.pre_vote, "confidence": report.confidence,
             "cited_fields": report.cited_fields, "invalidation": report.invalidation},
        )


def _lean(analysts: dict[str, AnalystReport]) -> str:
    if not analysts:
        return "no analyst pre-votes"
    counts = Counter(r.pre_vote for r in analysts.values())
    return ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))


def _format_served(served: list[_Served]) -> str:
    lines: list[str] = []
    for item in served:
        head = f"- You asked {item.ask.to}: {item.ask.task[:200]}"
        if item.reply is not None:
            note = " (already answered earlier)" if item.reused else ""
            lines.append(
                f"{head}\n  {item.ask.to} answered{note} [{item.reply.status}, "
                f"confidence {item.reply.confidence}]: {item.reply.answer}"
            )
        else:
            lines.append(f"{head}\n  DECLINED: {item.declined}")
    return "\n".join(lines)


__all__ = ["ANALYSTS", "DynamicMeetingRunner"]
