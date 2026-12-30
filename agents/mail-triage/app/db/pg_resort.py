"""The plan build, the apply and the move back in PostgreSQL (INT-004, ADR-0046, ADR-0047, ADR-0043).

One store per mailbox: every statement filters on ``mailbox_id``. The agent role may do exactly these writes
(``app/db/grants.sql``): create, advance and complete a plan, add items, move an item through apply with ``state``,
``reason`` and ``attempts`` only, append audit rows and take a lease on a plan or a move-back request. It never sets a
decision, never deletes a row, and never supplies the time, the actor or (for an apply) the channel of an audit row: the
database derives the actor and the time (ADR-0030) and the apply channel comes from the approval of the plan.

Every state change is one compare-and-set statement, so two agent processes cannot both win. A plan being built, a plan
being applied and a move-back request carry a lease (run id and expiry, both from the database clock): a crashed run's
lease ends and a later run takes the work over. The build also names the cursor it stands at, so no mail is judged from
an old position.

The plans of one request are a series of parts (ADR-0063). The database numbers a part and gives it the end of the part
before it as its start; every stop goes through ``app/db/pg_series.py``.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from typing import TYPE_CHECKING, Final

from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import aliased

from app.core.judgement import OTHER_ID, ListedCategory
from app.core.managed import ManagedLabel, ManagedSet, Role
from app.core.resort_plan import ItemState, ModelFailures, PlanKind, PlanState
from app.core.resort_series import PauseReason, SeriesState
from app.db import pg_categories
from app.db.migrate import RUNTIME_ROLE, WEB_ROLE
from app.db.models import (
    ApplyAudit,
    Category,
    LabelMigration,
    ListSettings,
    ListVersion,
    MailItem,
    MoveBackRequest,
    Plan,
    PlanApproval,
    PlanItem,
    Rejection,
)
from app.db.models import (
    ManagedLabel as ManagedLabelRow,
)
from app.db.models import (
    ResortRequest as ResortRequestRow,
)
from app.db.pg_plan_times import approved_at, starts_at
from app.db.pg_series import drop_building, end_series, is_refusal, mark_ended
from app.usecases.move_back import MoveBackJob
from app.usecases.plan_tips import TipRow
from app.usecases.resort_apply import ApplyItem, AuditMove, DuePlan, ResortLabels
from app.usecases.resort_build import BuildList, ItemDraft, PlanRecord, ResortRequest

if TYPE_CHECKING:
    from datetime import date

    from sqlalchemy import ColumnElement, ScalarSelect
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.usecases.resort_apply import SkipReason

__all__ = ["LEASE", "PgApplyStore", "PgBuildStore", "PgTipStore", "channel_of", "read_managed_labels"]

LEASE: Final = timedelta(minutes=5)  # how long a run holds a plan or a request before another may take it over
_BUILDABLE: Final = (Plan.state == PlanState.BUILDING.value, Plan.series_end_reason.is_(None))
_BUILD_PAUSES: Final = frozenset({PauseReason.BUDGET, PauseReason.PACE, PauseReason.CURSOR_LOST})
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
_DIGESTS: Final = {
    hashlib.sha256(WEB_ROLE.encode()).hexdigest(): "web",
    hashlib.sha256(RUNTIME_ROLE.encode()).hexdigest(): "telegram",
}


def channel_of(actor_digest: str) -> str:
    """The channel of a request from the digest of the login that wrote it (the database derives both the same way)."""
    return _DIGESTS.get(actor_digest.strip(), "operator")


async def read_managed_labels(sessions: async_sessionmaker[AsyncSession], mailbox_id: str) -> ResortLabels:
    """The managed labels of the latest list version (ADR-0060): the categories, "Other" and the archive label.

    The names come from the list and the two settings; the Gmail label ids come from ``managed_label`` and are
    ``None`` until the label sync stored them. A stored label of a category that left the list is not managed.

    The set carries the hold of the rename plan (R4): while the state of ``label_migration`` is ``pending`` or
    ``confirmed`` the adapters work on stored ids only. A mailbox without a state row has no old label, so no hold.
    This is the one place the hold is read for the adapters of triage, catch-up and the re-sort.
    """
    latest = select(func.max(ListVersion.version)).where(ListVersion.mailbox_id == mailbox_id).scalar_subquery()
    categories = select(Category.id, Category.name, Category.kind).where(
        Category.mailbox_id == mailbox_id, Category.version == latest
    )
    settings = select(ListSettings.other_label, ListSettings.archive_label).where(
        ListSettings.mailbox_id == mailbox_id, ListSettings.version == latest
    )
    stored = select(ManagedLabelRow.role, ManagedLabelRow.category_id, ManagedLabelRow.label_id).where(
        ManagedLabelRow.mailbox_id == mailbox_id
    )
    state = select(LabelMigration.state).where(LabelMigration.mailbox_id == mailbox_id)
    async with sessions() as session:
        listed = (await session.execute(categories)).all()
        names = (await session.execute(settings)).first()
        rows = (await session.execute(stored)).all()
        migration = (await session.execute(state)).scalar_one_or_none()
    ids = {(row.role, None if row.category_id is None else str(row.category_id)): row.label_id for row in rows}
    by_category = {
        str(row.id): ManagedLabel(
            row.name.strip(), ids.get(("category", str(row.id))), Role.EXTRA if row.kind == "extra" else Role.TOPIC
        )
        for row in listed
    }
    by_category[OTHER_ID] = ManagedLabel(
        "Other" if names is None else names.other_label, ids.get(("other", None)), Role.OTHER
    )
    archive = ManagedLabel(
        "Archive" if names is None else names.archive_label, ids.get(("archive", None)), Role.ARCHIVE
    )
    return ResortLabels(
        ManagedSet([*by_category.values(), archive], writes_held=migration not in (None, "done")), by_category
    )


def _record(
    plan: Plan, items: int, auto_items: int, checked_before: int, asked_at: datetime | None = None
) -> PlanRecord:
    return PlanRecord(
        plan.id,
        plan.list_version,
        PlanState(plan.state),
        plan.build_cursor,
        plan.checked_count,
        plan.unclear_count,
        items,
        plan.cap,
        plan.request_id,
        plan.threshold,
        auto_items,
        plan.part_no,
        plan.more_mail,
        plan.series_end_reason is not None,
        ModelFailures(plan.fail_mark, plan.fail_count),
        checked_before,
        None if plan.pause_reason is None else PauseReason(plan.pause_reason),
        None if asked_at is None else asked_at.astimezone(UTC).date(),
    )


class PgBuildStore:
    """``BuildStore`` on the list tables and ``plan``."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], mailbox_id: str) -> None:
        """Keep the session factory and the mailbox."""
        self._sessions = sessions
        self._mailbox = mailbox_id

    def _mine(self, plan_id: uuid.UUID) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
        return Plan.mailbox_id == self._mailbox, Plan.id == plan_id

    async def managed_labels(self) -> ResortLabels:
        """The managed labels of the latest list version (the categories, "Other" and the archive label)."""
        return await read_managed_labels(self._sessions, self._mailbox)

    async def current_list(self) -> BuildList:
        """The latest list version with its categories (kind, ticks, sender entries) in order; version 0 when none."""
        async with self._sessions() as session:
            current = await pg_categories.current_list(session, self._mailbox)
        if current.version == 0:
            return BuildList(0, _EPOCH, ())
        async with self._sessions() as session:
            created = (
                await session.execute(
                    select(ListVersion.created_at).where(
                        ListVersion.mailbox_id == self._mailbox, ListVersion.version == current.version
                    )
                )
            ).scalar_one()
        return BuildList(
            current.version,
            created,
            tuple(
                ListedCategory(str(c.id), c.name, c.description, c.kind, c.notify, c.senders)
                for c in current.categories
            ),
            current.general_instructions,
        )

    async def open_request(self) -> ResortRequest | None:
        """The newest request of the mailbox when no plan was made for it yet; an older one is never built."""
        newest = (
            select(ResortRequestRow.id, ResortRequestRow.threshold)
            .where(ResortRequestRow.mailbox_id == self._mailbox)
            .order_by(ResortRequestRow.at.desc(), ResortRequestRow.id.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            row = (await session.execute(newest)).first()
            if row is None:
                return None
            planned = select(Plan.id).where(Plan.mailbox_id == self._mailbox, Plan.request_id == row.id).limit(1)
            if (await session.execute(planned)).first() is not None:
                return None
        return ResortRequest(row.id, row.threshold)

    async def start_plan(
        self, request: ResortRequest, list_version: int, cap: int, *, part_no: int
    ) -> PlanRecord | None:
        """Insert the ``review`` and the ``auto`` plan of part ``part_no``; the database copies the threshold.

        Both are ``building``; the ``review`` plan carries the build progress and starts at the end of the part before
        it (a trigger sets the number and the cursor). ``None``, and neither is made, when the mailbox has an open plan
        of either kind (the one-open-plan index), when another instance made that part already, or when the series is
        over. A move back that was asked but not done yet ends the series here: the next part must not come first.
        """
        if await self._stopped_by_move_back(request.request_id):
            return None
        try:
            async with self._sessions.begin() as session:
                review = await self._insert_plan(session, request, PlanKind.REVIEW, list_version, cap)
                if review is None or review.part_no != part_no:
                    await session.rollback()
                    return None
                if await self._insert_plan(session, request, PlanKind.AUTO, list_version, cap) is None:
                    await session.rollback()
                    return None
                before = (
                    await session.execute(select(self._checked_before()).where(*self._mine(review.id)))
                ).scalar_one()
        except DBAPIError as error:
            if is_refusal(error):
                return None
            raise
        return _record(review, 0, 0, before)

    def _checked_before(self) -> ScalarSelect[int]:
        """The mails checked in the parts before a ``review`` plan (a column of a query on ``Plan``)."""
        earlier = aliased(Plan)
        return (
            select(func.coalesce(func.sum(earlier.checked_count), 0))
            .where(
                earlier.mailbox_id == Plan.mailbox_id,
                earlier.request_id == Plan.request_id,
                earlier.kind == PlanKind.REVIEW.value,
                earlier.part_no < Plan.part_no,
            )
            .correlate(Plan)
            .scalar_subquery()
        )

    async def _stopped_by_move_back(self, request_id: uuid.UUID) -> bool:
        asked = (
            select(Plan.id)
            .join(
                MoveBackRequest,
                and_(MoveBackRequest.mailbox_id == Plan.mailbox_id, MoveBackRequest.plan_id == Plan.id),
            )
            .where(Plan.mailbox_id == self._mailbox, Plan.request_id == request_id)
            .limit(1)
        )
        async with self._sessions.begin() as session:
            plan_id = (await session.execute(asked)).scalar_one_or_none()
            if plan_id is None:
                return False
            await end_series(session, self._mailbox, plan_id, PauseReason.ENDED)
            return True

    async def _insert_plan(
        self, session: AsyncSession, request: ResortRequest, kind: PlanKind, list_version: int, cap: int
    ) -> Plan | None:
        statement = (
            insert(Plan)
            .values(
                mailbox_id=self._mailbox,
                list_version=list_version,
                cap=cap,
                kind=kind.value,
                request_id=request.request_id,
            )
            .on_conflict_do_nothing()
            .returning(Plan)
        )
        return (await session.execute(statement)).scalar_one_or_none()

    async def latest_plan(self) -> PlanRecord | None:
        """The newest ``review`` plan of the mailbox, terminal or not, with the item count of its ``auto`` plan too."""
        items = (
            select(func.count())
            .select_from(PlanItem)
            .where(PlanItem.mailbox_id == Plan.mailbox_id, PlanItem.plan_id == Plan.id)
            .scalar_subquery()
        )
        auto = aliased(Plan)
        auto_items = (
            select(func.count())
            .select_from(PlanItem)
            .join(auto, and_(auto.mailbox_id == PlanItem.mailbox_id, auto.id == PlanItem.plan_id))
            .where(
                auto.mailbox_id == Plan.mailbox_id,
                auto.request_id == Plan.request_id,
                auto.part_no == Plan.part_no,
                auto.kind == PlanKind.AUTO.value,
            )
            .scalar_subquery()
        )
        asked_at = (
            select(ResortRequestRow.at)
            .where(ResortRequestRow.mailbox_id == Plan.mailbox_id, ResortRequestRow.id == Plan.request_id)
            .scalar_subquery()
        )
        statement = (
            select(Plan, items, auto_items, self._checked_before(), asked_at)
            .where(Plan.mailbox_id == self._mailbox, Plan.kind == PlanKind.REVIEW.value)
            .order_by(Plan.created_at.desc(), Plan.part_no.desc(), Plan.id.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            row = (await session.execute(statement)).first()
        return None if row is None else _record(*row)

    async def today(self) -> date:
        """The UTC day of the database: the day of the budget and of the parts."""
        async with self._sessions() as session:
            now: datetime = (await session.execute(select(func.categories.utc_now()))).scalar_one()
        return now.astimezone(UTC).date()

    async def series(self) -> SeriesState | None:
        """The newest series as the rules of ``resort_series`` need it; ``None`` while its last part is building."""
        plans = (
            select(Plan)
            .where(Plan.mailbox_id == self._mailbox, Plan.request_id.is_not(None))
            .order_by(Plan.created_at.desc(), Plan.part_no.desc(), Plan.kind.desc())
        )
        async with self._sessions() as session:
            newest = (await session.execute(plans.limit(1))).scalar_one_or_none()
            if newest is None:
                return None
            found = (await session.execute(plans.where(Plan.request_id == newest.request_id))).scalars().all()
            request = select(ResortRequestRow.at).where(
                ResortRequestRow.mailbox_id == self._mailbox, ResortRequestRow.id == newest.request_id
            )
            asked_at = (await session.execute(request)).scalar_one()
        reviews = [plan for plan in found if plan.kind == PlanKind.REVIEW.value]
        last = max(reviews, key=lambda plan: plan.part_no)
        if last.state == PlanState.BUILDING.value:
            return None
        return SeriesState(
            started_on=asked_at.astimezone(UTC).date(),
            part_closed_on=(last.closed_at or last.last_activity_at).astimezone(UTC).date(),
            part_plans=tuple(PlanState(plan.state) for plan in found if plan.part_no == last.part_no),
            checked=sum(plan.checked_count for plan in reviews),
            cap=last.cap,
            more_mail=last.more_mail,
            paused_by=PauseReason(last.pause_reason) if last.pause_reason in _BUILD_PAUSES else PauseReason.BUDGET,
            ended_by=None if last.series_end_reason is None else PauseReason(last.series_end_reason),
        )

    async def _auto_plan_id(self, session: AsyncSession, plan_id: uuid.UUID) -> uuid.UUID | None:
        """The ``auto`` plan of the same part as the ``review`` plan ``plan_id``."""
        auto = aliased(Plan)
        statement = (
            select(auto.id)
            .join(
                Plan,
                and_(
                    Plan.mailbox_id == auto.mailbox_id,
                    Plan.request_id == auto.request_id,
                    Plan.part_no == auto.part_no,
                ),
            )
            .where(*self._mine(plan_id), auto.kind == PlanKind.AUTO.value)
        )
        return (await session.execute(statement)).scalar_one_or_none()

    async def replace_plan(self, plan_id: uuid.UUID) -> bool:
        """End the series; ``building`` or ``ready`` to ``replaced`` without its items (one database function).

        The ``auto`` plan of the part goes too while it is still ``building``; once the system approved it, it
        finishes (spec D20, AC-51).
        """
        replace = select(func.categories.replace_plan(self._mailbox, plan_id))
        async with self._sessions.begin() as session:
            await mark_ended(session, self._mailbox, plan_id, PauseReason.ENDED)
            replaced = bool((await session.execute(replace)).scalar_one())
            await drop_building(session, self._mailbox, plan_id)
            return replaced

    async def end_series(self, plan_id: uuid.UUID, reason: PauseReason) -> bool:
        """End the series of the plan (``ended`` or ``expired``); true for the first call only."""
        async with self._sessions.begin() as session:
            return await end_series(session, self._mailbox, plan_id, reason)

    async def record_estimate(self, plan_id: uuid.UUID, estimate: int) -> None:
        """Store the estimated number of mails in scope."""
        statement = update(Plan).where(*self._mine(plan_id)).values(estimate_total=estimate)
        async with self._sessions.begin() as session:
            await session.execute(statement)

    def _held(self, plan_id: uuid.UUID, run_id: str) -> tuple[ColumnElement[bool], ...]:
        """The plan while ``run_id`` may write its build: it is ``building`` and its series is not over."""
        return *self._mine(plan_id), *_BUILDABLE, Plan.apply_run_id == run_id

    async def hold_build(self, plan_id: uuid.UUID, run_id: str, cursor: str | None) -> bool:
        """Take the lease of the build, or renew it, while the plan still stands at ``cursor``."""
        free = or_(
            Plan.apply_run_id.is_(None), Plan.apply_run_id == run_id, Plan.apply_lease_until <= func.clock_timestamp()
        )
        statement = (
            update(Plan)
            .where(*self._mine(plan_id), *_BUILDABLE, free, Plan.build_cursor.is_not_distinct_from(cursor))
            .values(apply_run_id=run_id, apply_lease_until=func.clock_timestamp() + LEASE)
            .returning(Plan.id)
        )
        async with self._sessions.begin() as session:
            return (await session.execute(statement)).first() is not None

    async def record_pause(self, plan_id: uuid.UUID, reason: PauseReason) -> None:
        """Store why the plan does not go on now; the next progress clears it."""
        statement = update(Plan).where(*self._mine(plan_id)).values(pause_reason=reason.value)
        async with self._sessions.begin() as session:
            await session.execute(statement)

    async def record_failures(self, plan_id: uuid.UUID, run_id: str, failures: ModelFailures) -> None:
        """Store how often the model failed on the mail at the position; only the holder of the build may."""
        statement = (
            update(Plan).where(*self._held(plan_id, run_id)).values(fail_mark=failures.mark, fail_count=failures.count)
        )
        async with self._sessions.begin() as session:
            await session.execute(statement)

    async def close_part(
        self, plan_id: uuid.UUID, run_id: str, *, not_looked_at: int, stopped_by: PauseReason | None
    ) -> bool:
        """Ready both plans and approve the ``auto`` one in one transaction; true for the one caller that did it.

        Only the holder closes, and only while the series is not over. ``stopped_by`` is why the build stopped before
        the end (then more mail waits); such a part closes only when it checked a mail.

        The ``auto`` plan is approved by ``approve_system_plan`` (which re-checks every item against the threshold of
        the plan and counts toward the rolling 24 hours), or replaced when it holds no item: an empty plan is no
        approval and must not block the next request. For the same reason a ``review`` plan without items is replaced:
        nobody could finish it, and the series or the next request would stand still.
        """
        stopped = stopped_by is not None
        ready = (
            update(Plan)
            .where(*self._held(plan_id, run_id), Plan.checked_count >= (1 if stopped else 0))
            .values(
                state=PlanState.READY.value,
                not_looked_at=not_looked_at,
                more_mail=stopped,
                pause_reason=stopped_by.value if stopped_by is not None else None,
                apply_run_id=None,
                apply_lease_until=None,
                last_activity_at=func.now(),
            )
            .returning(Plan.id)
        )
        async with self._sessions.begin() as session:
            if (await session.execute(ready)).first() is None:
                return False
            auto_id = await self._auto_plan_id(session, plan_id)
            if auto_id is not None:
                await self._settle_auto_plan(session, auto_id)
            if await self._item_count(session, plan_id) == 0:
                await session.execute(select(func.categories.replace_plan(self._mailbox, plan_id)))
            return True

    async def _item_count(self, session: AsyncSession, plan_id: uuid.UUID) -> int:
        count = (
            select(func.count())
            .select_from(PlanItem)
            .where(PlanItem.mailbox_id == self._mailbox, PlanItem.plan_id == plan_id)
        )
        return (await session.execute(count)).scalar_one()

    async def _settle_auto_plan(self, session: AsyncSession, auto_id: uuid.UUID) -> None:
        await session.execute(
            update(Plan)
            .where(*self._mine(auto_id), Plan.state == PlanState.BUILDING.value)
            .values(state=PlanState.READY.value, last_activity_at=func.now())
        )
        if await self._item_count(session, auto_id) == 0:
            await session.execute(select(func.categories.replace_plan(self._mailbox, auto_id)))
        else:
            await session.execute(select(func.categories.approve_system_plan(auto_id)))

    async def rejected_ids(self, list_version: int) -> frozenset[str]:
        """Mail the user rejected under this list version."""
        statement = select(Rejection.message_id).where(
            Rejection.mailbox_id == self._mailbox, Rejection.list_version == list_version
        )
        async with self._sessions() as session:
            return frozenset((await session.execute(statement)).scalars())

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
        """In one transaction add the item (to the plan of ``kind``), the counts and move the cursor on.

        False when ``run_id`` does not hold the build or the cursor is not at ``after`` any more. The update comes
        first and locks the ``review`` plan row, which carries the progress of both: a replace waits for this
        transaction and then drops the item, and a plan that was replaced before gets nothing. The agent
        cannot move an item between plans, so the item goes into its plan here.
        """
        progress = (
            update(Plan)
            .where(*self._held(plan_id, run_id), Plan.build_cursor.is_not_distinct_from(after))
            .values(
                build_cursor=cursor,
                pause_reason=None,
                checked_count=Plan.checked_count + checked,
                unclear_count=Plan.unclear_count + unclear,
                last_activity_at=func.now(),
            )
            .returning(Plan.id)
        )
        async with self._sessions.begin() as session:
            if (await session.execute(progress)).first() is None:
                return False
            if item is None:
                return True
            target = plan_id if kind is PlanKind.REVIEW else await self._auto_plan_id(session, plan_id)
            if target is None:
                raise LookupError("the plan has no auto plan to take the item")
            await session.execute(
                insert(PlanItem)
                .values(
                    mailbox_id=self._mailbox,
                    plan_id=target,
                    message_id=item.message_id,
                    sender_name=item.sender_name,
                    sender_address=item.sender_address,
                    subject=item.subject,
                    old_category_id=item.old_topic_id,  # the legacy columns hold the topic of the pair
                    new_category_id=item.new_topic_id,
                    old_topic_id=item.old_topic_id,
                    old_extra_id=item.old_extra_id,
                    new_topic_id=item.new_topic_id,
                    new_extra_id=item.new_extra_id,
                    confidence_pct=item.confidence_pct,
                )
                .on_conflict_do_nothing(constraint="uq_plan_item_message")  # a mail listed twice stays one item
            )
        return True


class PgTipStore:
    """``TipStore`` on the items of a ``review`` plan: the agent may read them and update only ``tip`` (migration 0029).

    The tip is a column of the item, so whatever deletes the item (replace, apply, the purge) deletes the tip.
    """

    def __init__(self, sessions: async_sessionmaker[AsyncSession], mailbox_id: str) -> None:
        """Keep the session factory and the mailbox."""
        self._sessions = sessions
        self._mailbox = mailbox_id

    async def below_threshold(self, plan_id: uuid.UUID) -> list[TipRow]:
        """The items of the ``review`` plan with their new topic, sender domain, subject and verified domain.

        Every item of a ``review`` plan is below the threshold of its request. The verified domain is stored with
        the filed mail (``mail_item``); an item without a stored mail, or one Gmail did not vouch for, has ``None``.
        """
        statement = (
            select(PlanItem.new_topic_id, PlanItem.sender_address, PlanItem.subject, MailItem.verified_domain)
            .join(Plan, and_(Plan.mailbox_id == PlanItem.mailbox_id, Plan.id == PlanItem.plan_id))
            .outerjoin(MailItem, MailItem.gmail_message_id == PlanItem.message_id)
            .where(
                PlanItem.mailbox_id == self._mailbox,
                PlanItem.plan_id == plan_id,
                Plan.kind == PlanKind.REVIEW.value,
                PlanItem.new_topic_id.is_not(None),
            )
            .order_by(PlanItem.id)
        )
        async with self._sessions() as session:
            rows = (await session.execute(statement)).all()
        return [
            TipRow(str(topic), _domain_of(address), subject, verified) for topic, address, subject, verified in rows
        ]

    async def store_tip(self, plan_id: uuid.UUID, category_id: str, tip: str) -> None:
        """Write the tip on the items of the category while the plan is still ``ready``; later it changes nothing."""
        ready = (
            select(Plan.id)
            .where(Plan.mailbox_id == PlanItem.mailbox_id, Plan.id == PlanItem.plan_id)
            .where(Plan.state == PlanState.READY.value)
            .exists()
        )
        statement = (
            update(PlanItem)
            .where(
                PlanItem.mailbox_id == self._mailbox,
                PlanItem.plan_id == plan_id,
                PlanItem.new_topic_id == uuid.UUID(category_id),
                ready,
            )
            .values(tip=tip)
        )
        async with self._sessions.begin() as session:
            await session.execute(statement)


def _domain_of(address: str) -> str:
    """The lower-case domain of a stored sender; ``unknown`` when there is none."""
    return parseaddr(address)[1].rpartition("@")[2].lower() or "unknown"


class PgApplyStore:
    """``ApplyStore`` and ``MoveBackStore`` on ``plan``, ``plan_item``, ``apply_audit`` and ``move_back_request``."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], mailbox_id: str, *, lease: timedelta = LEASE
    ) -> None:
        """Keep the session factory, the mailbox and how long a lease lasts."""
        self._sessions = sessions
        self._mailbox = mailbox_id
        self._lease = lease

    def _plan(self, plan_id: uuid.UUID) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
        return Plan.mailbox_id == self._mailbox, Plan.id == plan_id

    # --- ApplyStore -------------------------------------------------------------------------------------------------

    async def plans_to_apply(self) -> list[DuePlan]:
        """Plans that are ``scheduled`` or ``applying``, with the channel and actor of their latest approval."""
        statement = select(Plan).where(
            Plan.mailbox_id == self._mailbox,
            Plan.state.in_((PlanState.SCHEDULED.value, PlanState.APPLYING.value)),
        )
        found: list[DuePlan] = []
        async with self._sessions() as session:
            for plan in (await session.execute(statement)).scalars():
                approval = (
                    await session.execute(
                        select(PlanApproval.channel, PlanApproval.actor_digest)
                        .where(PlanApproval.mailbox_id == self._mailbox, PlanApproval.plan_id == plan.id)
                        .order_by(PlanApproval.at.desc(), PlanApproval.id.desc())
                        .limit(1)
                    )
                ).first()
                if approval is not None:  # a plan nobody approved is never applied
                    found.append(
                        DuePlan(
                            plan.id, PlanState(plan.state), plan.apply_after, approval.channel, approval.actor_digest
                        )
                    )
        return found

    async def claim(self, plan_id: uuid.UUID, run_id: str) -> bool:
        """``scheduled`` (due; announced when delayed) to ``applying``, or take over an old ``applying`` lease."""
        free = or_(Plan.apply_lease_until.is_(None), Plan.apply_lease_until <= func.now())
        # a delayed plan (the apply starts after the approval) waits for its notice: nobody could cancel before it
        announced = or_(Plan.announced_at.is_not(None), Plan.apply_after <= approved_at())
        takeable = or_(
            and_(Plan.state == PlanState.SCHEDULED.value, starts_at() <= func.now(), announced),
            and_(Plan.state == PlanState.APPLYING.value, free),
        )
        statement = (
            update(Plan)
            .where(*self._plan(plan_id), takeable)
            .values(
                state=PlanState.APPLYING.value,
                apply_run_id=run_id,
                apply_lease_until=func.now() + self._lease,
                last_activity_at=func.now(),
            )
            .returning(Plan.id)
        )
        async with self._sessions.begin() as session:
            return (await session.execute(statement)).first() is not None

    async def hold_apply(self, plan_id: uuid.UUID, run_id: str) -> bool:
        """True while the plan is ``applying`` and this run holds it; renews the lease."""
        statement = (
            update(Plan)
            .where(*self._plan(plan_id), Plan.state == PlanState.APPLYING.value, Plan.apply_run_id == run_id)
            .values(apply_lease_until=func.now() + self._lease, last_activity_at=func.now())
            .returning(Plan.id)
        )
        async with self._sessions.begin() as session:
            return (await session.execute(statement)).first() is not None

    async def cancel(self, plan_id: uuid.UUID) -> bool:
        """``scheduled`` or ``applying`` to ``cancelled``; false when the plan was already something else.

        Lock or a category that left the list stops the apply: both end the series in every case (INT-011, D9).
        """
        statement = (
            update(Plan)
            .where(*self._plan(plan_id), Plan.state.in_((PlanState.SCHEDULED.value, PlanState.APPLYING.value)))
            .values(state=PlanState.CANCELLED.value, apply_lease_until=None)
            .returning(Plan.id)
        )
        async with self._sessions.begin() as session:
            await end_series(session, self._mailbox, plan_id, PauseReason.ENDED)
            return (await session.execute(statement)).first() is not None

    async def end_series(self, plan_id: uuid.UUID, reason: PauseReason) -> bool:
        """End the series of the plan (a move back); true for the first call only."""
        async with self._sessions.begin() as session:
            return await end_series(session, self._mailbox, plan_id, reason)

    async def managed_labels(self) -> ResortLabels:
        """The managed labels of the latest list version (the categories, "Other" and the archive label)."""
        return await read_managed_labels(self._sessions, self._mailbox)

    async def target_ids(self, plan_id: uuid.UUID) -> frozenset[str]:
        """The ids of the categories the items still ``approved`` move mail into (the new topic and the new extra)."""
        topic = func.coalesce(PlanItem.new_topic_id, PlanItem.new_category_id)
        statement = select(topic, PlanItem.new_extra_id).where(
            PlanItem.mailbox_id == self._mailbox,
            PlanItem.plan_id == plan_id,
            PlanItem.state == ItemState.APPROVED.value,
        )
        async with self._sessions() as session:
            rows = (await session.execute(statement)).all()
        return frozenset(str(found) for row in rows for found in row if found is not None)

    async def next_items(self, plan_id: uuid.UUID, limit: int) -> list[ApplyItem]:
        """Up to ``limit`` items still ``approved``, in the order they were planned.

        An item of a plan made before pairs has no pair columns: its category ids stand in for the topics.
        """
        statement = (
            select(
                PlanItem.message_id,
                func.coalesce(PlanItem.old_topic_id, PlanItem.old_category_id),
                func.coalesce(PlanItem.new_topic_id, PlanItem.new_category_id),
                PlanItem.old_extra_id,
                PlanItem.new_extra_id,
            )
            .where(
                PlanItem.mailbox_id == self._mailbox,
                PlanItem.plan_id == plan_id,
                PlanItem.state == ItemState.APPROVED.value,
            )
            .order_by(PlanItem.id)
            .limit(limit)
        )
        async with self._sessions() as session:
            return [ApplyItem(*row) for row in (await session.execute(statement)).all()]

    async def intent_for(self, plan_id: uuid.UUID, message_id: str) -> AuditMove | None:
        """The apply audit row of this plan and mail, when one exists."""
        statement = select(ApplyAudit.message_id, ApplyAudit.old_label, ApplyAudit.new_label).where(
            *self._audit(plan_id), ApplyAudit.message_id == message_id
        )
        async with self._sessions() as session:
            row = (await session.execute(statement)).first()
        return None if row is None else AuditMove(row.message_id, row.old_label, row.new_label)

    def _audit(self, plan_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
        return ApplyAudit.mailbox_id == self._mailbox, ApplyAudit.plan_id == plan_id, ApplyAudit.kind == "apply"

    async def record_intent(self, plan_id: uuid.UUID, move: AuditMove) -> None:
        """Insert the apply row unless one exists; its channel is the one of the plan's latest approval.

        The actor and the time are the database's. A plan without approval has no channel: that is refused, so no mail
        is ever moved without an attributable audit row.
        """
        approval = (
            select(
                literal(self._mailbox),
                literal(plan_id),
                literal(move.message_id),
                literal(move.old_label),
                literal(move.new_label),
                PlanApproval.channel,
                literal("apply"),
            )
            .where(PlanApproval.mailbox_id == self._mailbox, PlanApproval.plan_id == plan_id)
            .order_by(PlanApproval.at.desc(), PlanApproval.id.desc())
            .limit(1)
        )
        statement = (
            insert(ApplyAudit)
            .from_select(["mailbox_id", "plan_id", "message_id", "old_label", "new_label", "channel", "kind"], approval)
            .on_conflict_do_nothing()
            .returning(ApplyAudit.id)
        )
        async with self._sessions.begin() as session:
            inserted = (await session.execute(statement)).first() is not None
        if not inserted and await self.intent_for(plan_id, move.message_id) is None:
            raise LookupError("the plan has no approval, so no move can be attributed")

    async def finish_item(
        self, plan_id: uuid.UUID, message_id: str, state: ItemState, reason: SkipReason | None
    ) -> bool:
        """Compare-and-set ``approved`` to ``applied``, ``skipped`` or ``failed`` with the reason."""
        statement = (
            update(PlanItem)
            .where(
                PlanItem.mailbox_id == self._mailbox,
                PlanItem.plan_id == plan_id,
                PlanItem.message_id == message_id,
                PlanItem.state == ItemState.APPROVED.value,
            )
            .values(state=state.value, reason=None if reason is None else reason.value)
            .returning(PlanItem.id)
        )
        async with self._sessions.begin() as session:
            return (await session.execute(statement)).first() is not None

    async def count_attempt(self, plan_id: uuid.UUID, message_id: str) -> int:
        """Count one failed move of an item still ``approved``; a decided item keeps its count, which is returned."""
        statement = (
            update(PlanItem)
            .where(
                PlanItem.mailbox_id == self._mailbox,
                PlanItem.plan_id == plan_id,
                PlanItem.message_id == message_id,
                PlanItem.state == ItemState.APPROVED.value,
            )
            .values(attempts=PlanItem.attempts + 1)
            .returning(PlanItem.attempts)
        )
        async with self._sessions.begin() as session:
            counted = (await session.execute(statement)).scalar_one_or_none()
            if counted is not None:
                return counted
            stored = select(PlanItem.attempts).where(
                PlanItem.mailbox_id == self._mailbox, PlanItem.plan_id == plan_id, PlanItem.message_id == message_id
            )
            return (await session.execute(stored)).scalar_one_or_none() or 0

    async def finish_plan(self, plan_id: uuid.UUID, run_id: str) -> bool:
        """Compare-and-set ``applying`` to ``applied`` for the lease holder; true for exactly one caller."""
        statement = (
            update(Plan)
            .where(*self._plan(plan_id), Plan.state == PlanState.APPLYING.value, Plan.apply_run_id == run_id)
            .values(state=PlanState.APPLIED.value, apply_lease_until=None, last_activity_at=func.now())
            .returning(Plan.id)
        )
        async with self._sessions.begin() as session:
            return (await session.execute(statement)).first() is not None

    async def item_counts(self, plan_id: uuid.UUID) -> dict[ItemState, int]:
        """Items per state."""
        statement = (
            select(PlanItem.state, func.count())
            .where(PlanItem.mailbox_id == self._mailbox, PlanItem.plan_id == plan_id)
            .group_by(PlanItem.state)
        )
        async with self._sessions() as session:
            return {ItemState(state): count for state, count in await session.execute(statement)}

    async def remove_applied_items(self, plan_id: uuid.UUID) -> None:
        """Delete the applied items of an applied plan (one database function: the agent has no DELETE right)."""
        statement = select(func.categories.remove_applied_items(self._mailbox, plan_id))
        async with self._sessions.begin() as session:
            await session.execute(statement)

    async def audit_moves(self, plan_id: uuid.UUID) -> list[AuditMove]:
        """The apply rows of the plan, never the restore rows a move back wrote under the same plan."""
        statement = (
            select(ApplyAudit.message_id, ApplyAudit.old_label, ApplyAudit.new_label)
            .where(*self._audit(plan_id))
            .order_by(ApplyAudit.id)
        )
        async with self._sessions() as session:
            return [AuditMove(r.message_id, r.old_label, r.new_label) for r in await session.execute(statement)]

    # --- MoveBackStore ----------------------------------------------------------------------------------------------

    async def pending_requests(self) -> list[MoveBackJob]:
        """Requests not yet processed, with the channel derived from the login that asked."""
        statement = (
            select(MoveBackRequest.plan_id, Plan.state, MoveBackRequest.actor_digest)
            .join(Plan, and_(Plan.mailbox_id == MoveBackRequest.mailbox_id, Plan.id == MoveBackRequest.plan_id))
            .where(MoveBackRequest.mailbox_id == self._mailbox, MoveBackRequest.processed.is_(False))
            .order_by(MoveBackRequest.at)
        )
        async with self._sessions() as session:
            rows = (await session.execute(statement)).all()
        return [MoveBackJob(r.plan_id, PlanState(r.state), channel_of(r.actor_digest), r.actor_digest) for r in rows]

    def _request(self, plan_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
        return (
            MoveBackRequest.mailbox_id == self._mailbox,
            MoveBackRequest.plan_id == plan_id,
            MoveBackRequest.processed.is_(False),
        )

    async def claim_request(self, plan_id: uuid.UUID, run_id: str) -> bool:
        """Take the request when it is open and no other run holds its lease."""
        statement = (
            update(MoveBackRequest)
            .where(
                *self._request(plan_id),
                or_(MoveBackRequest.lease_until.is_(None), MoveBackRequest.lease_until <= func.now()),
            )
            .values(run_id=run_id, lease_until=func.now() + self._lease)
            .returning(MoveBackRequest.plan_id)
        )
        async with self._sessions.begin() as session:
            return (await session.execute(statement)).first() is not None

    async def renew_request(self, plan_id: uuid.UUID, run_id: str) -> bool:
        """True while this run holds the lease of an open request; renews it."""
        statement = (
            update(MoveBackRequest)
            .where(*self._request(plan_id), MoveBackRequest.run_id == run_id)
            .values(lease_until=func.now() + self._lease)
            .returning(MoveBackRequest.plan_id)
        )
        async with self._sessions.begin() as session:
            return (await session.execute(statement)).first() is not None

    async def record_restore(self, plan_id: uuid.UUID, move: AuditMove, channel: str) -> None:
        """Insert a restore row (old and new swapped by the caller) with the channel of the request."""
        statement = insert(ApplyAudit).values(
            mailbox_id=self._mailbox,
            plan_id=plan_id,
            message_id=move.message_id,
            old_label=move.old_label,
            new_label=move.new_label,
            channel=channel,
            kind="restore",
        )
        async with self._sessions.begin() as session:
            await session.execute(statement)

    async def finish_request(self, plan_id: uuid.UUID, run_id: str) -> bool:
        """Compare-and-set the request to processed for the lease holder; true for exactly one caller."""
        statement = (
            update(MoveBackRequest)
            .where(*self._request(plan_id), MoveBackRequest.run_id == run_id)
            .values(processed=True, lease_until=None)
            .returning(MoveBackRequest.plan_id)
        )
        async with self._sessions.begin() as session:
            return (await session.execute(statement)).first() is not None
