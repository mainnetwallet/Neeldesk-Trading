"""The desk roster: who is on the desk, what each agent does and what to ask it.

In a dynamic meeting no agent is called "because it is stage N".  An agent is called
when someone needs it.  For that to work every agent must know the whole desk, so the
roster is rendered into every agent's system prompt: how many agents there are, what
each one does, and what is worth asking it.

The roster is built per meeting, not hard-coded into the prompts:

* an agent can be switched off (``MEETING_DISABLED_AGENTS``) and simply disappears
  from every other agent's roster, so nobody asks it;
* the News analyst is listed as unavailable when no news provider is configured, so
  nobody wastes a call on it;
* the agents that hold a vote or the veto (Technical, Order-flow, Derivatives, the
  Head Trader and the Critic) can never be switched off - the desk's rules need them.

Nothing here performs I/O and nothing here calls a model.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Final

from neeldesk.agents.activity import ROSTER as _ACTIVITY_ROSTER

#: What to ask each agent.  Written for the *asking* agent, in the second person.
ASK_GUIDE: Final[dict[str, str]] = {
    "scanner": "Works before the meeting. Cannot be asked.",
    "technical": (
        "A chart read: structure on a timeframe, a level, the reward-to-risk "
        "to the nearest opposing structure, whether a pattern holds."
    ),
    "orderflow": (
        "Whether the book and tape support a size or an entry: depth against the "
        "intended size, spread, aggressive flow, liquidation clusters."
    ),
    "derivatives": (
        "Positioning: funding cost over a holding period, open-interest "
        "change, long/short crowding, basis."
    ),
    "news": (
        "One named event or headline for this symbol. Unavailable when no "
        "news provider is configured."
    ),
    "bull": "The strongest honest LONG case, or an attack on a SHORT thesis.",
    "bear": "The strongest honest SHORT case, or an attack on a LONG thesis.",
    "head_trader": (
        "The desk's risk appetite or how a size would be chosen. The Head "
        "Trader owns the vote and the plan; a reply is not a vote."
    ),
    "critic": "A gate that only code opens after the plan exists. Cannot be asked.",
    "position_manager": (
        "Current exposure: open positions, correlation with this symbol, "
        "margin left, loss if every stop fills."
    ),
    "reviewer": (
        "Historical base rates for a (setup, symbol, regime) slice and how "
        "well past confidence was calibrated."
    ),
}

#: Agents that hold a vote or the veto.  They are never removed from a meeting.
PROTECTED_ROLES: Final[frozenset[str]] = frozenset(
    {"technical", "orderflow", "derivatives", "head_trader", "critic"}
)

#: Agents a teammate may ask during a meeting.
ASKABLE_ROLES: Final[tuple[str, ...]] = (
    "technical",
    "orderflow",
    "derivatives",
    "news",
    "bull",
    "bear",
    "head_trader",
    "position_manager",
    "reviewer",
)


@dataclass(frozen=True, slots=True)
class AgentCard:
    """One agent as the rest of the desk sees it."""

    role: str
    name: str
    job: str
    ask_guide: str
    askable: bool
    available: bool = True
    unavailable_reason: str = ""


class Roster:
    """The agents on the desk for one meeting."""

    def __init__(
        self,
        *,
        disabled: frozenset[str] | set[str] | tuple[str, ...] = (),
        news_provider_configured: bool = True,
    ) -> None:
        known = {role for role, _, _ in _ACTIVITY_ROSTER}
        self.ignored_disable_requests = tuple(
            sorted(r for r in disabled if r in PROTECTED_ROLES or r not in known)
        )
        removable = {r for r in disabled if r in known and r not in PROTECTED_ROLES}
        cards: list[AgentCard] = []
        for role, name, job in _ACTIVITY_ROSTER:
            available, reason = True, ""
            if role in removable:
                available, reason = False, "switched off for this desk"
            elif role == "news" and not news_provider_configured:
                available, reason = False, "no news provider is configured"
            cards.append(
                AgentCard(
                    role=role,
                    name=name,
                    job=job,
                    ask_guide=ASK_GUIDE.get(role, ""),
                    askable=role in ASKABLE_ROLES,
                    available=available,
                    unavailable_reason=reason,
                )
            )
        self._cards: dict[str, AgentCard] = {c.role: c for c in cards}

    # -- queries -------------------------------------------------------

    @property
    def cards(self) -> tuple[AgentCard, ...]:
        return tuple(self._cards.values())

    @property
    def count(self) -> int:
        """How many agents are on the desk right now."""
        return sum(1 for c in self._cards.values() if c.available)

    def card(self, role: str) -> AgentCard | None:
        return self._cards.get(role)

    def is_available(self, role: str) -> bool:
        card = self._cards.get(role)
        return bool(card and card.available)

    def can_ask(self, role: str) -> tuple[bool, str]:
        """Whether a teammate may ask ``role`` right now, and why not if they may not."""
        card = self._cards.get(role)
        if card is None:
            return False, f"there is no agent called {role!r} on this desk"
        if not card.askable:
            return False, f"{card.name} cannot be asked during a meeting"
        if not card.available:
            return False, f"{card.name} is unavailable: {card.unavailable_reason}"
        return True, ""

    def askable_roles(self) -> tuple[str, ...]:
        return tuple(c.role for c in self._cards.values() if c.askable and c.available)

    # -- rendering -----------------------------------------------------

    def render(self, for_role: str) -> str:
        """The roster block that goes into ``for_role``'s system prompt."""
        lines = [f"DESK ROSTER - {self.count} agents are on this desk right now. You are `{for_role}`."]
        for card in self._cards.values():
            marker = "  (you)" if card.role == for_role else ""
            if not card.available:
                lines.append(f"- {card.role} ({card.name}){marker}: UNAVAILABLE - {card.unavailable_reason}.")
                continue
            lines.append(f"- {card.role} ({card.name}){marker}: {card.job}.")
            if card.askable and card.role != for_role:
                lines.append(f"    Good for: {card.ask_guide}")
        return "\n".join(lines)


def roster_fingerprint() -> str:
    """A hash of everything about the static roster that shapes an agent's prompt."""
    digest = hashlib.sha256()
    for role, name, job in _ACTIVITY_ROSTER:
        digest.update(f"{role}|{name}|{job}|{ASK_GUIDE.get(role, '')}|{role in ASKABLE_ROLES}".encode())
    digest.update(",".join(sorted(PROTECTED_ROLES)).encode())
    return digest.hexdigest()


__all__ = [
    "ASKABLE_ROLES",
    "ASK_GUIDE",
    "AgentCard",
    "PROTECTED_ROLES",
    "Roster",
    "roster_fingerprint",
]
