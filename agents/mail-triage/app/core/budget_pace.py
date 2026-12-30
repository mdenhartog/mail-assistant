"""How the daily model budget is shared between new mail and the plan (ADR-0062). Pure: no clock and no I/O.

New mail may use the whole budget. The plan for older mail gets what the reserve leaves, spread evenly over the UTC
day, so a plan that runs just after midnight cannot take the calls that the mail of the day needs.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

BUDGET_RESERVE = 50  # model calls a day that stay for new mail; fixed in code, like the quiet hours
CALLS_PER_MAIL = 2  # the small model, and the large one when the small one is unsure
_HOURS_PER_DAY = 24
_LAST_HOUR = _HOURS_PER_DAY - 1


def plan_allowance(limit: int, reserve: int, hour_utc: int, spent_by_plan: int) -> int:
    """How many calls the plan may still spend now.

    Args:
        limit: The model calls of the whole day.
        reserve: The calls that stay for new mail.
        hour_utc: The hour of the UTC day, 0 to 23, from the database clock.
        spent_by_plan: The calls the plan spent today.

    Returns:
        The rest of the plan's share up to this hour, rounded down; never negative.

    Raises:
        ValueError: ``hour_utc`` is not an hour of the day.
    """
    if not 0 <= hour_utc < _HOURS_PER_DAY:
        raise ValueError("the hour must be 0 to 23")
    share = (limit - reserve) * hour_utc // _HOURS_PER_DAY
    return max(share - spent_by_plan, 0)


class Purpose(StrEnum):
    """What a model call is for: the fixed set of the ledger (migration 0032)."""

    NEW_MAIL = "new_mail"
    PLAN = "plan"
    CATCH_UP = "catch_up"


@dataclass(frozen=True, slots=True)
class CallsLeft:
    """The calls a purpose may still spend now, and whether the pace limits them: then more comes later today."""

    calls: int
    by_pace: bool


@dataclass(frozen=True, slots=True)
class DaySpend:
    """The UTC hour of the database and the calls stored for its day."""

    hour_utc: int
    total: int
    by_plan: int


class CallBudget(Protocol):
    """The daily budget as one purpose sees it."""

    async def remaining(self) -> CallsLeft:
        """What this purpose may still spend now. Reading never spends."""
        ...

    async def try_spend(self) -> bool:
        """Take one call; false when there is no room for it."""
        ...


def calls_left(spend: DaySpend, *, limit: int, floor: int, purpose: Purpose) -> CallsLeft:
    """What ``purpose`` may still spend: the day's budget above ``floor`` and, for the plan, its paced share.

    In the last hour of the day the share does not grow any more, so what stops the plan then is the budget of the day.
    """
    by_budget = max(limit - floor - spend.total, 0)
    if purpose is not Purpose.PLAN:
        return CallsLeft(by_budget, by_pace=False)
    by_pace = plan_allowance(limit, floor, spend.hour_utc, spend.by_plan)
    return CallsLeft(min(by_budget, by_pace), by_pace=by_pace < by_budget and spend.hour_utc < _LAST_HOUR)
