"""When a series of plan parts goes on, waits or ends (ADR-0063, INT-011 D9 and D13).

Pure logic: no I/O and no clock. The day is the UTC day of the database, passed in by the caller. The parts of one
"Sort everything again" request are a series. The rules, in order of strength:

1. an ended series stays ended, with its first reason;
2. a stop (Cancel, Undo or Lock of any part, a web lock) or a list change ends it;
3. the cap, or no more mail, ends it once its last part is finished: a series that is done never expires;
4. a part that is open for 14 days, or a series older than 14 days, expires;
5. an open part is finished first, also when it is the last one: ending the series would forbid its approval;
6. a lost cursor waits (it never restarts at the top), and so does the day the last part closed on;
7. otherwise the next part starts.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from app.core.resort_plan import PLAN_MAX_AGE, PlanState, build_may_start

if TYPE_CHECKING:
    from datetime import date

__all__ = ["Action", "Decision", "PauseReason", "SeriesEvent", "SeriesState", "decide"]


class PauseReason(StrEnum):
    """Why a series does not go on now: the fixed set of the database and the plan view."""

    BUDGET = "budget"
    PACE = "pace"
    WAITING_FOR_PART = "waiting_for_part"
    CURSOR_LOST = "cursor_lost"
    EXPIRED = "expired"
    ENDED = "ended"


class SeriesEvent(StrEnum):
    """What stops a series, whichever part it happened to."""

    CANCEL = "cancel"
    UNDO = "undo"
    LOCK = "lock"
    WEB_LOCK = "web_lock"
    LIST_CHANGED = "list_changed"


class Action(StrEnum):
    """What the agent does with the series."""

    START_NEXT_PART = "start_next_part"
    WAIT = "wait"
    END = "end"


_BUILD_PAUSES = frozenset({PauseReason.BUDGET, PauseReason.PACE, PauseReason.CURSOR_LOST})
_ENDS = frozenset({PauseReason.ENDED, PauseReason.EXPIRED})


@dataclass(frozen=True, slots=True)
class SeriesState:
    """The facts about a series that the rules need."""

    started_on: date  # the UTC day of the request
    part_closed_on: date  # the UTC day the last part closed: from then on it is open for review
    part_plans: tuple[PlanState, ...]  # the plans of the last part
    checked: int  # mails checked over every part
    cap: int  # mails the whole series may check
    more_mail: bool
    paused_by: PauseReason  # what stopped the build of the last part
    ended_by: PauseReason | None = None

    def __post_init__(self) -> None:
        """Refuse a state the rules have no meaning for."""
        if not self.part_plans:
            raise ValueError("part_plans is empty: a series has at least one part")
        if self.paused_by not in _BUILD_PAUSES:
            raise ValueError("paused_by must be a reason that pauses a build")
        if self.ended_by is not None and self.ended_by not in _ENDS:
            raise ValueError("ended_by must be a reason that ends a series")


@dataclass(frozen=True, slots=True)
class Decision:
    """The action and, unless the next part starts, its reason."""

    action: Action
    reason: PauseReason | None = None


def _part_is_open(series: SeriesState) -> bool:
    return not all(build_may_start(state) for state in series.part_plans)


def _end_reason(series: SeriesState, now_day: date, events: frozenset[SeriesEvent]) -> PauseReason | None:
    """Rules 1 to 4: why the series is over, or None."""
    if series.ended_by is not None:
        return series.ended_by
    if events:
        return PauseReason.ENDED
    part_is_open = _part_is_open(series)
    if not part_is_open and (series.checked >= series.cap or not series.more_mail):
        return PauseReason.ENDED
    part_expired = part_is_open and now_day - series.part_closed_on >= PLAN_MAX_AGE
    if part_expired or now_day - series.started_on > PLAN_MAX_AGE:
        return PauseReason.EXPIRED
    return None


def _wait_reason(series: SeriesState, now_day: date) -> PauseReason | None:
    """Rules 5 and 6: why a series that is not over does not go on today, or None."""
    if _part_is_open(series):
        return PauseReason.WAITING_FOR_PART
    if series.paused_by is PauseReason.CURSOR_LOST or now_day <= series.part_closed_on:
        return series.paused_by
    return None


def decide(series: SeriesState, now_day: date, events: frozenset[SeriesEvent] = frozenset()) -> Decision:
    """Say what happens to the series on ``now_day``, given the ``events`` since the last decision."""
    if end := _end_reason(series, now_day, events):
        return Decision(Action.END, end)
    if wait := _wait_reason(series, now_day):
        return Decision(Action.WAIT, wait)
    return Decision(Action.START_NEXT_PART)
