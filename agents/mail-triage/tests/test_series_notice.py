"""U-daily-budget-partial-plan-10: the words of the part notice and of the end of a series (AC 10, AC 16, SAC-17)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from app.core.resort_series import PauseReason
from app.usecases.resort_notice import PartReady, SeriesEnd, SeriesNotice, part_ready_text, series_end_text
from tests.list_notice_support import RecordingChat

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

PLAN = uuid.UUID("11111111-1111-1111-1111-111111111111")
PART = PartReady(part_no=2, checked=200, to_move=120, to_review=70, unclear=10, not_looked_at=0, more_mail=True)


def test_given_a_part_with_more_mail_behind_it_then_the_text_has_the_number_the_counts_and_that_the_rest_follows() -> (
    None
):
    assert part_ready_text(PART) == (
        "Sort again, part 2 is ready: 200 mails checked. 120 move on their own after the wait "
        "(you can cancel before then), 70 wait for your review in the web app. 10 unclear, 0 not looked at. "
        "More mail waits: the rest continues after this part is done."
    )


def test_given_the_last_part_then_the_text_does_not_promise_more() -> None:
    text = part_ready_text(replace(PART, more_mail=False, not_looked_at=3))

    assert text.endswith("10 unclear, 3 not looked at.")


@pytest.mark.parametrize(
    ("reason", "words"),
    [
        (PauseReason.EXPIRED, "Sort again ended because it was open for 14 days: 2 parts, 400 mails checked."),
        (PauseReason.ENDED, "Sort again has ended: 2 parts, 400 mails checked."),
    ],
)
def test_given_a_series_that_ended_then_the_text_has_counts_and_fixed_words(reason: PauseReason, words: str) -> None:
    assert series_end_text(SeriesEnd(reason, parts=2, checked=400)) == f"{words} No further part starts."


def test_given_one_part_and_one_mail_then_the_words_are_singular() -> None:
    assert "1 part, 1 mail checked" in series_end_text(SeriesEnd(PauseReason.ENDED, parts=1, checked=1))


class OnePartStore:
    """One ready part and one ended series; each is handed to ``send`` once, as the database does."""

    async def announce_ready_part(self, send: Callable[[PartReady], Awaitable[None]]) -> bool:
        await send(PART)
        return True

    async def announce_ended_series(self, send: Callable[[SeriesEnd], Awaitable[None]]) -> int:
        await send(SeriesEnd(PauseReason.EXPIRED, parts=2, checked=400))
        return 1


async def test_given_a_part_and_an_ended_series_when_the_notice_runs_then_both_are_said_and_the_log_has_counts_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    chat = RecordingChat()

    with caplog.at_level(logging.INFO):
        await SeriesNotice(OnePartStore(), chat).run_once()

    assert chat.notes == [
        part_ready_text(PART),
        series_end_text(SeriesEnd(PauseReason.EXPIRED, parts=2, checked=400)),
    ]
    assert [r.getMessage() for r in caplog.records if r.name == "app.usecases.resort_notice"] == [
        "part notice sent part=2 checked=200",
        "series end notice sent reason=expired parts=2",
    ]
