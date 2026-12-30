"""What the user is told about a series of plan parts, in PostgreSQL (INT-011, ADR-0063; port of ``resort_notice``).

A message and the record that it was sent are one transaction: the record is written first and holds a row, so a second
instance waits for it and then finds nothing to say, and a failed send leaves no record, so the next run tries again.
A process that dies between the send and the commit repeats a message; a message is never lost.

An ordinary part notice is recorded per mailbox and UTC day only (``notice_day``). A part was told, or came too late
for the message of its day, when there is a day at or after the day it closed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Date, and_, cast, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from app.core.resort_plan import PlanKind
from app.core.resort_series import PauseReason
from app.db.models import NoticeDay, Plan, PlanApproval, PlanItem
from app.usecases.resort_notice import PartReady, SeriesEnd

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["PgSeriesNoticeStore"]


class PgSeriesNoticeStore:
    """``SeriesNoticeStore`` on ``plan`` and ``notice_day``."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], mailbox_id: str) -> None:
        """Keep the session factory and the mailbox."""
        self._sessions = sessions
        self._mailbox = mailbox_id

    async def announce_ready_part(self, send: Callable[[PartReady], Awaitable[None]]) -> bool:
        """Send the newest part that closed and was not told yet, at most one per UTC day; true when it was sent."""
        today = insert(NoticeDay).values(mailbox_id=self._mailbox).on_conflict_do_nothing().returning(NoticeDay.day)
        async with self._sessions.begin() as session:
            part = await self._untold_part(session)
            if part is None or (await session.execute(today)).first() is None:
                return False
            await send(part)
            return True

    async def _untold_part(self, session: AsyncSession) -> PartReady | None:
        closed_on = cast(func.timezone("UTC", Plan.closed_at), Date)
        told = exists().where(NoticeDay.mailbox_id == Plan.mailbox_id, NoticeDay.day >= closed_on)
        auto = aliased(Plan)
        to_move = (
            select(func.coalesce(func.sum(PlanApproval.approved_count), 0))
            .join(auto, and_(auto.mailbox_id == PlanApproval.mailbox_id, auto.id == PlanApproval.plan_id))
            .where(
                auto.mailbox_id == Plan.mailbox_id,
                auto.request_id == Plan.request_id,
                auto.part_no == Plan.part_no,
                auto.kind == PlanKind.AUTO.value,
            )
            .scalar_subquery()
        )
        to_review = (
            select(func.count())
            .select_from(PlanItem)
            .where(PlanItem.mailbox_id == Plan.mailbox_id, PlanItem.plan_id == Plan.id)
            .scalar_subquery()
        )
        newest = (
            select(Plan, to_move.label("to_move"), to_review.label("to_review"), told.label("told"))
            .where(Plan.mailbox_id == self._mailbox, Plan.kind == PlanKind.REVIEW.value)
            .order_by(Plan.created_at.desc(), Plan.part_no.desc(), Plan.id.desc())
            .limit(1)
        )
        row = (await session.execute(newest)).first()
        if row is None or row.told:
            return None
        plan: Plan = row.Plan
        if plan.closed_at is None or plan.series_end_reason is not None:  # building, or its end is told instead
            return None
        return PartReady(
            part_no=plan.part_no,
            checked=plan.checked_count,
            to_move=row.to_move,
            to_review=row.to_review,
            unclear=plan.unclear_count,
            not_looked_at=plan.not_looked_at,
            more_mail=plan.more_mail,
        )

    async def announce_ended_series(self, send: Callable[[SeriesEnd], Awaitable[None]]) -> int:
        """Send one message per series that was cut off and was not told yet; how many were sent.

        A series that was done already (its last part closed and left no mail) can still be marked ended, by a Move
        back for example: that stops nothing, so there is nothing to tell.
        """
        last = aliased(Plan)
        last_part = (
            select(or_(last.more_mail, last.closed_at.is_(None)))
            .where(
                last.mailbox_id == Plan.mailbox_id,
                or_(last.id == Plan.id, last.request_id == Plan.request_id),
                last.kind == PlanKind.REVIEW.value,
            )
            .order_by(last.part_no.desc())
            .limit(1)
            .correlate(Plan)
            .scalar_subquery()
        )
        ended = (
            select(Plan.id)
            .where(
                Plan.mailbox_id == self._mailbox,
                Plan.kind == PlanKind.REVIEW.value,
                Plan.part_no == 1,
                Plan.series_end_reason.is_not(None),
                Plan.series_end_announced_at.is_(None),
                or_(Plan.series_end_reason == PauseReason.EXPIRED.value, last_part),
            )
            .order_by(Plan.created_at)
        )
        async with self._sessions() as session:
            found = (await session.execute(ended)).scalars().all()
        sent = 0
        for first_part in found:
            sent += await self._announce_end(first_part, send)
        return sent

    async def _announce_end(self, first_part: object, send: Callable[[SeriesEnd], Awaitable[None]]) -> bool:
        first = and_(Plan.mailbox_id == self._mailbox, Plan.id == first_part)
        told = (
            update(Plan)
            .where(first, Plan.series_end_announced_at.is_(None))
            .values(series_end_announced_at=func.now())
            .returning(Plan.request_id, Plan.series_end_reason)
        )
        async with self._sessions.begin() as session:
            row = (await session.execute(told)).first()
            if row is None or row.series_end_reason is None:
                return False
            counts = select(func.count(), func.coalesce(func.sum(Plan.checked_count), 0)).where(
                Plan.mailbox_id == self._mailbox,
                Plan.kind == PlanKind.REVIEW.value,
                or_(Plan.id == first_part, Plan.request_id == row.request_id),
            )
            parts, checked = (await session.execute(counts)).one()
            await send(SeriesEnd(PauseReason(row.series_end_reason), parts=parts, checked=checked))
            return True
