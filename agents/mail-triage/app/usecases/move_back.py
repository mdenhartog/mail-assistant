"""Move back an applied plan: restore the old labels from the apply audit (INT-004).

ADR-0046 point 5, spec AC-41, AC-57, AC-26 (the one exception: old labels come back even when their category left
the list).

Only an ``applied`` plan with an open request is processed, once: one run holds a lease on the request, and the one
compare-and-set that closes it decides who sends the single Telegram notice. A mail is restored only when it still
looks the way the apply left it (in scope and carrying the new label and no other managed label); anything else
was changed meanwhile and is skipped. Only managed labels are looked at and changed, by id (ADR-0060): a label of the
user stays, and an old label that is not managed any more (its category left the list) is not restored. Like the
apply, the swap adds the old label first and removes the new one second, so a crash between the two leaves both
labels and a retry finishes it. The web lock stops it before the next batch.

Move back is a stop: it ends the series of the plan before anything else, also while the lock holds up the restore, so
no later part moves mail (INT-011, D9).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from app.core.mail_errors import MailFailed, MailGone
from app.core.managed import LabelRef
from app.core.resort_plan import PlanState
from app.core.resort_series import PauseReason
from app.core.scope import Scope, classify
from app.usecases.resort_apply import AuditMove, held_label_ids, label_ids

if TYPE_CHECKING:
    from app.core.managed import ManagedSet
    from app.usecases.resort_apply import ApplyLock, ApplyMailbox, ApplyNotifier, ResortLabels

__all__ = ["BATCH_SIZE", "MoveBack", "MoveBackJob", "MoveBackStore"]

logger = logging.getLogger(__name__)

BATCH_SIZE = 50


@dataclass(frozen=True, slots=True)
class MoveBackJob:
    """An open request: the plan, its state, and the channel and actor digest of whoever asked."""

    plan_id: uuid.UUID
    plan_state: PlanState
    channel: str
    actor_digest: str


class MoveBackStore(Protocol):
    """``move_back_request`` and ``apply_audit`` as the move back needs them."""

    async def pending_requests(self) -> list[MoveBackJob]:
        """Requests not yet processed."""
        ...

    async def end_series(self, plan_id: uuid.UUID, reason: PauseReason) -> bool:
        """End the series of the plan, so no later part is built or approved; true for the first call only."""
        ...

    async def claim_request(self, plan_id: uuid.UUID, run_id: str) -> bool:
        """Take the request when it is open and no other run holds its lease; one caller wins."""
        ...

    async def renew_request(self, plan_id: uuid.UUID, run_id: str) -> bool:
        """True while this run holds the lease of an open request; renews the lease."""
        ...

    async def audit_moves(self, plan_id: uuid.UUID) -> list[AuditMove]:
        """The apply rows of the plan (not rows written by a move back)."""
        ...

    async def managed_labels(self) -> ResortLabels:
        """The managed labels now: the current list, the "Other" setting and the archive label (ADR-0060)."""
        ...

    async def record_restore(self, plan_id: uuid.UUID, move: AuditMove, channel: str) -> None:
        """Insert an audit row for a restore (old and new swapped) with the channel and actor of the request."""
        ...

    async def finish_request(self, plan_id: uuid.UUID, run_id: str) -> bool:
        """Compare-and-set the request to processed for the lease holder; true for exactly one caller."""
        ...


class MoveBack:
    """Restores the labels of applied plans on request."""

    def __init__(
        self,
        *,
        mailbox: ApplyMailbox,
        store: MoveBackStore,
        lock: ApplyLock,
        notifier: ApplyNotifier,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        """Wire the ports."""
        self._mail = mailbox
        self._store = store
        self._lock = lock
        self._notifier = notifier
        self._batch = batch_size

    async def run_once(self) -> None:
        """Process every open request of an applied plan."""
        for job in await self._store.pending_requests():
            if job.plan_state is not PlanState.APPLIED:
                continue
            await self._store.end_series(job.plan_id, PauseReason.ENDED)
            run_id = uuid.uuid4().hex
            if await self._store.claim_request(job.plan_id, run_id):
                await self._restore_plan(job, run_id)

    async def _restore_plan(self, job: MoveBackJob, run_id: str) -> None:
        moves = await self._store.audit_moves(job.plan_id)
        restored = skipped = 0
        for start in range(0, len(moves), self._batch):
            if await self._lock.is_locked():
                logger.info("move back stopped by the lock plan=%s", job.plan_id)
                return  # the request stays open; a later run continues
            if not await self._store.renew_request(job.plan_id, run_id):
                return
            managed = (await self._store.managed_labels()).managed
            self._mail.set_managed(managed)
            names = await asyncio.to_thread(self._mail.label_names)
            for move in moves[start : start + self._batch]:
                if await self._restore_one(job, move, names, managed):
                    restored += 1
                else:
                    skipped += 1
        if await self._store.finish_request(job.plan_id, run_id):
            logger.info("move back done plan=%s restored=%d skipped=%d", job.plan_id, restored, skipped)
            await self._notifier.say(
                f"Move back done: {restored} restored, {skipped} skipped because they changed meanwhile."
            )

    async def _restore_one(self, job: MoveBackJob, move: AuditMove, names: dict[str, str], managed: ManagedSet) -> bool:
        """True when the mail carries its old pair afterwards; false when it was changed and is left alone.

        The audit row holds the labels of the whole pair before and after. The swap adds the labels the old pair
        regains and removes the ones the apply added, so a crash between the two leaves both and a retry finishes it.
        """
        mail = await asyncio.to_thread(self._mail.fetch, move.message_id)
        if mail is None:
            return False
        held = held_label_ids(mail, names, managed)
        old, new = label_ids(move.old_label), label_ids(move.new_label)
        if frozenset(held) == old:
            return True  # already back (a retry, or the user did it)
        if not new - old <= held or held - (new | old):
            return False  # not as the apply left it, or another label as well: changed meanwhile
        refs = [LabelRef(i, names.get(i, "")) for i in mail.labels]
        if not (old and old <= held) and classify(refs, managed) is not Scope.IN_SCOPE:
            return False  # archived, trashed or out of the inbox meanwhile
        try:
            for label_id in sorted(old - held):
                await asyncio.to_thread(self._mail.add_label, move.message_id, label_id)
            for label_id in sorted((new - old) & held):
                await asyncio.to_thread(self._mail.remove_label, move.message_id, label_id)
        except (MailGone, MailFailed):
            return False  # gone, or Gmail keeps refusing this one: the request must still finish
        await self._store.record_restore(
            job.plan_id, AuditMove(move.message_id, move.new_label, move.old_label), job.channel
        )
        return True
