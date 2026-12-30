"""U-daily-budget-partial-plan-06: when a series of plan parts goes on, waits or ends (ADR-0063, D9, D13)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.core.resort_plan import PlanState
from app.core.resort_series import (
    Action,
    Decision,
    PauseReason,
    SeriesEvent,
    SeriesState,
    decide,
)

DAY = date(2026, 12, 1)
NEXT_DAY = DAY + timedelta(days=1)
DONE = (PlanState.APPLIED, PlanState.APPLIED)
TERMINAL = [PlanState.APPLIED, PlanState.REPLACED, PlanState.DISCARDED, PlanState.CANCELLED]
OPEN = [PlanState.BUILDING, PlanState.READY, PlanState.SCHEDULED, PlanState.APPLYING]
SERIES = SeriesState(
    started_on=DAY,
    part_closed_on=DAY,
    part_plans=DONE,
    checked=225,
    cap=5000,
    more_mail=True,
    paused_by=PauseReason.BUDGET,
)
START = Decision(Action.START_NEXT_PART)
ENDED = Decision(Action.END, PauseReason.ENDED)
EXPIRED = Decision(Action.END, PauseReason.EXPIRED)

days = st.dates(min_value=date(2026, 1, 1), max_value=date(2027, 12, 31))
events = st.frozensets(st.sampled_from(SeriesEvent))
series_states = st.builds(
    SeriesState,
    started_on=days,
    part_closed_on=days,
    part_plans=st.lists(st.sampled_from(PlanState), min_size=1, max_size=2).map(tuple),
    checked=st.integers(min_value=1, max_value=5010),
    cap=st.just(5000),
    more_mail=st.booleans(),
    paused_by=st.sampled_from([PauseReason.BUDGET, PauseReason.PACE, PauseReason.CURSOR_LOST]),
    ended_by=st.sampled_from([None, PauseReason.ENDED, PauseReason.EXPIRED]),
)


def _wait(reason: PauseReason) -> Decision:
    return Decision(Action.WAIT, reason)


@pytest.mark.parametrize("state", TERMINAL)
def test_given_part_1_is_finished_when_the_next_utc_day_starts_then_the_next_part_starts(state: PlanState) -> None:
    assert decide(replace(SERIES, part_plans=(state, PlanState.APPLIED)), NEXT_DAY) == START


@pytest.mark.parametrize("reason", [PauseReason.BUDGET, PauseReason.PACE])
@pytest.mark.parametrize("today", [DAY, DAY - timedelta(days=1)])
def test_given_part_1_is_finished_when_it_is_not_a_later_day_then_it_waits_with_the_reason_of_the_pause(
    today: date, reason: PauseReason
) -> None:
    assert decide(replace(SERIES, paused_by=reason), today) == _wait(reason)


@pytest.mark.parametrize("state", OPEN)
@pytest.mark.parametrize("position", [0, 1])
def test_given_a_plan_of_part_1_is_open_when_the_next_day_starts_then_it_waits_for_the_part(
    state: PlanState, position: int
) -> None:
    plans = (state, PlanState.APPLIED) if position == 0 else (PlanState.APPLIED, state)

    assert decide(replace(SERIES, part_plans=plans), NEXT_DAY) == _wait(PauseReason.WAITING_FOR_PART)


@pytest.mark.parametrize("event", list(SeriesEvent))
@pytest.mark.parametrize("plans", [DONE, (PlanState.APPLYING, PlanState.READY)])
def test_given_a_stop_or_a_list_change_when_decided_then_the_series_ends(
    event: SeriesEvent, plans: tuple[PlanState, ...]
) -> None:
    assert decide(replace(SERIES, part_plans=plans), NEXT_DAY, frozenset({event})) == ENDED


def test_given_the_events_when_listed_then_every_stop_of_the_design_is_one() -> None:
    assert {event.value for event in SeriesEvent} == {"cancel", "undo", "lock", "web_lock", "list_changed"}


@pytest.mark.parametrize("checked", [5000, 5001])
def test_given_5000_mails_checked_when_decided_then_the_series_ends(checked: int) -> None:
    assert decide(replace(SERIES, checked=checked), NEXT_DAY) == ENDED


def test_given_4999_mails_checked_when_decided_then_the_next_part_starts() -> None:
    assert decide(replace(SERIES, checked=4999), NEXT_DAY) == START


def test_given_all_mail_is_checked_when_decided_then_the_series_ends() -> None:
    assert decide(replace(SERIES, more_mail=False), NEXT_DAY) == ENDED


@pytest.mark.parametrize("last", [{"checked": 5000}, {"more_mail": False}])
def test_given_the_last_part_is_still_open_when_decided_then_the_series_waits_so_the_part_can_be_approved(
    last: dict[str, int],
) -> None:
    series = replace(SERIES, part_plans=(PlanState.READY, PlanState.READY), **last)

    assert decide(series, NEXT_DAY) == _wait(PauseReason.WAITING_FOR_PART)


@pytest.mark.parametrize(("age", "expected"), [(13, _wait(PauseReason.WAITING_FOR_PART)), (14, EXPIRED), (15, EXPIRED)])
def test_given_a_part_open_for_14_days_when_decided_then_the_series_expires(age: int, expected: Decision) -> None:
    today = DAY + timedelta(days=age)
    series = replace(SERIES, started_on=today, part_plans=(PlanState.APPLIED, PlanState.READY))

    assert decide(series, today) == expected


@pytest.mark.parametrize(("age", "expected"), [(14, START), (15, EXPIRED)])
def test_given_a_series_older_than_14_days_when_decided_then_it_expires(age: int, expected: Decision) -> None:
    assert decide(replace(SERIES, part_closed_on=DAY + timedelta(days=13)), DAY + timedelta(days=age)) == expected


def test_given_a_lost_cursor_when_later_days_start_then_it_waits_until_the_series_expires() -> None:
    series = replace(SERIES, paused_by=PauseReason.CURSOR_LOST)

    assert decide(series, NEXT_DAY) == _wait(PauseReason.CURSOR_LOST)
    assert decide(series, DAY + timedelta(days=15)) == EXPIRED
    assert decide(series, NEXT_DAY, frozenset({SeriesEvent.CANCEL})) == ENDED


def test_given_one_mail_checked_and_no_moves_when_its_plans_are_terminal_then_the_next_part_starts() -> None:
    assert decide(replace(SERIES, checked=1, part_plans=(PlanState.DISCARDED,)), NEXT_DAY) == START
    assert decide(replace(SERIES, checked=5000, part_plans=(PlanState.DISCARDED,)), NEXT_DAY) == ENDED


@pytest.mark.parametrize("reason", [PauseReason.WAITING_FOR_PART, PauseReason.ENDED, PauseReason.EXPIRED])
def test_given_a_reason_that_does_not_pause_a_build_when_a_series_is_made_with_it_then_it_is_refused(
    reason: PauseReason,
) -> None:
    with pytest.raises(ValueError, match="paused_by"):
        replace(SERIES, paused_by=reason)


@pytest.mark.parametrize("reason", [PauseReason.BUDGET, PauseReason.WAITING_FOR_PART, PauseReason.CURSOR_LOST])
def test_given_a_reason_that_does_not_end_a_series_when_a_series_is_made_with_it_then_it_is_refused(
    reason: PauseReason,
) -> None:
    with pytest.raises(ValueError, match="ended_by"):
        replace(SERIES, ended_by=reason)


def test_given_a_series_without_a_part_when_it_is_made_then_it_is_refused() -> None:
    with pytest.raises(ValueError, match="part_plans"):
        replace(SERIES, part_plans=())


@given(series_states, days, events, st.sampled_from([PauseReason.ENDED, PauseReason.EXPIRED]))
def test_given_an_ended_series_when_any_event_arrives_then_it_stays_ended_with_its_first_reason(
    series: SeriesState, today: date, happened: frozenset[SeriesEvent], reason: PauseReason
) -> None:
    assert decide(replace(series, ended_by=reason), today, happened) == Decision(Action.END, reason)


@given(series_states, days, events)
def test_given_any_series_when_the_next_part_starts_then_every_condition_holds(
    series: SeriesState, today: date, happened: frozenset[SeriesEvent]
) -> None:
    if decide(series, today, happened).action is not Action.START_NEXT_PART:
        return
    assert series.ended_by is None
    assert not happened
    assert today > series.part_closed_on
    assert today - series.started_on <= timedelta(days=14)
    assert all(state in TERMINAL for state in series.part_plans)
    assert series.checked < series.cap
    assert series.more_mail
    assert series.paused_by is not PauseReason.CURSOR_LOST


def test_given_a_smaller_cap_of_the_plan_when_it_is_reached_then_the_series_ends() -> None:
    assert decide(replace(SERIES, checked=299, cap=300), NEXT_DAY) == START
    assert decide(replace(SERIES, checked=300, cap=300), NEXT_DAY) == ENDED


@pytest.mark.parametrize("reason", [PauseReason.BUDGET, PauseReason.PACE])
def test_given_a_build_stopped_by_budget_or_pace_when_the_next_day_starts_then_the_next_part_starts(
    reason: PauseReason,
) -> None:
    assert decide(replace(SERIES, paused_by=reason), NEXT_DAY) == START


def test_given_a_series_that_is_done_when_weeks_pass_then_it_ended_and_never_expires() -> None:
    done = replace(SERIES, more_mail=False)

    assert decide(done, DAY + timedelta(days=40)) == Decision(Action.END, PauseReason.ENDED)
