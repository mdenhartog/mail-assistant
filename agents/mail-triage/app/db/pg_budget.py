"""The daily model budget in PostgreSQL (INT-011, ADR-0062): one count for every purpose, kept over a restart.

A call is spent by ``categories.spend_model_calls`` (migration 0032): one conditional, atomic step that never passes the
limit less the floor. The day and the hour are the database's, never the agent's (SAC-1). The plan also keeps its pace
over the day (``plan_allowance``); the pace is read before the spend, so two agents could pass it by a call, but never
the floor. A spend is committed before the request is sent: a crash can lose a call, not hide one.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy import Date, Integer, cast, extract, func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.budget_pace import CallsLeft, DaySpend, Purpose, calls_left
from app.db.models import CategoryMailbox, ModelBudgetLedger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["PgBudget", "PgCallBudget"]

logger = logging.getLogger(__name__)


class PgBudget:
    """The budget of one mailbox; each use gets its own share of it."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], mailbox_id: str, limit: int) -> None:
        """Keep the session factory, the mailbox and the calls of a whole day."""
        self._sessions = sessions
        self._mailbox = mailbox_id
        self._limit = limit

    def share(self, purpose: Purpose, *, floor: int) -> PgCallBudget:
        """The budget as ``purpose`` sees it: it always leaves ``floor`` calls of the day."""
        return PgCallBudget(self._sessions, self._mailbox, self._limit, purpose, floor)


class PgCallBudget:
    """``CallBudget`` of one purpose on the ledger."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], mailbox_id: str, limit: int, purpose: Purpose, floor: int
    ) -> None:
        """Keep what a spend needs."""
        self._sessions = sessions
        self._mailbox = mailbox_id
        self._limit = limit
        self._purpose = purpose
        self._floor = floor

    async def remaining(self) -> CallsLeft:
        """What this purpose may still spend now. Reading never spends."""
        now = func.timezone("UTC", func.categories.utc_now())
        calls = func.coalesce(func.sum(ModelBudgetLedger.calls), 0)
        by_plan = func.coalesce(
            func.sum(ModelBudgetLedger.calls).filter(ModelBudgetLedger.purpose == Purpose.PLAN.value), 0
        )
        today = select(cast(calls, Integer).label("total"), cast(by_plan, Integer).label("by_plan")).where(
            ModelBudgetLedger.mailbox_id == self._mailbox, ModelBudgetLedger.day == cast(now, Date)
        )
        spent = today.subquery()
        statement = select(cast(extract("hour", now), Integer), spent.c.total, spent.c.by_plan)
        async with self._sessions() as session:
            hour, total, plan = (await session.execute(statement)).one()
        return calls_left(DaySpend(hour, total, plan), limit=self._limit, floor=self._floor, purpose=self._purpose)

    async def try_spend(self) -> bool:
        """Store one call; false, and nothing stored, when the budget or the pace has no room for it."""
        spent = False
        if self._purpose is not Purpose.PLAN or (await self.remaining()).calls > 0:
            spend = func.categories.spend_model_calls(self._mailbox, self._purpose.value, 1, self._limit, self._floor)
            async with self._sessions.begin() as session:
                await session.execute(insert(CategoryMailbox).values(id=self._mailbox).on_conflict_do_nothing())
                spent = bool((await session.execute(select(spend))).scalar_one())
        if not spent:
            logger.info("model call refused by the budget purpose=%s limit=%d", self._purpose.value, self._limit)
        return spent
