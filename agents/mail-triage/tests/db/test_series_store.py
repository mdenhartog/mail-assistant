"""U-daily-budget-partial-plan-08: the parts, the build lease and the end of a series on the real database (ADR-0063).

Every store acts as the agent role. Two instances have their own connections, so their statements really overlap.
"""
# every statement is a fixed test literal inside a throwaway container, never user input

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.resort_plan import ModelFailures, PlanKind, PlanState
from app.core.resort_series import PauseReason
from app.db.pg_approval import PgApprovalStore
from app.db.pg_resort import PgApplyStore, PgBuildStore
from app.db.pg_web_lock import PgWebLock
from app.usecases.approval_notice import CancelOutcome
from app.usecases.resort_build import ItemDraft, PlanRecord, ResortRequest
from tests.db.agent_engine import create_agent_engine
from tests.db.budget_support import clock_sql
from tests.db.plan_support import set_apply_config
from tests.db.resort_support import MAILBOX, OTHER_ID, RUN, close, progress, seed_list

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    import asyncpg

type Sessions = async_sessionmaker[Any]

CAP = 5000
OTHER_RUN = "run-2"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
async def instances(cat_owner: asyncpg.Connection, cat_url: str) -> AsyncIterator[tuple[Sessions, Sessions]]:
    """The sessions of two agent processes."""
    engines = create_agent_engine(cat_url), create_agent_engine(cat_url)
    yield async_sessionmaker(engines[0], expire_on_commit=False), async_sessionmaker(engines[1], expire_on_commit=False)
    for engine in engines:
        await engine.dispose()


class Series:
    """A series under test: the request, the list and the store of the first instance."""

    def __init__(self, owner: asyncpg.Connection, sessions: Sessions, request: ResortRequest, category: str) -> None:
        self.owner = owner
        self.store = PgBuildStore(sessions, MAILBOX)
        self.request = request
        self.category = category

    async def start(self, part_no: int = 1) -> PlanRecord:
        plan = await self.store.start_plan(self.request, 1, CAP, part_no=part_no)
        assert plan is not None
        return plan

    def item(self, message_id: str, confidence: int = 95) -> ItemDraft:
        other = uuid.UUID(OTHER_ID)
        return ItemDraft(
            message_id, "S", "s@example.test", "x", other, None, uuid.UUID(self.category), None, confidence
        )

    async def look(self, plan: PlanRecord, message_id: str, kind: PlanKind = PlanKind.AUTO) -> None:
        item = self.item(message_id, 95 if kind is PlanKind.AUTO else 60)
        assert await progress(
            self.store, plan.plan_id, item=item, kind=kind, cursor=f"c-{message_id}", checked=1, unclear=0
        )

    async def closed_part(self, part_no: int = 1) -> PlanRecord:
        """A part of two mails that the budget stopped: one moves by itself, one waits for the user."""
        plan = await self.start(part_no)
        await self.look(plan, f"p{part_no}-sure")
        await self.look(plan, f"p{part_no}-unsure", PlanKind.REVIEW)
        assert await close(self.store, plan.plan_id, stopped_by=PauseReason.BUDGET)
        return plan

    async def finish(self) -> None:
        """Every plan there is has been handled."""
        await self.owner.execute("update categories.plan set state = 'cancelled' where state = 'scheduled'")
        await self.owner.execute("update categories.plan set state = 'replaced' where state in ('building', 'ready')")

    async def plans(self) -> list[tuple[str, int, str, str | None]]:
        rows = await self.owner.fetch(
            "select kind, part_no, state, series_end_reason from categories.plan order by part_no, kind"
        )
        return [(r["kind"], r["part_no"], r["state"], r["series_end_reason"]) for r in rows]

    async def auto_id(self, part_no: int = 1) -> uuid.UUID:
        found = await self.owner.fetchval(
            "select id from categories.plan where kind = 'auto' and part_no = $1", part_no
        )
        return uuid.UUID(str(found))

    async def ends(self) -> set[str | None]:
        return {end for *_, end in await self.plans()}


@pytest.fixture
async def series(cat_owner: asyncpg.Connection, instances: tuple[Sessions, Sessions]) -> Series:
    category = (await seed_list(cat_owner, ["Finance"]))[0]
    await set_apply_config(cat_owner, MAILBOX, threshold=1000, delay_minutes=15)
    request = uuid.uuid4()
    await cat_owner.execute(
        "insert into categories.resort_request (mailbox_id, id, threshold) values ($1, $2, 80)", MAILBOX, request
    )
    return Series(cat_owner, instances[0], ResortRequest(request, 80), category)


# Criterion 1 and 2: closing a part.


async def test_given_a_build_the_budget_stopped_when_the_part_closes_then_one_plan_of_each_kind_has_its_number(
    series: Series,
) -> None:
    plan = await series.closed_part()

    assert await series.plans() == [("auto", 1, "scheduled", None), ("review", 1, "ready", None)]
    row = await series.owner.fetchrow(
        "select more_mail, pause_reason, checked_count, build_cursor, apply_run_id, apply_lease_until, closed_at "
        "from categories.plan where id = $1",
        plan.plan_id,
    )
    assert row is not None
    assert tuple(row)[:6] == (True, "budget", 2, "c-p1-unsure", None, None)
    assert row["closed_at"] is not None


async def test_given_the_end_of_the_mailbox_when_the_part_closes_then_no_more_mail_waits_and_there_is_no_pause_reason(
    series: Series,
) -> None:
    plan = await series.start()
    await series.look(plan, "m1")

    assert await close(series.store, plan.plan_id, not_looked_at=4)

    row = await series.owner.fetchrow(
        "select more_mail, pause_reason, not_looked_at from categories.plan where id = $1", plan.plan_id
    )
    assert row is not None
    assert tuple(row) == (False, None, 4)


async def test_given_no_mail_was_checked_when_the_budget_is_empty_then_no_part_closes_and_the_plan_waits(
    series: Series,
) -> None:
    plan = await series.start()
    await progress(series.store, plan.plan_id, item=None, kind=PlanKind.REVIEW, cursor="c1", checked=0, unclear=0)

    assert not await close(series.store, plan.plan_id, stopped_by=PauseReason.BUDGET)

    assert await series.plans() == [("auto", 1, "building", None), ("review", 1, "building", None)]


async def test_given_an_empty_mailbox_when_the_build_reaches_its_end_then_the_part_closes_with_nothing_checked(
    series: Series,
) -> None:
    plan = await series.start()

    assert await close(series.store, plan.plan_id)

    assert await series.plans() == [("auto", 1, "replaced", None), ("review", 1, "ready", None)]


async def test_given_part_1_is_done_when_part_2_starts_then_it_goes_on_at_the_end_of_part_1_with_its_own_items(
    series: Series,
) -> None:
    await series.closed_part()
    await series.finish()

    second = await series.closed_part(2)

    latest = await series.store.latest_plan()
    assert latest is not None
    assert (latest.plan_id, latest.part_no) == (second.plan_id, 2)
    assert (second.cursor, second.checked) == ("c-p1-unsure", 0)
    assert (latest.checked, latest.items, latest.auto_items) == (2, 1, 1)  # part 2 alone
    assert (second.checked_before, latest.checked_before) == (2, 2)
    assert [plan[:3] for plan in await series.plans()][2:] == [("auto", 2, "scheduled"), ("review", 2, "ready")]
    messages = await series.owner.fetch(
        "select i.message_id from categories.plan_item i join categories.plan p on p.id = i.plan_id "
        "where p.part_no = 2 and p.kind = 'auto'"
    )
    assert [r["message_id"] for r in messages] == ["p2-sure"]


# Criterion 3 and 8: two instances.


async def test_given_two_instances_when_both_start_part_2_then_one_part_2_exists_per_kind(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await series.closed_part()
    await series.finish()
    second = PgBuildStore(instances[1], MAILBOX)

    started = await asyncio.gather(
        series.store.start_plan(series.request, 1, CAP, part_no=2),
        second.start_plan(series.request, 1, CAP, part_no=2),
    )

    assert sum(plan is not None for plan in started) == 1
    assert [plan[:2] for plan in await series.plans()] == [("auto", 1), ("review", 1), ("auto", 2), ("review", 2)]


async def test_given_part_2_is_done_when_a_late_instance_starts_part_2_then_no_part_3_is_made(series: Series) -> None:
    await series.closed_part()
    await series.finish()
    await series.closed_part(2)
    await series.finish()

    assert await series.store.start_plan(series.request, 1, CAP, part_no=2) is None

    assert max(plan[1] for plan in await series.plans()) == 2


async def test_given_two_instances_when_both_want_the_next_mail_then_only_one_may_judge_it(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    plan = await series.start()
    second = PgBuildStore(instances[1], MAILBOX)

    held = await asyncio.gather(
        series.store.hold_build(plan.plan_id, RUN, None), second.hold_build(plan.plan_id, OTHER_RUN, None)
    )

    assert sorted(held) == [False, True]


async def test_given_the_holder_when_it_goes_on_then_it_keeps_the_build_and_another_run_is_refused(
    series: Series,
) -> None:
    plan = await series.start()
    await series.look(plan, "m1")

    assert await series.store.hold_build(plan.plan_id, RUN, "c-m1")
    assert not await series.store.hold_build(plan.plan_id, OTHER_RUN, "c-m1")
    assert not await series.store.record_progress(
        plan.plan_id, OTHER_RUN, item=None, kind=PlanKind.REVIEW, after="c-m1", cursor="c-m2", checked=1, unclear=0
    )
    assert not await series.store.close_part(plan.plan_id, OTHER_RUN, not_looked_at=0, stopped_by=None)


async def test_given_a_dead_holder_when_its_lease_ends_then_another_goes_on_and_the_old_run_can_write_nothing(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    plan = await series.start()
    await series.look(plan, "m1")
    second = PgBuildStore(instances[1], MAILBOX)
    await series.owner.execute("update categories.plan set apply_lease_until = now() where id = $1", plan.plan_id)

    assert await second.hold_build(plan.plan_id, OTHER_RUN, "c-m1")
    assert await second.record_progress(
        plan.plan_id, OTHER_RUN, item=None, kind=PlanKind.REVIEW, after="c-m1", cursor="c-m2", checked=1, unclear=0
    )

    assert not await series.store.hold_build(plan.plan_id, RUN, "c-m1")
    assert not await series.store.record_progress(
        plan.plan_id,
        RUN,
        item=series.item("m2"),
        kind=PlanKind.AUTO,
        after="c-m1",
        cursor="c-m2",
        checked=1,
        unclear=0,
    )
    assert not await series.store.close_part(plan.plan_id, RUN, not_looked_at=0, stopped_by=None)
    latest = await series.store.latest_plan()
    assert latest is not None
    assert (latest.cursor, latest.checked, latest.auto_items) == ("c-m2", 2, 1)


async def test_given_a_position_that_is_not_the_stored_one_when_it_is_held_or_written_then_it_is_refused(
    series: Series,
) -> None:
    plan = await series.start()
    await series.look(plan, "m1")
    await series.look(plan, "m2")
    await series.owner.execute("update categories.plan set apply_lease_until = now() where id = $1", plan.plan_id)

    assert not await series.store.hold_build(plan.plan_id, OTHER_RUN, "c-m1")  # read before the other run went on
    assert not await series.store.record_progress(
        plan.plan_id, RUN, item=None, kind=PlanKind.REVIEW, after=None, cursor="c-m1", checked=1, unclear=0
    )
    latest = await series.store.latest_plan()
    assert latest is not None
    assert (latest.cursor, latest.checked) == ("c-m2", 2)


# Criterion 4 and 10: the user says stop.


async def _cancel(series: Series, sessions: Sessions) -> None:
    await PgApprovalStore(sessions, MAILBOX).cancel_before_start(await series.auto_id())


async def _lock(series: Series, sessions: Sessions) -> None:
    await PgWebLock(sessions, MAILBOX).lock(NOW)
    await PgApprovalStore(sessions, MAILBOX).cancel_open_plans()


async def _undo(series: Series, sessions: Sessions) -> None:
    await PgApplyStore(sessions, MAILBOX).end_series(await series.auto_id(), PauseReason.ENDED)


async def _apply_stops(series: Series, sessions: Sessions) -> None:
    await PgApplyStore(sessions, MAILBOX).cancel(await series.auto_id())


STOPS = [_cancel, _lock, _undo, _apply_stops]
type Stop = Callable[[Series, Sessions], Awaitable[None]]


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("state", ["scheduled", "applying", "applied"])
async def test_given_a_stop_on_a_part_when_the_next_day_starts_then_the_series_is_over_and_no_part_2_is_made(
    series: Series, instances: tuple[Sessions, Sessions], stop: Stop, state: str
) -> None:
    await series.closed_part()
    await series.owner.execute(
        "update categories.plan set announced_at = now(), apply_after = now() - interval '1 minute' where kind = 'auto'"
    )
    if state != "scheduled":
        assert await PgApplyStore(instances[0], MAILBOX).claim(await series.auto_id(), RUN)
    if state == "applied":
        assert await PgApplyStore(instances[0], MAILBOX).finish_plan(await series.auto_id(), RUN)

    await stop(series, instances[1])
    await series.finish()

    assert await series.ends() == {"ended"}
    assert await series.store.start_plan(series.request, 1, CAP, part_no=2) is None
    assert len(await series.plans()) == 2


async def test_given_an_applying_part_when_cancel_comes_too_late_then_it_finishes_but_the_series_is_over(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await series.closed_part()
    await series.owner.execute("update categories.plan set apply_after = now() where kind = 'auto'")

    outcome = await PgApprovalStore(instances[1], MAILBOX).cancel_before_start(await series.auto_id())

    assert outcome is CancelOutcome.TOO_LATE
    assert ("auto", 1, "scheduled", "ended") in await series.plans()


@pytest.mark.parametrize("stop", STOPS)
async def test_given_a_stop_while_the_part_closes_when_both_finish_then_the_series_is_over_without_part_2(
    series: Series, instances: tuple[Sessions, Sessions], stop: Stop
) -> None:
    plan = await series.start()
    await series.look(plan, "m1")

    await asyncio.gather(
        series.store.close_part(plan.plan_id, RUN, not_looked_at=0, stopped_by=PauseReason.BUDGET),
        stop(series, instances[1]),
    )
    await series.finish()

    assert await series.ends() == {"ended"}
    assert await series.store.start_plan(series.request, 1, CAP, part_no=2) is None


async def test_given_a_stop_during_a_build_when_it_goes_on_then_every_write_is_refused_and_its_items_are_gone(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    plan = await series.start()
    await series.look(plan, "m1")

    await PgWebLock(instances[1], MAILBOX).lock(NOW)

    assert await series.plans() == [("auto", 1, "replaced", "ended"), ("review", 1, "replaced", "ended")]
    assert await series.owner.fetchval("select count(*) from categories.plan_item") == 0
    assert not await series.store.hold_build(plan.plan_id, RUN, "c-m1")
    assert not await series.store.close_part(plan.plan_id, RUN, not_looked_at=0, stopped_by=None)


async def test_given_an_end_that_left_the_plan_building_when_the_build_goes_on_then_the_store_still_refuses(
    series: Series,
) -> None:
    plan = await series.start()
    await series.look(plan, "m1")
    await series.owner.execute("select categories.end_series($1, $2, 'ended')", MAILBOX, plan.plan_id)

    assert not await series.store.hold_build(plan.plan_id, RUN, "c-m1")
    assert not await series.store.record_progress(
        plan.plan_id, RUN, item=None, kind=PlanKind.REVIEW, after="c-m1", cursor="c-m2", checked=1, unclear=0
    )
    assert not await series.store.close_part(plan.plan_id, RUN, not_looked_at=0, stopped_by=None)


async def test_given_a_move_back_asked_on_the_page_when_part_2_would_start_first_then_the_series_ends_instead(
    series: Series,
) -> None:
    await series.closed_part()
    await series.owner.execute(
        "update categories.plan set announced_at = now(), apply_after = now() where kind = 'auto'"
    )
    await series.owner.execute("update categories.plan set state = 'applying' where kind = 'auto'")
    await series.owner.execute("update categories.plan set state = 'applied' where kind = 'auto'")
    await series.finish()
    await series.owner.execute(
        "insert into categories.move_back_request (mailbox_id, plan_id) values ($1, $2)",
        MAILBOX,
        await series.auto_id(),
    )

    assert await series.store.start_plan(series.request, 1, CAP, part_no=2) is None

    assert await series.ends() == {"ended"}


async def test_given_a_series_that_is_done_when_the_web_is_locked_then_it_is_not_marked_as_stopped(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    plan = await series.start()
    await series.look(plan, "m1")
    await close(series.store, plan.plan_id)
    await series.finish()

    await PgWebLock(instances[1], MAILBOX).lock(NOW)

    assert await series.ends() == {None}


async def test_given_the_web_is_locked_already_when_it_is_locked_again_then_a_new_series_ends_too(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    lock = PgWebLock(instances[1], MAILBOX)
    assert await lock.lock(NOW)
    await series.closed_part()

    assert not await lock.lock(NOW)

    assert await series.ends() == {"ended"}


# Criterion 5 and 6: a list change (the build itself is in tests/test_resort_build_limits.py).


async def test_given_a_list_change_when_the_part_is_replaced_then_the_series_ends_and_an_approved_part_finishes(
    series: Series,
) -> None:
    plan = await series.closed_part()

    assert await series.store.replace_plan(plan.plan_id)

    assert await series.plans() == [("auto", 1, "scheduled", "ended"), ("review", 1, "replaced", "ended")]


async def test_given_a_finished_part_when_the_list_changes_then_nothing_is_replaced_but_the_series_ends(
    series: Series,
) -> None:
    plan = await series.closed_part()
    await series.finish()

    assert not await series.store.replace_plan(plan.plan_id)

    assert await series.ends() == {"ended"}
    latest = await series.store.latest_plan()
    assert latest is not None
    assert (latest.more_mail, latest.series_ended) == (True, True)


# Criterion 7: the audit.


async def test_given_a_series_end_when_it_is_logged_then_the_line_holds_the_plan_the_part_and_a_fixed_reason_once(
    series: Series, caplog: pytest.LogCaptureFixture
) -> None:
    await series.closed_part()
    await series.finish()
    second = await series.closed_part(2)
    caplog.set_level(logging.INFO, logger="app.db.pg_series")

    assert await series.store.end_series(second.plan_id, PauseReason.EXPIRED)
    assert not await series.store.end_series(second.plan_id, PauseReason.ENDED)

    lines = [r.getMessage() for r in caplog.records if r.name == "app.db.pg_series"]
    assert lines == [f"series ended plan={second.plan_id} part=2 reason=expired"]
    assert await series.ends() == {"expired"}


# Criterion 9: a crash.


async def test_given_a_crash_while_the_part_closes_when_the_next_run_starts_then_neither_plan_closed_and_it_can_close(
    series: Series,
) -> None:
    plan = await series.start()
    await series.look(plan, "m1")
    await series.owner.execute(
        "revoke execute on function categories.approve_system_plan(uuid) from mail_triage_runtime"
    )
    with pytest.raises(Exception, match="permission denied"):  # the last statement of the transaction fails
        await series.store.close_part(plan.plan_id, RUN, not_looked_at=0, stopped_by=PauseReason.BUDGET)

    assert await series.plans() == [("auto", 1, "building", None), ("review", 1, "building", None)]

    await series.owner.execute("grant execute on function categories.approve_system_plan(uuid) to mail_triage_runtime")
    assert await series.store.close_part(plan.plan_id, RUN, not_looked_at=0, stopped_by=PauseReason.BUDGET)
    assert await series.plans() == [("auto", 1, "scheduled", None), ("review", 1, "ready", None)]


# What the build stores and reads for the rules of the series (unit 06).


async def test_given_a_pause_when_it_is_stored_then_the_plan_shows_it_until_the_build_goes_on(series: Series) -> None:
    plan = await series.start()

    await series.store.record_pause(plan.plan_id, PauseReason.PACE)
    latest = await series.store.latest_plan()
    assert latest is not None
    assert latest.pause_reason is PauseReason.PACE
    assert await series.owner.fetchval("select pause_reason from categories.plan where kind = 'review'") == "pace"

    await series.look(plan, "m1")
    assert await series.owner.fetchval("select pause_reason from categories.plan where kind = 'review'") is None


async def test_given_failures_of_the_model_when_they_are_stored_then_a_restart_reads_them_and_a_stale_run_cannot_write(
    series: Series,
) -> None:
    plan = await series.start()
    assert plan.failures == ModelFailures()
    assert await series.store.hold_build(plan.plan_id, RUN, None)

    await series.store.record_failures(plan.plan_id, RUN, ModelFailures("c-m1", 2))
    await series.store.record_failures(plan.plan_id, OTHER_RUN, ModelFailures("c-m1", 9))

    latest = await series.store.latest_plan()
    assert latest is not None
    assert latest.failures == ModelFailures("c-m1", 2)


async def test_given_a_series_when_its_state_is_read_then_it_covers_every_part_and_the_plans_of_the_last(
    series: Series,
) -> None:
    assert await series.store.series() is None
    await series.closed_part()
    await series.finish()
    second = await series.start(2)
    assert await series.store.series() is None  # a part that is still building has not closed
    await series.look(second, "p2-sure")
    assert await close(series.store, second.plan_id, stopped_by=PauseReason.PACE)

    state = await series.store.series()

    assert state is not None
    today = datetime.now(UTC).date()
    assert (state.started_on, state.part_closed_on) == (today, today)
    assert sorted(state.part_plans) == sorted((PlanState.SCHEDULED, PlanState.READY))
    assert (state.checked, state.cap, state.more_mail) == (3, CAP, True)
    assert (state.paused_by, state.ended_by) == (PauseReason.PACE, None)

    await series.store.end_series(second.plan_id, PauseReason.EXPIRED)
    ended = await series.store.series()
    assert ended is not None
    assert ended.ended_by is PauseReason.EXPIRED


async def test_given_the_clock_of_the_database_when_the_day_is_read_then_it_is_its_utc_day(series: Series) -> None:
    await series.owner.execute(clock_sql(datetime(2026, 12, 31, 23, 59, tzinfo=UTC)))
    assert await series.store.today() == date(2026, 12, 31)
    await series.owner.execute(clock_sql(datetime(2027, 1, 1, 0, 0, tzinfo=UTC)))
    assert await series.store.today() == date(2027, 1, 1)
