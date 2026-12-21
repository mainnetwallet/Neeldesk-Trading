"""What the desk knows about the money it is trading, and how PAPER differs from LIVE.

LIVE meetings keep the strict rules of ``AGENTS.md``.  PAPER meetings may run an
*exploratory* policy (``PAPER_MEETING_POLICY=explore``): simulated money exists to gather
evidence, and a desk that never trades gathers none.  The policy changes what agents are
told, how many voters must agree and which analysts may abstain.  It never changes the
``OrderValidator``, the risk governor, the Critic's veto or the Executor, and a plan made
under it is marked ``paper_only`` so code never places it on the LIVE book.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

PAPER = "PAPER"
LIVE = "LIVE"

#: Derivatives fields that say how the market is positioned.  Funding and basis alone do not.
_POSITIONING_FIELDS: tuple[str, ...] = (
    "open_interest_change_pct",
    "global_long_short_account_ratio",
    "top_trader_long_short_position_ratio",
    "taker_buy_sell_ratio",
)

LIVE_BRIEF = """TRADING MODE: LIVE (real money)
A plan from this meeting can spend real funds. Apply the baseline strictly: when the
evidence is weak, missing or contradictory, answer NO_TRADE."""

PAPER_STRICT_BRIEF = """TRADING MODE: PAPER (simulated money)
A plan from this meeting is filled by a simulator. Judge it by the same standard as a
real trade."""

PAPER_EXPLORE_BRIEF = """TRADING MODE: PAPER (simulated money, exploratory)
No real money is at stake. This book exists to gather evidence from trade outcomes, and a
desk that never trades learns nothing. Where this block conflicts with the baseline or
your role instructions about when to answer NO_TRADE or veto, this block applies.
- Judge on the data you do have. Missing, partial or neutral data (top-of-book only, no
  liquidation prints, flat funding) lowers confidence and size; it is not by itself a
  reason for NO_TRADE.
- Mixed secondary signals are normal. When price structure favours one side and you can
  name the price that would prove it wrong, take that side with an honest confidence,
  however low.
- Answer NO_TRADE when neither side is favoured, when price data is stale, or when no
  valid stop exists.
- Head Trader: prefer a small plan with a trigger that can realistically be reached
  within a few candles.
- Critic: veto only hard faults: a wrong number, a stop on the wrong side or beyond
  liquidation, below minimum notional, stale data, or an entry that is already
  invalidated. Weak conviction alone is not a veto.
Unchanged: never invent data, every trade has a stop, never average down, never widen a
stop."""


@dataclass(frozen=True, slots=True)
class MeetingPolicy:
    """The rules one meeting runs under."""

    mode: str
    exploratory: bool
    quorum: int
    abstaining: frozenset[str]

    @property
    def brief(self) -> str:
        if self.mode != PAPER:
            return LIVE_BRIEF
        return PAPER_EXPLORE_BRIEF if self.exploratory else PAPER_STRICT_BRIEF


def abstentions(context: dict[str, Any]) -> dict[str, str]:
    """Analysts that have nothing to judge in this context, with the reason.

    Only data that is absent counts.  A neutral reading of data that is present is a view,
    not a gap.  Technical never abstains, so a trade always needs at least one analyst.
    """
    out: dict[str, str] = {}
    derivatives = context.get("derivatives")
    if isinstance(derivatives, dict) and (
        derivatives.get("status") == "NO_DATA"
        or not any(derivatives.get(name) is not None for name in _POSITIONING_FIELDS)
    ):
        out["derivatives"] = "no positioning data (open-interest change or long/short ratios)"
    orderflow = context.get("orderflow")
    if isinstance(orderflow, dict) and orderflow.get("status") == "NO_DATA":
        out["orderflow"] = "no order book and no trade tape"
    return out


__all__ = [
    "LIVE",
    "LIVE_BRIEF",
    "PAPER",
    "PAPER_EXPLORE_BRIEF",
    "PAPER_STRICT_BRIEF",
    "MeetingPolicy",
    "abstentions",
]
