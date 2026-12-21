"""Agent sessions: retries, in-conversation repair and memory across calls.

Three layers are covered:

* ``AgentSession`` on its own, against a scripted client;
* the model client's transport (history on the wire, retryable vs rejected);
* the meeting runner, to prove a flaky model no longer sinks a meeting and that each
  agent carries its own context from stage to stage without seeing anyone else's.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest
from pydantic import Field

from neeldesk.agents.activity import AgentActivityTracker
from neeldesk.agents.llm import (
    ApiSurface,
    ChatTurn,
    CircuitOpenError,
    LLMResult,
    LLMUnavailable,
    MeetingCancelledError,
    OpenAIClient,
    _chat_messages,
)
from neeldesk.agents.meeting import MeetingRunner, MeetingStatus
from neeldesk.agents.schemas import StrictModel
from neeldesk.agents.session import AgentSession, RetryPolicy
from neeldesk.config import Settings
from neeldesk.execution.validator import OrderValidator
from tests.conftest import ScriptedModel, json_response
from tests.test_meeting import base_payloads, make_request

# --------------------------------------------------------------------------
# A scripted client for AgentSession
# --------------------------------------------------------------------------


class Reply(StrictModel):
    role: Literal["technical"]
    answer: str
    confidence: float = Field(ge=0, le=1)


GOOD = {"role": "technical", "answer": "range-bound", "confidence": 0.6}
SCHEMA: dict[str, Any] = {"type": "object"}
FAST = RetryPolicy(max_attempts=4, base_delay=2.0, max_delay=30.0, jitter=0.0, repair_turns=2)


class ScriptClient:
    """Plays back a list of outcomes: an exception is raised, a dict is returned as
    parsed JSON, a string is returned as unparsable text."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[SimpleNamespace] = []

    async def call(self, *, user: str, history: Any = None, images: Any = None,
                   timeout_seconds: float | None = None, **_: Any) -> LLMResult:
        self.calls.append(
            SimpleNamespace(user=user, history=list(history or []), images=images,
                            timeout=timeout_seconds)
        )
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, dict):
            text, parsed = json.dumps(step), step
        else:
            text, parsed = step, None
        return LLMResult(text=text, parsed=parsed, surface=ApiSurface.RESPONSES,
                         model="m", tokens_in=10, tokens_out=5)


def make_session(script: list[Any], *, policy: RetryPolicy = FAST) -> tuple[AgentSession, ScriptClient, list[float], list[tuple[str, dict]]]:
    client = ScriptClient(script)
    sleeps: list[float] = []
    events: list[tuple[str, dict]] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    session = AgentSession(
        client,  # type: ignore[arg-type]
        role="technical", meeting_id="m1", system="sys", policy=policy,
        on_event=lambda kind, data: events.append((kind, data)), sleep=fake_sleep,
    )
    return session, client, sleeps, events


async def ask(session: AgentSession, question: str = "Q1", **kwargs: Any):
    return await session.ask(question, model_cls=Reply, schema=SCHEMA, schema_name="technical", **kwargs)


# --------------------------------------------------------------------------
# Retries
# --------------------------------------------------------------------------


async def test_a_transient_failure_is_retried_with_backoff() -> None:
    session, client, sleeps, events = make_session(
        [LLMUnavailable("503 no routing targets"), LLMUnavailable("503 again"), GOOD]
    )
    answer = await ask(session)
    assert answer.value.answer == "range-bound"
    assert (answer.calls, answer.retries, answer.repairs) == (3, 2, 0)
    assert sleeps == [2.0, 4.0]
    assert [kind for kind, _ in events] == ["retry", "retry"]


async def test_retries_run_out_and_the_original_error_is_raised() -> None:
    session, client, sleeps, _ = make_session([LLMUnavailable("503")] * 4)
    with pytest.raises(LLMUnavailable, match="503"):
        await ask(session)
    assert len(client.calls) == 4
    assert sleeps == [2.0, 4.0, 8.0]


async def test_a_request_the_provider_rejected_is_not_retried() -> None:
    session, client, sleeps, _ = make_session([LLMUnavailable("400 bad schema", retryable=False)])
    with pytest.raises(LLMUnavailable):
        await ask(session)
    assert len(client.calls) == 1 and sleeps == []


async def test_a_mislabelled_role_does_not_cost_a_repair_round_trip() -> None:
    session, client, _, events = make_session(
        [{"role": "Technical Analyst", "answer": "range-bound", "confidence": 0.6}]
    )
    answer = await ask(session)
    assert answer.value.role == "technical"
    assert (answer.calls, answer.repairs) == (1, 0)
    assert events == []


async def test_an_empty_reply_is_retried() -> None:
    session, client, sleeps, _ = make_session(["", GOOD])
    answer = await ask(session)
    assert answer.retries == 1 and len(client.calls) == 2 and sleeps == [2.0]


async def test_an_open_circuit_breaker_is_waited_out() -> None:
    session, _, sleeps, _ = make_session([CircuitOpenError("open", retry_after=45.0), GOOD])
    await ask(session)
    assert sleeps and sleeps[0] >= 46.0


async def test_no_retry_when_the_deadline_cannot_fit_another_attempt() -> None:
    # 11s left < 2s backoff + the 10s a model call needs.
    session, client, sleeps, _ = make_session([LLMUnavailable("503"), GOOD])
    with pytest.raises(LLMUnavailable):
        await ask(session, timeout_seconds=11.0)
    assert len(client.calls) == 1 and sleeps == []


@pytest.mark.parametrize(
    "error", [asyncio.TimeoutError(), MeetingCancelledError("Meeting m1 cancelled: stale")]
)
async def test_timeouts_and_cancelled_meetings_are_never_retried(error: BaseException) -> None:
    session, client, sleeps, _ = make_session([error, GOOD])
    with pytest.raises(type(error)):
        await ask(session)
    assert len(client.calls) == 1 and sleeps == []


# --------------------------------------------------------------------------
# Repair inside the conversation
# --------------------------------------------------------------------------


async def test_unusable_json_is_repaired_in_the_same_conversation() -> None:
    bad = "Sure! Here is my view: {range-bound"
    session, client, sleeps, events = make_session(
        [LLMUnavailable("could not be parsed", raw_text=bad), GOOD]
    )
    answer = await ask(session, "What do you see on BTCUSDT?")
    assert (answer.repairs, answer.retries) == (1, 0) and sleeps == []

    repair_call = client.calls[1]
    assert repair_call.user.startswith("Your previous reply was rejected")
    # The model sees the question it was asked and the reply it gave.
    assert [(t.role, t.text) for t in repair_call.history[-2:]] == [
        ("user", "What do you see on BTCUSDT?"),
        ("assistant", bad),
    ]
    # Only the accepted exchange is remembered; the failed attempt is not.
    assert [t.role for t in session.history] == ["user", "assistant"]
    assert json.loads(session.history[1].text) == GOOD
    assert events[0][0] == "repair"


async def test_a_schema_violation_is_repaired_with_the_exact_error() -> None:
    session, client, _, _ = make_session([{**GOOD, "confidence": 7}, GOOD])
    answer = await ask(session)
    assert answer.repairs == 1
    assert "confidence" in client.calls[1].user
    assert "less than or equal to 1" in client.calls[1].user


async def test_repair_turns_are_limited() -> None:
    session, client, _, _ = make_session([{**GOOD, "confidence": 7}] * 3)
    with pytest.raises(Exception, match="confidence"):
        await ask(session)
    assert len(client.calls) == 3  # first try + 2 fix-up turns


async def test_a_missing_role_field_is_filled_in() -> None:
    session, _, _, _ = make_session([{"answer": "ok", "confidence": 0.5}])
    answer = await ask(session)
    assert answer.value.role == "technical"


# --------------------------------------------------------------------------
# Memory
# --------------------------------------------------------------------------


async def test_an_agent_remembers_its_earlier_answers() -> None:
    second = {**GOOD, "answer": "breakout"}
    session, client, _, _ = make_session([GOOD, second, GOOD])
    await ask(session, "report")
    await ask(session, "rebuttal")
    await ask(session, "vote")

    assert client.calls[0].history == []
    assert [t.text for t in client.calls[1].history][0] == "report"
    assert "range-bound" in client.calls[1].history[1].text
    third = client.calls[2].history
    assert [t.role for t in third] == ["user", "assistant", "user", "assistant"]
    assert "breakout" in third[3].text


async def test_memory_stays_within_its_character_budget() -> None:
    policy = RetryPolicy(jitter=0.0, max_history_chars=400)
    session, client, _, _ = make_session([GOOD] * 6, policy=policy)
    for index in range(6):
        await ask(session, f"question {index} " + "x" * 80)
    used = sum(len(t.text) for t in session.history)
    assert used <= 400
    # The newest exchange survives; the oldest were dropped first.
    texts = [t.text for t in session.history if t.role == "user"]
    assert texts[-1].startswith("question 5")
    assert not any(text.startswith("question 0") for text in texts)


async def test_memory_can_be_turned_off() -> None:
    session, client, _, _ = make_session([GOOD, GOOD], policy=RetryPolicy(max_history_chars=0))
    await ask(session, "one")
    await ask(session, "two")
    assert client.calls[1].history == [] and session.history == []


async def test_a_context_overflow_drops_memory_and_carries_on_statelessly() -> None:
    overflow = LLMUnavailable(
        "request rejected 400: context_length_exceeded", retryable=False
    )
    session, client, sleeps, events = make_session([GOOD, overflow, GOOD])
    await ask(session, "first")
    answer = await ask(session, "second")
    assert answer.value.answer == "range-bound" and sleeps == []
    assert client.calls[1].history and client.calls[2].history == []
    assert [t.text for t in session.history][0] == "second"
    assert events[0][0] == "memory_dropped"


# --------------------------------------------------------------------------
# The model client's transport
# --------------------------------------------------------------------------


def make_client(settings: Settings, handler: Any) -> OpenAIClient:
    http = httpx.AsyncClient(base_url="https://llm.test/v1", transport=httpx.MockTransport(handler))
    return OpenAIClient(settings, http=http)


@pytest.fixture()
def fast_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def quick(_delay: float, *args: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", quick)


async def test_the_client_sends_the_conversation_to_the_responses_api(settings: Settings) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return json_response({"ok": True})

    client = make_client(settings, handler)
    try:
        await client.call(
            role="technical", meeting_id="m1", system="sys", user="Q2",
            schema={"type": "object"}, schema_name="x",
            history=[ChatTurn("user", "Q1"), ChatTurn("assistant", "A1")],
        )
    finally:
        await client.aclose()

    assert seen["instructions"] == "sys"
    assert [(m["role"], m["content"][0]["type"], m["content"][0]["text"]) for m in seen["input"]] == [
        ("user", "input_text", "Q1"),
        ("assistant", "output_text", "A1"),
        ("user", "input_text", "Q2"),
    ]


def test_chat_completions_messages_keep_the_conversation_in_order() -> None:
    messages = _chat_messages(
        "sys", "Q2", [], [ChatTurn("user", "Q1"), ChatTurn("assistant", "A1")]
    )
    assert [(m["role"], m["content"]) for m in messages] == [
        ("system", "sys"), ("user", "Q1"), ("assistant", "A1"), ("user", "Q2"),
    ]


async def test_a_provider_outage_is_retryable_but_a_rejected_request_is_not(
    settings: Settings, fast_sleep: None
) -> None:
    outage = make_client(settings, lambda r: httpx.Response(503, text='{"error":"no routing targets"}'))
    rejected = make_client(settings, lambda r: httpx.Response(400, text='{"error":"bad schema"}'))
    try:
        with pytest.raises(LLMUnavailable) as down:
            await outage.call(role="news", meeting_id="m", system="s", user="u",
                              schema={"type": "object"}, schema_name="news")
        with pytest.raises(LLMUnavailable) as refused:
            await rejected.call(role="news", meeting_id="m", system="s", user="u",
                                schema={"type": "object"}, schema_name="news")
    finally:
        await outage.aclose()
        await rejected.aclose()
    assert down.value.retryable is True and down.value.raw_text is None
    assert refused.value.retryable is False


async def test_repeated_request_rejections_do_not_open_the_api_breaker(
    settings: Settings, fast_sleep: None
) -> None:
    """A provider that refuses *this request* (400) is a config problem, not an outage."""
    hits = {"n": 0}

    def reject(request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        return httpx.Response(400, text='{"error":"response_format is not supported"}')

    client = make_client(settings, reject)
    try:
        for _ in range(4):
            with pytest.raises(LLMUnavailable) as refused:
                await client.call(role="news", meeting_id="m", system="s", user="u",
                                  schema={"type": "object"}, schema_name="news")
            assert refused.value.retryable is False
        assert client.api_breaker.is_open is False
        # One try per API surface (Responses, then Chat Completions), no same-request retries —
        # plus a single extra try, once, in plain-JSON mode after the first response_format 400.
        assert hits["n"] == 4 * 2 + 1
    finally:
        await client.aclose()


async def test_a_non_json_reply_is_handed_back_with_its_text(
    settings: Settings, fast_sleep: None
) -> None:
    prose = "I cannot answer that in JSON."
    client = make_client(
        settings,
        lambda r: httpx.Response(
            200,
            json={"output": [{"content": [{"type": "output_text", "text": prose}]}],
                  "usage": {"input_tokens": 1, "output_tokens": 1}},
        ),
    )
    try:
        with pytest.raises(LLMUnavailable) as failure:
            await client.call(role="derivatives", meeting_id="m", system="s", user="u",
                              schema={"type": "object"}, schema_name="derivatives")
        assert failure.value.raw_text == prose
        # Repeated bad payloads open the schema breaker, which tells callers how
        # long to wait instead of just refusing.
        with pytest.raises(CircuitOpenError) as open_breaker:
            await client.call(role="derivatives", meeting_id="m", system="s", user="u",
                              schema={"type": "object"}, schema_name="derivatives")
        assert open_breaker.value.retry_after > 0
    finally:
        await client.aclose()


# --------------------------------------------------------------------------
# The meeting
# --------------------------------------------------------------------------

NO_WAIT = RetryPolicy(max_attempts=4, base_delay=0.0, max_delay=0.0, jitter=0.0)


class FlakyModel(ScriptedModel):
    """Fails the first ``failures`` calls of one schema with a provider outage."""

    def __init__(self, payloads: dict[str, Any], *, schema: str, failures: int) -> None:
        super().__init__(payloads)
        self.schema = schema
        self.failures = failures

    async def call(self, **kwargs: Any) -> Any:
        if kwargs["schema_name"] == self.schema and self.failures > 0:
            self.failures -= 1
            raise LLMUnavailable("provider error 503: No routing targets are currently available")
        return await super().call(**kwargs)


async def test_a_flaky_model_no_longer_sinks_the_meeting() -> None:
    model = FlakyModel(base_payloads(), schema="derivatives", failures=2)
    runner = MeetingRunner(model, validator=OrderValidator(), retry_policy=NO_WAIT)
    outcome = await runner.run(make_request())
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason


async def test_a_model_that_stays_down_still_fails_closed() -> None:
    model = FlakyModel(base_payloads(), schema="derivatives", failures=99)
    runner = MeetingRunner(model, validator=OrderValidator(), retry_policy=NO_WAIT)
    outcome = await runner.run(make_request())
    assert outcome.status is MeetingStatus.FAILED
    assert outcome.plan is None and "derivatives" in outcome.reason


async def test_retries_are_visible_on_the_agents_page() -> None:
    tracker = AgentActivityTracker()
    model = FlakyModel(base_payloads(), schema="news", failures=1)
    runner = MeetingRunner(model, validator=OrderValidator(), activity=tracker, retry_policy=NO_WAIT)
    outcome = await runner.run(make_request())
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason

    snap = tracker.snapshot()
    news = next(a for a in snap["agents"] if a["role"] == "news")
    assert news["errors"] == 0 and news["status"] == "idle"
    assert any(e["text"].startswith("Retrying in") for e in snap["events"])
    assert any(
        e["kind"] == "done" and "Answered news" in e["text"] and "after 1 retry" in e["text"]
        for e in snap["events"]
    )


async def test_every_agent_starts_blank_and_keeps_its_own_context() -> None:
    model = ScriptedModel(base_payloads(critic_verdicts=["VETO", "APPROVE"]))
    runner = MeetingRunner(model, validator=OrderValidator(), retry_policy=NO_WAIT)
    outcome = await runner.run(make_request())
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason

    by_role: dict[str, list[list[ChatTurn]]] = {}
    for role, history in model.histories:
        by_role.setdefault(role, []).append(history)

    # Stage 1 isolation: nobody's first call carries anything from another agent.
    for role, calls in by_role.items():
        assert calls[0] == [], f"{role} started with someone else's context"

    # The analysts remember their own report when they vote.
    technical_vote = by_role["technical"][-1]
    assert any("technical sees a trend" in t.text for t in technical_vote if t.role == "assistant")
    # ... and never another analyst's private Stage 1 reply.
    assert not any(
        "orderflow sees a trend" in t.text for t in technical_vote if t.role == "assistant"
    )

    # The Head Trader remembers its vote when it writes the plan and the revision.
    plan_history, revision_history = by_role["head_trader"][-2], by_role["head_trader"][-1]
    assert any('"final_vote": "LONG"' in t.text for t in plan_history)
    assert len(revision_history) > len(plan_history)

    # The Critic remembers its own veto when it reviews the revised plan.
    second_review = by_role["critic"][-1]
    assert any('"verdict": "VETO"' in t.text for t in second_review if t.role == "assistant")


async def test_memory_can_be_disabled_for_the_whole_meeting() -> None:
    model = ScriptedModel(base_payloads())
    policy = RetryPolicy(base_delay=0.0, max_delay=0.0, jitter=0.0, max_history_chars=0)
    runner = MeetingRunner(model, validator=OrderValidator(), retry_policy=policy)
    outcome = await runner.run(make_request())
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason
    assert all(history == [] for _, history in model.histories)


async def test_sessions_do_not_outlive_their_meeting() -> None:
    runner = MeetingRunner(ScriptedModel(base_payloads()), validator=OrderValidator(), retry_policy=NO_WAIT)
    await runner.run(make_request())
    assert runner._sessions == {}
