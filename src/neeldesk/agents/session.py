"""Agent sessions: retries and a conversation that survives across calls.

An agent used to be a single stateless call.  When that call failed (a 503 from the
model router, a reply that was not valid JSON) the whole role was lost and the meeting
failed closed.  An :class:`AgentSession` is the professional version of the same agent:

* **It retries.**  Transient failures (outages, 5xx, timeouts, an open circuit breaker)
  are retried with exponential backoff and jitter, never past the meeting deadline.
  Failures that cannot get better (a 400/401 from the provider) are not retried.
* **It repairs inside the conversation.**  When the model answers with something that is
  not JSON or does not fit the schema, the session sends the bad reply back together
  with the exact validation error and asks the model to fix it, instead of repeating
  the same prompt and hoping for a different result.
* **It remembers.**  Every accepted question and answer is kept, so a later call for
  the same agent (a debate rebuttal, a final vote, a plan revision, a second review)
  continues the same conversation instead of starting from nothing.  Failed attempts
  and repair exchanges are *not* kept, so the memory stays clean.

Memory is an enhancement, never a dependency.  It is bounded by a character budget
(oldest exchanges are dropped first) and, if the provider reports that the context is
too large, the session forgets its history once and carries on statelessly - which is
exactly how an agent behaved before sessions existed.

None of this relaxes the desk's fail-closed rules.  When the retries are used up the
original error is raised and the meeting turns it into ``NO_TRADE`` as before.  Retries
are an operational control, not a way to shop for a friendlier answer: only a *failed*
call is repeated, never a successful one.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, get_args

from pydantic import ValidationError

from neeldesk.agents.llm import (
    ChatTurn,
    CircuitOpenError,
    LLMError,
    LLMUnavailable,
    MeetingCancelledError,
    OpenAIClient,
    RequestRejectedError,
)
from neeldesk.agents.schemas import StrictModel

logger = logging.getLogger("neeldesk.agents.session")

#: A retry is pointless unless a model call has at least this long to finish.
_MIN_ATTEMPT_SECONDS = 10.0

_CONTEXT_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "maximum context length",
    "context window",
    "too many tokens",
    "input is too long",
    "prompt is too long",
    "reduce the length",
)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """How hard one agent question is retried.  Operational, not a budget."""

    #: Total tries of one question (the first call included).
    max_attempts: int = 4
    base_delay: float = 2.0
    max_delay: float = 30.0
    #: Random extra delay as a fraction of the delay, so six agents hitting the same
    #: outage do not retry in lockstep.
    jitter: float = 0.25
    #: How many times the model may be asked to fix a reply that was not valid.
    repair_turns: int = 2
    #: Character budget for one agent's remembered conversation; ``0`` turns the
    #: memory off.
    max_history_chars: int = 300_000

    def delay(self, attempt: int) -> float:
        """Backoff before retry number ``attempt`` (1 = the first retry)."""
        base = min(self.max_delay, self.base_delay * (2 ** max(0, attempt - 1)))
        return base + random.uniform(0.0, max(0.0, self.jitter) * base)

    @classmethod
    def from_settings(cls, settings: Any) -> "RetryPolicy":
        return cls(
            max_attempts=max(1, int(getattr(settings, "ai_agent_max_attempts", 4))),
            base_delay=float(getattr(settings, "ai_retry_base_seconds", 2.0)),
            max_delay=float(getattr(settings, "ai_retry_max_seconds", 30.0)),
            repair_turns=max(0, int(getattr(settings, "ai_agent_repair_turns", 2))),
            max_history_chars=max(0, int(getattr(settings, "ai_agent_history_chars", 300_000))),
        )


@dataclass(slots=True)
class AgentAnswer:
    """A validated reply plus what it took to get it."""

    value: StrictModel
    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    #: Model calls made for this question (1 means it worked first time).
    calls: int = 1
    retries: int = 0
    repairs: int = 0


EventHook = Callable[[str, dict[str, Any]], None]


class AgentSession:
    """One agent's conversation within a meeting."""

    def __init__(
        self,
        client: OpenAIClient,
        *,
        role: str,
        meeting_id: str,
        system: str,
        policy: RetryPolicy | None = None,
        on_event: EventHook | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.client = client
        self.role = role
        self.meeting_id = meeting_id
        self.system = system
        self.policy = policy or RetryPolicy()
        self._on_event = on_event
        self._sleep = sleep
        self.history: list[ChatTurn] = []
        self.questions = 0
        self.total_retries = 0
        self.total_repairs = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def ask(
        self,
        user: str,
        *,
        model_cls: type[StrictModel],
        schema: dict[str, Any],
        schema_name: str,
        priority: float = 0.0,
        images: list[str] | None = None,
        dedupe_key: str | None = None,
        timeout_seconds: float | None = None,
    ) -> AgentAnswer:
        """Ask one question and return a validated answer, retrying as needed.

        Raises the last error once the retries are used up, and
        :class:`asyncio.TimeoutError` if ``timeout_seconds`` (the meeting deadline)
        runs out - a timeout is never retried.
        """
        self.questions += 1
        policy = self.policy
        deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds

        attempts = 0  # failed attempts caused by availability
        repairs = 0  # fix-up turns used on unusable replies
        calls = 0
        tokens_in = 0
        tokens_out = 0
        bad_text: str | None = None
        bad_problem = ""
        forgot_history = False

        while True:
            if bad_text is not None:
                # Repair turn: the conversation so far, the question, the unusable
                # reply, and a precise request to fix it.
                prompt = _repair_prompt(bad_problem)
                turns = [*self._budgeted(len(user) + len(bad_text) + len(prompt)),
                         ChatTurn("user", user), ChatTurn("assistant", bad_text)]
                call_images = None
            else:
                prompt = user
                turns = list(self._budgeted(len(user)))
                call_images = images

            extra: dict[str, Any] = {"history": turns} if turns else {}
            calls += 1
            try:
                result = await self.client.call(
                    role=self.role,
                    meeting_id=self.meeting_id,
                    system=self.system,
                    user=prompt,
                    schema=schema,
                    schema_name=schema_name,
                    priority=priority,
                    images=call_images,
                    dedupe_key=dedupe_key,
                    timeout_seconds=_left(deadline),
                    **extra,
                )
            except (asyncio.TimeoutError, asyncio.CancelledError, MeetingCancelledError):
                raise
            except LLMError as exc:
                if self.history and not forgot_history and _is_context_overflow(exc):
                    # Memory made the request too large: forget it and go on stateless.
                    forgot_history = True
                    self.history.clear()
                    self._emit(
                        "memory_dropped",
                        {"reason": "the provider reported the context as too large"},
                    )
                    bad_text = None
                    continue
                raw = getattr(exc, "raw_text", None)
                if isinstance(exc, LLMUnavailable) and raw:
                    # The model replied, but not with usable JSON.
                    repairs += 1
                    if repairs > policy.repair_turns:
                        raise
                    bad_text, bad_problem = raw, "it was not valid JSON"
                    self._note_repair(repairs, bad_problem)
                    continue
                if not _is_retryable(exc):
                    raise
                attempts += 1
                if attempts >= policy.max_attempts:
                    raise
                delay = policy.delay(attempts)
                if isinstance(exc, CircuitOpenError):
                    delay = max(delay, exc.retry_after + 1.0)
                if deadline is not None and _left(deadline, floor=0.0) < delay + _MIN_ATTEMPT_SECONDS:
                    raise
                await self._back_off(attempts, exc, delay)
                continue

            tokens_in += int(getattr(result, "tokens_in", 0) or 0)
            tokens_out += int(getattr(result, "tokens_out", 0) or 0)
            text = getattr(result, "text", "") or ""
            payload = getattr(result, "parsed", None)

            if payload is None:
                if text.strip():
                    repairs += 1
                    if repairs > policy.repair_turns:
                        raise LLMError(f"{self.role} returned no parsable payload")
                    bad_text, bad_problem = text, "it was not valid JSON"
                    self._note_repair(repairs, bad_problem)
                    continue
                # Empty reply: nothing to repair, so treat it like an outage.
                attempts += 1
                empty = LLMError(f"{self.role} returned an empty reply")
                if attempts >= policy.max_attempts:
                    raise empty
                await self._back_off(attempts, empty, policy.delay(attempts))
                bad_text = None
                continue

            payload = dict(payload)
            _normalise_role(model_cls, payload, self.role)
            try:
                value = model_cls.model_validate(payload)
            except ValidationError as exc:
                repairs += 1
                if repairs > policy.repair_turns:
                    raise
                bad_text = text or _dump(payload)
                bad_problem = "it did not satisfy the required schema:\n" + _summarise(exc)
                self._note_repair(repairs, bad_problem)
                continue

            self._remember(user, text or _dump(payload))
            return AgentAnswer(
                value=value,
                text=text,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                calls=calls,
                retries=attempts,
                repairs=repairs,
            )

    def forget(self) -> None:
        """Drop the remembered conversation (the next question starts fresh)."""
        self.history.clear()

    # ------------------------------------------------------------------
    # Memory
    # ------------------------------------------------------------------

    def _remember(self, user: str, answer: str) -> None:
        if self.policy.max_history_chars <= 0:
            return
        self.history.append(ChatTurn("user", user))
        self.history.append(ChatTurn("assistant", answer))
        self._budgeted(0)

    def _budgeted(self, incoming_chars: int) -> list[ChatTurn]:
        """Trim the oldest exchanges so history plus the next prompt fits the budget."""
        limit = self.policy.max_history_chars
        if limit <= 0:
            self.history.clear()
            return self.history
        size = sum(len(t.text) for t in self.history) + incoming_chars
        while self.history and size > limit:
            dropped = self.history[:2]
            del self.history[:2]
            size -= sum(len(t.text) for t in dropped)
        return self.history

    # ------------------------------------------------------------------
    # Retry plumbing
    # ------------------------------------------------------------------

    async def _back_off(self, attempt: int, exc: Exception, delay: float) -> None:
        self.total_retries += 1
        self._emit(
            "retry",
            {
                "attempt": attempt,
                "max_attempts": self.policy.max_attempts,
                "delay": round(delay, 1),
                "error": f"{type(exc).__name__}: {exc}"[:300],
            },
        )
        await self._sleep(delay)

    def _note_repair(self, number: int, problem: str) -> None:
        self.total_repairs += 1
        self._emit("repair", {"attempt": number, "max": self.policy.repair_turns, "problem": problem[:300]})

    def _emit(self, kind: str, data: dict[str, Any]) -> None:
        logger.warning("%s/%s %s: %s", self.meeting_id, self.role, kind, data)
        if self._on_event is not None:
            try:
                self._on_event(kind, data)
            except Exception:  # pragma: no cover - a hook must never break the call
                logger.exception("agent session event hook failed")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _left(deadline: float | None, *, floor: float = 1.0) -> float | None:
    if deadline is None:
        return None
    return max(floor, deadline - time.monotonic())


def _is_retryable(exc: LLMError) -> bool:
    if isinstance(exc, LLMUnavailable):
        return exc.retryable
    if isinstance(exc, RequestRejectedError):
        return exc.retryable
    return True


def _is_context_overflow(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _CONTEXT_OVERFLOW_MARKERS)


def _repair_prompt(problem: str) -> str:
    return (
        f"Your previous reply was rejected: {problem}\n\n"
        "Reply again with ONE complete JSON object that satisfies the required schema "
        "exactly. No commentary, no code fences, no extra keys. Keep the analysis you "
        "already did and change only what was wrong."
    )


def _summarise(exc: ValidationError, limit: int = 8) -> str:
    lines = []
    for error in exc.errors()[:limit]:
        location = ".".join(str(part) for part in error.get("loc", ())) or "(root)"
        lines.append(f"- {location}: {error.get('msg', 'invalid')}")
    extra = len(exc.errors()) - limit
    if extra > 0:
        lines.append(f"- ... and {extra} more")
    return "\n".join(lines)


def _dump(payload: dict[str, Any]) -> str:
    import json

    return json.dumps(payload, default=str)


__all__ = ["AgentAnswer", "AgentSession", "RetryPolicy"]


def _normalise_role(model_cls: Any, payload: dict[str, Any], role: str) -> None:
    """Make the payload's ``role`` label match the session's own role.

    The role is routing metadata the engine already knows, not an analytical
    judgement, so a model that labels itself ``"News Analyst"`` instead of
    ``"news"`` must not cost a whole repair round-trip.  Only a value the schema
    allows for this role is written; anything else is left for validation to report.
    """
    field = model_cls.model_fields.get("role")
    if field is None:
        return
    if "role" not in payload:
        payload["role"] = role
        return
    if role in get_args(field.annotation):
        payload["role"] = role
