"""U-daily-budget-partial-plan-10: the one daily notice, the notice before a move and the end of a series (ADR-0063).

On the real database as the agent role; two instances have their own connections. The cases (a) to (e) of the unit are
counted exactly. ``categories.utc_now()`` is the clock.
"""
# every statement is a fixed test literal inside a throwaway container, never user input

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from app.core.resort_plan import PlanKind
from app.core.resort_series import PauseReason
from app.db.pg_approval import PgApprovalStore, PgMoveBackRequests
from app.db.pg_list_notice import PgActionStore
from app.db.pg_resort import PgApplyStore
from app.db.pg_series_notice import PgSeriesNoticeStore
from app.usecases.approval_notice import ApprovalNotice, CancelOutcome
from app.usecases.resort_notice import SeriesNotice
from app.usecases.telegram_actions import TelegramActions
from tests.db.budget_support import clock_sql
from tests.db.resort_support import MAILBOX, RUN, close, progress
from tests.db.test_series_store import CAP, Series, Sessions, instances, series
from tests.list_notice_support import CHAT, RecordingChat

if TYPE_CHECKING:
    from app.core.alert_text import AlertMessage
    from app.usecases.resort_build import PlanRecord

__all__ = ["instances", "series"]

DAY = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class SlowChat(RecordingChat):
    """Telegram takes a moment, so two instances overlap; ``down`` makes every send fail."""

    down = False

    async def _wait(self) -> None:
        await asyncio.sleep(0.05)
        if self.down:
            raise RuntimeError("telegram is down")

    async def say(self, text: str) -> None:
        await self._wait()
        await super().say(text)

    async def send(self, message: AlertMessage) -> int:
        await self._wait()
        return await super().send(message)


def _series_notice(sessions: Sessions, chat: RecordingChat) -> SeriesNotice:
    return SeriesNotice(PgSeriesNoticeStore(sessions, MAILBOX), chat)


def _approval_notice(sessions: Sessions, chat: RecordingChat) -> ApprovalNotice:
    actions = TelegramActions(PgActionStore(sessions, MAILBOX), lambda: secrets.token_urlsafe(24))
    return ApprovalNotice(actions, PgApprovalStore(sessions, MAILBOX), chat, chat_id=CHAT)


async def _on(series: Series, day: int) -> None:
    await series.owner.execute(clock_sql(DAY + timedelta(days=day)))


async def _review_part(series: Series, part_no: int = 1) -> PlanRecord:
    """A part with one mail for the user and none that moves by itself."""
    plan = await series.start(part_no)
    await series.look(plan, f"p{part_no}-unsure", PlanKind.REVIEW)
    assert await close(series.store, plan.plan_id, stopped_by=PauseReason.BUDGET)
    return plan


# The first two cases: one message for a part of the user, none for a second part on the same day


async def test_given_a_review_part_when_the_notice_runs_twice_then_one_message_has_the_part_and_its_counts(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await _on(series, 0)
    await series.closed_part()
    chat = RecordingChat()

    await _series_notice(instances[0], chat).run_once()
    await _series_notice(instances[0], chat).run_once()

    (text,) = chat.notes
    assert "part 1 is ready: 2 mails checked. 1 move on their own" in text
    assert "1 wait for your review" in text
    assert "the rest continues after this part is done" in text
    assert await series.owner.fetchval("select count(*) from categories.notice_day") == 1


async def test_given_a_notice_today_when_a_second_part_closes_the_same_day_then_it_is_never_announced(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await _on(series, 0)
    chat = RecordingChat()
    notice = _series_notice(instances[0], chat)
    await _review_part(series)
    await notice.run_once()
    await series.finish()
    await _review_part(series, 2)

    await notice.run_once()
    await _on(series, 1)  # the next day it is old news
    await notice.run_once()

    assert len(chat.notes) == 1


async def test_given_a_part_on_each_of_two_days_then_each_day_has_its_one_message(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await _on(series, 0)
    chat = RecordingChat()
    notice = _series_notice(instances[0], chat)
    await _review_part(series)
    await notice.run_once()
    await _on(series, 1)
    await notice.run_once()  # part 1 is still open: nothing new to say
    assert len(chat.notes) == 1
    await series.finish()
    await _review_part(series, 2)

    await notice.run_once()

    assert ["part 1" in chat.notes[0], "part 2" in chat.notes[1], len(chat.notes)] == [True, True, 2]


# Case (c), criteria 2 to 4


async def test_given_a_notice_today_when_a_part_with_sure_items_closes_then_its_own_notice_is_still_sent(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await _on(series, 0)
    chat = RecordingChat()
    await _review_part(series)
    await _series_notice(instances[0], chat).run_once()
    await series.finish()
    await series.closed_part(2)

    await _series_notice(instances[0], chat).run_once()
    await _approval_notice(instances[0], chat).run(datetime.now(UTC))
    await _approval_notice(instances[0], chat).run(datetime.now(UTC))

    assert (len(chat.notes), len(chat.sent)) == (1, 1)
    assert "1 mail moves on its own" in chat.sent[0].text
    assert "1 wait for your review" in chat.sent[0].text  # part 2 alone, not the mail left in part 1


async def test_given_a_failed_notice_of_sure_items_when_the_apply_time_passes_then_nothing_moves_until_it_is_sent(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await series.closed_part()
    chat = SlowChat()
    chat.down = True
    notice = _approval_notice(instances[0], chat)
    with pytest.raises(RuntimeError):
        await notice.run(datetime.now(UTC))
    await series.owner.execute(
        "update categories.plan set apply_after = now() - interval '1 second' where kind = 'auto'"
    )
    await series.owner.execute("update categories.plan_approval set at = now() - interval '1 minute'")
    applies = PgApplyStore(instances[0], MAILBOX)

    assert not await applies.claim(await series.auto_id(), RUN)

    chat.down = False
    await notice.run(datetime.now(UTC))

    assert len(chat.sent) == 1
    assert "1 mail moves on its own in 1 minute" in chat.sent[0].text
    assert not await applies.claim(await series.auto_id(), RUN)  # the wait starts with the notice (D7)
    await series.owner.execute(
        "update categories.plan set announced_at = now() - interval '1 minute' where kind = 'auto'"
    )
    assert await applies.claim(await series.auto_id(), RUN)


async def test_given_a_notice_that_came_late_when_cancel_is_pressed_in_its_wait_then_nothing_moves(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await series.closed_part()
    await series.owner.execute("update categories.plan_approval set at = now() - interval '60 minutes'")
    await series.owner.execute(
        "update categories.plan set apply_after = now() - interval '45 minutes' where kind = 'auto'"
    )
    chat = RecordingChat()
    now = datetime.now(UTC)
    await _approval_notice(instances[0], chat).run(now)

    outcome = await PgApprovalStore(instances[1], MAILBOX).cancel(await series.auto_id())

    assert f"in 15 minutes (at {now + timedelta(minutes=15):%H:%M} UTC)" in chat.sent[0].text
    assert outcome is CancelOutcome.CANCELLED


async def test_given_a_plan_from_before_the_parts_when_the_notice_runs_then_nothing_is_said(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await series.closed_part()
    await series.finish()
    await series.owner.execute("update categories.plan set closed_at = null")
    chat = RecordingChat()

    await _series_notice(instances[0], chat).run_once()

    assert chat.notes == []


async def test_given_a_series_that_was_done_when_the_user_moves_it_back_then_no_message_says_it_ended(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await _on(series, 0)
    plan = await series.start()
    await series.look(plan, "m1")
    assert await close(series.store, plan.plan_id)
    await series.store.end_series(plan.plan_id, PauseReason.ENDED)
    chat = RecordingChat()

    await _series_notice(instances[0], chat).run_once()

    assert chat.notes == []


async def test_given_the_last_part_moves_everything_by_itself_when_it_closes_then_no_empty_review_stays_open(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await _on(series, 0)
    plan = await series.start()
    await series.look(plan, "m1")
    assert await close(series.store, plan.plan_id)
    chat = RecordingChat()

    await _series_notice(instances[0], chat).run_once()

    assert await series.plans() == [("auto", 1, "scheduled", None), ("review", 1, "replaced", None)]
    assert "1 mails checked. 1 move on their own" in chat.notes[0]


async def test_given_a_failed_part_notice_when_the_next_run_comes_then_it_is_sent_then_also_on_the_next_day(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await _on(series, 0)
    await _review_part(series)
    chat = SlowChat()
    chat.down = True
    with pytest.raises(RuntimeError):
        await _series_notice(instances[0], chat).run_once()
    assert await series.owner.fetchval("select count(*) from categories.notice_day") == 0

    chat.down = False
    await _on(series, 1)
    await _series_notice(instances[0], chat).run_once()
    await _series_notice(instances[0], chat).run_once()

    assert len(chat.notes) == 1


async def test_given_two_instances_when_both_announce_then_each_notice_is_sent_once(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await series.closed_part()
    chat = SlowChat()
    now = datetime.now(UTC)

    await asyncio.gather(*(_series_notice(one, chat).run_once() for one in instances))
    await asyncio.gather(*(_approval_notice(one, chat).run(now) for one in instances))
    await PgApplyStore(instances[0], MAILBOX).cancel(await series.auto_id())  # the series ends
    await asyncio.gather(*(_series_notice(one, chat).run_once() for one in instances))

    assert len(chat.sent) == 1
    assert ["is ready" in chat.notes[0], "has ended" in chat.notes[1], len(chat.notes)] == [True, True, 2]


# Case (e), criterion 6


@pytest.mark.parametrize(
    ("reason", "words"), [(PauseReason.EXPIRED, "was open for 14 days"), (PauseReason.ENDED, "has ended")]
)
async def test_given_a_series_that_ended_when_the_notice_runs_then_it_is_said_once_with_the_counts_of_every_part(
    series: Series, instances: tuple[Sessions, Sessions], reason: PauseReason, words: str
) -> None:
    await _on(series, 0)
    chat = RecordingChat()
    notice = _series_notice(instances[0], chat)
    await series.closed_part()
    await notice.run_once()
    await series.finish()
    second = await series.closed_part(2)
    await series.store.end_series(second.plan_id, reason)

    await notice.run_once()
    await notice.run_once()

    assert len(chat.notes) == 2  # the end does not count as the notice of the day
    assert words in chat.notes[1]
    assert "2 parts, 4 mails checked" in chat.notes[1]


async def test_given_a_failed_end_notice_when_the_next_run_comes_then_it_is_sent_then(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    plan = await series.closed_part()
    await series.store.end_series(plan.plan_id, PauseReason.EXPIRED)
    chat = SlowChat()
    chat.down = True
    with pytest.raises(RuntimeError):
        await _series_notice(instances[0], chat).run_once()

    chat.down = False
    await _series_notice(instances[0], chat).run_once()

    assert len(chat.notes) == 1
    assert "14 days" in chat.notes[0]  # an ended series has no part to look at any more


# Criterion 5 and 8


async def test_given_part_2_exists_when_cancel_of_part_1_is_pressed_then_part_2_keeps_its_plans(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await series.closed_part()
    first = await series.auto_id()
    await series.finish()
    await series.closed_part(2)

    outcome = await PgApprovalStore(instances[1], MAILBOX).cancel(first)

    assert outcome is CancelOutcome.NOT_SCHEDULED
    states = {(kind, part): state for kind, part, state, _ in await series.plans()}
    assert (states["auto", 2], states["review", 2]) == ("scheduled", "ready")
    assert await series.ends() == {"ended"}  # the user said stop: no part 3


@pytest.mark.parametrize("undo", [False, True])
async def test_given_an_applying_part_when_cancel_or_undo_comes_then_the_run_no_longer_holds_it(
    series: Series, instances: tuple[Sessions, Sessions], undo: bool
) -> None:
    await series.closed_part()
    await series.owner.execute(
        "update categories.plan set announced_at = now(), apply_after = now() - interval '1 minute' where kind = 'auto'"
    )
    auto_id = await series.auto_id()
    applies = PgApplyStore(instances[0], MAILBOX)
    assert await applies.claim(auto_id, RUN)

    outcome = await PgApprovalStore(instances[1], MAILBOX).cancel(auto_id)
    if undo:
        assert not await PgMoveBackRequests(instances[1], MAILBOX).request(auto_id)

    assert outcome is CancelOutcome.STOPPED
    assert not await applies.hold_apply(auto_id, RUN)
    assert ("auto", 1, "cancelled", "ended") in await series.plans()


# Criterion 9


async def test_given_a_part_where_every_mail_is_unclear_when_it_closes_then_no_plan_is_open_and_part_2_can_start(
    series: Series, instances: tuple[Sessions, Sessions]
) -> None:
    await _on(series, 0)
    plan = await series.start()
    await progress(series.store, plan.plan_id, item=None, kind=PlanKind.REVIEW, cursor="c1", checked=1, unclear=1)
    assert await close(series.store, plan.plan_id, stopped_by=PauseReason.BUDGET)
    chat = RecordingChat()

    await _series_notice(instances[0], chat).run_once()
    await _approval_notice(instances[0], chat).run(datetime.now(UTC))

    assert chat.sent == []
    assert ["1 unclear" in chat.notes[0], len(chat.notes)] == [True, 1]
    assert await series.plans() == [("auto", 1, "replaced", None), ("review", 1, "replaced", None)]
    second = await series.store.start_plan(series.request, 1, CAP, part_no=2)
    assert second is not None
    assert second.cursor == "c1"


# Criterion 7


async def test_given_mail_with_private_words_when_the_notices_are_sent_then_no_text_and_no_log_holds_them(
    series: Series, instances: tuple[Sessions, Sessions], caplog: pytest.LogCaptureFixture
) -> None:
    plan = await series.closed_part()
    chat = RecordingChat()

    with caplog.at_level(logging.DEBUG, logger="app"):
        await _series_notice(instances[0], chat).run_once()
        await _approval_notice(instances[0], chat).run(datetime.now(UTC))
        await series.store.end_series(plan.plan_id, PauseReason.ENDED)
        await _series_notice(instances[0], chat).run_once()

    seen = "\n".join([caplog.text, *chat.notes, *(m.text for m in chat.sent)])
    assert (len(chat.notes), len(chat.sent)) == (2, 1)
    assert [word for word in ("s@example.test", "Finance", "p1-sure", "p1-unsure") if word in seen] == []
