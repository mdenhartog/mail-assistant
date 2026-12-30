"""U-daily-budget-partial-plan-08, criteria 3 and 8: two builds on one database judge no mail twice (SAC-3).

The use case runs on the real store; each instance has its own database connection. Gmail and the model are doubles.
"""
# every statement is a fixed test literal inside a throwaway container, never user input

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.pg_resort import PgBuildStore
from app.usecases.resort_build import BuildStatus, ResortBuild
from tests.db.agent_engine import create_agent_engine
from tests.db.budget_support import clock_sql
from tests.db.plan_support import set_apply_config
from tests.db.resort_support import MAILBOX, seed_list
from tests.resort_build_support import PINNED, Rig, ScriptedJudge

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    import asyncpg

    from app.adapters.judge_anthropic import TrimmedMail
    from app.core.judgement import Judgement, ListedCategory, NeedsAttention

MAILS = 6


class SlowJudge(ScriptedJudge):
    """Gives the other instance time to act while a mail is judged; ``dies`` ends the instance at that call."""

    dies_at: int | None = None

    async def judge(
        self, mail: TrimmedMail, categories: Sequence[ListedCategory], instructions: str
    ) -> Judgement | NeedsAttention:
        await asyncio.sleep(0.02)
        if self.dies_at is not None and self.calls == self.dies_at:
            raise asyncio.CancelledError
        return await super().judge(mail, categories, instructions)


class Instances:
    """Two agent processes on one mailbox."""

    def __init__(self, stores: tuple[PgBuildStore, PgBuildStore], category: str) -> None:
        self.rig = Rig()
        for number in range(MAILS):
            self.rig.gmail.add_mail(("INBOX",), subject=f"s{number}")
        self.judges = SlowJudge(answer=category), SlowJudge(answer=category)
        self.builds = [
            ResortBuild(
                mailbox=self.rig.mailbox,
                judge=judge,
                store=store,
                notifier=self.rig.telegram,
                tips=self.rig.tips,
                budget=self.rig,
                now=self.rig.clock,
                pinned=PINNED,
            )
            for judge, store in zip(self.judges, stores, strict=True)
        ]

    def judged(self) -> Counter[str]:
        return Counter([*self.judges[0].subjects, *self.judges[1].subjects])


@pytest.fixture
async def two(cat_owner: asyncpg.Connection, cat_url: str) -> AsyncIterator[Instances]:
    category = (await seed_list(cat_owner, ["Finance"]))[0]
    await set_apply_config(cat_owner, MAILBOX, threshold=1000, delay_minutes=15)
    await cat_owner.execute(
        "insert into categories.resort_request (mailbox_id, id, threshold) values ($1, $2, 80)", MAILBOX, uuid.uuid4()
    )
    engines = create_agent_engine(cat_url), create_agent_engine(cat_url)
    first, second = (PgBuildStore(async_sessionmaker(e, expire_on_commit=False), MAILBOX) for e in engines)
    yield Instances((first, second), category)
    for engine in engines:
        await engine.dispose()


async def test_given_two_instances_when_both_build_then_each_mail_is_judged_once_and_one_plan_of_each_kind_exists(
    two: Instances, cat_owner: asyncpg.Connection
) -> None:
    results = await asyncio.gather(*(build.run_once() for build in two.builds))

    assert BuildStatus.READY in {result.status for result in results}
    assert two.judged() == Counter({f"s{number}": 1 for number in range(MAILS)})
    rows = await cat_owner.fetch("select kind, part_no, checked_count from categories.plan order by kind")
    assert [tuple(row) for row in rows] == [("auto", 1, 0), ("review", 1, MAILS)]
    assert len(two.rig.telegram.texts) == 1


async def test_given_an_instance_that_died_when_its_lease_ends_then_the_other_finishes_without_judging_a_mail_twice(
    two: Instances, cat_owner: asyncpg.Connection
) -> None:
    two.judges[0].dies_at = 3
    with pytest.raises(asyncio.CancelledError):
        await two.builds[0].run_once()

    waiting = await two.builds[1].run_once()
    assert (waiting.status, two.judges[1].calls) == (BuildStatus.PAUSED, 0)  # the lease of the dead one still counts

    await cat_owner.execute("update categories.plan set apply_lease_until = now()")
    done = await two.builds[1].run_once()

    assert done.status is BuildStatus.READY
    assert two.judged() == Counter({f"s{number}": 1 for number in range(MAILS)})
    assert await cat_owner.fetchval("select checked_count from categories.plan where kind = 'review'") == MAILS


async def test_given_a_day_budget_of_two_mails_when_days_pass_then_the_parts_cover_every_mail_once(
    two: Instances, cat_owner: asyncpg.Connection
) -> None:
    today = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    build, judge = two.builds[0], two.judges[0]
    for day in range(3):
        await cat_owner.execute(clock_sql(today + timedelta(days=day)))
        judge.budget_after = 2 * (day + 1)
        assert (await build.run_once()).status is BuildStatus.READY
        assert (await build.run_once()).status is BuildStatus.IDLE
        await cat_owner.execute("update categories.plan set state = 'cancelled' where state = 'scheduled'")
        await cat_owner.execute("update categories.plan set state = 'replaced' where state = 'ready'")
        assert (await build.run_once()).status is BuildStatus.IDLE  # the same day

    assert two.judged() == Counter({f"s{number}": 1 for number in range(MAILS)})
    rows = await cat_owner.fetch(
        "select part_no, checked_count, more_mail from categories.plan where kind = 'review' order by part_no"
    )
    assert [tuple(row) for row in rows] == [(1, 2, True), (2, 2, True), (3, 2, False)]
