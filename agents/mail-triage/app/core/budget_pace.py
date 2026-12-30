"""How the daily model budget is shared between new mail and the plan (ADR-0062). Pure: no clock and no I/O.

New mail may use the whole budget. The plan for older mail gets what the reserve leaves, spread evenly over the UTC
day, so a plan that runs just after midnight cannot take the calls that the mail of the day needs.
"""

from __future__ import annotations

BUDGET_RESERVE = 50  # model calls a day that stay for new mail; fixed in code, like the quiet hours
CALLS_PER_MAIL = 2  # the small model, and the large one when the small one is unsure
_HOURS_PER_DAY = 24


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
