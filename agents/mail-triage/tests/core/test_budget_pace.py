"""U-daily-budget-partial-plan-04: the paced share of the plan in the daily model budget (ADR-0062, AC 9 and 22)."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.core.budget_pace import (
    BUDGET_RESERVE,
    CALLS_PER_MAIL,
    CallsLeft,
    DaySpend,
    Purpose,
    calls_left,
    plan_allowance,
)


@pytest.mark.parametrize(("hour", "calls"), [(0, 0), (1, 18), (2, 37), (12, 225), (23, 431)])
def test_given_an_hour_and_nothing_spent_when_asked_then_the_plan_gets_its_share_rounded_down(
    hour: int, calls: int
) -> None:
    assert plan_allowance(limit=500, reserve=50, hour_utc=hour, spent_by_plan=0) == calls


def test_given_the_plan_spent_a_part_of_its_share_when_asked_then_the_rest_is_left() -> None:
    assert plan_allowance(limit=500, reserve=50, hour_utc=12, spent_by_plan=200) == 25


@pytest.mark.parametrize("spent", [225, 226, 450])
def test_given_the_plan_spent_its_share_when_asked_then_nothing_is_left_and_never_less(spent: int) -> None:
    assert plan_allowance(limit=500, reserve=50, hour_utc=12, spent_by_plan=spent) == 0


@pytest.mark.parametrize("limit", [0, 49, 50])
def test_given_a_limit_that_only_covers_the_reserve_when_asked_then_the_plan_gets_nothing(limit: int) -> None:
    assert plan_allowance(limit=limit, reserve=50, hour_utc=23, spent_by_plan=0) == 0


@pytest.mark.parametrize("hour", [-1, 24, 25])
def test_given_an_hour_outside_the_day_when_asked_then_it_is_refused(hour: int) -> None:
    with pytest.raises(ValueError, match="hour"):
        plan_allowance(limit=500, reserve=50, hour_utc=hour, spent_by_plan=0)


@given(
    reserve=st.integers(0, 200),
    for_the_plan=st.integers(0, 1000),
    hour=st.integers(0, 23),
    data=st.data(),
)
def test_given_any_state_when_the_plan_spends_all_it_may_then_the_reserve_stays(
    reserve: int, for_the_plan: int, hour: int, data: st.DataObject
) -> None:
    spent = data.draw(st.integers(0, for_the_plan))

    allowance = plan_allowance(limit=reserve + for_the_plan, reserve=reserve, hour_utc=hour, spent_by_plan=spent)

    assert allowance >= 0
    assert spent + allowance <= for_the_plan


@given(limit=st.integers(50, 1000), spent=st.integers(0, 1000), hour=st.integers(0, 22))
def test_given_a_later_hour_when_asked_then_the_plan_never_gets_less(limit: int, spent: int, hour: int) -> None:
    now, later = (plan_allowance(limit=limit, reserve=50, hour_utc=h, spent_by_plan=spent) for h in (hour, hour + 1))

    assert now <= later


def test_given_the_fixed_numbers_when_read_then_new_mail_keeps_50_calls_and_a_mail_costs_at_most_2() -> None:
    assert (BUDGET_RESERVE, CALLS_PER_MAIL) == (50, 2)


@pytest.mark.parametrize(("hour", "by_pace"), [(1, True), (22, True), (23, False)])
def test_given_the_share_is_used_when_no_more_comes_that_day_then_it_is_the_budget_and_not_the_pace(
    hour: int,
    by_pace: bool,
) -> None:
    used = (500 - 50) * hour // 24
    spend = DaySpend(hour_utc=hour, total=used, by_plan=used)

    assert calls_left(spend, limit=500, floor=50, purpose=Purpose.PLAN) == CallsLeft(0, by_pace=by_pace)
