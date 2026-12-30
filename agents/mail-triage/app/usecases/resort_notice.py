"""The Telegram side of the plans: the part notice, the end of a series, plain notes and the result notice.

INT-011 (ADR-0063, D7): one "part ready" message per mailbox and UTC day and one message when a series ends. Both hold
counts and fixed words only. The notice of the mails that move on their own is not one of them: ``ApprovalNotice``
sends it always, with its buttons (INT-004, ADR-0046 point 7).

The buttons and their single-use nonces belong to ``ApprovalNotice`` (U-mail-categories-16): the result notice goes
through its ``send_result``. This adapter only escapes the text (Telegram shows it as HTML and it names a label) and
supplies the clock.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from app.core.resort_series import PauseReason

if TYPE_CHECKING:
    import uuid
    from collections.abc import Awaitable, Callable
    from datetime import datetime

    from app.usecases.list_notice import NoticeChat
    from app.usecases.resort_apply import Offer

__all__ = [
    "PartReady",
    "ResultNotice",
    "SeriesEnd",
    "SeriesNotice",
    "SeriesNoticeStore",
    "TelegramApplyNotifier",
    "part_ready_text",
    "series_end_text",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PartReady:
    """The numbers of a part that closed."""

    part_no: int
    checked: int
    to_move: int  # they move on their own after the wait
    to_review: int  # they wait for the user
    unclear: int
    not_looked_at: int
    more_mail: bool


@dataclass(frozen=True, slots=True)
class SeriesEnd:
    """A series that is over: why, and what it did."""

    reason: PauseReason
    parts: int
    checked: int


def part_ready_text(part: PartReady) -> str:
    """The notice of a part: numbers and fixed words only, never a sender, subject or category name (AC 10)."""
    rest = " More mail waits: the rest continues after this part is done." if part.more_mail else ""
    return (
        f"Sort again, part {part.part_no} is ready: {part.checked} mails checked. {part.to_move} move on their own "
        f"after the wait (you can cancel before then), {part.to_review} wait for your review in the web app. "
        f"{part.unclear} unclear, {part.not_looked_at} not looked at.{rest}"
    )


def series_end_text(end: SeriesEnd) -> str:
    """The notice of an ended series: numbers and fixed words only (AC 16)."""
    why = "ended because it was open for 14 days" if end.reason is PauseReason.EXPIRED else "has ended"
    parts = "1 part" if end.parts == 1 else f"{end.parts} parts"
    mails = "1 mail" if end.checked == 1 else f"{end.checked} mails"
    return f"Sort again {why}: {parts}, {mails} checked. No further part starts."


class SeriesNoticeStore(Protocol):
    """What still has to be said. A message counts as said only when ``send`` returned; one caller sends it."""

    async def announce_ready_part(self, send: Callable[[PartReady], Awaitable[None]]) -> bool:
        """Hand the newest untold part to ``send``, at most one per UTC day; true when it was sent."""
        ...

    async def announce_ended_series(self, send: Callable[[SeriesEnd], Awaitable[None]]) -> int:
        """Hand every untold end of a series to ``send``; how many were sent."""
        ...


class SeriesNotice:
    """Says that a part is ready and that a series ended."""

    def __init__(self, store: SeriesNoticeStore, chat: NoticeChat) -> None:
        """Wire the records and Telegram."""
        self._store = store
        self._chat = chat

    async def run_once(self) -> None:
        """Say what was not said yet; a failed send is tried again in the next run."""
        await self._store.announce_ready_part(self._say_ready)
        await self._store.announce_ended_series(self._say_ended)

    async def _say_ready(self, part: PartReady) -> None:
        await self._chat.say(part_ready_text(part))
        logger.info("part notice sent part=%d checked=%d", part.part_no, part.checked)

    async def _say_ended(self, end: SeriesEnd) -> None:
        await self._chat.say(series_end_text(end))
        logger.info("series end notice sent reason=%s parts=%d", end.reason.value, end.parts)


class ResultNotice(Protocol):
    """What the notifier needs of ``ApprovalNotice``."""

    async def send_result(self, text: str, plan_id: uuid.UUID, offers: tuple[Offer, ...], now: datetime) -> int:
        """Send the result ``text`` with the buttons of ``offers``."""
        ...


class TelegramApplyNotifier:
    """``ApplyNotifier`` on the chat and the approval notice."""

    def __init__(self, chat: NoticeChat, notice: ResultNotice, *, now: Callable[[], datetime]) -> None:
        """Wire the chat, the approval notice and the clock."""
        self._chat = chat
        self._notice = notice
        self._now = now

    async def say(self, text: str) -> None:
        """Send a plain note."""
        await self._chat.say(text)

    async def result(self, text: str, *, plan_id: uuid.UUID, offers: tuple[Offer, ...]) -> None:
        """Send the result notice with a Move back and/or Lock button, each with its own nonce."""
        await self._notice.send_result(html.escape(text, quote=False), plan_id, offers, self._now())
