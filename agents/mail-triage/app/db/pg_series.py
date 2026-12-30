"""The end of a series of plan parts in PostgreSQL (INT-011, ADR-0063, D9).

Every stop goes through here: Cancel, Undo, Lock, a web lock and a list change, whatever store it comes from. The
callers end the series first and change a plan after it, in one transaction: ``end_series`` locks the ``review`` plans
of the series in the order of the parts, as a new part, a closing part and the progress of a build do, so none of them
can slip through a stop.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased

from app.core.resort_plan import PlanKind, PlanState
from app.core.resort_series import PauseReason
from app.db.models import Plan

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["TERMINAL", "drop_building", "end_series", "is_refusal", "mark_ended", "stop_open_series"]

logger = logging.getLogger(__name__)

TERMINAL: Final = tuple(
    state.value for state in (PlanState.APPLIED, PlanState.REPLACED, PlanState.DISCARDED, PlanState.CANCELLED)
)
_NOT_ALLOWED: Final = "MC409"


def is_refusal(error: DBAPIError) -> bool:
    """Whether the database refused the statement because the state of the plan or the series does not allow it."""
    return getattr(error.orig, "sqlstate", None) == _NOT_ALLOWED


async def mark_ended(session: AsyncSession, mailbox_id: str, plan_id: uuid.UUID, reason: PauseReason) -> bool:
    """End the series of the plan; true for the first call only. The log line holds plan, part and reason."""
    first = bool(
        (await session.execute(select(func.categories.end_series(mailbox_id, plan_id, reason.value)))).scalar()
    )
    if first:
        part = select(Plan.part_no).where(Plan.mailbox_id == mailbox_id, Plan.id == plan_id)
        logger.info(
            "series ended plan=%s part=%d reason=%s", plan_id, (await session.execute(part)).scalar_one(), reason.value
        )
    return first


async def drop_building(session: AsyncSession, mailbox_id: str, plan_id: uuid.UUID) -> None:
    """Replace the plans of the series that are still ``building``: nobody was shown them, so nothing may stay open."""
    named = aliased(Plan)
    building = (
        select(Plan.id)
        .join(named, named.mailbox_id == Plan.mailbox_id)
        .where(
            named.mailbox_id == mailbox_id,
            named.id == plan_id,
            or_(Plan.id == named.id, Plan.request_id == named.request_id),
            Plan.state == PlanState.BUILDING.value,
        )
        .order_by(Plan.kind.desc())  # the review plan first, as everywhere
    )
    for found in (await session.execute(building)).scalars().all():
        await session.execute(select(func.categories.replace_plan(mailbox_id, found)))


async def end_series(session: AsyncSession, mailbox_id: str, plan_id: uuid.UUID, reason: PauseReason) -> bool:
    """End the series of the plan and drop the part that is being built; true for the first call only."""
    first = await mark_ended(session, mailbox_id, plan_id, reason)
    await drop_building(session, mailbox_id, plan_id)
    return first


async def stop_open_series(session: AsyncSession, mailbox_id: str) -> None:
    """End the newest series of the mailbox, unless it is done: no plan is open and no mail waits for a next part."""
    part = aliased(Plan)
    open_part = (
        select(part.id)
        .where(
            part.mailbox_id == Plan.mailbox_id,
            or_(part.id == Plan.id, part.request_id == Plan.request_id),
            part.state.not_in(TERMINAL),
        )
        .exists()
    )
    newest = (
        select(Plan.id, or_(open_part, Plan.more_mail).label("goes_on"))
        .where(Plan.mailbox_id == mailbox_id, Plan.kind == PlanKind.REVIEW.value)
        .order_by(Plan.created_at.desc(), Plan.part_no.desc(), Plan.id.desc())
        .limit(1)
    )
    found = (await session.execute(newest)).first()
    if found is not None and found.goes_on:
        await end_series(session, mailbox_id, found.id, PauseReason.ENDED)
