"""When a scheduled plan may start, as an expression on ``plan`` (ADR-0046, INT-011 D7).

The wait before a move is there so that the user can cancel. It counts from the notice: when the notice was late, the
start moves with it, and ``apply_after`` (which the database sets at the approval) is only the earliest moment.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from app.db.models import Plan, PlanApproval

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement, ScalarSelect

__all__ = ["approved_at", "starts_at"]


def approved_at() -> ScalarSelect[Any]:
    """The time of the latest approval of the plan."""
    return (
        select(func.max(PlanApproval.at))
        .where(PlanApproval.mailbox_id == Plan.mailbox_id, PlanApproval.plan_id == Plan.id)
        .correlate(Plan)
        .scalar_subquery()
    )


def starts_at() -> ColumnElement[Any]:
    """``apply_after``, or the full wait after the notice when that is later (``greatest`` ignores a NULL)."""
    return func.greatest(Plan.apply_after, Plan.announced_at + (Plan.apply_after - approved_at()))
