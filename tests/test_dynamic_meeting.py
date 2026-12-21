"""Dynamic trade meeting: agents are called when needed and can ask each other.

The dynamic runner must keep every fail-closed rule of the classic meeting (quorum of
3 of 4 including the Head Trader, missing voter/Critic means no trade, failing news
provider fails closed) while spending far fewer model calls, never running more than
``max_parallel`` of them at once, and letting agents ask each other for work.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from neeldesk.agents.activity import AgentActivityTracker
from neeldesk.agents.dynamic import DynamicMeetingRunner
from neeldesk.agents.meeting import MeetingRunner, MeetingStatus
from neeldesk.agents.prompts import load_desk_protocol, prompt_fingerprint
from neeldesk.agents.roster import PROTECTED_ROLES, Roster
from neeldesk.agents.schemas import schema_for
from neeldesk.execution.validator import OrderValidator
from tests.conftest import ScriptedModel
from tests.test_meeting import analyst, base_payloads, make_request

ANALYSTS = ("technical", "orderflow", "derivatives")


def chair(action: str = "VOTE_NOW", asks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"role": "head_trader", "action": action, "reason": f"chair says {action}", "asks": asks or []}


def reply(role: str, answer: str = "checked", asks: list[dict[str, Any]] | None = None,
          status: str = "DONE") -> dict[str, Any]:
    return {"role": role, "status": status, "answer": answer, "cited_fields": ["depth"],
            "confidence": 0.7, "asks": asks or []}


def ask(to: str, task: str = "check the thing", why: str = "it changes my vote") -> dict[str, Any]:
    return {"to": to, "task": task, "why": why}


def dyn_payloads(**kwargs: Any) -> dict[str, Any]:
    """Classic payloads plus everything the dynamic runner may ask a model for."""
    payloads = base_payloads(**kwargs)
    votes = kwargs.get("votes") or {}
    for role in ANALYSTS:
        payloads[f"{role}_dynreport"] = {**payloads[role], "asks": []}
        payloads[f"{role}_report"] = payloads[role]
        payloads[f"{role}_consult"] = reply(role)
    payloads["head_trader_chair"] = chair()
    for role in ("bull", "bear", "head_trader", "news", "position_manager", "reviewer"):
        payloads[f"{role}_consult"] = reply(role)
    payloads["_votes"] = votes
    payloads.pop("_votes")
    return payloads


class RecordingModel(ScriptedModel):
    """Remembers each agent's system prompt and how many calls ran at once."""

    def __init__(self, payloads: dict[str, Any], **kw: Any) -> None:
        super().__init__(payloads, **kw)
        self.systems: dict[str, str] = {}
        self.in_flight = 0
        self.max_in_flight = 0

    async def call(self, **kw: Any) -> Any:
        self.systems.setdefault(kw["role"], kw["system"])
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0.01)
            return await super().call(**kw)
        finally:
            self.in_flight -= 1


async def run_dyn(
    payloads: dict[str, Any] | None = None,
    *,
    news_configured: bool = False,
    runner: dict[str, Any] | None = None,
    model_cls: type[ScriptedModel] = ScriptedModel,
    **kwargs: Any,
):
    model = model_cls(payloads if payloads is not None else dyn_payloads(**kwargs))
    dynamic = DynamicMeetingRunner(
        model, validator=OrderValidator(), news_provider_configured=news_configured, **(runner or {})
    )
    outcome = await dynamic.run(make_request())
    return outcome, model


def called(model: ScriptedModel) -> list[str]:
    return [name for name, _ in model.calls]


# --------------------------------------------------------------------------
# Happy path and call savings
# --------------------------------------------------------------------------


async def test_unanimous_long_completes_without_calling_the_whole_desk() -> None:
    outcome, model = await run_dyn()
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    assert outcome.decision == "LONG" and outcome.plan is not None
    assert outcome.validation is not None and outcome.validation.ok
    names = called(model)
    for idle in ("news", "bull_consult", "bear_consult", "reviewer_consult", "technical_debate"):
        assert idle not in names, f"{idle} was called although nobody needed it"
    assert outcome.llm_calls == len(names)
    assert len(outcome.votes) == 4


async def test_dynamic_meeting_uses_fewer_calls_than_classic() -> None:
    classic_model = ScriptedModel(base_payloads())
    classic = await MeetingRunner(classic_model, validator=OrderValidator()).run(make_request())
    assert classic.status is MeetingStatus.COMPLETED
    outcome, model = await run_dyn()
    assert outcome.status is MeetingStatus.COMPLETED
    assert len(model.calls) < len(classic_model.calls)


async def test_outcome_reports_calls_and_skipped_steps() -> None:
    outcome, _ = await run_dyn()
    data = outcome.to_dict()
    assert data["llm_calls"] == outcome.llm_calls > 0
    assert any("news" in s for s in data["skipped"])


# --------------------------------------------------------------------------
# Limited parallelism
# --------------------------------------------------------------------------


@pytest.mark.parametrize("limit", [1, 2])
async def test_calls_in_flight_never_exceed_max_parallel(limit: int) -> None:
    outcome, model = await run_dyn(runner={"max_parallel": limit}, model_cls=RecordingModel)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    assert model.max_in_flight <= limit
    if limit == 2:
        assert model.max_in_flight == 2, "independent analysts should still overlap up to the limit"


# --------------------------------------------------------------------------
# Every agent knows the desk
# --------------------------------------------------------------------------


async def test_every_agent_prompt_carries_the_roster_and_the_teamwork_rules() -> None:
    outcome, model = await run_dyn(model_cls=RecordingModel)
    assert outcome.status is MeetingStatus.COMPLETED
    assert model.systems, "no agent was called"
    for role, system in model.systems.items():
        assert "DESK ROSTER" in system, role
        assert f"You are `{role}`" in system, role
        assert "HOW THIS DESK WORKS TOGETHER" in system, role
        for other in ("technical", "orderflow", "derivatives", "head_trader", "critic"):
            assert f"- {other} (" in system, f"{role} does not know about {other}"
    # No news provider: the roster says so, and the agent count follows.
    assert "news (News Analyst): UNAVAILABLE" in model.systems["technical"]
    assert "10 agents are on this desk" in model.systems["technical"]


async def test_a_switched_off_agent_disappears_from_every_roster() -> None:
    _, model = await run_dyn(runner={"disabled_roles": {"bull", "bear"}}, model_cls=RecordingModel)
    system = model.systems["technical"]
    assert "bull (Bull Advocate): UNAVAILABLE" in system
    assert "8 agents are on this desk" in system


def test_roster_never_removes_agents_that_hold_a_vote_or_the_veto() -> None:
    roster = Roster(disabled=set(PROTECTED_ROLES) | {"bull", "ghost"})
    assert set(roster.ignored_disable_requests) == set(PROTECTED_ROLES) | {"ghost"}
    assert all(roster.is_available(r) for r in PROTECTED_ROLES)
    assert not roster.is_available("bull")
    assert roster.can_ask("critic")[0] is False
    assert roster.can_ask("scanner")[0] is False
    assert roster.can_ask("orderflow") == (True, "")


def test_a_configured_news_provider_cannot_be_switched_off() -> None:
    runner = DynamicMeetingRunner(ScriptedModel({}), news_provider_configured=True, disabled_roles={"news"})
    assert runner.roster.is_available("news")


def test_prompt_fingerprint_covers_the_teamwork_rules() -> None:
    assert "ask" in load_desk_protocol().lower()
    assert len(prompt_fingerprint()) == 64


# --------------------------------------------------------------------------
# News: cheap gate first, fail-closed
# --------------------------------------------------------------------------


async def test_without_a_provider_the_news_agent_is_not_called() -> None:
    outcome, model = await run_dyn()
    assert "news" not in called(model)
    assert outcome.news_status == "NO_PROVIDER"


async def test_event_block_stops_the_meeting_before_any_analyst_is_paid_for() -> None:
    outcome, model = await run_dyn(news_configured=True, event_block=True, news_status="OK")
    assert outcome.status is MeetingStatus.REJECTED
    assert "event risk" in outcome.reason
    assert called(model) == ["news"]


async def test_configured_but_failing_news_provider_fails_closed() -> None:
    outcome, model = await run_dyn(news_configured=True, news_status="PROVIDER_ERROR")
    assert outcome.status is MeetingStatus.REJECTED
    assert "fails closed" in outcome.reason
    assert called(model) == ["news"]


async def test_news_call_failure_with_a_provider_fails_closed() -> None:
    payloads = dyn_payloads()
    payloads.pop("news")
    outcome, _ = await run_dyn(payloads, news_configured=True)
    assert outcome.status is MeetingStatus.REJECTED
    assert outcome.news_status == "PROVIDER_ERROR"


# --------------------------------------------------------------------------
# Skipping what cannot matter
# --------------------------------------------------------------------------


async def test_two_analysts_pre_voting_no_trade_stops_the_meeting() -> None:
    votes = {"technical": "NO_TRADE", "orderflow": "NO_TRADE", "derivatives": "LONG", "head_trader": "LONG"}
    outcome, model = await run_dyn(votes=votes)
    assert outcome.status is MeetingStatus.NO_TRADE and outcome.plan is None
    assert called(model) == [f"{r}_dynreport" for r in ANALYSTS]
    assert outcome.skipped


async def test_early_exit_can_be_switched_off() -> None:
    votes = {"technical": "NO_TRADE", "orderflow": "NO_TRADE", "derivatives": "LONG", "head_trader": "LONG"}
    outcome, model = await run_dyn(votes=votes, runner={"early_exit_no_trade": False})
    assert outcome.status is MeetingStatus.NO_TRADE
    assert "head_trader_chair" in called(model)


async def test_head_trader_vote_is_not_requested_when_no_quorum_is_possible() -> None:
    payloads = dyn_payloads()
    for role, vote in zip(ANALYSTS, ("LONG", "SHORT", "NO_TRADE")):
        payloads[f"{role}_vote"] = {
            "role": role, "final_vote": vote, "confidence": 0.6,
            "changed_from_pre_vote": False, "change_reason": "", "reason": "split",
        }
    outcome, model = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.NO_TRADE
    assert "head_trader_vote" not in called(model)
    assert "head_trader_plan" not in called(model)
    assert len(outcome.votes) == 3
    assert "not requested" in outcome.reason


async def test_quorum_still_needs_the_head_trader() -> None:
    votes = {"technical": "LONG", "orderflow": "LONG", "derivatives": "LONG", "head_trader": "NO_TRADE"}
    outcome, _ = await run_dyn(votes=votes)
    assert outcome.status is MeetingStatus.NO_TRADE and outcome.plan is None
    assert "Head Trader" in outcome.reason


# --------------------------------------------------------------------------
# The Head Trader chairs: consult on demand, or stop
# --------------------------------------------------------------------------


async def test_chair_consults_bull_and_bear_only_when_it_asks() -> None:
    rounds = {"n": 0}

    def chair_script(_user: str) -> dict[str, Any]:
        rounds["n"] += 1
        if rounds["n"] == 1:
            return chair("CONSULT", [ask("bull", "make the LONG case"), ask("bear", "make the SHORT case")])
        return chair("VOTE_NOW")

    payloads = dyn_payloads()
    payloads["head_trader_chair"] = chair_script
    outcome, model = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    names = called(model)
    assert names.count("bull_consult") == 1 and names.count("bear_consult") == 1
    assert names.count("head_trader_chair") == 2
    consults = [t for t in outcome.transcript if t.phase == "CONSULT"]
    assert any(t.payload.get("from") == "head_trader" and t.payload.get("to") == "bull" for t in consults)
    bull_prompt = next(u for n, u in model.calls if n == "bull_consult")
    assert "make the LONG case" in bull_prompt and "From: head_trader" in bull_prompt


async def test_chair_no_trade_ends_the_meeting_without_votes() -> None:
    payloads = dyn_payloads()
    payloads["head_trader_chair"] = chair("NO_TRADE")
    outcome, model = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.NO_TRADE and outcome.plan is None
    assert not any(n.endswith("_vote") for n in called(model))
    assert "closed the meeting" in outcome.reason


async def test_the_last_chair_round_cannot_consult() -> None:
    payloads = dyn_payloads()
    payloads["head_trader_chair"] = chair("CONSULT", [ask("bull")])
    outcome, model = await run_dyn(payloads, runner={"max_chair_rounds": 1})
    assert outcome.status is MeetingStatus.COMPLETED
    assert "bull_consult" not in called(model)


# --------------------------------------------------------------------------
# Agents ask each other
# --------------------------------------------------------------------------


async def test_an_analyst_can_ask_a_teammate_and_gets_the_answer_back() -> None:
    payloads = dyn_payloads()
    payloads["technical_dynreport"] = {
        **analyst("technical", "LONG"), "asks": [ask("orderflow", "is the bid wall at 97 real?")],
    }
    payloads["orderflow_consult"] = reply("orderflow", "the 97 wall is 3x our size")
    outcome, model = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    names = called(model)
    assert names.count("orderflow_consult") == 1
    assert names.count("technical_report") == 1, "the asker revises once the answer is in"
    assert names.index("orderflow_consult") > names.index("derivatives_dynreport")
    revision_prompt = next(u for n, u in model.calls if n == "technical_report")
    assert "the 97 wall is 3x our size" in revision_prompt
    consult_prompt = next(u for n, u in model.calls if n == "orderflow_consult")
    assert "is the bid wall at 97 real?" in consult_prompt
    assert "CONTEXT PACKAGE" not in consult_prompt, "orderflow already holds the context"
    first_pre_vote = next(p for p in outcome.pre_votes if p["role"] == "technical")
    assert first_pre_vote["direction"] == "LONG"


async def test_the_independent_pre_vote_is_kept_when_an_answer_changes_the_view() -> None:
    payloads = dyn_payloads()
    payloads["technical_dynreport"] = {**analyst("technical", "LONG"), "asks": [ask("orderflow")]}
    payloads["technical_report"] = analyst("technical", "SHORT", 0.4)
    outcome, _ = await run_dyn(payloads)
    first = next(p for p in outcome.pre_votes if p["role"] == "technical")
    assert first["direction"] == "LONG"
    assert any("revised pre-vote LONG -> SHORT" in t.summary for t in outcome.transcript)


async def test_a_reply_can_ask_a_third_agent_down_to_the_depth_limit() -> None:
    state = {"n": 0}

    def orderflow_script(_user: str) -> dict[str, Any]:
        state["n"] += 1
        if state["n"] == 1:
            return reply("orderflow", "need funding first", asks=[ask("derivatives", "funding cost for 8h?")])
        return reply("orderflow", "funding is cheap, so the size is fine")

    payloads = dyn_payloads()
    payloads["technical_dynreport"] = {**analyst("technical", "LONG"), "asks": [ask("orderflow")]}
    payloads["orderflow_consult"] = orderflow_script
    payloads["derivatives_consult"] = reply("derivatives", "funding 0.01% per 8h")
    outcome, model = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    names = called(model)
    assert names.count("derivatives_consult") == 1
    assert names.count("orderflow_consult") == 2, "asked again with the third agent's answer"
    final_prompt = [u for n, u in model.calls if n == "orderflow_consult"][1]
    assert "funding 0.01% per 8h" in final_prompt


async def test_depth_limit_stops_the_chain() -> None:
    payloads = dyn_payloads()
    payloads["technical_dynreport"] = {**analyst("technical", "LONG"), "asks": [ask("orderflow")]}
    payloads["orderflow_consult"] = reply("orderflow", "need more", asks=[ask("derivatives")])
    outcome, model = await run_dyn(payloads, runner={"max_ask_depth": 1})
    assert outcome.status is MeetingStatus.COMPLETED
    assert "derivatives_consult" not in called(model)


async def test_asking_back_up_the_chain_is_declined() -> None:
    payloads = dyn_payloads()
    payloads["technical_dynreport"] = {**analyst("technical", "LONG"), "asks": [ask("orderflow")]}
    payloads["orderflow_consult"] = reply("orderflow", "ask technical", asks=[ask("technical", "what do you think?")])
    outcome, model = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.COMPLETED
    assert "technical_consult" not in called(model)
    assert any("would loop" in t.summary for t in outcome.transcript)


async def test_an_agent_cannot_ask_itself_or_an_unavailable_agent() -> None:
    payloads = dyn_payloads()
    payloads["technical_dynreport"] = {
        **analyst("technical", "LONG"), "asks": [ask("technical", "ask me"), ask("bull", "argue")],
    }
    outcome, model = await run_dyn(payloads, runner={"disabled_roles": {"bull"}})
    assert outcome.status is MeetingStatus.COMPLETED
    names = called(model)
    assert "technical_consult" not in names and "bull_consult" not in names
    declined = [t.summary for t in outcome.transcript if "declined" in t.summary]
    assert any("cannot ask itself" in d for d in declined)
    assert any("unavailable" in d for d in declined)


async def test_the_same_ask_is_answered_once() -> None:
    payloads = dyn_payloads()
    payloads["technical_dynreport"] = {**analyst("technical", "LONG"), "asks": [ask("derivatives", "Funding cost?")]}
    payloads["orderflow_dynreport"] = {**analyst("orderflow", "LONG"), "asks": [ask("derivatives", "funding   COST?")]}
    outcome, model = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.COMPLETED
    assert called(model).count("derivatives_consult") == 1
    assert called(model).count("technical_report") == 1 and called(model).count("orderflow_report") == 1


async def test_a_spent_call_budget_declines_asks_but_the_meeting_still_decides() -> None:
    payloads = dyn_payloads()
    payloads["technical_dynreport"] = {**analyst("technical", "LONG"), "asks": [ask("orderflow")]}
    payloads["head_trader_chair"] = chair("CONSULT", [ask("bull"), ask("bear")])
    outcome, model = await run_dyn(payloads, runner={"max_calls": 8})
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    names = called(model)
    assert not any(n.endswith("_consult") for n in names)
    assert any("budget" in t.summary for t in outcome.transcript)


async def test_a_failed_optional_consult_does_not_fail_the_meeting() -> None:
    payloads = dyn_payloads()
    payloads["head_trader_chair"] = chair("CONSULT", [ask("reviewer", "base rates?")])
    payloads.pop("reviewer_consult")
    outcome, _ = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    assert any("could not answer" in t.summary for t in outcome.transcript)


class _SlowTeammate(ScriptedModel):
    """Answers every call at once except ``slow_schema``, which never comes back in time."""

    def __init__(self, payloads: dict[str, Any], *, slow_schema: str, tracker: AgentActivityTracker,
                 **kw: Any) -> None:
        super().__init__(payloads, **kw)
        self.slow_schema = slow_schema
        self.tracker = tracker
        self.seen_while_asking: dict[str, Any] = {}

    async def call(self, **kw: Any) -> Any:
        if kw["schema_name"] == self.slow_schema:
            self.seen_while_asking = next(
                a for a in self.tracker.snapshot()["agents"] if a["role"] == "technical"
            )
            await asyncio.sleep(30)
        return await super().call(**kw)


def _technical_asks_orderflow() -> dict[str, Any]:
    payloads = dyn_payloads()
    payloads["technical_dynreport"] = {
        **analyst("technical", "LONG"), "asks": [ask("orderflow", "is the bid wall at 97 real?")],
    }
    return payloads


async def test_the_dashboard_shows_the_asker_waiting_while_the_teammate_answers() -> None:
    tracker = AgentActivityTracker()
    seen: dict[str, Any] = {}

    class Probe(ScriptedModel):
        async def call(self, **kw: Any) -> Any:
            if kw["schema_name"] == "orderflow_consult":
                seen.update(next(a for a in tracker.snapshot()["agents"] if a["role"] == "technical"))
            return await super().call(**kw)

    payloads = _technical_asks_orderflow()
    payloads["orderflow_consult"] = reply("orderflow", "the 97 wall is 3x our size")
    runner = DynamicMeetingRunner(
        Probe(payloads), validator=OrderValidator(), news_provider_configured=False, activity=tracker
    )
    outcome = await runner.run(make_request())
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    assert seen["status"] == "waiting" and seen["waiting_on"] == ["orderflow"]
    assert seen["task"] == "Waiting for Order-Flow Analyst"
    technical = next(a for a in tracker.snapshot()["agents"] if a["role"] == "technical")
    assert technical["waiting_on"] == [] and technical["status"] == "idle", "the wait always ends"


async def test_a_teammate_that_never_answers_is_given_up_on_and_the_meeting_goes_on() -> None:
    tracker = AgentActivityTracker()
    model = _SlowTeammate(_technical_asks_orderflow(), slow_schema="orderflow_consult", tracker=tracker)
    runner = DynamicMeetingRunner(
        model, validator=OrderValidator(), news_provider_configured=False, activity=tracker,
        ask_timeout_seconds=0.2,
    )
    started = asyncio.get_running_loop().time()
    outcome = await runner.run(make_request())
    assert asyncio.get_running_loop().time() - started < 10, "must not wait for the meeting deadline"
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    assert any("did not answer within" in t.summary for t in outcome.transcript)
    assert model.seen_while_asking["status"] == "waiting"
    assert "technical_report" not in called(model), "no answer, so the asker keeps its own report"
    technical = next(a for a in tracker.snapshot()["agents"] if a["role"] == "technical")
    assert technical["waiting_on"] == []


async def test_the_meeting_deadline_still_beats_the_ask_timeout() -> None:
    from datetime import UTC, datetime, timedelta

    tracker = AgentActivityTracker()
    model = _SlowTeammate(_technical_asks_orderflow(), slow_schema="orderflow_consult", tracker=tracker)
    runner = DynamicMeetingRunner(
        model, validator=OrderValidator(), news_provider_configured=False, activity=tracker,
        ask_timeout_seconds=60,
    )
    outcome = await runner.run(make_request(deadline_at=datetime.now(tz=UTC) + timedelta(seconds=2)))
    assert outcome.status is not MeetingStatus.COMPLETED, "a meeting that ran out of time is no trade"
    technical = next(a for a in tracker.snapshot()["agents"] if a["role"] == "technical")
    assert technical["waiting_on"] == [], "even a cancelled wait is cleared"


# --------------------------------------------------------------------------
# Fail-closed rules carried over from the classic meeting
# --------------------------------------------------------------------------


async def test_a_missing_analyst_report_means_no_trade() -> None:
    payloads = dyn_payloads()
    payloads.pop("orderflow_dynreport")
    outcome, _ = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.FAILED and outcome.plan is None
    assert "orderflow" in outcome.reason


async def test_a_missing_voter_means_no_trade() -> None:
    payloads = dyn_payloads()
    payloads.pop("derivatives_vote")
    outcome, _ = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.FAILED and outcome.plan is None
    assert "derivatives" in outcome.reason


async def test_a_missing_head_trader_vote_means_no_trade() -> None:
    payloads = dyn_payloads()
    payloads.pop("head_trader_vote")
    outcome, _ = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.FAILED and outcome.plan is None


async def test_a_failing_chair_goes_straight_to_the_vote() -> None:
    payloads = dyn_payloads()
    payloads.pop("head_trader_chair")
    outcome, _ = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason


async def test_a_missing_critic_means_no_trade() -> None:
    payloads = dyn_payloads()
    payloads.pop("critic")
    outcome, _ = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.FAILED and outcome.plan is None


async def test_double_critic_veto_still_ends_as_no_trade() -> None:
    outcome, _ = await run_dyn(critic_verdicts=["VETO", "VETO"])
    assert outcome.status is MeetingStatus.REJECTED and outcome.plan is None
    assert outcome.revisions == 1


async def test_a_missing_position_manager_report_does_not_block_the_plan() -> None:
    payloads = dyn_payloads()
    payloads.pop("position_manager_report")
    outcome, _ = await run_dyn(payloads)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason


# --------------------------------------------------------------------------
# Schemas stay valid for strict structured output
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "usage",
    ["technical:dynreport", "orderflow:dynreport", "derivatives:dynreport",
     "head_trader:chair", "bull:consult", "news:consult", "reviewer:consult"],
)
def test_dynamic_schemas_are_strict(usage: str) -> None:
    schema = schema_for(usage)
    asks = schema["properties"]["asks"]["items"]
    assert "$ref" not in asks
    assert asks["additionalProperties"] is False
    assert set(asks["required"]) == {"to", "task", "why"}
    assert "critic" not in asks["properties"]["to"]["enum"]
    assert "scanner" not in asks["properties"]["to"]["enum"]


def test_nested_objects_keep_their_shape_in_the_strict_schema() -> None:
    """A ``$ref`` must resolve to its definition, never to an empty ``{}``.

    Before this was fixed, ``trigger`` and the ``take_profits`` items of the Head Trader's
    plan (and any ``asks``) reached the model as ``{}``: no fields, no types.
    """
    plan = schema_for("head_trader:plan")["properties"]
    assert set(plan["trigger"]["properties"]) == {"type", "timeframe", "price"}
    assert plan["trigger"]["additionalProperties"] is False
    assert set(plan["take_profits"]["items"]["properties"]) == {"r", "price", "close_pct"}
    assert plan["take_profits"]["items"]["required"]


async def test_concurrent_meetings_keep_their_own_symbol_in_the_activity_feed() -> None:
    """Two meetings on one runner must not stamp each other's symbol on their events."""
    tracker = AgentActivityTracker()
    model = ScriptedModel(dyn_payloads())
    runner = DynamicMeetingRunner(model, validator=OrderValidator(), activity=tracker)
    first = make_request(meeting_id="mtg_a", decision_id="dec_a", symbol="AAAUSDT")
    second = make_request(meeting_id="mtg_b", decision_id="dec_b", symbol="BBBUSDT")
    await asyncio.gather(runner.run(first), runner.run(second))
    expected = {"mtg_a": "AAAUSDT", "mtg_b": "BBBUSDT"}
    events = [e for e in tracker.snapshot(limit=1000)["events"] if e.get("meeting_id") in expected]
    assert events, "the meetings produced no activity"
    for event in events:
        assert event["symbol"] == expected[event["meeting_id"]], event
