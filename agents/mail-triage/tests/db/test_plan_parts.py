"""U-daily-budget-partial-plan-03: revision 0033, the parts and the series of a sort-again request (ADR-0063).

SAC-3, SAC-9, SAC-11, SAC-12, SAC-14, SAC-16 on the migrated template database with the real roles.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import TYPE_CHECKING

import asyncpg
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.resort_series import PauseReason
from app.db.models import Base
from tests.db.conftest import AGENT_ROLE, alembic_config, connect_as
from tests.db.plan_support import CAT_A, NIL, set_apply_config

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

DENIED = asyncpg.InsufficientPrivilegeError  # SQLSTATE 42501
REQUEST = "select categories.request_resort('mb1', 80)"
END = "select categories.end_series('mb1', $1, $2)"
CURSOR = "1790000000000:m1"
SECRET_COLUMNS = ("build_cursor", "start_cursor", "fail_mark")


async def _request(owner: asyncpg.Connection, mailbox: str = "mb1") -> uuid.UUID:
    return uuid.UUID(
        str(
            await owner.fetchval(
                "insert into categories.resort_request (mailbox_id, threshold) values ($1, 80) returning id", mailbox
            )
        )
    )


async def _insert(connection: asyncpg.Connection, request: uuid.UUID | None, kind: str = "review") -> uuid.UUID:
    """A plan as the agent inserts it: it names no part and no cursor."""
    return uuid.UUID(
        str(
            await connection.fetchval(
                "insert into categories.plan (mailbox_id, list_version, cap, kind, request_id) "
                "values ('mb1', 1, 5000, $1, $2) returning id",
                kind,
                request,
            )
        )
    )


async def _part(connection: asyncpg.Connection, request: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    return await _insert(connection, request, "review"), await _insert(connection, request, "auto")


async def _finish(owner: asyncpg.Connection, *plans: uuid.UUID, checked: int = 10, more: bool = True) -> None:
    """The part closed with more mail waiting, and both its plans are done."""
    await owner.execute(
        "update categories.plan set build_cursor = $2, checked_count = case kind when 'review' then $3 else 0 end, "
        "more_mail = $4 where id = any($1::uuid[])",
        list(plans),
        CURSOR,
        checked,
        more,
    )
    await owner.execute("update categories.plan set state = 'replaced' where id = any($1::uuid[])", list(plans))


@pytest.fixture
async def second_agent(cat_url: str, cat_owner: asyncpg.Connection) -> AsyncIterator[asyncpg.Connection]:
    connection = await connect_as(cat_url, AGENT_ROLE)
    yield connection
    await connection.close()


# Criterion 1: the number and the start of a part are the database's.
async def test_given_part_1_ended_at_a_cursor_when_the_agent_inserts_part_2_then_it_starts_there_as_number_2(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    request = await _request(cat_owner)
    await _finish(cat_owner, *await _part(cat_agent, request))

    plans = await _part(cat_agent, request)

    rows = await cat_owner.fetch(
        "select part_no, start_cursor, build_cursor from categories.plan where id = any($1::uuid[])", list(plans)
    )
    assert [tuple(row) for row in rows] == [(2, CURSOR, CURSOR)] * 2


async def test_given_another_number_or_cursor_when_the_owner_inserts_part_2_then_the_right_ones_are_stored(
    cat_owner: asyncpg.Connection,
) -> None:
    request = await _request(cat_owner)
    await _finish(cat_owner, *await _part(cat_owner, request))

    row = await cat_owner.fetchrow(
        "insert into categories.plan (mailbox_id, list_version, request_id, part_no, start_cursor) "
        "values ('mb1', 1, $1, 7, 'elsewhere') returning part_no, start_cursor",
        request,
    )

    assert row is not None
    assert tuple(row) == (2, CURSOR)


@pytest.mark.parametrize("column", ["part_no", "start_cursor"])
async def test_given_the_agent_when_it_names_a_part_number_or_a_start_then_it_is_denied(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, column: str
) -> None:
    plan = await _insert(cat_agent, await _request(cat_owner))

    with pytest.raises(DENIED):
        await cat_agent.execute(f"update categories.plan set {column} = null where id = $1", plan)  # noqa: S608
    with pytest.raises(DENIED):
        await cat_agent.execute(f"insert into categories.plan (mailbox_id, {column}) values ('mb1', null)")  # noqa: S608


# Criterion 2: the request stays insert-only.
async def test_given_the_agent_when_it_updates_a_request_then_it_is_denied(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    await _request(cat_owner)

    with pytest.raises(DENIED):
        await cat_agent.execute("update categories.resort_request set threshold = 50")


# Criterion 3: the web role never reads a cursor.
@pytest.mark.parametrize("column", [*SECRET_COLUMNS, "*"])
async def test_given_the_web_role_when_it_selects_a_cursor_column_then_it_is_denied(
    cat_api: asyncpg.Connection, column: str
) -> None:
    with pytest.raises(DENIED):
        await cat_api.fetch(f"select {column} from categories.plan")  # noqa: S608


async def test_given_the_web_role_when_it_selects_the_part_the_totals_and_the_reason_then_it_reads_them(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, cat_api: asyncpg.Connection
) -> None:
    await _insert(cat_agent, await _request(cat_owner))
    await cat_agent.execute("update categories.plan set pause_reason = 'budget'")

    row = await cat_api.fetchrow(
        "select part_no, checked_count, cap, estimate_total, pause_reason, more_mail, series_end_reason, "
        "series_ended_at from categories.plan"
    )

    assert row is not None
    assert tuple(row) == (1, 0, 5000, None, "budget", False, None, None)


# Criterion 4: only fixed words.
async def test_given_a_pause_reason_when_stored_then_only_the_fixed_set_is_accepted(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    await _insert(cat_agent, await _request(cat_owner))
    for reason in PauseReason:
        await cat_agent.execute("update categories.plan set pause_reason = $1", reason.value)

    with pytest.raises(asyncpg.CheckViolationError):
        await cat_agent.execute("update categories.plan set pause_reason = 'model error'")


# Criterion 5: one part N+1 per kind.
@pytest.mark.parametrize("kind", ["review", "auto"])
async def test_given_two_agents_when_both_insert_the_next_part_then_only_one_succeeds(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, second_agent: asyncpg.Connection, kind: str
) -> None:
    request = await _request(cat_owner)
    await _finish(cat_owner, *await _part(cat_agent, request))
    first = cat_agent.transaction()
    await first.start()
    await _insert(cat_agent, request, kind)

    other = asyncio.create_task(_insert(second_agent, request, kind))
    await asyncio.sleep(0.3)
    assert not other.done()
    await first.commit()

    with pytest.raises(asyncpg.UniqueViolationError):
        await other
    numbers = await cat_owner.fetch("select part_no from categories.plan where kind = $1 order by part_no", kind)
    assert [row["part_no"] for row in numbers] == [1, 2]


# Criteria 6 and 10: plans from before the revision.
async def test_given_plans_from_before_when_the_revision_runs_then_each_is_part_1_without_an_end_and_keeps_its_cursor(
    cat_url: str, cat_owner: asyncpg.Connection
) -> None:
    config = alembic_config(cat_url)
    await asyncio.to_thread(command.downgrade, config, "0032")
    done, building = await _request(cat_owner), await _request(cat_owner)
    await cat_owner.execute(
        "insert into categories.plan (mailbox_id, list_version, state, request_id, build_cursor) "
        "values ('mb1', 1, 'applied', $1, 'old1'), ('mb1', 1, 'building', $2, 'old2'), "
        "('mb2', 1, 'ready', null, null)",
        done,
        building,
    )

    await asyncio.to_thread(command.upgrade, config, "head")

    rows = await cat_owner.fetch(
        "select state, part_no, start_cursor, build_cursor, more_mail, series_ended_at, "
        "closed_at is not null as closed from categories.plan order by state"
    )
    assert [tuple(row) for row in rows] == [
        # no plan from before is a part that has just closed: nobody is told about it (RED-001)
        ("applied", 1, None, "old1", False, None, False),
        ("building", 1, None, "old2", False, None, False),  # GmailBuild places a bare message id (unit 07)
        ("ready", 1, None, None, False, None, False),
    ]


# Criterion 7: up and down.
async def test_given_the_schema_when_compared_with_the_models_then_the_plan_and_the_notice_day_are_the_same(
    migrated_url: str,
) -> None:
    engine = create_async_engine(migrated_url)
    async with engine.connect() as connection:
        found = await connection.run_sync(
            lambda sync: compare_metadata(
                MigrationContext.configure(sync, opts={"include_schemas": True}), Base.metadata
            )
        )
    await engine.dispose()

    assert [d for d in found if "'plan'" in str(d) or "notice_day" in str(d)] == []


async def test_given_a_series_of_two_parts_when_downgraded_and_upgraded_then_both_complete_and_the_parts_are_numbered(
    cat_url: str, cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    request = await _request(cat_owner)
    await _finish(cat_owner, *await _part(cat_agent, request))
    await _finish(cat_owner, *await _part(cat_agent, request))
    config = alembic_config(cat_url)

    await asyncio.to_thread(command.downgrade, config, "0032")
    columns = await cat_owner.fetch(
        "select column_name from information_schema.columns where table_schema = 'categories' and table_name = 'plan'"
    )
    assert not {"part_no", "start_cursor", "more_mail", "closed_at"} & {row["column_name"] for row in columns}
    assert await cat_owner.fetchval("select to_regclass('categories.notice_day')") is None
    assert await cat_owner.fetchval(REQUEST) is not None  # the function of revision 0029 is back
    await cat_owner.fetchval("select categories.purge_expired()")

    await asyncio.to_thread(command.upgrade, config, "head")
    numbers = await cat_owner.fetch("select part_no from categories.plan where kind = 'review' order by created_at")
    assert [row["part_no"] for row in numbers] == [1, 2]


# Criterion 8: nothing moves by itself before its notice.
async def test_given_an_auto_part_with_items_and_no_notice_when_it_starts_to_apply_then_the_database_refuses(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    plan = await _insert(cat_owner, await _request(cat_owner), "auto")
    await _item(cat_owner, plan)
    await cat_owner.execute("update categories.plan set state = 'ready'")
    await cat_owner.execute("update categories.plan set state = 'scheduled', apply_after = now()")

    for connection in (cat_agent, cat_owner):
        with pytest.raises(asyncpg.PostgresError, match="not announced"):
            await connection.execute("update categories.plan set state = 'applying'")

    await cat_agent.execute("update categories.plan set announced_at = now()")
    assert await cat_agent.execute("update categories.plan set state = 'applying'") == "UPDATE 1"


async def test_given_a_review_part_without_a_notice_when_the_user_approved_it_then_it_may_apply(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    plan = await _insert(cat_owner, await _request(cat_owner))
    await _item(cat_owner, plan)
    await cat_owner.execute("update categories.plan set state = 'ready'")
    await cat_owner.execute("update categories.plan set state = 'scheduled', apply_after = now()")

    assert await cat_agent.execute("update categories.plan set state = 'applying'") == "UPDATE 1"


async def _item(owner: asyncpg.Connection, plan: uuid.UUID) -> None:
    await owner.execute(
        "insert into categories.plan_item (mailbox_id, plan_id, message_id, sender_name, sender_address, subject, "
        "old_category_id, new_category_id, confidence_pct) "
        "values ('mb1', $1, 'm1', 's', 's@example.test', 'x', $2, $3, 90)",
        plan,
        NIL,
        CAT_A,
    )


# Criterion 9: one series at a time.
async def _refused(api: asyncpg.Connection, owner: asyncpg.Connection) -> bool:
    before = await owner.fetchval("select count(*) from categories.resort_request")
    assert await owner.fetchval("select categories.series_unfinished('mb1')") is True
    with pytest.raises(asyncpg.PostgresError) as error:
        await api.fetchval(REQUEST)
    assert error.value.sqlstate == "MC409"  # type: ignore[attr-defined]
    return bool(await owner.fetchval("select count(*) from categories.resort_request") == before)


async def test_given_an_open_part_or_more_mail_when_a_new_request_comes_then_it_is_refused_and_nothing_is_stored(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, cat_api: asyncpg.Connection
) -> None:
    plans = await _part(cat_agent, await _request(cat_owner))
    assert await _refused(cat_api, cat_owner)

    await _finish(cat_owner, *plans)

    assert await _refused(cat_api, cat_owner)  # no plan is open, but the next part waits for its day


async def test_given_a_later_part_that_is_open_when_a_new_request_comes_then_it_is_refused(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, cat_api: asyncpg.Connection
) -> None:
    request = await _request(cat_owner)
    await _finish(cat_owner, *await _part(cat_agent, request))
    await _part(cat_agent, request)

    assert await _refused(cat_api, cat_owner)


async def test_given_the_last_part_is_done_when_a_new_request_comes_then_it_is_accepted(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, cat_api: asyncpg.Connection
) -> None:
    request = await _request(cat_owner)
    await _finish(cat_owner, *await _part(cat_agent, request))  # part 1 still says "more mail": part 2 answered it
    await _finish(cat_owner, *await _part(cat_agent, request), more=False)

    assert await cat_api.fetchval(REQUEST) is not None


@pytest.mark.parametrize("reason", ["ended", "expired"])
async def test_given_an_ended_series_when_a_new_request_comes_then_it_is_accepted_also_with_a_part_open(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, cat_api: asyncpg.Connection, reason: str
) -> None:
    review, _auto = await _part(cat_agent, await _request(cat_owner))

    assert await cat_agent.fetchval(END, review, reason) is True

    assert await cat_api.fetchval(REQUEST) is not None


@pytest.mark.parametrize(("checked", "accepted"), [(2499, False), (2500, True), (2501, True)])
async def test_given_a_series_at_its_cap_when_a_new_request_comes_then_it_is_accepted(
    cat_owner: asyncpg.Connection,
    cat_agent: asyncpg.Connection,
    cat_api: asyncpg.Connection,
    checked: int,
    accepted: bool,
) -> None:
    request = await _request(cat_owner)
    await _finish(cat_owner, *await _part(cat_agent, request), checked=2500)
    await _finish(cat_owner, *await _part(cat_agent, request), checked=checked)

    if accepted:
        assert await cat_api.fetchval(REQUEST) is not None
    else:
        assert await _refused(cat_api, cat_owner)


async def test_given_a_series_in_one_mailbox_when_another_asks_then_it_is_accepted(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, cat_api: asyncpg.Connection
) -> None:
    await _part(cat_agent, await _request(cat_owner))

    assert await cat_api.fetchval("select categories.request_resort('mb2', 80)") is not None


# The end of a series: once, for every part, and nothing after it (SAC-13).
async def test_given_a_series_when_it_ends_twice_then_the_first_reason_stays_on_every_part(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    request = await _request(cat_owner)
    first = await _part(cat_agent, request)
    await _finish(cat_owner, *first)
    await _part(cat_agent, request)

    assert await cat_agent.fetchval(END, first[1], "expired") is True
    assert await cat_agent.fetchval(END, first[0], "ended") is False

    rows = await cat_owner.fetch("select series_end_reason, series_ended_at is not null as at from categories.plan")
    assert [tuple(row) for row in rows] == [("expired", True)] * 4


async def test_given_a_plan_without_a_request_when_its_series_ends_then_only_that_plan_is_marked(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    old = await _insert(cat_owner, None)
    await cat_owner.execute("update categories.plan set state = 'replaced'")
    await _insert(cat_owner, None)

    assert await cat_agent.fetchval(END, old, "ended") is True

    assert await cat_owner.fetchval("select count(*) from categories.plan where series_end_reason is not null") == 1


async def test_given_an_unknown_plan_or_reason_when_a_series_is_ended_then_nothing_ends(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    review, _auto = await _part(cat_agent, await _request(cat_owner))

    assert await cat_agent.fetchval(END, uuid.uuid4(), "ended") is False
    with pytest.raises(asyncpg.InvalidParameterValueError):
        await cat_agent.fetchval(END, review, "budget")
    with pytest.raises(DENIED):
        await cat_agent.execute("update categories.plan set series_end_reason = 'ended'")
    assert await cat_owner.fetchval("select count(*) from categories.plan where series_end_reason is not null") == 0


async def test_given_an_ended_series_when_a_next_part_is_inserted_then_it_is_refused(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    request = await _request(cat_owner)
    plans = await _part(cat_agent, request)
    await _finish(cat_owner, *plans)
    await cat_agent.fetchval(END, plans[0], "ended")

    with pytest.raises(asyncpg.PostgresError, match="series is over"):
        await _insert(cat_agent, request)


async def test_given_the_end_and_the_next_part_at_once_when_both_finish_then_no_open_part_escapes_the_end(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, second_agent: asyncpg.Connection
) -> None:
    request = await _request(cat_owner)
    plans = await _part(cat_agent, request)
    await _finish(cat_owner, *plans)
    ending = cat_agent.transaction()
    await ending.start()
    await cat_agent.fetchval(END, plans[0], "ended")

    insert = asyncio.create_task(_insert(second_agent, request))
    await asyncio.sleep(0.3)
    assert not insert.done()
    await ending.commit()

    with pytest.raises(asyncpg.PostgresError, match="series is over"):
        await insert


async def test_given_the_next_part_is_being_made_when_the_series_ends_then_the_new_part_is_ended_too(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection, second_agent: asyncpg.Connection
) -> None:
    request = await _request(cat_owner)
    plans = await _part(cat_agent, request)
    await _finish(cat_owner, *plans)
    making = cat_agent.transaction()
    await making.start()
    await _part(cat_agent, request)

    end = asyncio.create_task(second_agent.fetchval(END, plans[0], "ended"))
    await asyncio.sleep(0.3)
    assert not end.done()
    await making.commit()

    assert await end is True
    assert await cat_owner.fetchval("select count(*) from categories.plan where series_end_reason is null") == 0


async def test_given_an_ended_series_when_the_system_approves_a_part_then_it_is_refused(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    await set_apply_config(cat_owner)
    plan = await _insert(cat_owner, await _request(cat_owner), "auto")
    await _item(cat_owner, plan)
    await cat_owner.execute("update categories.plan set state = 'ready'")
    await cat_agent.fetchval(END, plan, "ended")

    with pytest.raises(asyncpg.PostgresError, match="series is over"):
        await cat_agent.fetchrow("select * from categories.approve_system_plan($1)", plan)

    assert await cat_owner.fetchval("select state from categories.plan") == "ready"


async def test_given_the_web_role_when_it_ends_a_series_or_writes_a_notice_day_then_it_is_denied(
    cat_api: asyncpg.Connection,
) -> None:
    for statement in (
        "select categories.end_series('mb1', gen_random_uuid(), 'ended')",
        "select categories.series_unfinished('mb1')",
        "insert into categories.notice_day (mailbox_id) values ('mb1')",
        "select * from categories.notice_day",
        "update categories.plan set pause_reason = 'budget'",
    ):
        with pytest.raises(DENIED):
            await cat_api.execute(statement)


# When a part closed, the attempts of the model and the notice of the day.
async def test_given_a_build_when_it_becomes_ready_then_the_database_stores_when_it_closed(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    await _insert(cat_agent, await _request(cat_owner))
    assert await cat_owner.fetchval("select closed_at from categories.plan") is None

    await cat_agent.execute("update categories.plan set state = 'ready'")

    assert await cat_owner.fetchval("select now() - closed_at < interval '1 minute' from categories.plan") is True
    with pytest.raises(DENIED):
        await cat_agent.execute("update categories.plan set closed_at = now()")


async def test_given_the_agent_when_it_counts_a_failure_of_the_model_then_the_count_and_the_mark_are_stored(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    await _insert(cat_agent, await _request(cat_owner))

    await cat_agent.execute("update categories.plan set fail_count = 2, fail_mark = $1, more_mail = true", CURSOR)

    row = await cat_owner.fetchrow("select fail_count, fail_mark, more_mail from categories.plan")
    assert row is not None
    assert tuple(row) == (2, CURSOR, True)
    with pytest.raises(asyncpg.CheckViolationError):
        await cat_agent.execute("update categories.plan set fail_count = -1")


async def test_given_a_notice_of_today_when_another_is_recorded_then_the_day_is_the_databases_and_only_one_exists(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    record = "insert into categories.notice_day (mailbox_id) values ($1) on conflict do nothing returning day"
    today = await cat_owner.fetchval("select (now() at time zone 'UTC')::date")

    assert await cat_agent.fetchval(record, "mb1") == today
    assert await cat_agent.fetchval(record, "mb1") is None
    assert await cat_agent.fetchval(record, "mb2") == today
    for statement in (
        "insert into categories.notice_day (mailbox_id, day) values ('mb1', '2020-01-01')",
        "update categories.notice_day set day = day - 1",
        "delete from categories.notice_day",
    ):
        with pytest.raises(DENIED):
            await cat_agent.execute(statement)


async def test_given_an_old_notice_day_when_the_purge_runs_then_only_that_row_goes(
    cat_owner: asyncpg.Connection, cat_agent: asyncpg.Connection
) -> None:
    await cat_owner.execute(
        "insert into categories.notice_day (mailbox_id, day) "
        "select 'mb1', (now() at time zone 'UTC')::date - age from unnest(array[0, 90, 91]) age"
    )

    removed = json.loads(str(await cat_agent.fetchval("select categories.purge_expired()")))

    assert removed["notice_day"] == 1
    assert await cat_owner.fetchval("select count(*) from categories.notice_day") == 2
