"""Live agent activity: which agent is doing what, right now.

The meeting runner reports every model call (start, success, failure) and every
transcript line to an :class:`AgentActivityTracker`.  The dashboard's Agents page
polls :meth:`AgentActivityTracker.snapshot` (``GET /api/agents``).

State is in memory only: it is a live view, not an audit log.  The durable record of
what each agent said stays in the meeting transcript.
"""

from __future__ import annotations

import threading
from collections import deque
from datetime import UTC, datetime
from typing import Any, Final

#: ``(role id, display name, one-line job)`` in the order the dashboard shows them.
ROSTER: Final[tuple[tuple[str, str, str], ...]] = (
    ("scanner", "Scanner", "Picks candidate symbols and setups on each 15m close"),
    ("technical", "Technical Analyst", "Chart structure, indicators and a pre-vote"),
    ("orderflow", "Order-Flow Analyst", "Depth, aggressive flow and liquidity"),
    ("derivatives", "Derivatives Analyst", "Funding, open interest, basis and liquidations"),
    ("news", "News Analyst", "Headline and event risk; can block a trade"),
    ("bull", "Bull Advocate", "Argues the strongest LONG case"),
    ("bear", "Bear Advocate", "Argues the strongest SHORT case"),
    ("head_trader", "Head Trader", "Casts the deciding vote and writes the trade plan"),
    ("critic", "Critic", "Pre-mortem and hard veto on the plan"),
    ("position_manager", "Position Manager", "Exposure report and open-position management"),
    ("reviewer", "Reviewer", "Historical base rates and post-trade review"),
)

_KNOWN_ROLES: Final[frozenset[str]] = frozenset(r for r, _, _ in ROSTER)
_MAX_EVENTS: Final[int] = 300
_MAX_TEXT: Final[int] = 280


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _clip(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= _MAX_TEXT else text[: _MAX_TEXT - 1] + "…"


class AgentActivityTracker:
    """Thread-safe, bounded record of what every agent is doing."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=_MAX_EVENTS)
        self._state: dict[str, dict[str, Any]] = {
            role: self._blank(role, name, job) for role, name, job in ROSTER
        }

    @staticmethod
    def _blank(role: str, name: str, job: str) -> dict[str, Any]:
        return {
            "role": role,
            "name": name,
            "job": job,
            "status": "idle",
            "task": None,
            "symbol": None,
            "meeting_id": None,
            "busy_since": None,
            "last_action": None,
            "last_at": None,
            "calls": 0,
            "errors": 0,
            "last_error": None,
            "tokens_in": 0,
            "tokens_out": 0,
            "active_calls": 0,
            #: Roles this agent has asked a question and is waiting on (one entry per ask).
            "waiting_on": [],
        }

    # -- recording -------------------------------------------------------

    def started(self, role: str, *, task: str, symbol: str | None = None, meeting_id: str | None = None) -> None:
        with self._lock:
            state = self._state_for(role)
            state["active_calls"] += 1
            state["status"] = "working"
            state["task"] = _clip(task)
            state["symbol"] = symbol
            state["meeting_id"] = meeting_id
            if state["busy_since"] is None:
                state["busy_since"] = _now().isoformat()
            self._event(role, "start", f"Started: {task}", symbol, meeting_id)

    def finished(
        self,
        role: str,
        *,
        summary: str,
        symbol: str | None = None,
        meeting_id: str | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> None:
        with self._lock:
            state = self._state_for(role)
            state["calls"] += 1
            state["tokens_in"] += max(0, int(tokens_in))
            state["tokens_out"] += max(0, int(tokens_out))
            self._release(state)
            state["last_action"] = _clip(summary)
            state["last_at"] = _now().isoformat()
            self._event(role, "done", summary, symbol, meeting_id)

    def failed(self, role: str, *, error: str, symbol: str | None = None, meeting_id: str | None = None) -> None:
        with self._lock:
            state = self._state_for(role)
            state["errors"] += 1
            state["last_error"] = _clip(error)
            self._release(state)
            state["last_action"] = _clip(f"Failed: {error}")
            state["last_at"] = _now().isoformat()
            if state["status"] == "idle":
                state["status"] = "error"
            self._event(role, "error", f"Failed: {error}", symbol, meeting_id)

    def note(self, role: str, summary: str, *, symbol: str | None = None, meeting_id: str | None = None) -> None:
        """A finished piece of work reported by the meeting transcript."""
        if role not in _KNOWN_ROLES:
            return
        with self._lock:
            state = self._state_for(role)
            state["last_action"] = _clip(summary)
            state["last_at"] = _now().isoformat()
            self._event(role, "note", summary, symbol, meeting_id)

    def asked(
        self, asker: str, to: str, *, symbol: str | None = None, meeting_id: str | None = None
    ) -> None:
        """``asker`` put a question to ``to`` and now waits for the answer.

        The question and the answer already appear in the feed as the two agents'
        transcript lines; this only keeps the *waiting* state, so the dashboard can show
        who is blocked on whom.  Always pair it with :meth:`answered`.
        """
        with self._lock:
            state = self._state_for(asker)
            state["waiting_on"].append(to)
            if state["active_calls"] == 0:
                state["symbol"] = symbol
                state["meeting_id"] = meeting_id
            self._settle(state)

    def answered(self, asker: str, to: str) -> None:
        """The wait of ``asker`` for ``to`` is over (answered, declined, timed out or cancelled)."""
        with self._lock:
            state = self._state_for(asker)
            if to in state["waiting_on"]:
                state["waiting_on"].remove(to)
            self._settle(state)

    # -- reading ---------------------------------------------------------

    def snapshot(self, limit: int = 100) -> dict[str, Any]:
        limit = max(1, min(int(limit), _MAX_EVENTS))
        with self._lock:
            agents = [
                {**self._state[role], "waiting_on": list(self._state[role]["waiting_on"])}
                for role, _, _ in ROSTER
            ]
            events = list(self._events)[-limit:]
        events.reverse()  # newest first
        return {
            "as_of": _now().isoformat(),
            "working": sum(1 for a in agents if a["status"] == "working"),
            "waiting": sum(1 for a in agents if a["status"] == "waiting"),
            "agents": agents,
            "events": events,
        }

    # -- internals -------------------------------------------------------

    def _state_for(self, role: str) -> dict[str, Any]:
        if role not in _KNOWN_ROLES:
            # An unknown role id still gets a row rather than being dropped.
            self._state[role] = self._blank(role, role.replace("_", " ").title(), "")
        return self._state[role]

    def _release(self, state: dict[str, Any]) -> None:
        state["active_calls"] = max(0, state["active_calls"] - 1)
        self._settle(state)

    def _settle(self, state: dict[str, Any]) -> None:
        """Working beats waiting beats idle; waiting names who the agent waits for."""
        if state["active_calls"] > 0:
            return
        if state["waiting_on"]:
            names = []
            for role in state["waiting_on"]:
                name = self._state.get(role, {}).get("name", role)
                if name not in names:
                    names.append(name)
            state["status"] = "waiting"
            state["task"] = _clip("Waiting for " + ", ".join(names))
            if state["busy_since"] is None:
                state["busy_since"] = _now().isoformat()
        else:
            state["status"] = "idle"
            state["task"] = None
            state["busy_since"] = None

    def _event(self, role: str, kind: str, text: str, symbol: str | None, meeting_id: str | None) -> None:
        self._seq += 1
        self._events.append(
            {
                "seq": self._seq,
                "at": _now().isoformat(),
                "role": role,
                "kind": kind,
                "text": _clip(text),
                "symbol": symbol,
                "meeting_id": meeting_id,
            }
        )


__all__ = ["AgentActivityTracker", "ROSTER"]
