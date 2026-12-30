"""The plan build: judge the mail in scope against the list and write the moves it would take (INT-008).

ADR-0056, ADR-0055, spec AC-9 to AC-11, AC-13, AC-17, AC-18, AC-33, AC-47, AC-53, AC-54.

No build starts by itself (spec D12): a list change or a first start creates no plan. A plan starts only from a
``resort_request`` row (the user pressed "Sort everything again"): the newest request without a plan gets a plan of its
own, and the database copies the threshold onto it. This use case then continues a plan that is ``building`` and
replaces a ``building`` or ``ready`` plan that a newer list outdated. It lists mail newest first, reads each mail once,
and writes an item only when the pair (topic, extra label) would change, with the confidence of the answer as a whole
percentage. A mail that a sender rule files is decided in code at confidence 100 without a model call. It spends only
the paced share of the model budget above the reserve (ADR-0062). Nothing here moves or labels mail: the mailbox port
has no write.

Parts (ADR-0063): when the budget of the day is used, the mails checked so far close as one part, an ordinary pair of
plans the user can handle at once; with no mail checked the plan waits. A stop by the pace, the end of a slice or a
model that is down keeps the same part ``building``. The next part starts on a later UTC day, from the end of the part
before it, when ``resort_series`` says so; the estimate and the cap count the whole series. A mail on which the model
failed three times is unclear and the build goes past it.

Every write of progress is one compare-and-set on the plan, so a plan that was replaced meanwhile gets no more items.
The notice holds numbers only (AC-18); logs hold ids and counts, never mail text.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from email.utils import parseaddr
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from app.adapters.judge_anthropic import ModelUnavailable, trim_mail
from app.core.budget_pace import CALLS_PER_MAIL
from app.core.judgement import OTHER_ID, ListedCategory, NeedsAttention, file_under
from app.core.managed import LabelRef, ManagedLabel, Role
from app.core.pinned import pinned_kind
from app.core.resort_plan import ModelFailures, PlanKind, PlanState, kind_for, on_list_changed
from app.core.resort_series import Action, PauseReason, decide, is_too_old
from app.core.scope import Scope, classify, clean_display
from app.core.sender_rules import ExtraRule, RuleFiling, RuleSkipped, SenderRules

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import date, datetime

    from app.adapters.gmail_read import FetchedMail
    from app.adapters.judge_anthropic import TrimmedMail
    from app.core.budget_pace import CallBudget, CallsLeft
    from app.core.judgement import Judgement
    from app.core.pinned import PinnedSenders
    from app.core.resort_series import SeriesState
    from app.usecases.resort_apply import ResortLabels

__all__ = [
    "BUILD_SLICE",
    "PAGE_SIZE",
    "PLAN_CAP",
    "BuildList",
    "BuildResult",
    "BuildStatus",
    "BuildTips",
    "Candidate",
    "CursorLost",
    "ItemDraft",
    "PlanNumbers",
    "PlanRecord",
    "ResortBuild",
    "ResortRequest",
]

logger = logging.getLogger(__name__)

PLAN_CAP = 5000  # mails a plan looks at, newest first (D15)
PAGE_SIZE = 100
# Mails one run looks at before it gives the cycle back (ADR-0051). At about 2 to 3 seconds per judged mail this is
# under a minute, so alerts, the overview and the heartbeat (180 seconds) are never kept waiting by a long build.
BUILD_SLICE = 20
SUBJECT_MAX = 120
NAME_MAX = 120
ADDRESS_MAX = 320


class BuildStatus(StrEnum):
    """How a run ended."""

    IDLE = "idle"  # nothing to build
    PAUSED = "paused"  # budget or model: the plan stays building and continues next run
    CANCELLED = "cancelled"  # a newer list replaced the plan under construction
    READY = "ready"


@dataclass(frozen=True, slots=True)
class PlanNumbers:
    """The counts of a part."""

    checked: int
    to_move: int  # items of the ``auto`` plan: they move on their own after the wait
    to_review: int  # items of the ``review`` plan: they wait for the user
    unclear: int
    not_looked_at: int


@dataclass(frozen=True, slots=True)
class BuildResult:
    """The outcome of one run; ``numbers`` only when a plan became ready."""

    status: BuildStatus
    numbers: PlanNumbers | None = None


@dataclass(frozen=True, slots=True)
class BuildList:
    """The current list version, when it was saved, and its categories."""

    version: int  # 0 before the first version exists
    changed_at: datetime
    categories: tuple[ListedCategory, ...]
    general_instructions: str = ""  # the owner's rules for the whole list: untrusted text for the model


@dataclass(frozen=True, slots=True)
class PlanRecord:
    """A plan and its build progress as stored."""

    plan_id: uuid.UUID
    list_version: int
    state: PlanState
    cursor: str | None
    checked: int
    unclear: int
    items: int  # items of the ``review`` plan, the plan this record stands for
    cap: int
    request_id: uuid.UUID | None = None  # the request the plan was made for; ``None`` for a plan of an older kind
    threshold: int | None = None  # copied from the request by the database; ``None`` without a request
    auto_items: int = 0  # items of the ``auto`` plan of the same part
    part_no: int = 1
    more_mail: bool = False  # the part closed before the end of the mailbox
    series_ended: bool = False  # no later part may be built
    failures: ModelFailures = field(default_factory=ModelFailures)
    checked_before: int = 0  # mails checked in the earlier parts: the cap counts the whole series
    pause_reason: PauseReason | None = None
    asked_on: date | None = None  # the UTC day of the request; ``None`` without one


@dataclass(frozen=True, slots=True)
class ResortRequest:
    """A "Sort everything again" request: its id and the confidence threshold the user typed (50 to 100)."""

    request_id: uuid.UUID
    threshold: int


@dataclass(frozen=True, slots=True)
class Candidate:
    """A listed mail and the opaque cursor that resumes the listing just after it."""

    message_id: str
    resume_after: str


@dataclass(frozen=True, slots=True)
class ItemDraft:
    """One planned move of a pair (topic, extra label), with only what the review page shows (AC-39: no body).

    ``confidence_pct`` is the model's own report as a whole percentage (100 for a sender rule).
    """

    message_id: str
    sender_name: str
    sender_address: str
    subject: str
    old_topic_id: uuid.UUID
    old_extra_id: uuid.UUID | None
    new_topic_id: uuid.UUID
    new_extra_id: uuid.UUID | None
    confidence_pct: int


class CursorLost(RuntimeError):  # noqa: N818  # a finding, not a failure of Gmail
    """The place of the stored cursor cannot be found; the listing must not start again from the top (ADR-0063)."""

    def __init__(self) -> None:
        """Fixed words only: a cursor is never logged."""
        super().__init__("cursor_lost")


class BuildMailbox(Protocol):
    """Gmail, read only. Blocking calls; run in a thread."""

    def label_names(self) -> dict[str, str]:
        """Label id to label name."""
        ...

    def estimate_in_scope(self) -> int:
        """A rough count of the mails the listing would return (an estimate, not exact)."""
        ...

    def candidates(self, after: str | None, limit: int) -> list[Candidate]:
        """List up to ``limit`` mails of the inbox or a managed label (not spam or trash).

        Newest first, strictly after the cursor ``after`` (``None`` starts at the top). The use case decides scope
        again by label id, so a listing that is too wide never plans mail of a label that is not managed. Raises
        ``CursorLost`` when the cursor cannot be placed.
        """
        ...

    def count_after(self, after: str | None) -> int:
        """How many mails that listing still holds after the cursor; raises ``CursorLost`` like ``candidates``."""
        ...

    def fetch(self, message_id: str) -> FetchedMail | None:
        """Headers, text and label ids of one mail; ``None`` when it no longer exists."""
        ...


class BuildJudge(Protocol):
    """The model adapter of the judging code."""

    async def judge(
        self, mail: TrimmedMail, categories: Sequence[ListedCategory], instructions: str
    ) -> Judgement | NeedsAttention:
        """A valid judgement for this one mail, or needs-attention."""
        ...


class BuildStore(Protocol):
    """The plan tables as the build needs them."""

    async def current_list(self) -> BuildList:
        """The latest list version."""
        ...

    async def managed_labels(self) -> ResortLabels:
        """The managed labels now: the current list, the "Other" setting and the archive label (ADR-0060)."""
        ...

    async def latest_plan(self) -> PlanRecord | None:
        """The newest plan of the mailbox, terminal or not."""
        ...

    async def open_request(self) -> ResortRequest | None:
        """The newest request of the mailbox when no plan was made for it yet; older requests are never built."""
        ...

    async def start_plan(
        self, request: ResortRequest, list_version: int, cap: int, *, part_no: int
    ) -> PlanRecord | None:
        """Insert the ``building`` ``review`` and ``auto`` plans of part ``part_no`` of ``request``.

        ``None`` when a plan is open already, the series is over or another instance made that part. The returned
        record is the ``review`` plan; it carries the build progress of both and starts where the part before it ended.
        """
        ...

    async def today(self) -> date:
        """The UTC day of the budget (the clock of the database)."""
        ...

    async def series(self) -> SeriesState | None:
        """The newest series for the rules of ``resort_series``; ``None`` while its last part is building."""
        ...

    async def end_series(self, plan_id: uuid.UUID, reason: PauseReason) -> bool:
        """End the series of the plan, so no later part is built or approved; true for the first call only."""
        ...

    async def record_pause(self, plan_id: uuid.UUID, reason: PauseReason) -> None:
        """Store why the plan does not go on now; the next progress clears it."""
        ...

    async def record_failures(self, plan_id: uuid.UUID, run_id: str, failures: ModelFailures) -> None:
        """Store how often the model failed on the mail at the position; only the holder of the build may."""
        ...

    async def replace_plan(self, plan_id: uuid.UUID) -> bool:
        """End the series and replace its open plans with their items; an approved ``auto`` plan finishes.

        True when the ``review`` plan was still ``building`` or ``ready``.
        """
        ...

    async def record_estimate(self, plan_id: uuid.UUID, estimate: int) -> None:
        """Store the estimated number of mails in scope ("N of about M")."""
        ...

    async def hold_build(self, plan_id: uuid.UUID, run_id: str, cursor: str | None) -> bool:
        """Take or renew the lease of the build; false when another run holds it.

        False as well when the plan does not stand at ``cursor`` any more, is not ``building`` or its series is over.
        """
        ...

    async def close_part(
        self, plan_id: uuid.UUID, run_id: str, *, not_looked_at: int, stopped_by: PauseReason | None
    ) -> bool:
        """Close the part: ``building`` to ``ready``, and approve its ``auto`` plan, in one step.

        The ``auto`` plan goes ``ready`` and then ``scheduled`` through ``approve_system_plan``, or is dropped when it
        holds no item. ``stopped_by`` says why the build stopped before the end; ``None`` is the end of the mailbox or
        the cap. A part that was stopped with no mail checked does not close. True for the one caller, the holder.
        """
        ...

    async def rejected_ids(self, list_version: int) -> frozenset[str]:
        """Mail the user rejected under this list version (AC-13)."""
        ...

    async def record_progress(  # noqa: PLR0913
        self,
        plan_id: uuid.UUID,
        run_id: str,
        *,
        item: ItemDraft | None,
        kind: PlanKind,
        after: str | None,
        cursor: str,
        checked: int,
        unclear: int,
    ) -> bool:
        """In one transaction add the item (to the plan of ``kind``), the counts and move the cursor on from ``after``.

        False when this run does not hold the build any more, or the cursor is no longer at ``after``.
        """
        ...


class BuildTips(Protocol):
    """The tips of a ready ``review`` plan (``PlanTips``)."""

    async def write(self, plan_id: uuid.UUID, categories: Sequence[ListedCategory]) -> int:
        """Store a tip per category with items below the threshold; how many were stored."""
        ...


class _Pause(Exception):  # noqa: N818 - control flow inside this module only
    """The run stops here: for a ``reason`` the plan shows, or (``None``) only until the next run."""

    def __init__(self, reason: PauseReason | None = None) -> None:
        super().__init__()
        self.reason = reason


class _Cancelled(Exception):  # noqa: N818 - control flow inside this module only
    """The plan is no longer ours to build."""


class ResortBuild:
    """Builds the plan for the current list, a bit at a time."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        mailbox: BuildMailbox,
        judge: BuildJudge,
        store: BuildStore,
        tips: BuildTips,
        budget: CallBudget,
        now: Callable[[], datetime],
        pinned: PinnedSenders,
        cap: int = PLAN_CAP,
        per_run: int = BUILD_SLICE,  # how many mails one run looks at before it pauses (ADR-0051)
    ) -> None:
        """Wire the ports, the clock and the allow-list of pinned sender domains."""
        self._mail = mailbox
        self._judge = judge
        self._store = store
        self._tips = tips
        self._budget = budget
        self._now = now
        self._pinned = pinned
        self._cap = cap
        self._per_run = per_run
        self._run_id = uuid.uuid4().hex  # one per process: the lease of a build outlives the slices of its runs

    async def run_once(self) -> BuildResult:
        """Replace an outdated plan, start the plan of a new request and work on the plan being built."""
        current = await self._store.current_list()
        if current.version == 0:
            return BuildResult(BuildStatus.IDLE)
        latest = await self._store.latest_plan()
        if latest is not None and latest.list_version != current.version and self._goes_on(latest):
            await self._store.replace_plan(latest.plan_id)  # a list change ends the series, also between two parts
            latest = await self._store.latest_plan()
        latest = await self._replace_for_new_request(latest)
        if latest is None or latest.state is not PlanState.BUILDING:
            latest = await self._start(current) or await self._next_part(latest)
        if latest is None or not self._continues(latest, current):
            return BuildResult(BuildStatus.IDLE)
        if latest.asked_on is not None and is_too_old(latest.asked_on, await self._store.today()):
            return await self._drop(latest, PauseReason.EXPIRED)
        return await self._build(latest, current)

    async def _drop(self, plan: PlanRecord, reason: PauseReason) -> BuildResult:
        """End the series while its part is still being built: nobody was shown that part, so it goes too."""
        await self._store.end_series(plan.plan_id, reason)
        return BuildResult(BuildStatus.CANCELLED)

    async def _replace_for_new_request(self, latest: PlanRecord | None) -> PlanRecord | None:
        """A newer request replaces the pending ``review`` plan (and its ``auto`` plan while that is still building)."""
        if latest is None or latest.state not in _REPLACEABLE:
            return latest
        request = await self._store.open_request()
        if request is None or request.request_id == latest.request_id:
            return latest
        await self._store.replace_plan(latest.plan_id)
        return await self._store.latest_plan()

    async def _start(self, current: BuildList) -> PlanRecord | None:
        """The plan of the newest request that has none; no request, no plan (D12)."""
        request = await self._store.open_request()
        if request is None:
            return None
        return await self._store.start_plan(request, current.version, self._cap, part_no=1)

    async def _next_part(self, last: PlanRecord | None) -> PlanRecord | None:
        """The part after ``last`` when the rules of the series let it start today (ADR-0063)."""
        series = None if last is None or last.series_ended else await self._store.series()
        if last is None or last.request_id is None or last.threshold is None or series is None:
            return None
        decision = decide(series, await self._store.today())
        if decision.action is Action.START_NEXT_PART:
            request = ResortRequest(last.request_id, last.threshold)
            return await self._store.start_plan(request, last.list_version, last.cap, part_no=last.part_no + 1)
        lost = series.paused_by is PauseReason.CURSOR_LOST
        if decision.reason is not None and (lost or decision.reason is PauseReason.EXPIRED):
            await self._store.end_series(last.plan_id, decision.reason)
        elif decision.action is Action.WAIT and decision.reason is not None and series.more_mail:
            await self._say_why(last, decision.reason)
        return None

    async def _say_why(self, last: PlanRecord, reason: PauseReason) -> None:
        """Store why the next part waits."""
        if last.pause_reason is not reason:
            await self._store.record_pause(last.plan_id, reason)

    @staticmethod
    def _goes_on(latest: PlanRecord) -> bool:
        """Whether a list change stops something: a plan that is not approved, or a next part that would come."""
        return not latest.series_ended and (on_list_changed(latest.state).discard_decisions or latest.more_mail)

    @staticmethod
    def _continues(latest: PlanRecord, current: BuildList) -> bool:
        return latest.state is PlanState.BUILDING and not latest.series_ended and latest.list_version == current.version

    async def _build(self, plan: PlanRecord, current: BuildList) -> BuildResult:
        if not await self._store.hold_build(plan.plan_id, self._run_id, plan.cursor):
            return BuildResult(BuildStatus.PAUSED)  # another instance builds this plan
        if plan.part_no == 1 and plan.cursor is None:  # one estimate for the whole series
            await self._store.record_estimate(plan.plan_id, await asyncio.to_thread(self._mail.estimate_in_scope))
        done = _Progress(plan.checked, plan.unclear, plan.items, plan.auto_items, plan.cursor)
        stopped_by: PauseReason | None = None
        try:
            await self._scan(plan, current, done)
        except _Pause as pause:
            if pause.reason is None:
                return BuildResult(BuildStatus.PAUSED)
            stopped_by = pause.reason
        except CursorLost:
            logger.warning("the position of the plan build is lost; it does not start again from the top")
            stopped_by = PauseReason.CURSOR_LOST  # the next run ends the series
        except _Cancelled:
            return BuildResult(BuildStatus.CANCELLED)
        if stopped_by is PauseReason.PACE or (stopped_by is not None and done.checked == 0):
            return await self._pause(plan, stopped_by)
        return await self._close(plan, current, done, stopped_by)

    async def _pause(self, plan: PlanRecord, reason: PauseReason) -> BuildResult:
        """Leave the part open, so that it goes on later; without a position there is nothing to go on from."""
        if reason is PauseReason.CURSOR_LOST:
            return await self._drop(plan, PauseReason.ENDED)
        await self._store.record_pause(plan.plan_id, reason)
        return BuildResult(BuildStatus.PAUSED)

    async def _close(
        self, plan: PlanRecord, current: BuildList, done: _Progress, stopped_by: PauseReason | None
    ) -> BuildResult:
        """Close the part with the mails checked so far and write the tips; ``SeriesNotice`` tells the user."""
        at_cap = plan.checked_before + done.checked >= plan.cap
        not_looked_at = await asyncio.to_thread(self._mail.count_after, done.cursor) if at_cap else 0
        if not await self._store.close_part(
            plan.plan_id, self._run_id, not_looked_at=not_looked_at, stopped_by=stopped_by
        ):
            return BuildResult(BuildStatus.CANCELLED)
        numbers = PlanNumbers(done.checked, done.auto, done.review, done.unclear, not_looked_at)
        logger.info(
            "part ready part=%d checked=%d auto=%d review=%d unclear=%d not_looked_at=%d stopped_by=%s",
            plan.part_no,
            done.checked,
            done.auto,
            done.review,
            done.unclear,
            not_looked_at,
            "end" if stopped_by is None else stopped_by.value,
        )
        await self._tips.write(plan.plan_id, current.categories)  # after the close: a help, never part of the plan
        return BuildResult(BuildStatus.READY, numbers)

    async def _scan(self, plan: PlanRecord, current: BuildList, done: _Progress) -> None:
        """Look at the listed mail until the cap of the series or the end; ``done`` keeps what was reached.

        After ``per_run`` mails the run pauses (the progress of each mail is already stored) and the next run goes on.
        """
        names = await asyncio.to_thread(self._mail.label_names)
        rejected = await self._store.rejected_ids(plan.list_version)
        lookup = _Lookup(current, await self._store.managed_labels())
        room = plan.cap - plan.checked_before
        looked = 0
        while done.checked < room:
            left = self._per_run - looked  # at 0 one more is asked for: is there anything left to pause for?
            page = await asyncio.to_thread(self._mail.candidates, done.cursor, min(PAGE_SIZE, max(left, 1)))
            if not page:
                break
            if left <= 0:
                raise _Pause
            for candidate in page:
                if done.checked >= room:
                    break
                await self._still_ours(plan, done.cursor)
                await self._look(plan, candidate, done, lookup, names, rejected)
                looked += 1

    async def _still_ours(self, plan: PlanRecord, cursor: str | None) -> None:
        """Before each mail: a newer list replaces the plan at once (AC-33), and only the holder judges the mail."""
        if (await self._store.current_list()).version != plan.list_version:
            await self._store.replace_plan(plan.plan_id)
            raise _Cancelled
        if not await self._store.hold_build(plan.plan_id, self._run_id, cursor):
            raise _Cancelled

    async def _look(  # noqa: PLR0913, PLR0917
        self,
        plan: PlanRecord,
        candidate: Candidate,
        done: _Progress,
        lookup: _Lookup,
        names: dict[str, str],
        rejected: frozenset[str],
    ) -> None:
        """Look at one mail, write its progress and add it to ``done``."""
        item: ItemDraft | None = None
        checked = unclear = 0
        mail = (
            None
            if candidate.message_id in rejected
            else await asyncio.to_thread(self._mail.fetch, candidate.message_id)
        )
        if mail is not None:
            refs = [LabelRef(i, names.get(i, "")) for i in mail.labels]
            scope = classify(refs, lookup.labels.managed)
            if scope is Scope.UNCLEAR:
                checked = unclear = 1
            elif scope is Scope.IN_SCOPE and pinned_kind(mail.auth_results, mail.sender, self._pinned) is None:
                checked = 1
                if plan.failures.gives_up(candidate.resume_after):
                    unclear = 1  # the model failed on this mail too often: no more calls for it (SAC-4)
                else:
                    item = await self._judged_item(plan, candidate, mail, lookup, lookup.held(refs))
        kind = PlanKind.REVIEW if item is None else kind_for(item.confidence_pct, plan.threshold)
        if not await self._store.record_progress(
            plan.plan_id,
            self._run_id,
            item=item,
            kind=kind,
            after=done.cursor,
            cursor=candidate.resume_after,
            checked=checked,
            unclear=unclear,
        ):
            raise _Cancelled
        done.cursor = candidate.resume_after
        done.checked += checked
        done.unclear += unclear
        done.review += item is not None and kind is PlanKind.REVIEW
        done.auto += item is not None and kind is PlanKind.AUTO

    async def _judged_item(
        self,
        plan: PlanRecord,
        candidate: Candidate,
        mail: FetchedMail,
        lookup: _Lookup,
        labels: list[ManagedLabel],
    ) -> ItemDraft | None:
        ruled = lookup.rules.apply(mail.auth_results, mail.sender)
        if isinstance(ruled, RuleFiling):  # decided in code: no model call, no budget (ADR-0054, ADR-0055)
            target = _Target(ruled.topic.category_id, _id_of(ruled.extra), CERTAIN)
        else:
            try:
                target = await self._judged_target(mail, lookup, ruled)
            except ModelUnavailable:
                logger.warning("model unavailable; the plan build continues next run")
                failures = plan.failures.after_failure(candidate.resume_after)
                await self._store.record_failures(plan.plan_id, self._run_id, failures)
                raise _Pause from None
        return None if target is None else _draft(mail, lookup, labels, target)

    async def _judged_target(
        self, mail: FetchedMail, lookup: _Lookup, ruled: ExtraRule | RuleSkipped | None
    ) -> _Target | None:
        left = await self._budget.remaining()
        if left.calls < CALLS_PER_MAIL:
            raise _Pause(_reason_of(left))
        verdict = await self._judge.judge(
            trim_mail(mail.subject, mail.sender, mail.text), lookup.categories, lookup.instructions
        )
        if isinstance(verdict, NeedsAttention):
            if verdict.reason == "budget":
                raise _Pause(_reason_of(await self._budget.remaining()))
            return None  # no trustworthy answer: the mail stays where it is
        filing = file_under(verdict, lookup.categories, other_label=lookup.other_name)
        extra = _id_of(ruled.extra) if isinstance(ruled, ExtraRule) else _id_of(filing.extra)
        return _Target(filing.category_id, extra, _percent(verdict.confidence))


def _reason_of(left: CallsLeft) -> PauseReason:
    return PauseReason.PACE if left.by_pace else PauseReason.BUDGET


@dataclass(slots=True)
class _Progress:
    """How far the part is, as stored after the last mail."""

    checked: int
    unclear: int
    review: int  # items of the ``review`` plan
    auto: int  # items of the ``auto`` plan
    cursor: str | None


_REPLACEABLE = frozenset({PlanState.BUILDING, PlanState.READY})
CERTAIN = 100  # the confidence of a sender rule: it is code, not a guess


@dataclass(frozen=True, slots=True)
class _Target:
    """The pair a mail should carry and how sure the answer was."""

    topic_id: str
    extra_id: str | None
    confidence_pct: int


class _Lookup:
    """The list of this run: the managed labels, the sender rules and the instructions."""

    def __init__(self, current: BuildList, labels: ResortLabels) -> None:
        self.categories = current.categories
        self.instructions = current.general_instructions
        self.rules = SenderRules(current.categories)
        self.labels = labels
        self.other_name = labels.by_category[OTHER_ID].name  # the "Other" setting
        self.category_of = {label: cid for cid, label in labels.by_category.items()}

    def held(self, refs: list[LabelRef]) -> list[ManagedLabel]:
        """The managed labels a mail carries; the labels of the user are not part of its pair."""
        found = (self.labels.managed.find(ref) for ref in refs)
        return [label for label in found if label is not None]


def _id_of(category: ListedCategory | None) -> str | None:
    return None if category is None else category.category_id


def _percent(confidence: float) -> int:
    """The validated 0 to 1 confidence as a whole percentage; the model's text never sets it any other way."""
    return max(0, min(100, round(confidence * 100)))


def _draft(mail: FetchedMail, lookup: _Lookup, labels: list[ManagedLabel], target: _Target) -> ItemDraft | None:
    """An item only when the pair would change; mail without a topic label counts as Other."""
    topic_label = next((label for label in labels if label.role is not Role.EXTRA), None)
    extra_label = next((label for label in labels if label.role is Role.EXTRA), None)
    old_topic = lookup.category_of.get(topic_label, OTHER_ID) if topic_label else OTHER_ID
    old_extra = lookup.category_of.get(extra_label) if extra_label else None
    if (old_topic, old_extra) == (target.topic_id, target.extra_id):
        return None
    name, _address = parseaddr(mail.headers.get("From", ""))
    name = clean_display(name, NAME_MAX)
    return ItemDraft(
        message_id=mail.message_id,
        sender_name=name,
        sender_address=clean_display(mail.sender, ADDRESS_MAX),
        subject=clean_display(mail.subject, SUBJECT_MAX),
        old_topic_id=uuid.UUID(old_topic),
        old_extra_id=None if old_extra is None else uuid.UUID(old_extra),
        new_topic_id=uuid.UUID(target.topic_id),
        new_extra_id=None if target.extra_id is None else uuid.UUID(target.extra_id),
        confidence_pct=target.confidence_pct,
    )
