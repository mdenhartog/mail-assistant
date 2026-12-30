"""Gmail, read only, for the plan build (INT-004, ADR-0046 item 3, spec AC-9, AC-10, AC-52).

The build lists the mail in scope (the inbox or a managed label; Gmail leaves out spam and trash) newest first, a page
at a time, and reads each mail once. This adapter has no write operation at all. The search names the managed labels
the label sync last handed over (``set_managed``); it may be wider than the scope, never narrower, because the use case
decides scope again by label id.

The cursor of a candidate is a mark: the date Gmail received the mail (``internalDate``, milliseconds) and its message
id, as ``<date>:<id>`` (ADR-0063). It is stored with the plan and survives a crash. A listing after a mark searches from
the second of the mark and leaves out every mail that is not strictly after it, in the order newest first and, within
one millisecond, highest id first. So the mail of the mark may be gone, and mail that was judged is never listed again.
A cursor stored before the marks is a bare message id: its date is asked once. When that mail is gone too the position
cannot be known: ``CursorLost``, never a new start at the top. No cursor, id or date is logged or put in an error.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from googleapiclient.errors import HttpError

from app.adapters.gmail_read import BACKOFF_SECONDS, HTTP_NOT_FOUND, MAX_ATTEMPTS, GmailReader, retryable
from app.core.managed import Role
from app.usecases.resort_build import Candidate, CursorLost

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from app.adapters.gmail_read import FetchedMail
    from app.core.managed import ManagedSet

__all__ = ["IN_SCOPE_QUERY", "PAGE_SIZE", "WIDE_QUERY", "GmailBuild", "scope_query"]

ME: Final = "me"
PAGE_SIZE: Final = 100
HTTP_BAD_REQUEST: Final = 400
# Gmail never searches spam or trash unless asked to. Without a managed label only the inbox is in scope.
IN_SCOPE_QUERY: Final = "in:inbox -in:sent"
WIDE_QUERY: Final = "-in:sent"  # the whole mailbox: used when a label name cannot be put in a search safely
MAX_QUERY_LENGTH: Final = 1500


def scope_query(label_names: Iterable[str]) -> str:
    """The search for the inbox and these labels (Gmail also searches the labels below a label name).

    A name with a quote or a backslash, or a search that grows too long, falls back to the whole mailbox: the use case
    decides scope again by id, so a wide listing only costs calls.
    """
    names = list(label_names)
    if not names:
        return IN_SCOPE_QUERY
    if any('"' in name or "\\" in name for name in names):
        return WIDE_QUERY
    terms = " OR ".join(["in:inbox", *(f'label:"{name}"' for name in names)])
    query = f"({terms}) -in:sent"
    return query if len(query) <= MAX_QUERY_LENGTH else WIDE_QUERY


_MARK: Final = re.compile(r"([0-9]{1,16}):([^:\s]+)")


@dataclass(frozen=True, order=True, slots=True)
class _Mark:
    """Where a mail is in the listing. Newest first means from the greatest mark to the smallest."""

    received_ms: int
    message_id: str


class GmailBuild:
    """The ``BuildMailbox`` port on a Gmail v1 service. ``sleep`` is injectable so tests do not wait."""

    def __init__(
        self,
        service: Any,  # noqa: ANN401
        sleep: Callable[[float], None] = time.sleep,
        page_size: int = PAGE_SIZE,
    ) -> None:
        """Keep the service, the sleep between retries and the page size."""
        self._service = service
        self._sleep = sleep
        self._reader = GmailReader(service, sleep)
        self._page_size = page_size
        self._managed: ManagedSet | None = None
        self._query: str | None = None  # built from the managed labels at the first listing after ``set_managed``

    def set_managed(self, managed: ManagedSet) -> None:
        """Search for the inbox and these managed labels from now on."""
        self._managed = managed
        self._query = None

    def _scope(self) -> str:
        if self._query is None:
            gmail_names = self.label_names()
            labels = (
                [label for label in self._managed.labels() if label.role is not Role.ARCHIVE] if self._managed else []
            )
            self._query = scope_query(
                gmail_names.get(label.label_id or "", label.name) if label.label_id else label.name for label in labels
            )
        return self._query

    def _run(self, request: Any) -> Any:  # noqa: ANN401
        for attempt in range(MAX_ATTEMPTS):
            try:
                return request.execute()
            except HttpError as error:
                if attempt == MAX_ATTEMPTS - 1 or not retryable(error):
                    raise
                self._sleep(BACKOFF_SECONDS * 2**attempt)
        raise AssertionError("unreachable")  # pragma: no cover

    def label_names(self) -> dict[str, str]:
        """Label id to label name."""
        listing = self._run(self._service.users().labels().list(userId=ME))
        return {str(item["id"]): str(item["name"]) for item in listing.get("labels", [])}

    def estimate_in_scope(self) -> int:
        """Gmail's own estimate of the mails the listing would return."""
        answer = self._run(self._service.users().messages().list(userId=ME, q=self._scope(), maxResults=1))
        return int(answer.get("resultSizeEstimate", 0))

    def _message_ids(self, mark: _Mark | None) -> Iterator[str]:
        """The ids of the mail in scope, newest first; with a mark from the second of the mark on."""
        query = self._scope() if mark is None else f"{self._scope()} before:{mark.received_ms // 1000 + 1}"
        request: dict[str, Any] = {"userId": ME, "q": query, "maxResults": self._page_size}
        while True:
            page: dict[str, Any] = self._run(self._service.users().messages().list(**request))
            for item in page.get("messages", []):
                yield str(item["id"])
            if not (token := page.get("nextPageToken")):
                return
            request["pageToken"] = token

    def _mark_of(self, message_id: str) -> _Mark | None:
        """The date and id of a mail, nothing else about it; ``None`` when it is gone."""
        request = (
            self._service.users().messages().get(userId=ME, id=message_id, format="minimal", fields="internalDate")
        )
        try:
            return _Mark(int(self._run(request)["internalDate"]), message_id)
        except HttpError as error:
            if error.resp.status == HTTP_NOT_FOUND:
                return None
            raise

    def _place(self, cursor: str | None) -> _Mark | None:
        """The mark of a stored cursor (``None``: from the top)."""
        if cursor is None:
            return None
        if parts := _MARK.fullmatch(cursor):
            return _Mark(int(parts[1]), parts[2])
        try:
            mark = self._mark_of(cursor) if cursor else None  # a bare message id, stored before the marks
        except HttpError as error:
            if error.resp.status != HTTP_BAD_REQUEST:
                raise
            mark = None  # not an id at all
        if mark is None:
            raise CursorLost
        return mark

    def _marks_after(self, mark: _Mark | None) -> Iterator[_Mark]:
        for message_id in self._message_ids(mark):
            found = self._mark_of(message_id)
            if found is not None and (mark is None or found < mark):
                yield found

    def candidates(self, after: str | None, limit: int) -> list[Candidate]:
        """Up to ``limit`` mails in scope, newest first, strictly after the mark ``after`` (``None``: from the top).

        Each mail costs a small call for its date, so ask for no more than will be looked at.
        """
        found: list[_Mark] = []
        for mark in self._marks_after(self._place(after)):
            # Gmail promises no order within one millisecond: read all of it before the limit cuts by id.
            if len(found) >= limit and mark.received_ms != found[-1].received_ms:
                break
            found.append(mark)
        found.sort(reverse=True)
        return [Candidate(m.message_id, f"{m.received_ms}:{m.message_id}") for m in found[:limit]]

    def count_after(self, after: str | None) -> int:
        """How many mails in scope come after the mark; only the mails next to the mark need their date."""
        mark = self._place(after)
        ids = self._message_ids(mark)
        if mark is None:
            return sum(1 for _ in ids)
        count = 0
        for message_id in ids:
            found = self._mark_of(message_id)
            count += found is not None and found < mark
            if found is not None and found.received_ms < mark.received_ms:
                break
        return count + sum(1 for _ in ids)

    def fetch(self, message_id: str) -> FetchedMail | None:
        """Headers, text and label ids of one mail; ``None`` when it was deleted after it was listed."""
        try:
            return self._reader.fetch(message_id)
        except HttpError as error:
            if error.resp.status == HTTP_NOT_FOUND:
                return None
            raise
