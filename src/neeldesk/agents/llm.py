"""The OpenAI client used by every agent.

Spec section 4 requires, in full:

* ``OPENAI_API_KEY``, ``OPENAI_BASE_URL``, ``OPENAI_MODEL`` from the environment;
* **no** cost cap, token saving, cheaper model or call quota;
* the highest supported reasoning effort and a large output limit, detected at
  startup by trying from the highest setting downward;
* the Responses API with strict schemas, falling back to Chat Completions, then
  to validated JSON with a repair retry (the last-resort runtime path that does
  not satisfy ``preflight``);
* parallel calls, a queue and backoff for rate limits, with tokens and cost
  shown for information;
* a retry limit and a circuit breaker on repeated schema failures — explicitly
  *"not a budget and never reduce quality"*;
* operational controls, not budget controls: a global concurrency limit sized
  from the provider's rate-limit headers, a priority queue ordered by nearest
  trigger, duplicate-meeting suppression, stale-meeting cancellation, stuck-agent
  detection and an API-outage circuit breaker.  Token/cost tracking is
  informational only.

The client never invents a response.  When every surface fails it raises
:class:`LLMUnavailable`, and the meeting turns that into ``NO_TRADE``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Awaitable, Callable, Sequence

import httpx

from neeldesk.config import Settings

logger = logging.getLogger("neeldesk.agents.llm")


class ApiSurface(str, Enum):
    RESPONSES = "responses"
    CHAT_COMPLETIONS = "chat_completions"
    JSON_REPAIR = "json_repair"


class LLMError(RuntimeError):
    """Base error for the model client."""


class LLMUnavailable(LLMError):
    """Every surface failed; the caller must fail closed (no trade).

    ``raw_text`` carries the model's last unusable reply when the failure was a bad
    payload rather than an outage, so an agent session can ask the model to fix its
    own answer with the conversation intact.  ``retryable`` is ``False`` when the
    provider rejected the request itself (for example a 400 or 401), where trying
    again can only waste calls.
    """

    def __init__(
        self, message: str = "", *, raw_text: str | None = None, retryable: bool = True
    ) -> None:
        super().__init__(message)
        self.raw_text = raw_text
        self.retryable = retryable


class SchemaValidationError(LLMError):
    """The model returned a payload that does not satisfy the strict schema."""

    def __init__(self, message: str = "", *, raw_text: str | None = None) -> None:
        super().__init__(message)
        self.raw_text = raw_text


class CircuitOpenError(LLMError):
    """The circuit breaker is open after repeated failures."""

    def __init__(self, message: str = "", *, retry_after: float = 0.0) -> None:
        super().__init__(message)
        #: Seconds until the breaker's cooldown ends.
        self.retry_after = retry_after


class MeetingCancelledError(LLMError):
    """A queued call was dropped because its meeting was cancelled.  Never retried."""


class RequestRejectedError(LLMError):
    """The provider refused the request itself (an HTTP 4xx other than 429)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status

    @property
    def retryable(self) -> bool:
        # Request timeout, conflict and "too early" are the transient 4xx codes.
        return self.status in {408, 409, 425}


@dataclass(frozen=True, slots=True)
class ChatTurn:
    """One earlier message of an agent's conversation (text only).

    Images are deliberately not replayed: the agent's own earlier answer already
    carries what it read from the chart, and re-uploading a PNG on every turn would
    only add weight.
    """

    role: str  # "user" or "assistant"
    text: str


class RateLimitedError(LLMError):
    """The provider asked us to slow down."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"Rate limited; retry after {retry_after:.1f}s")
        self.retry_after = retry_after


#: Reasoning efforts, highest first.  The client probes from the top.
REASONING_EFFORTS: tuple[str, ...] = ("xhigh", "high", "medium", "low", "minimal")

#: Output token budgets, highest first.  "Large output limit" per spec section 4.
OUTPUT_TOKEN_BUDGETS: tuple[int, ...] = (64000, 32000, 16000, 8000)


@dataclass(slots=True)
class ModelCapabilities:
    """What the configured model actually accepted, detected at startup."""

    model: str
    reasoning_effort: str | None = None
    max_output_tokens: int = 8000
    surface: ApiSurface | None = None
    supports_strict_schema: bool = False
    probed_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    notes: list[str] = field(default_factory=list)
    rate_limit_requests_per_min: int | None = None
    rate_limit_tokens_per_min: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "max_output_tokens": self.max_output_tokens,
            "surface": self.surface.value if self.surface else None,
            "supports_strict_schema": self.supports_strict_schema,
            "probed_at": self.probed_at.isoformat(),
            "notes": self.notes,
            "rate_limit_requests_per_min": self.rate_limit_requests_per_min,
            "rate_limit_tokens_per_min": self.rate_limit_tokens_per_min,
        }


@dataclass(slots=True)
class LLMResult:
    """One successful model call."""

    text: str
    parsed: dict[str, Any] | None
    surface: ApiSurface
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal = Decimal("0")
    latency_ms: int = 0
    reasoning_effort: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface": self.surface.value,
            "model": self.model,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": str(self.cost_usd),
            "latency_ms": self.latency_ms,
            "reasoning_effort": self.reasoning_effort,
        }


@dataclass(slots=True)
class PriorityCall:
    """A queued model call ordered by how soon its trigger fires."""

    priority: float
    sequence: int
    role: str
    meeting_id: str
    runner: Callable[[], Awaitable[Any]]
    future: asyncio.Future[Any]
    enqueued_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None


class CircuitBreaker:
    """Protects against runaway loops caused by bugs.  Not a budget.

    Two independent breakers:

    * **schema failures** — repeated invalid payloads mean something is wrong
      with the prompt/schema pair, so calls are refused for a cooldown instead
      of spinning.
    * **API outage** — repeated transport failures open the breaker so the engine
      degrades to ``NO_TRADE`` quickly rather than waiting on every call.
    """

    def __init__(self, *, threshold: int = 5, cooldown_seconds: int = 120) -> None:
        self.threshold = max(1, threshold)
        self.cooldown_seconds = cooldown_seconds
        self._failures = 0
        self._opened_at: float | None = None
        self._reason = ""
        self.trips = 0

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        if time.monotonic() - self._opened_at >= self.cooldown_seconds:
            self.reset(reason="cooldown elapsed")
            return False
        return True

    @property
    def reason(self) -> str:
        return self._reason

    @property
    def failures(self) -> int:
        return self._failures

    def seconds_until_closed(self) -> float:
        """How long the cooldown has left; ``0`` when the breaker is closed."""
        if self._opened_at is None:
            return 0.0
        return max(0.0, self.cooldown_seconds - (time.monotonic() - self._opened_at))

    def record_success(self) -> None:
        self._failures = 0

    def record_failure(self, reason: str) -> None:
        self._failures += 1
        if self._failures >= self.threshold and not self.is_open:
            self._opened_at = time.monotonic()
            self._reason = reason
            self.trips += 1
            logger.error(
                "Circuit breaker opened after %d consecutive failures: %s", self._failures, reason
            )

    def reset(self, *, reason: str = "manual") -> None:
        if self._opened_at is not None:
            logger.warning("Circuit breaker closed (%s)", reason)
        self._failures = 0
        self._opened_at = None
        self._reason = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "open": self.is_open,
            "reason": self._reason,
            "failures": self._failures,
            "threshold": self.threshold,
            "trips": self.trips,
        }


class StuckAgentDetector:
    """Detects a call that has been running far longer than any healthy call.

    Spec section 4: *"stuck-agent detection"* — an operational control, not a
    budget.  The detector does not cancel work by itself; it reports so the
    meeting can be finalised as ``NO_TRADE`` and the operator alerted.
    """

    def __init__(self, threshold_seconds: float = 180.0) -> None:
        self.threshold_seconds = threshold_seconds
        self._started: dict[str, float] = {}

    def start(self, key: str) -> None:
        self._started[key] = time.monotonic()

    def finish(self, key: str) -> None:
        self._started.pop(key, None)

    def stuck(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [
            {"key": key, "running_seconds": round(now - started, 1)}
            for key, started in self._started.items()
            if now - started > self.threshold_seconds
        ]

    def snapshot(self) -> dict[str, Any]:
        return {"in_flight": len(self._started), "stuck": self.stuck()}


class PriorityQueue:
    """Global concurrency-limited queue ordered by nearest trigger.

    The engine enqueues a meeting with ``priority = trigger_deadline`` (as a
    monotonic timestamp), so the meeting whose trigger fires soonest runs first.
    Duplicate meetings for the same ``(symbol, candle)`` are suppressed by the
    caller; this queue only orders and limits.
    """

    def __init__(self, *, concurrency: int = 6) -> None:
        self.concurrency = max(1, concurrency)
        self._heap: list[PriorityCall] = []
        self._seq = 0
        self._running = 0
        self._event = asyncio.Event()
        self._pending: dict[str, PriorityCall] = {}
        self._worker: asyncio.Task[None] | None = None
        self.completed = 0
        self.cancelled = 0

    async def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(), name="neeldesk-ai-queue")

    async def stop(self) -> None:
        for call in list(self._pending.values()):
            if not call.future.done():
                call.future.cancel()
        self._pending.clear()
        self._heap.clear()
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass
            self._worker = None

    async def submit(
        self,
        *,
        role: str,
        meeting_id: str,
        priority: float,
        runner: Callable[[], Awaitable[Any]],
        dedupe_key: str | None = None,
    ) -> Any:
        """Queue a call and await its result."""
        if dedupe_key and dedupe_key in self._pending:
            raise LLMError(f"Duplicate call suppressed for {dedupe_key}")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._seq += 1
        call = PriorityCall(
            priority=priority,
            sequence=self._seq,
            role=role,
            meeting_id=meeting_id,
            runner=runner,
            future=future,
        )
        self._heap.append(call)
        self._heap.sort(key=lambda c: (c.priority, c.sequence))
        if dedupe_key:
            self._pending[dedupe_key] = call
        self._event.set()
        try:
            return await future
        finally:
            if dedupe_key:
                self._pending.pop(dedupe_key, None)

    def cancel_meeting(self, meeting_id: str, reason: str = "stale") -> int:
        """Cancel every queued (not yet started) call for a meeting."""
        cancelled = 0
        remaining: list[PriorityCall] = []
        for call in self._heap:
            if call.meeting_id == meeting_id:
                if not call.future.done():
                    call.future.set_exception(
                        MeetingCancelledError(f"Meeting {meeting_id} cancelled: {reason}")
                    )
                cancelled += 1
            else:
                remaining.append(call)
        self._heap = remaining
        self.cancelled += cancelled
        if cancelled:
            logger.info("Cancelled %d queued AI call(s) for meeting %s (%s)", cancelled, meeting_id, reason)
        return cancelled

    @property
    def depth(self) -> int:
        return len(self._heap)

    @property
    def running(self) -> int:
        return self._running

    async def _run(self) -> None:
        tasks: set[asyncio.Task[None]] = set()
        while True:
            if not self._heap:
                self._event.clear()
                try:
                    await asyncio.wait_for(self._event.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                continue
            if self._running >= self.concurrency:
                await asyncio.sleep(0.02)
                continue
            call = self._heap.pop(0)
            if call.future.done():
                continue
            self._running += 1
            call.started_at = time.monotonic()
            task = asyncio.create_task(self._execute(call))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    async def _execute(self, call: PriorityCall) -> None:
        try:
            result = await call.runner()
            if not call.future.done():
                call.future.set_result(result)
            self.completed += 1
        except asyncio.CancelledError:
            if not call.future.done():
                call.future.cancel()
            raise
        except Exception as exc:
            if not call.future.done():
                call.future.set_exception(exc)
        finally:
            self._running -= 1

    def snapshot(self) -> dict[str, Any]:
        return {
            "depth": self.depth,
            "running": self._running,
            "concurrency": self.concurrency,
            "completed": self.completed,
            "cancelled": self.cancelled,
        }


class OpenAIClient:
    """Strict-schema OpenAI client with surface fallback and probing."""

    def __init__(
        self,
        settings: Settings,
        *,
        http: httpx.AsyncClient | None = None,
        concurrency: int | None = None,
    ) -> None:
        self.settings = settings
        self.model = settings.openai_model
        self.fallback_model = settings.openai_fallback_model or ""
        self.base_url = settings.openai_base_url.rstrip("/")
        self._http = http
        self._owns_http = http is None
        self.capabilities = ModelCapabilities(model=self.model)
        self.schema_breaker = CircuitBreaker(
            threshold=settings.ai_schema_failure_breaker_threshold, cooldown_seconds=120
        )
        self.api_breaker = CircuitBreaker(
            threshold=settings.ai_schema_failure_breaker_threshold, cooldown_seconds=60
        )
        self.queue = PriorityQueue(concurrency=concurrency or settings.ai_max_concurrency)
        self.stuck = StuckAgentDetector(threshold_seconds=180.0)
        self.tokens_in_total = 0
        self.tokens_out_total = 0
        self.cost_total = Decimal("0")
        self.calls = 0
        self.failures = 0
        #: Set once a provider behind the gateway rejects strict json_schema: later calls then ask
        #: for plain JSON in the prompt (parsed/repaired locally) instead of sending response_format.
        self._plain_json = False
        self._recent_latencies: deque[float] = deque(maxlen=50)
        self._rate_limit_requests: int | None = None
        self._header_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=httpx.Timeout(connect=15.0, read=300.0, write=60.0, pool=15.0),
                headers={
                    "Authorization": f"Bearer {self.settings.openai_api_key}",
                    "Content-Type": "application/json",
                },
            )
        return self._http

    async def aclose(self) -> None:
        await self.queue.stop()
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    @property
    def configured(self) -> bool:
        return bool(self.settings.openai_api_key)

    # ------------------------------------------------------------------
    # Probing (startup / preflight)
    # ------------------------------------------------------------------

    async def probe(self) -> ModelCapabilities:
        """Detect the best reasoning effort, output budget and API surface.

        Tries from the highest effort downwards (spec section 4) and records
        exactly what the model accepted.  Never silently downgrades the model: a
        fallback model is only used when ``OPENAI_FALLBACK_MODEL`` is set and the
        primary model is unavailable.
        """
        caps = ModelCapabilities(model=self.model)
        if not self.configured:
            caps.notes.append("OPENAI_API_KEY is not set")
            self.capabilities = caps
            return caps

        listed = await self._list_models()
        if listed is not None:
            caps.notes.append(f"model listing returned {len(listed)} entries")
            if self.model not in listed:
                caps.notes.append(f"{self.model} was not in the provider's model list")
                if self.fallback_model and self.fallback_model in listed:
                    caps.notes.append(f"falling back to {self.fallback_model}")
                    self.model = self.fallback_model
                    caps.model = self.fallback_model
        else:
            caps.notes.append("provider has no model listing endpoint; probing by call")

        schema = {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        }

        for surface in (ApiSurface.RESPONSES, ApiSurface.CHAT_COMPLETIONS):
            for effort in REASONING_EFFORTS:
                for budget in OUTPUT_TOKEN_BUDGETS:
                    try:
                        result = await self._raw_call(
                            system="Reply with the requested JSON only.",
                            user='Return {"ok": true}.',
                            schema=schema,
                            schema_name="probe",
                            surface=surface,
                            reasoning_effort=effort,
                            max_output_tokens=budget,
                        )
                    except Exception as exc:
                        note = f"{surface.value}/{effort}/{budget}: {type(exc).__name__}: {exc}"
                        caps.notes.append(note[:300])
                        # A model that rejects the effort will reject every lower
                        # effort too only if the error is about the effort name;
                        # otherwise try the next budget.
                        if _is_effort_rejection(exc):
                            break
                        if _is_budget_rejection(exc):
                            continue
                        break
                    parsed = result.parsed
                    if isinstance(parsed, dict) and parsed.get("ok") is True:
                        caps.surface = surface
                        caps.reasoning_effort = effort
                        caps.max_output_tokens = budget
                        caps.supports_strict_schema = True
                        caps.notes.append(
                            f"accepted {surface.value} at effort={effort} with {budget} output tokens"
                        )
                        self.capabilities = caps
                        return caps
                    caps.notes.append(f"{surface.value}/{effort}/{budget}: returned {parsed!r}")
                    break

        caps.notes.append("no strict-schema surface accepted the probe call")
        self.capabilities = caps
        return caps

    async def _list_models(self) -> list[str] | None:
        try:
            client = await self._client()
            response = await client.get("/models")
            if response.status_code != 200:
                return None
            payload = response.json()
        except Exception:
            return None
        data = payload.get("data")
        if not isinstance(data, list):
            return None
        return [str(item.get("id")) for item in data if isinstance(item, dict) and item.get("id")]

    # ------------------------------------------------------------------
    # Public call surface
    # ------------------------------------------------------------------

    async def call(
        self,
        *,
        role: str,
        meeting_id: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        schema_name: str,
        priority: float = 0.0,
        images: list[str] | None = None,
        dedupe_key: str | None = None,
        timeout_seconds: float | None = None,
        history: Sequence[ChatTurn] | None = None,
    ) -> LLMResult:
        """Run one structured call through the priority queue.

        ``history`` is the agent's earlier conversation (oldest first); the new
        ``user`` message is appended after it.
        """
        if self.schema_breaker.is_open:
            raise CircuitOpenError(
                f"Schema circuit breaker is open: {self.schema_breaker.reason}",
                retry_after=self.schema_breaker.seconds_until_closed(),
            )
        if self.api_breaker.is_open:
            raise CircuitOpenError(
                f"API circuit breaker is open: {self.api_breaker.reason}",
                retry_after=self.api_breaker.seconds_until_closed(),
            )

        async def runner() -> LLMResult:
            return await self._call_with_fallback(
                role=role,
                meeting_id=meeting_id,
                system=system,
                user=user,
                schema=schema,
                schema_name=schema_name,
                images=images or [],
                timeout_seconds=timeout_seconds,
                history=tuple(history or ()),
            )

        await self.queue.start()
        key = f"{meeting_id}:{role}"
        self.stuck.start(key)
        try:
            if timeout_seconds is not None:
                return await asyncio.wait_for(
                    self.queue.submit(
                        role=role,
                        meeting_id=meeting_id,
                        priority=priority,
                        runner=runner,
                        dedupe_key=dedupe_key,
                    ),
                    timeout=timeout_seconds,
                )
            return await self.queue.submit(
                role=role,
                meeting_id=meeting_id,
                priority=priority,
                runner=runner,
                dedupe_key=dedupe_key,
            )
        finally:
            self.stuck.finish(key)

    async def _call_with_fallback(
        self,
        *,
        role: str,
        meeting_id: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        schema_name: str,
        images: list[str],
        timeout_seconds: float | None,
        history: tuple[ChatTurn, ...] = (),
    ) -> LLMResult:
        surfaces: list[ApiSurface] = []
        if self.capabilities.surface is not None:
            surfaces.append(self.capabilities.surface)
        for surface in (ApiSurface.RESPONSES, ApiSurface.CHAT_COMPLETIONS):
            if surface not in surfaces:
                surfaces.append(surface)

        last_error: Exception | None = None
        last_text: str | None = None
        for surface in surfaces:
            for attempt in range(3):
                try:
                    result = await self._raw_call(
                        system=system,
                        user=user,
                        schema=schema,
                        schema_name=schema_name,
                        surface=surface,
                        reasoning_effort=self.capabilities.reasoning_effort,
                        max_output_tokens=self.capabilities.max_output_tokens,
                        images=images,
                        history=history,
                    )
                    parsed = result.parsed
                    if parsed is None:
                        parsed = await self._repair_json(result.text, schema, surface)
                    if parsed is None:
                        last_text = result.text or last_text
                        raise SchemaValidationError(
                            f"{role} returned a payload that could not be parsed as JSON",
                            raw_text=result.text,
                        )
                    result.parsed = parsed
                    self.schema_breaker.record_success()
                    self.api_breaker.record_success()
                    return result
                except RateLimitedError as exc:
                    last_error = exc
                    await asyncio.sleep(min(exc.retry_after, 60.0) + random.random())
                    continue
                except SchemaValidationError as exc:
                    last_error = exc
                    self.schema_breaker.record_failure(str(exc))
                    logger.warning("Schema failure for %s on %s: %s", role, surface.value, exc)
                    continue
                except RequestRejectedError as exc:
                    last_error = exc
                    if exc.retryable:
                        self.api_breaker.record_failure(f"{type(exc).__name__}: {exc}")
                        logger.warning("Model call failed for %s on %s: %s", role, surface.value, exc)
                        await asyncio.sleep(0.5 * (2**attempt) + random.random())
                        continue
                    # A 400/401/403/404 is the provider refusing *this request* (for example
                    # a model that does not support strict json_schema).  Repeating it only
                    # burns calls and, counted as an outage, would trip the API breaker and
                    # block healthy requests.  Move on to the next surface instead.
                    logger.warning("Model call rejected for %s on %s: %s", role, surface.value, exc)
                    if _is_effort_rejection(exc):
                        self.capabilities.reasoning_effort = None
                        continue
                    if _is_format_rejection(exc) and not self._plain_json:
                        self._plain_json = True
                        logger.warning(
                            "Provider does not support response_format; switching to plain-JSON mode"
                        )
                        continue
                    break
                except Exception as exc:
                    last_error = exc
                    self.api_breaker.record_failure(f"{type(exc).__name__}: {exc}")
                    logger.warning("Model call failed for %s on %s: %s", role, surface.value, exc)
                    if _is_effort_rejection(exc):
                        self.capabilities.reasoning_effort = None
                    await asyncio.sleep(0.5 * (2**attempt) + random.random())
                    continue

        self.failures += 1
        # A bad payload (as opposed to an outage) is handed back with its text so the
        # agent session can fix it inside the same conversation.
        bad_payload = isinstance(last_error, SchemaValidationError)
        retryable = not (
            isinstance(last_error, RequestRejectedError) and not last_error.retryable
        )
        raise LLMUnavailable(
            f"All API surfaces failed for {role}: {last_error}",
            raw_text=last_text if bad_payload else None,
            retryable=retryable,
        ) from last_error

    # ------------------------------------------------------------------
    # Raw surfaces
    # ------------------------------------------------------------------

    async def _raw_call(
        self,
        *,
        system: str,
        user: str,
        schema: dict[str, Any],
        schema_name: str,
        surface: ApiSurface,
        reasoning_effort: str | None,
        max_output_tokens: int,
        images: list[str] | None = None,
        history: Sequence[ChatTurn] = (),
    ) -> LLMResult:
        started = time.monotonic()
        client = await self._client()
        if self._plain_json:
            system = (
                f"{system}\n\nRespond with ONLY one JSON object (no markdown fences, no prose) "
                f"that conforms to this JSON Schema:\n{json.dumps(schema)[:12000]}"
            )
        if surface is ApiSurface.RESPONSES:
            path = "/responses"
            payload = {
                "model": self.model,
                "instructions": system,
                "input": _responses_input(user, images or [], history),
                "max_output_tokens": max_output_tokens,
            }
            if not self._plain_json:
                payload["text"] = {
                    "format": {
                        "type": "json_schema",
                        "name": schema_name,
                        "schema": schema,
                        "strict": True,
                    }
                }
            if reasoning_effort:
                payload["reasoning"] = {"effort": reasoning_effort}
        else:
            path = "/chat/completions"
            payload = {
                "model": self.model,
                "messages": _chat_messages(system, user, images or [], history),
                "max_completion_tokens": max_output_tokens,
            }
            if not self._plain_json:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": schema_name, "schema": schema, "strict": True},
                }
            if reasoning_effort:
                payload["reasoning_effort"] = reasoning_effort

        try:
            response = await client.post(path, json=payload)
        except httpx.HTTPError as exc:
            raise LLMError(f"transport failure: {exc}") from exc

        await self._capture_rate_limits(response)

        if response.status_code == 429:
            retry_after = float(response.headers.get("retry-after", "5") or 5)
            raise RateLimitedError(retry_after)
        if response.status_code >= 500:
            raise LLMError(f"provider error {response.status_code}: {response.text[:300]}")
        if response.status_code >= 400:
            raise RequestRejectedError(
                response.status_code,
                f"request rejected {response.status_code}: {response.text[:500]}",
            )

        body = response.json()
        text, tokens_in, tokens_out = _extract_text(surface, body)
        latency_ms = int((time.monotonic() - started) * 1000)
        self.calls += 1
        self.tokens_in_total += tokens_in
        self.tokens_out_total += tokens_out
        cost = _estimate_cost(self.model, tokens_in, tokens_out)
        self.cost_total += cost
        self._recent_latencies.append(latency_ms)
        parsed = _try_parse_json(text)
        return LLMResult(
            text=text,
            parsed=parsed,
            surface=surface,
            model=self.model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost,
            latency_ms=latency_ms,
            reasoning_effort=reasoning_effort,
            raw={"status": response.status_code},
        )

    async def _capture_rate_limits(self, response: httpx.Response) -> None:
        """Size concurrency from the provider's rate-limit headers."""
        headers = response.headers
        for name in (
            "x-ratelimit-limit-requests",
            "x-ratelimit-limit-tokens",
            "x-ratelimit-remaining-requests",
            "x-ratelimit-remaining-tokens",
        ):
            value = headers.get(name)
            if value is None:
                continue
            try:
                number = int(float(value))
            except ValueError:
                continue
            async with self._header_lock:
                if name == "x-ratelimit-limit-requests":
                    self._rate_limit_requests = number
                    self.capabilities.rate_limit_requests_per_min = number
                    # Keep the queue comfortably below the provider's ceiling.
                    target = max(1, min(self.settings.ai_max_concurrency, number // 60 or 1))
                    if target != self.queue.concurrency:
                        self.queue.concurrency = target
                elif name == "x-ratelimit-limit-tokens":
                    self.capabilities.rate_limit_tokens_per_min = number

    async def _repair_json(
        self, text: str, schema: dict[str, Any], surface: ApiSurface
    ) -> dict[str, Any] | None:
        """Last-resort JSON repair (does not satisfy preflight — spec section 4)."""
        if not text.strip():
            return None
        candidate = _try_parse_json(text)
        if candidate is not None:
            return candidate
        # Extract the outermost JSON object from prose/fences.
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return None
        candidate = _try_parse_json(text[start : end + 1])
        if candidate is not None:
            return candidate
        # One repair round-trip asking the model to fix its own output.
        try:
            repaired = await self._raw_call(
                system="You repair malformed JSON. Return only valid JSON matching the schema.",
                user=f"Schema:\n{json.dumps(schema)[:4000]}\n\nMalformed output:\n{text[:6000]}",
                schema=schema,
                schema_name="repair",
                surface=surface,
                reasoning_effort=self.capabilities.reasoning_effort,
                max_output_tokens=self.capabilities.max_output_tokens,
            )
        except Exception:
            return None
        return repaired.parsed

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        avg_latency = (
            sum(self._recent_latencies) / len(self._recent_latencies)
            if self._recent_latencies
            else 0.0
        )
        return {
            "model": self.model,
            "api_surface": self.capabilities.surface.value if self.capabilities.surface else None,
            "reasoning_effort": self.capabilities.reasoning_effort,
            "max_output_tokens": self.capabilities.max_output_tokens,
            "queue": self.queue.snapshot(),
            "stuck_agents": self.stuck.snapshot(),
            "schema_breaker": self.schema_breaker.to_dict(),
            "api_breaker": self.api_breaker.to_dict(),
            "calls": self.calls,
            "failures": self.failures,
            "tokens_in": self.tokens_in_total,
            "tokens_out": self.tokens_out_total,
            "cost_usd": str(self.cost_total),
            "avg_latency_ms": round(avg_latency, 1),
            "rate_limit_requests_per_min": self._rate_limit_requests,
        }


# --------------------------------------------------------------------------
# Payload helpers
# --------------------------------------------------------------------------


def _responses_input(
    user: str, images: list[str], history: Sequence[ChatTurn] = ()
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for turn in history:
        if turn.role == "assistant":
            items.append(
                {"role": "assistant", "content": [{"type": "output_text", "text": turn.text}]}
            )
        else:
            items.append(
                {"role": "user", "content": [{"type": "input_text", "text": turn.text}]}
            )
    content: list[dict[str, Any]] = [{"type": "input_text", "text": user}]
    for image in images:
        content.append({"type": "input_image", "image_url": image})
    items.append({"role": "user", "content": content})
    return items


def _chat_messages(
    system: str, user: str, images: list[str], history: Sequence[ChatTurn] = ()
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for turn in history:
        messages.append(
            {"role": "assistant" if turn.role == "assistant" else "user", "content": turn.text}
        )
    if not images:
        messages.append({"role": "user", "content": user})
        return messages
    content: list[dict[str, Any]] = [{"type": "text", "text": user}]
    for image in images:
        content.append({"type": "image_url", "image_url": {"url": image}})
    messages.append({"role": "user", "content": content})
    return messages


def _extract_text(surface: ApiSurface, body: dict[str, Any]) -> tuple[str, int, int]:
    """Pull the assistant text and token counts out of either API shape."""
    tokens_in = 0
    tokens_out = 0
    usage = body.get("usage") or {}
    if surface is ApiSurface.RESPONSES:
        tokens_in = int(usage.get("input_tokens", 0) or 0)
        tokens_out = int(usage.get("output_tokens", 0) or 0)
        chunks: list[str] = []
        for item in body.get("output", []) or []:
            if not isinstance(item, dict):
                continue
            for block in item.get("content", []) or []:
                if isinstance(block, dict) and block.get("type") in {"output_text", "text"}:
                    chunks.append(str(block.get("text", "")))
        if not chunks and isinstance(body.get("output_text"), str):
            chunks.append(body["output_text"])
        return "".join(chunks), tokens_in, tokens_out

    tokens_in = int(usage.get("prompt_tokens", 0) or 0)
    tokens_out = int(usage.get("completion_tokens", 0) or 0)
    choices = body.get("choices") or []
    if not choices:
        return "", tokens_in, tokens_out
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content, tokens_in, tokens_out
    if isinstance(content, list):
        return "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        ), tokens_in, tokens_out
    return "", tokens_in, tokens_out


def _try_parse_json(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        if stripped.lower().startswith("json"):
            stripped = stripped[4:]
        stripped = stripped.strip()
    try:
        value = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _is_format_rejection(exc: Exception) -> bool:
    """The provider refused the structured-output parameter itself (not the content)."""
    message = str(exc).lower()
    return any(
        token in message
        for token in ("response_format", "json_schema", "structured output", "text.format")
    )


def _is_effort_rejection(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(
        token in message
        for token in (
            "reasoning_effort",
            "reasoning effort",
            "unsupported value",
            "unknown parameter",
            "unrecognized request argument",
        )
    )


def _is_budget_rejection(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(
        token in message
        for token in ("max_output_tokens", "max_completion_tokens", "too large", "exceeds")
    )


#: Informational price table (USD per 1M tokens).  Cost is never used to gate a
#: call — it is reported to the operator (spec section 4).
_PRICES: dict[str, tuple[Decimal, Decimal]] = {
    "gpt-6.3-astra": (Decimal("5.00"), Decimal("20.00")),
    "gpt-6": (Decimal("5.00"), Decimal("20.00")),
    "gpt-5": (Decimal("5.00"), Decimal("20.00")),
    "gpt-4.1": (Decimal("2.00"), Decimal("8.00")),
    "gpt-4o": (Decimal("2.50"), Decimal("10.00")),
    "o3": (Decimal("2.00"), Decimal("8.00")),
}


def _estimate_cost(model: str, tokens_in: int, tokens_out: int) -> Decimal:
    price_in, price_out = _PRICES.get(model, (Decimal("5.00"), Decimal("20.00")))
    return (
        Decimal(tokens_in) * price_in + Decimal(tokens_out) * price_out
    ) / Decimal("1000000")


__all__ = [
    "ApiSurface",
    "ChatTurn",
    "CircuitBreaker",
    "CircuitOpenError",
    "LLMError",
    "LLMResult",
    "LLMUnavailable",
    "MeetingCancelledError",
    "ModelCapabilities",
    "OpenAIClient",
    "OUTPUT_TOKEN_BUDGETS",
    "PriorityQueue",
    "REASONING_EFFORTS",
    "RateLimitedError",
    "RequestRejectedError",
    "SchemaValidationError",
    "StuckAgentDetector",
]