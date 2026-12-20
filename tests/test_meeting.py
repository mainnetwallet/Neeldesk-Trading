"""Trade-meeting protocol tests.

Verifies the five-stage flow and, critically, that every failure path is
fail-closed (spec sections 7.1, 7.2, 16):

* a missing voter, Head Trader or Critic means NO_TRADE;
* a configured-but-failing news provider means NO_TRADE;
* a missed deadline means NO_TRADE;
* a double Critic veto ends the meeting as NO_TRADE;
* the quorum is 3 of 4 **including** the Head Trader.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from neeldesk.agents.meeting import MeetingRequest, MeetingRunner, MeetingStatus
from neeldesk.execution.validator import OrderValidator

FUTURE = lambda: (datetime.now(tz=UTC) + timedelta(minutes=10)).isoformat()  # noqa: E731


def head_plan(direction: str = "LONG") -> dict[str, Any]:
    if direction == "LONG":
        return {
            "role": "head_trader", "setup": "S1", "regime": "TREND_UP", "symbol": "TESTUSDT",
            "direction": "LONG",
            "trigger": {"type": "MARKET", "timeframe": "15m", "price": "100"},
            "entry_zone": ["99.5", "100.5"], "stop_loss": "97",
            "take_profits": [
                {"r": 1, "price": None, "close_pct": 50},
                {"r": 2, "price": None, "close_pct": 50},
            ],
            "trail": {"mode": "ATR", "atr_mult": 2.5, "channel_lookback": 0},
            "margin_pct": "20", "leverage": 10, "invalidation": ["close below 97"],
            "valid_until": FUTURE(), "time_stop_bars": 8, "confidence": 0.6,
            "size_reason": "20% of a 100 USDT book at 10x clears the 5 USDT minimum",
            "thesis": "trend pullback into EMA20",
            "evidence": [{"field": "ema20_15m", "value": "100", "note": "support"}],
            "loss_at_stop_usdt": "6.00",
        }
    return {
        "role": "head_trader", "setup": "S1", "regime": "TREND_DOWN", "symbol": "TESTUSDT",
        "direction": "SHORT",
        "trigger": {"type": "MARKET", "timeframe": "15m", "price": "100"},
        "entry_zone": ["99.5", "100.5"], "stop_loss": "103",
        "take_profits": [{"r": 1, "price": None, "close_pct": 100}],
        "trail": {"mode": "ATR", "atr_mult": 2.5, "channel_lookback": 0},
        "margin_pct": "20", "leverage": 10, "invalidation": ["close above 103"],
        "valid_until": FUTURE(), "time_stop_bars": 8, "confidence": 0.6,
        "size_reason": "20% of a 100 USDT book at 10x clears the 5 USDT minimum",
        "thesis": "failed rally", "evidence": [], "loss_at_stop_usdt": "6.00",
    }


def analyst(role: str, vote: str = "LONG", confidence: float = 0.7) -> dict[str, Any]:
    return {
        "role": role, "summary": f"{role} sees a trend", "key_levels": ["97"],
        "cited_fields": ["ema20_15m"], "pre_vote": vote, "confidence": confidence,
        "invalidation": "close below 97", "would_prove_wrong": "loss of EMA",
        "data_quality_concern": "",
    }


def final_vote(role: str, direction: str) -> dict[str, Any]:
    return {
        "role": role, "final_vote": direction, "confidence": 0.65,
        "changed_from_pre_vote": False, "change_reason": "", "reason": "structure holds",
    }


def base_payloads(
    *,
    votes: dict[str, str] | None = None,
    news_status: str = "NO_PROVIDER",
    event_block: bool = False,
    critic_verdicts: list[str] | None = None,
    missing_roles: set[str] | None = None,
) -> dict[str, Any]:
    votes = votes or {
        "technical": "LONG", "orderflow": "LONG", "derivatives": "LONG", "head_trader": "LONG",
    }
    critic_verdicts = critic_verdicts or ["APPROVE"]
    missing_roles = missing_roles or set()
    state = {"critic": 0}

    def critic(_user: str) -> dict[str, Any]:
        index = min(state["critic"], len(critic_verdicts) - 1)
        state["critic"] += 1
        verdict = critic_verdicts[index]
        return {
            "role": "critic", "verdict": verdict,
            "premortem": "stopped when 97 fails on a funding flush",
            "numeric_checks": ["stop below entry zone"],
            "veto_reasons": ["loss_at_stop does not match"] if verdict == "VETO" else [],
            "stop_side_ok": True, "stop_before_liquidation_ok": True,
            "loss_at_stop_ok": verdict == "APPROVE", "min_notional_ok": True,
            "sizing_comment": "ok",
        }

    payloads: dict[str, Any] = {
        "critic": critic,
        "technical": analyst("technical", votes["technical"]),
        "orderflow": analyst("orderflow", votes["orderflow"]),
        "derivatives": analyst("derivatives", votes["derivatives"]),
        "technical_debate": {"role": "technical", "round": 1, "argument": "structure holds at 97",
                             "rebuttal_to": "", "questions": [], "answers": []},
        "orderflow_debate": {"role": "orderflow", "round": 1, "argument": "bids stacked at 97",
                             "rebuttal_to": "", "questions": [], "answers": []},
        "derivatives_debate": {"role": "derivatives", "round": 1, "argument": "funding neutral",
                               "rebuttal_to": "", "questions": [], "answers": []},
        "bull": {"role": "bull", "round": 1, "argument": "uptrend with stacked bids at 97",
                 "rebuttal_to": "", "questions": [], "answers": []},
        "bear": {"role": "bear", "round": 1, "argument": "range risk into funding",
                 "rebuttal_to": "", "questions": [], "answers": []},
        "technical_vote": final_vote("technical", votes["technical"]),
        "orderflow_vote": final_vote("orderflow", votes["orderflow"]),
        "derivatives_vote": final_vote("derivatives", votes["derivatives"]),
        "head_trader_vote": final_vote("head_trader", votes["head_trader"]),
        "head_trader_plan": lambda _u: head_plan(votes["head_trader"]),
        "news": {
            "role": "news", "data_status": news_status,
            "summary": "no news provider configured" if news_status == "NO_PROVIDER" else "provider failing",
            "event_block": event_block,
            "block_reason": "FOMC in 30 minutes" if event_block else "",
            "headlines": [], "impact": "HIGH" if event_block else "NONE",
        },
        "position_manager_report": {
            "role": "position_manager", "open_positions": 0, "total_exposure_pct": 0.0,
            "available_margin": "100", "loss_at_stop_total": "0", "correlated_symbols": [],
            "summary": "flat, full margin available", "recommendation": "ROOM_FOR_TRADE",
        },
        "reviewer_history": {
            "role": "reviewer", "sample_size": 0, "wins": 0, "losses": 0,
            "expectancy_r": None, "win_rate": None, "summary": "no history",
            "similar_trades_note": "",
        },
    }
    for role in missing_roles:
        payloads.pop(role, None)
    return payloads


def make_request(**overrides) -> MeetingRequest:
    payload = dict(
        meeting_id="mtg_1", decision_id="dec_1", symbol="TESTUSDT", setup="S1",
        regime="TREND_UP", trigger_kind="SETUP_SIGNAL", trigger_timeframe="15m",
        trigger_candle_open=datetime.now(tz=UTC),
        context={
            "last_price": "100", "equity": "100", "available_margin": "100",
            "data_age_seconds": 0.5, "spread_bps": "1.0",
            "filters": {
                "symbol": "TESTUSDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "1000"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ],
            },
            "signal_direction": "LONG", "book": "PAPER",
        },
        deadline_at=datetime.now(tz=UTC) + timedelta(minutes=5),
    )
    payload.update(overrides)
    return MeetingRequest(**payload)


async def run_meeting(scripted, **kwargs):
    from tests.conftest import ScriptedModel

    model = ScriptedModel(base_payloads(**kwargs))
    runner = MeetingRunner(
        model,
        validator=OrderValidator(),
        news_provider_configured=kwargs.get("news_status") == "PROVIDER_ERROR",
    )
    return await runner.run(make_request())


# --------------------------------------------------------------------------
# Happy path and quorum
# --------------------------------------------------------------------------


async def test_unanimous_long_produces_a_valid_plan() -> None:
    outcome = await run_meeting(None)
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    assert outcome.decision == "LONG"
    assert outcome.plan is not None
    assert outcome.validation is not None and outcome.validation.ok
    assert outcome.critic_verdict == "APPROVE"
    assert len(outcome.votes) == 4


async def test_three_of_four_without_head_trader_is_no_trade() -> None:
    outcome = await run_meeting(
        None,
        votes={"technical": "LONG", "orderflow": "LONG", "derivatives": "LONG", "head_trader": "NO_TRADE"},
    )
    assert outcome.status is MeetingStatus.NO_TRADE
    assert outcome.plan is None
    assert "Head Trader" in outcome.reason


async def test_two_two_split_is_no_trade() -> None:
    outcome = await run_meeting(
        None,
        votes={"technical": "LONG", "orderflow": "LONG", "derivatives": "SHORT", "head_trader": "SHORT"},
    )
    assert outcome.status is MeetingStatus.NO_TRADE
    assert outcome.plan is None


async def test_two_long_two_short_never_reaches_quorum() -> None:
    outcome = await run_meeting(
        None,
        votes={"technical": "LONG", "orderflow": "SHORT", "derivatives": "LONG", "head_trader": "SHORT"},
    )
    assert outcome.status is MeetingStatus.NO_TRADE


# --------------------------------------------------------------------------
# News: fail-closed
# --------------------------------------------------------------------------


async def test_news_event_block_rejects_the_meeting() -> None:
    outcome = await run_meeting(None, event_block=True)
    assert outcome.status is MeetingStatus.REJECTED
    assert outcome.plan is None
    assert "event risk" in outcome.reason


async def test_configured_but_failing_news_provider_fails_closed() -> None:
    """A provider that is configured and broken must not be treated as "no news"."""
    outcome = await run_meeting(None, news_status="PROVIDER_ERROR")
    assert outcome.status is MeetingStatus.REJECTED
    assert outcome.plan is None
    assert "fails closed" in outcome.reason


async def test_no_news_provider_is_allowed() -> None:
    outcome = await run_meeting(None, news_status="NO_PROVIDER")
    assert outcome.status is MeetingStatus.COMPLETED
    assert outcome.news_status == "NO_PROVIDER"


# --------------------------------------------------------------------------
# Critic veto
# --------------------------------------------------------------------------


async def test_double_veto_ends_the_meeting_as_no_trade() -> None:
    outcome = await run_meeting(None, critic_verdicts=["VETO", "VETO"])
    assert outcome.status is MeetingStatus.REJECTED
    assert outcome.plan is None
    assert outcome.revisions == 1, "exactly one revision is allowed"
    assert "vetoed the plan twice" in outcome.reason


async def test_veto_then_approve_succeeds() -> None:
    outcome = await run_meeting(None, critic_verdicts=["VETO", "APPROVE"])
    assert outcome.status is MeetingStatus.COMPLETED
    assert outcome.plan is not None
    assert outcome.revisions == 1


# --------------------------------------------------------------------------
# Missing participants: fail-closed
# --------------------------------------------------------------------------


async def test_missing_analyst_means_no_meeting() -> None:
    outcome = await run_meeting(None, missing_roles={"derivatives"})
    assert outcome.status is MeetingStatus.FAILED
    assert "missing analyst" in outcome.reason


async def test_missing_voter_means_no_plan() -> None:
    """``technical_vote`` is one of the four binding votes; without it there is no quorum."""
    outcome = await run_meeting(None, missing_roles={"technical_vote"})
    assert outcome.status is MeetingStatus.FAILED
    assert outcome.plan is None
    assert "voter" in outcome.reason


async def test_missing_head_trader_vote_means_no_plan() -> None:
    outcome = await run_meeting(None, missing_roles={"head_trader_vote"})
    assert outcome.status is MeetingStatus.FAILED
    assert "head_trader" in outcome.reason
    assert outcome.plan is None


async def test_missing_critic_means_no_plan() -> None:
    """No Critic means no pre-mortem, and therefore no plan (spec section 7.1).

    The meeting is reported as FAILED (the Critic did not respond) rather than
    REJECTED (it responded with a veto).  Either way the essential guarantee
    holds: no plan reaches the executor.
    """
    outcome = await run_meeting(None, missing_roles={"critic"})
    assert outcome.status is MeetingStatus.FAILED
    assert outcome.plan is None
    assert "Critic" in outcome.reason


async def test_missing_head_trader_plan_means_no_plan() -> None:
    outcome = await run_meeting(None, missing_roles={"head_trader_plan"})
    assert outcome.status is MeetingStatus.FAILED
    assert outcome.plan is None


# --------------------------------------------------------------------------
# Transcript, votes and determinism
# --------------------------------------------------------------------------


async def test_transcript_records_every_stage() -> None:
    outcome = await run_meeting(None)
    phases = {entry.phase for entry in outcome.transcript}
    assert "REPORTS" in phases
    assert "DISCUSSION" in phases
    assert "VOTE" in phases
    assert "PLAN" in phases
    assert "PREMORTEM" in phases
    # Sequence numbers must be strictly increasing.
    seqs = [entry.seq for entry in outcome.transcript]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


async def test_votes_record_roles_and_directions() -> None:
    outcome = await run_meeting(None)
    roles = {v["role"] for v in outcome.votes}
    assert roles == {"technical", "orderflow", "derivatives", "head_trader"}
    assert all(v["final_vote"] == "LONG" for v in outcome.votes)


async def test_outcome_is_json_safe() -> None:
    import json

    outcome = await run_meeting(None)
    json.dumps(outcome.to_dict())


async def test_setup_label_is_relabelled_when_direction_disagrees() -> None:
    """Spec section 6: a signal name survives only when the direction agrees."""
    from tests.conftest import ScriptedModel

    payloads = base_payloads(
        votes={"technical": "SHORT", "orderflow": "SHORT", "derivatives": "SHORT", "head_trader": "SHORT"}
    )
    model = ScriptedModel(payloads)
    runner = MeetingRunner(model, validator=OrderValidator())
    outcome = await runner.run(make_request())
    assert outcome.status is MeetingStatus.COMPLETED
    assert outcome.plan is not None
    assert outcome.plan.setup.value == "AGENT", (
        "a SHORT trade cannot carry the LONG S1 signal's name"
    )


async def test_meeting_times_out_without_a_plan() -> None:
    """A meeting past its deadline produces no plan (spec section 5).

    The scripted model is instant, so the deadline is driven to a value that has
    already passed: the runner must then refuse to produce a plan rather than
    finishing "late" and handing the engine a stale trigger.
    """
    from tests.conftest import ScriptedModel

    model = ScriptedModel(base_payloads())
    runner = MeetingRunner(model, validator=OrderValidator())
    request = make_request(deadline_at=datetime.now(tz=UTC) - timedelta(seconds=1))
    outcome = await runner.run(request)
    assert outcome.plan is None
    assert outcome.status in {MeetingStatus.TIMED_OUT, MeetingStatus.FAILED}
