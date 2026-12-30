"""Fixtures for the plan stores on PostgreSQL: every connection acts as the real agent role.

``SET SESSION AUTHORIZATION`` makes the grants part of what is tested.

The grants are part of what the tests exercise. The owner connection (``cat_owner``) seeds lists and plans, and the api
role writes what the user does (approvals, move-back requests).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.judgement import OTHER_ID
from tests.db.agent_engine import create_agent_engine
from tests.db.conftest import write_list

if TYPE_CHECKING:
    import uuid
    from collections.abc import AsyncIterator

    import asyncpg

    from app.core.resort_plan import PlanKind
    from app.core.resort_series import PauseReason
    from app.db.pg_resort import PgBuildStore
    from app.usecases.resort_build import ItemDraft

MAILBOX = "mb1"
RUN = "run-1"  # the run that holds the build in a test about something else


@pytest.fixture
async def agent_sessions(cat_owner: asyncpg.Connection, cat_url: str) -> AsyncIterator[async_sessionmaker[Any]]:
    """Sessions whose connections act as the agent role."""
    engine = create_agent_engine(cat_url)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def seed_list(owner: asyncpg.Connection, names: list[str], version: int = 1, mailbox: str = MAILBOX) -> list[str]:
    """Write a list version; return the ids of its categories in position order."""
    await write_list(owner, mailbox, version, names)
    rows = await owner.fetch(
        "select id from categories.category where mailbox_id = $1 and version = $2 order by position", mailbox, version
    )
    return [str(r["id"]) for r in rows]


async def seed_approval(owner: asyncpg.Connection, plan_id: uuid.UUID, channel: str = "web") -> None:
    """The approval record ``approve_plan`` leaves (the owner writes it directly, as the other tests do)."""
    await owner.execute(
        "insert into categories.plan_approval (mailbox_id, plan_id, approved_count, channel, actor_digest) "
        "values ($1, $2, 1, $3, $4)",
        MAILBOX,
        plan_id,
        channel,
        "c" * 64,
    )


async def sent() -> None:
    """Telegram took the notice."""


async def _cursor(store: PgBuildStore) -> str | None:
    plan = await store.latest_plan()
    return None if plan is None else plan.cursor


async def progress(  # noqa: PLR0913
    store: PgBuildStore,
    plan_id: uuid.UUID,
    *,
    item: ItemDraft | None,
    kind: PlanKind,
    cursor: str,
    checked: int,
    unclear: int,
) -> bool:
    """One mail looked at by ``RUN``, the way the build does it: hold the plan at its cursor, then write."""
    after = await _cursor(store)
    await store.hold_build(plan_id, RUN, after)
    return await store.record_progress(
        plan_id, RUN, item=item, kind=kind, after=after, cursor=cursor, checked=checked, unclear=unclear
    )


async def close(
    store: PgBuildStore, plan_id: uuid.UUID, *, not_looked_at: int = 0, stopped_by: PauseReason | None = None
) -> bool:
    """``RUN`` holds the plan and closes the part."""
    await store.hold_build(plan_id, RUN, await _cursor(store))
    return await store.close_part(plan_id, RUN, not_looked_at=not_looked_at, stopped_by=stopped_by)


__all__ = ["MAILBOX", "OTHER_ID", "RUN", "agent_sessions", "close", "progress", "seed_approval", "seed_list", "sent"]
