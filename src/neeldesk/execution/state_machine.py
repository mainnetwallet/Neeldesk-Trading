"""Plan lifecycle and position-protection state machines.

Two machines, both persisted, both idempotent, both total (every state has a
defined exit), and both driven by code only — no AI call ever blocks a stop
(spec sections 5, 10 and 16).

Plan lifecycle (spec section 5)::

    DETECTED -> MEETING -> ARMED -> ENTERING -> OPEN -> CLOSED -> REVIEWED
                       \\-> REJECTED   \\-> EXPIRED / INVALIDATED

Position protection (spec section 10)::

    UNPROTECTED -> PROTECTION_PENDING -> PROTECTED -> EXITING

Transition rules that matter for safety:

* ``UNPROTECTED`` may only move to ``PROTECTION_PENDING``; a position may never
  be considered ``PROTECTED`` without a confirmed exchange-side stop.
* ``PROTECTED -> UNPROTECTED`` is **forbidden**: losing protection raises a
  critical alert and goes through ``PROTECTION_PENDING`` again.
* No new entry is permitted while any position in the book is not ``PROTECTED``.
* ``CLOSED`` is terminal for the plan; a closed plan may be replaced by a new
  plan for the same symbol (one active plan per symbol per book).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Iterable


class PlanState(str, Enum):
    DETECTED = "DETECTED"
    MEETING = "MEETING"
    ARMED = "ARMED"
    ENTERING = "ENTERING"
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    REVIEWED = "REVIEWED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    INVALIDATED = "INVALIDATED"


class ProtectionState(str, Enum):
    UNPROTECTED = "UNPROTECTED"
    PROTECTION_PENDING = "PROTECTION_PENDING"
    PROTECTED = "PROTECTED"
    EXITING = "EXITING"


#: Terminal plan states: no further transitions are possible.
TERMINAL_PLAN_STATES: frozenset[PlanState] = frozenset(
    {PlanState.CLOSED, PlanState.REVIEWED, PlanState.REJECTED, PlanState.EXPIRED, PlanState.INVALIDATED}
)

#: States in which a plan occupies its symbol (one active plan per symbol/book).
ACTIVE_PLAN_STATES: frozenset[PlanState] = frozenset(
    {PlanState.DETECTED, PlanState.MEETING, PlanState.ARMED, PlanState.ENTERING, PlanState.OPEN}
)

#: States in which the plan may still be filled or replaced.
PENDING_ENTRY_STATES: frozenset[PlanState] = frozenset(
    {PlanState.ARMED, PlanState.ENTERING}
)

#: Legal plan transitions.
PLAN_TRANSITIONS: dict[PlanState, frozenset[PlanState]] = {
    PlanState.DETECTED: frozenset(
        {PlanState.MEETING, PlanState.REJECTED, PlanState.EXPIRED, PlanState.INVALIDATED}
    ),
    PlanState.MEETING: frozenset(
        {PlanState.ARMED, PlanState.REJECTED, PlanState.EXPIRED, PlanState.INVALIDATED}
    ),
    PlanState.ARMED: frozenset(
        {
            PlanState.ENTERING,
            PlanState.EXPIRED,
            PlanState.INVALIDATED,
            PlanState.REJECTED,
            PlanState.CLOSED,
        }
    ),
    PlanState.ENTERING: frozenset(
        {PlanState.OPEN, PlanState.CLOSED, PlanState.INVALIDATED, PlanState.EXPIRED}
    ),
    PlanState.OPEN: frozenset({PlanState.CLOSED}),
    PlanState.CLOSED: frozenset({PlanState.REVIEWED}),
    PlanState.REVIEWED: frozenset(),
    PlanState.REJECTED: frozenset(),
    PlanState.EXPIRED: frozenset(),
    PlanState.INVALIDATED: frozenset(),
}

#: Legal protection transitions.  Note the absence of PROTECTED -> UNPROTECTED.
PROTECTION_TRANSITIONS: dict[ProtectionState, frozenset[ProtectionState]] = {
    ProtectionState.UNPROTECTED: frozenset({ProtectionState.PROTECTION_PENDING}),
    ProtectionState.PROTECTION_PENDING: frozenset(
        {ProtectionState.PROTECTED, ProtectionState.EXITING, ProtectionState.UNPROTECTED}
    ),
    ProtectionState.PROTECTED: frozenset({ProtectionState.EXITING, ProtectionState.PROTECTION_PENDING}),
    ProtectionState.EXITING: frozenset({ProtectionState.UNPROTECTED, ProtectionState.PROTECTION_PENDING}),
}


class TransitionError(RuntimeError):
    """Raised when an illegal state transition is attempted."""


@dataclass(slots=True)
class Transition:
    """One recorded state change."""

    machine: str
    entity: str
    from_state: str
    to_state: str
    reason: str
    at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "entity": self.entity,
            "from": self.from_state,
            "to": self.to_state,
            "reason": self.reason,
            "at": self.at.isoformat(),
            "meta": self.meta,
        }


class PlanStateMachine:
    """Validates and records plan transitions.

    The machine is stateless: the current state is supplied by the caller (which
    read it from the database).  That keeps the transition table the single
    authority and makes every transition independently testable.
    """

    machine = "plan"

    @staticmethod
    def can_transition(current: PlanState, target: PlanState) -> bool:
        if current == target:
            return True  # idempotent no-op
        return target in PLAN_TRANSITIONS.get(current, frozenset())

    @classmethod
    def assert_transition(cls, current: PlanState, target: PlanState, reason: str) -> None:
        if not cls.can_transition(current, target):
            raise TransitionError(
                f"Illegal plan transition {current.value} -> {target.value} ({reason}). "
                f"Allowed from {current.value}: "
                f"{sorted(s.value for s in PLAN_TRANSITIONS.get(current, frozenset()))}"
            )

    @classmethod
    def transition(
        cls, entity: str, current: PlanState, target: PlanState, reason: str, **meta: Any
    ) -> Transition | None:
        """Return the :class:`Transition` to persist, or ``None`` for a no-op."""
        cls.assert_transition(current, target, reason)
        if current == target:
            return None
        return Transition(
            machine=cls.machine,
            entity=entity,
            from_state=current.value,
            to_state=target.value,
            reason=reason,
            meta=meta,
        )

    @staticmethod
    def is_terminal(state: PlanState) -> bool:
        return state in TERMINAL_PLAN_STATES

    @staticmethod
    def is_active(state: PlanState) -> bool:
        return state in ACTIVE_PLAN_STATES


class ProtectionStateMachine:
    """Validates and records position-protection transitions."""

    machine = "protection"

    @staticmethod
    def can_transition(current: ProtectionState, target: ProtectionState) -> bool:
        if current == target:
            return True
        return target in PROTECTION_TRANSITIONS.get(current, frozenset())

    @classmethod
    def assert_transition(
        cls, current: ProtectionState, target: ProtectionState, reason: str
    ) -> None:
        if not cls.can_transition(current, target):
            raise TransitionError(
                f"Illegal protection transition {current.value} -> {target.value} ({reason}). "
                f"Allowed from {current.value}: "
                f"{sorted(s.value for s in PROTECTION_TRANSITIONS.get(current, frozenset()))}"
            )

    @classmethod
    def transition(
        cls,
        entity: str,
        current: ProtectionState,
        target: ProtectionState,
        reason: str,
        **meta: Any,
    ) -> Transition | None:
        cls.assert_transition(current, target, reason)
        if current == target:
            return None
        return Transition(
            machine=cls.machine,
            entity=entity,
            from_state=current.value,
            to_state=target.value,
            reason=reason,
            meta=meta,
        )

    @staticmethod
    def is_protected(state: ProtectionState) -> bool:
        return state is ProtectionState.PROTECTED

    @staticmethod
    def allows_new_entry(states: Iterable[ProtectionState]) -> bool:
        """No new entry while ANY position in the book is not PROTECTED."""
        return all(s is ProtectionState.PROTECTED for s in states)


__all__ = [
    "ACTIVE_PLAN_STATES",
    "PENDING_ENTRY_STATES",
    "PLAN_TRANSITIONS",
    "PROTECTION_TRANSITIONS",
    "PlanState",
    "PlanStateMachine",
    "ProtectionState",
    "ProtectionStateMachine",
    "TERMINAL_PLAN_STATES",
    "Transition",
    "TransitionError",
]
