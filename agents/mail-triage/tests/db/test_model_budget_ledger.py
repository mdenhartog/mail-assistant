"""U-daily-budget-partial-plan-02: the stored count of model calls and its spend function (ADR-0062, SAC-1, 2, 8)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.models import Base
from tests.db.conftest import AGENT_ROLE, alembic_config, connect_as

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

SPEND = "select categories.spend_model_calls($1, $2, $3, $4, $5)"
ROWS = "select day, purpose, calls from categories.model_budget_ledger where mailbox_id = $1 order by day, purpose"
NOON = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
DENIED = asyncpg.InsufficientPrivilegeError  # SQLSTATE 42501


async def set_clock(owner: asyncpg.Connection, moment: datetime) -> None:
    """Move the database clock of the budget; only a superuser of a test database can."""
    await owner.execute(
        "create or replace function categories.utc_now() returns timestamptz language sql stable "
        f"set search_path = pg_catalog, pg_temp as $$ select timestamptz '{moment.isoformat()}' $$"
    )


async def spend(connection: asyncpg.Connection, calls: int = 1, purpose: str = "plan", **bounds: Any) -> bool:
    limit, floor, mailbox = bounds.get("limit", 500), bounds.get("floor", 0), bounds.get("mailbox", "mb1")
    return bool(await connection.fetchval(SPEND, mailbox, purpose, calls, limit, floor))


async def rows(connection: asyncpg.Connection, mailbox: str = "mb1") -> list[tuple[date, str, int]]:
    return [(r["day"], r["purpose"], r["calls"]) for r in await connection.fetch(ROWS, mailbox)]


@pytest.fixture
async def second_agent(cat_url: str, cat_owner: asyncpg.Connection) -> AsyncIterator[asyncpg.Connection]:
    connection = await connect_as(cat_url, AGENT_ROLE)
    yield connection
    await connection.close()


# Criterion 1: a restart keeps the count, and the day is the database's.
async def test_given_120_calls_spent_when_a_new_session_reads_then_they_still_count_on_the_database_day(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, second_agent: asyncpg.Connection
) -> None:
    await set_clock(cat_owner, NOON)
    assert await spend(cat_agent, 120)
    await cat_agent.close()

    assert await rows(second_agent) == [(date(2026, 12, 1), "plan", 120)]


async def test_given_no_override_when_a_call_is_spent_then_the_day_is_the_utc_day_of_the_database(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    await cat_agent.execute("set time zone 'Pacific/Kiritimati'")  # 14 hours ahead: the session zone must not matter

    assert await spend(cat_agent)

    today = await cat_owner.fetchval("select (now() at time zone 'UTC')::date")
    assert [row[0] for row in await rows(cat_owner)] == [today]


# Criterion 2: two sessions can never pass the limit together.
@pytest.mark.parametrize("purposes", [("plan", "plan"), ("plan", "new_mail")])
async def test_given_3_calls_left_when_two_sessions_spend_2_at_once_then_exactly_one_succeeds(
    cat_agent: asyncpg.Connection, second_agent: asyncpg.Connection, purposes: tuple[str, str]
) -> None:
    assert await spend(cat_agent, 447, "catch_up", limit=500, floor=50)
    first = cat_agent.transaction()
    await first.start()
    assert await spend(cat_agent, 2, purposes[0], limit=500, floor=50)

    other = asyncio.create_task(spend(second_agent, 2, purposes[1], limit=500, floor=50))
    await asyncio.sleep(0.3)
    assert not other.done()  # it waits for the first spend, it does not read around it
    await first.commit()

    assert await other is False
    assert sum(calls for _day, _purpose, calls in await rows(cat_agent)) == 449


async def test_given_calls_down_to_the_floor_when_spent_then_the_last_fits_and_one_more_is_refused(
    cat_agent: asyncpg.Connection,
) -> None:
    assert await spend(cat_agent, 450, limit=500, floor=50)
    assert not await spend(cat_agent, 1, limit=500, floor=50)
    assert await spend(cat_agent, 50, "new_mail", limit=500, floor=0)
    assert not await spend(cat_agent, 1, "new_mail", limit=500, floor=0)
    assert [row[1:] for row in await rows(cat_agent)] == [("new_mail", 50), ("plan", 450)]


async def test_given_two_mailboxes_when_one_spends_its_budget_then_the_other_keeps_its_own(
    cat_agent: asyncpg.Connection,
) -> None:
    assert await spend(cat_agent, 60, limit=60)

    assert await spend(cat_agent, 60, limit=60, mailbox="mb2")


@pytest.mark.parametrize(
    ("calls", "purpose", "limit", "floor"),
    [(0, "plan", 500, 0), (-1, "plan", 500, 0), (1, "other", 500, 0), (1, "plan", 500, -1), (None, "plan", 500, 0)],
)
async def test_given_a_spend_that_makes_no_sense_when_called_then_it_is_refused_and_nothing_is_stored(
    cat_agent: asyncpg.Connection, calls: int | None, purpose: str, limit: int, floor: int
) -> None:
    with pytest.raises(asyncpg.InvalidParameterValueError):
        await cat_agent.fetchval(SPEND, "mb1", purpose, calls, limit, floor)

    assert await rows(cat_agent) == []


# Criteria 3 and 4: only the function writes, and only the agent may call it.
@pytest.mark.parametrize(
    "statement",
    [
        "select * from categories.model_budget_ledger",
        "insert into categories.model_budget_ledger (mailbox_id, day, purpose, calls) values ('mb1', now(), 'plan', 1)",
        "update categories.model_budget_ledger set calls = 0",
        "delete from categories.model_budget_ledger",
        "select categories.spend_model_calls('mb1', 'plan', 1, 500, 0)",
        "select categories.utc_now()",
    ],
)
async def test_given_the_web_role_when_it_touches_the_ledger_then_it_is_denied(
    cat_api: asyncpg.Connection, statement: str
) -> None:
    with pytest.raises(DENIED):
        await cat_api.execute(statement)


@pytest.mark.parametrize(
    "statement",
    [
        "insert into categories.model_budget_ledger (mailbox_id, day, purpose, calls) values ('mb2', now(), 'plan', 1)",
        "update categories.model_budget_ledger set calls = 0",
        "delete from categories.model_budget_ledger",
        "truncate categories.model_budget_ledger",
    ],
)
async def test_given_the_agent_role_when_it_writes_the_ledger_itself_then_it_is_denied(
    cat_agent: asyncpg.Connection, statement: str
) -> None:
    await spend(cat_agent, 5)

    with pytest.raises(DENIED):
        await cat_agent.execute(statement)


@pytest.mark.parametrize("change", ["calls = 4", "day = day + 1", "purpose = 'new_mail'", "mailbox_id = 'mb2'"])
async def test_given_any_role_when_a_row_is_lowered_or_moved_then_the_database_refuses(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, change: str
) -> None:
    await spend(cat_agent, 5)

    with pytest.raises(asyncpg.PostgresError, match="never goes down"):
        await cat_owner.execute(f"update categories.model_budget_ledger set {change}")  # noqa: S608


# Criteria 5 and 8: midnight UTC starts one new count.
async def test_given_midnight_passes_when_spent_on_both_sides_then_each_day_has_its_own_count(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    await set_clock(cat_owner, datetime(2026, 12, 1, 23, 59, 59, tzinfo=UTC))
    assert await spend(cat_agent, 60, limit=60)
    assert not await spend(cat_agent, 1, limit=60)
    await set_clock(cat_owner, datetime(2026, 12, 2, 0, 0, 1, tzinfo=UTC))

    assert await spend(cat_agent, 59, limit=60)
    assert not await spend(cat_agent, 2, limit=60)

    assert await rows(cat_agent) == [(date(2026, 12, 1), "plan", 60), (date(2026, 12, 2), "plan", 59)]


# Criterion 6: old rows go, today's stays.
async def test_given_a_row_older_than_90_days_when_the_purge_runs_then_only_that_row_goes(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    await cat_owner.execute(
        "insert into categories.model_budget_ledger (mailbox_id, day, purpose, calls) "
        "select 'mb1', (now() at time zone 'UTC')::date - age, 'plan', age + 1 from unnest(array[0, 90, 91]) age"
    )

    removed = json.loads(str(await cat_agent.fetchval("select categories.purge_expired()")))

    assert removed["model_budget_ledger"] == 1
    assert [row[2] for row in await rows(cat_owner)] == [91, 1]


# Criterion 7: the revision goes up and down, and the models match.
async def test_given_the_schema_when_compared_with_the_models_then_the_ledger_is_the_same(migrated_url: str) -> None:
    engine = create_async_engine(migrated_url)
    async with engine.connect() as connection:
        found = await connection.run_sync(
            lambda sync: compare_metadata(
                MigrationContext.configure(sync, opts={"include_schemas": True}), Base.metadata
            )
        )
    await engine.dispose()

    assert [difference for difference in found if "model_budget" in str(difference)] == []


def test_given_the_migration_when_downgraded_and_upgraded_then_the_objects_go_and_come_back(migrated_url: str) -> None:
    config = alembic_config(migrated_url)

    async def objects() -> tuple[bool, bool, bool]:
        connection = await connect_as(migrated_url, None)
        try:
            row = await connection.fetchrow(
                "select to_regclass('categories.model_budget_ledger') is not null, "
                "to_regproc('categories.spend_model_calls') is not null, to_regproc('categories.utc_now') is not null"
            )
            await connection.fetchval("select categories.purge_expired()")  # the purge works on both sides
        finally:
            await connection.close()
        assert row is not None
        return bool(row[0]), bool(row[1]), bool(row[2])

    command.downgrade(config, "0030")
    assert asyncio.run(objects()) == (False, False, False)
    command.upgrade(config, "head")
    assert asyncio.run(objects()) == (True, True, True)


async def test_given_a_transaction_that_reads_an_old_snapshot_when_it_spends_then_it_is_refused(
    cat_agent: asyncpg.Connection,
) -> None:
    async with cat_agent.transaction(isolation="repeatable_read"):
        with pytest.raises(asyncpg.InvalidParameterValueError):
            async with cat_agent.transaction():
                await spend(cat_agent)

    assert await rows(cat_agent) == []


async def test_given_an_unknown_mailbox_when_a_call_is_spent_then_it_is_refused(cat_agent: asyncpg.Connection) -> None:
    with pytest.raises(asyncpg.InvalidParameterValueError):
        await spend(cat_agent, mailbox="nobody")
