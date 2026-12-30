"""U-daily-budget-partial-plan-09: a build in parts, one after the other over the days (ADR-0063, ADR-0062)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from app.core.resort_plan import PlanState
from app.core.resort_series import PauseReason
from app.usecases.resort_build import BuildStatus
from tests.resort_build_support import RESERVE, TRAVEL, Rig

if TYPE_CHECKING:
    import uuid

DAY = timedelta(days=1)


def _rig(mails: int, *, calls: int, cap: int = 5000, per_run: int = 100_000) -> Rig:
    """A request, ``mails`` in the inbox (s0 is the oldest) and ``calls`` a day above the reserve."""
    rig = Rig(daily_total=RESERVE + calls, cap=cap, per_run=per_run)
    rig.request()
    for number in range(mails):
        rig.gmail.add_mail(("INBOX",), subject=f"s{number}")
    rig.judge.answer = TRAVEL
    return rig


def _done(rig: Rig, state: PlanState = PlanState.APPLIED) -> uuid.UUID:
    """The user and the apply finished both plans of the last part."""
    plan = rig.store.plan()
    rig.store.plans[-1] = replace(plan, state=state)
    rig.store.auto_state[plan.plan_id] = state
    return plan.plan_id


# Criterion 1
async def test_given_one_call_left_when_a_mail_needs_two_then_the_checked_mails_close_as_part_1_for_the_budget() -> (
    None
):
    rig = _rig(5, calls=7)  # three mails, and one call that is not enough

    result = await rig.build.run_once()

    plan = rig.store.plan()
    assert result.status is BuildStatus.READY
    assert (plan.state, plan.part_no, plan.checked, plan.more_mail) == (
        PlanState.REPLACED,  # nothing to review: only the mails that move on their own are open
        1,
        3,
        True,
    )
    assert plan.pause_reason is PauseReason.BUDGET
    assert rig.ledger.available() == 1
    assert result.numbers is not None
    assert (result.numbers.checked, result.numbers.not_looked_at) == (3, 0)


async def test_given_no_budget_at_all_when_the_build_runs_then_no_part_closes_and_it_waits_for_the_next_day() -> None:
    rig = _rig(2, calls=0)

    result = await rig.build.run_once()

    plan = rig.store.plan()
    assert (result.status, plan.state, plan.pause_reason) == (
        BuildStatus.PAUSED,
        PlanState.BUILDING,
        PauseReason.BUDGET,
    )


# Criterion 2
async def test_given_part_1_is_done_when_the_next_day_starts_then_part_2_goes_on_and_no_mail_is_judged_twice() -> None:
    rig = _rig(5, calls=6)
    await rig.build.run_once()
    _done(rig)

    assert (await rig.build.run_once()).status is BuildStatus.IDLE  # the same day: the budget day has not changed
    rig.clock.advance(DAY)
    result = await rig.build.run_once()

    plan = rig.store.plan()
    assert result.status is BuildStatus.READY
    assert (plan.part_no, plan.checked, plan.checked_before, plan.more_mail) == (2, 2, 3, False)
    assert rig.judge.subjects == ["s4", "s3", "s2", "s1", "s0"]
    assert len(rig.store.estimates) == 1  # one estimate for the whole series


async def test_given_the_whole_mailbox_was_checked_when_days_pass_then_the_series_is_simply_done() -> None:
    rig = _rig(2, calls=50)
    await rig.build.run_once()
    _done(rig)

    for _ in range(20):
        rig.clock.advance(DAY)
        assert (await rig.build.run_once()).status is BuildStatus.IDLE

    assert len(rig.store.plans) == 1
    assert rig.store.ended == []  # nothing was stopped, so nothing is announced


# Criterion 3
@pytest.mark.parametrize("state", [PlanState.READY, PlanState.SCHEDULED, PlanState.APPLYING])
async def test_given_part_1_is_open_when_the_next_day_starts_then_part_2_waits_for_it(state: PlanState) -> None:
    rig = _rig(5, calls=6)
    await rig.build.run_once()
    _done(rig, state)
    rig.clock.advance(DAY)

    assert (await rig.build.run_once()).status is BuildStatus.IDLE

    assert len(rig.store.plans) == 1
    assert rig.store.plan().pause_reason is PauseReason.WAITING_FOR_PART
    _done(rig)
    assert (await rig.build.run_once()).status is BuildStatus.READY
    assert rig.store.plan().part_no == 2


async def test_given_the_last_part_is_open_and_no_mail_waits_when_the_build_runs_then_it_says_nothing_is_waiting() -> (
    None
):
    rig = _rig(2, calls=50)
    await rig.build.run_once()

    await rig.build.run_once()

    assert rig.store.plan().pause_reason is None


# Criterion 4
async def test_given_a_cap_over_the_parts_when_it_is_reached_then_the_rest_is_not_looked_at_and_no_part_follows() -> (
    None
):
    rig = _rig(7, calls=6, cap=5)
    await rig.build.run_once()
    _done(rig)
    rig.clock.advance(DAY)

    result = await rig.build.run_once()

    plan = rig.store.plan()
    assert result.numbers is not None
    assert (plan.part_no, plan.checked, plan.more_mail, result.numbers.not_looked_at) == (2, 2, False, 2)
    _done(rig)
    rig.clock.advance(DAY)
    assert (await rig.build.run_once()).status is BuildStatus.IDLE
    assert rig.judge.calls == 5


async def test_given_the_budget_ends_exactly_at_the_cap_when_the_part_closes_then_no_more_mail_waits() -> None:
    rig = _rig(4, calls=6, cap=3)

    result = await rig.build.run_once()

    assert result.numbers is not None
    assert (rig.store.plan().more_mail, result.numbers.not_looked_at) == (False, 1)


# Criterion 6, 8 and 10
async def test_given_the_pace_stops_the_build_when_the_day_goes_on_then_the_same_part_goes_on() -> None:
    rig = _rig(5, calls=50)
    rig.paced_calls = 4

    first = await rig.build.run_once()

    assert (first.status, rig.store.plan().state) == (BuildStatus.PAUSED, PlanState.BUILDING)
    assert (rig.store.plan().checked, rig.store.plan().pause_reason) == (2, PauseReason.PACE)

    rig.paced_calls = 100
    done = await rig.build.run_once()

    assert done.status is BuildStatus.READY
    assert (len(rig.store.plans), rig.store.plan().checked, rig.store.plan().more_mail) == (1, 5, False)


async def test_given_a_paced_part_when_midnight_passes_then_it_stays_one_part_and_part_2_comes_a_day_later() -> None:
    rig = _rig(9, calls=8)
    rig.clock.advance(timedelta(hours=14, minutes=59))  # 23:59 UTC
    rig.paced_calls = 4
    await rig.build.run_once()

    rig.clock.advance(timedelta(minutes=2))
    rig.paced_calls = 0  # the new day starts with no share
    assert (await rig.build.run_once()).status is BuildStatus.PAUSED
    rig.paced_calls = None
    result = await rig.build.run_once()

    assert result.status is BuildStatus.READY
    assert (rig.store.plan().part_no, rig.store.plan().checked) == (1, 6)
    _done(rig)
    assert (await rig.build.run_once()).status is BuildStatus.IDLE
    rig.clock.advance(DAY)
    await rig.build.run_once()
    assert rig.store.plan().part_no == 2


async def test_given_the_judge_runs_out_of_budget_halfway_when_it_says_so_then_the_part_closes_without_that_mail() -> (
    None
):
    rig = _rig(3, calls=50)
    rig.judge.budget_after = 1

    result = await rig.build.run_once()

    assert result.status is BuildStatus.READY
    assert (rig.store.plan().checked, rig.store.plan().pause_reason) == (1, PauseReason.BUDGET)


async def test_given_a_lost_position_when_mails_were_checked_then_they_close_as_a_part_and_the_series_ends() -> None:
    rig = _rig(5, calls=50, per_run=2)
    await rig.build.run_once()
    rig.mailbox.cursor_lost = True

    result = await rig.build.run_once()

    assert result.status is BuildStatus.READY
    assert (rig.store.plan().checked, rig.store.plan().pause_reason) == (2, PauseReason.CURSOR_LOST)
    part = rig.store.plan().plan_id
    await rig.build.run_once()
    await rig.build.run_once()
    assert rig.store.ended == [(part, PauseReason.ENDED)]  # a new request is possible at once
    _done(rig)
    rig.clock.advance(DAY)
    assert (await rig.build.run_once()).status is BuildStatus.IDLE
    assert len(rig.store.plans) == 1  # it never starts again from the top by itself


async def test_given_a_lost_position_when_nothing_was_checked_then_the_part_is_dropped_and_the_series_ends() -> None:
    rig = _rig(5, calls=50)
    rig.mailbox.cursor_lost = True

    result = await rig.build.run_once()

    assert result.status is BuildStatus.CANCELLED
    assert rig.store.ended == [(rig.store.plan().plan_id, PauseReason.ENDED)]
    assert rig.judge.calls == 0


@pytest.mark.parametrize(("days", "expired"), [(14, False), (15, True)])
async def test_given_a_part_that_never_gets_calls_when_the_series_is_older_than_14_days_then_it_expires(
    days: int, expired: bool
) -> None:
    rig = _rig(3, calls=0)
    await rig.build.run_once()
    plan = rig.store.plan()
    rig.clock.advance(DAY * days)

    result = await rig.build.run_once()

    assert (rig.store.ended == [(plan.plan_id, PauseReason.EXPIRED)]) is expired
    assert result.status is (BuildStatus.CANCELLED if expired else BuildStatus.PAUSED)


# Criterion 7
async def test_given_parts_that_close_and_wait_when_the_log_is_read_then_it_holds_numbers_and_fixed_words(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = _rig(5, calls=6)
    with caplog.at_level("DEBUG"):
        await rig.build.run_once()
        await rig.build.run_once()

    lines = [r.getMessage() for r in caplog.records if r.name == "app.usecases.resort_build"]
    assert lines == ["part ready part=1 checked=3 auto=3 review=0 unclear=0 not_looked_at=0 stopped_by=budget"]
    for mail in rig.gmail.mail_table.values():
        assert mail.mid not in caplog.text


# Criterion 9
async def test_given_a_part_open_for_14_days_when_the_next_day_starts_then_the_series_expires_without_a_part() -> None:
    rig = _rig(5, calls=6)
    await rig.build.run_once()

    rig.clock.advance(timedelta(days=13))
    await rig.build.run_once()
    assert rig.store.ended == []
    rig.clock.advance(DAY)
    assert (await rig.build.run_once()).status is BuildStatus.IDLE

    assert rig.store.ended == [(rig.store.plan().plan_id, PauseReason.EXPIRED)]
    _done(rig)
    rig.clock.advance(DAY)
    assert (await rig.build.run_once()).status is BuildStatus.IDLE
    assert len(rig.store.plans) == 1


# AC 18 (SAC-4): a mail the model keeps failing on.
async def test_given_a_mail_the_model_fails_on_3_times_when_the_build_goes_on_then_it_is_unclear_and_passed() -> None:
    rig = _rig(3, calls=50)
    rig.judge.down_for = {"s1"}

    for _ in range(3):
        assert (await rig.build.run_once()).status is BuildStatus.PAUSED
    assert rig.store.plan().checked == 1
    result = await rig.build.run_once()

    assert result.status is BuildStatus.READY
    assert (rig.store.plan().checked, rig.store.plan().unclear) == (3, 1)
    assert rig.judge.subjects.count("s1") == 3
    assert rig.judge.subjects.count("s0") == 1


async def test_given_a_restart_when_the_model_failed_before_then_the_count_goes_on() -> None:
    rig = _rig(1, calls=50)
    rig.judge.down_for = {"s0"}
    await rig.build.run_once()
    await rig.build.run_once()
    rig.restart()
    rig.clock.advance(timedelta(minutes=6))  # the lease of the process that stopped has ended

    await rig.build.run_once()
    result = await rig.build.run_once()

    assert result.status is BuildStatus.READY
    assert rig.judge.calls == 3
