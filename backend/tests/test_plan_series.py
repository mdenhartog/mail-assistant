# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""U-daily-budget-partial-plan-11: the plan view shows the part, the totals of the series and why it waits (ADR-0063).

The owner seeds the parts as the agent leaves them; the route reads them as the web role, whose grant holds no cursor.
"""

import uuid

import asyncpg
import pytest
from sqlalchemy import event

from tests.db.conftest import (  # noqa: F401  # the shared fixtures of U-09, used here without editing them
    db,
    owner,
    pg_server,
    server,
    template_name,
    web_database,
)
from tests.test_plan_api import MAILBOX, Api, api, call  # noqa: F401  # the app fixture of the plan API tests
from tests.test_plan_pairs import seed_kind_plan, seed_request

CURSOR = "1790000000000:cursor-canary"
FAIL_MARK = "1780000000000:fail-canary"
NOTHING = (None, 0, None, None)


async def seed_part(  # noqa: PLR0913  # one switch per column a test varies
    owner: asyncpg.Connection,
    request: uuid.UUID,
    *,
    state: str = "ready",
    checked: int = 0,
    estimate: int | None = None,
    reason: str | None = None,
    end: str | None = None,
) -> uuid.UUID:
    """The next ``review`` part of the request; a part before it must have ended (the one-open-plan index)."""
    plan_id = await seed_kind_plan(owner, "review", request, state)
    await owner.execute(
        "update categories.plan set checked_count = $2, estimate_total = $3, pause_reason = $4::text, "
        "build_cursor = $5, fail_mark = $6, more_mail = $4::text is not null, series_end_reason = $7::text, "
        "series_ended_at = case when $7::text is null then null else now() end where id = $1",
        plan_id,
        checked,
        estimate,
        reason,
        CURSOR,
        FAIL_MARK,
        end,
    )
    return plan_id


async def shown(api: Api) -> tuple[int | None, int, int | None, str | None]:
    response = await call(api, "GET", "/api/plan")
    assert response.status_code == 200
    body = response.json()
    return body["part"], body["seriesChecked"], body["seriesEstimate"], body["pauseReason"]


# Criterion 1
async def test_given_a_paused_part_2_when_the_plan_is_read_then_it_holds_the_part_the_totals_and_the_reason_only(
    api: Api, owner: asyncpg.Connection
) -> None:
    request = await seed_request(owner)
    await seed_part(owner, request, state="applied", checked=250, estimate=4800, reason="budget")
    await seed_part(owner, request, state="building", checked=90, reason="pace")

    response = await call(api, "GET", "/api/plan")

    body = response.json()
    assert (body["part"], body["seriesChecked"], body["seriesEstimate"], body["pauseReason"]) == (2, 340, 4800, "pace")
    assert body["progress"]["checked"] == 90  # the part alone
    assert "canary" not in response.text
    assert not {key for key in body if "cursor" in key.lower() or "fail" in key.lower()}


async def test_given_part_1_is_done_and_part_2_waits_for_the_next_day_when_read_then_the_series_still_shows(
    api: Api, owner: asyncpg.Connection
) -> None:
    await seed_part(owner, await seed_request(owner), state="applied", checked=250, estimate=4800, reason="budget")

    assert await shown(api) == (1, 250, 4800, "budget")
    assert (await call(api, "GET", "/api/plan")).json()["state"] is None


@pytest.mark.parametrize("reason", ["budget", "pace", "waiting_for_part", "cursor_lost", "expired", "ended"])
async def test_given_each_reason_of_the_database_when_the_plan_is_read_then_it_is_in_the_fixed_set(
    api: Api, owner: asyncpg.Connection, reason: str
) -> None:
    await seed_part(owner, await seed_request(owner), reason=reason)

    assert (await shown(api))[3] == reason


@pytest.mark.parametrize("end", ["ended", "expired"])
async def test_given_an_ended_series_when_the_plan_is_read_then_the_end_wins_from_the_pause(
    api: Api, owner: asyncpg.Connection, end: str
) -> None:
    await seed_part(owner, await seed_request(owner), state="applied", checked=5, reason="budget", end=end)

    assert await shown(api) == (1, 5, None, end)


async def test_given_no_plan_or_a_plan_without_a_request_when_read_then_there_is_no_part_and_no_reason(
    api: Api, owner: asyncpg.Connection
) -> None:
    assert await shown(api) == NOTHING

    await seed_kind_plan(owner, "review", None)

    assert await shown(api) == NOTHING


async def test_given_a_new_request_without_a_plan_when_read_then_the_old_series_is_not_shown_any_more(
    api: Api, owner: asyncpg.Connection
) -> None:
    await seed_part(owner, await seed_request(owner), state="replaced", checked=5, end="ended")
    await seed_request(owner)

    assert await shown(api) == NOTHING


async def test_given_a_series_of_another_mailbox_when_the_plan_is_read_then_none_of_it_shows(
    api: Api, owner: asyncpg.Connection
) -> None:
    await owner.execute("insert into categories.mailbox (id) values ('other') on conflict do nothing")
    request = await owner.fetchval(
        "insert into categories.resort_request (mailbox_id, threshold) values ('other', 80) returning id"
    )
    await owner.execute(
        "insert into categories.plan (mailbox_id, list_version, cap, kind, request_id, checked_count) "
        "values ('other', 1, 5000, 'review', $1, 77)",
        request,
    )

    assert await shown(api) == NOTHING


# Criterion 2
async def test_given_no_session_when_the_plan_of_a_series_is_read_then_401(api: Api, owner: asyncpg.Connection) -> None:
    await seed_part(owner, await seed_request(owner), reason="budget")

    response = await call(api, "GET", "/api/plan", cookie=False)

    assert response.status_code == 401
    assert "budget" not in response.text


# Criterion 5
async def test_given_the_plan_is_read_when_the_statements_are_watched_then_no_secret_column_is_ever_named(
    api: Api, owner: asyncpg.Connection
) -> None:
    await seed_part(owner, await seed_request(owner), reason="budget")
    seen: list[str] = []
    engine = api.app.state.database._engine.sync_engine

    def watch(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", watch)
    try:
        assert (await shown(api))[0] == 1
    finally:
        event.remove(engine, "before_cursor_execute", watch)

    text = "\n".join(seen)
    assert "categories.plan" in text
    assert not [name for name in ("build_cursor", "start_cursor", "fail_mark") if name in text]


async def _replaced_when_closed(owner: asyncpg.Connection, kind: str, request: uuid.UUID, *, shown_first: bool) -> None:
    """A plan that is replaced in the transaction that closed it, or later, as the agent and a list change do."""
    plan_id = await seed_kind_plan(owner, kind, request, "building")
    if shown_first:
        await owner.execute("update categories.plan set state = 'ready' where id = $1", plan_id)
        await owner.execute("update categories.plan set state = 'replaced' where id = $1", plan_id)
        return
    async with owner.transaction():
        await owner.execute("update categories.plan set state = 'ready' where id = $1", plan_id)
        await owner.execute("update categories.plan set state = 'replaced' where id = $1", plan_id)


# REV-004: Move back of what did move stays within reach
async def test_given_a_later_part_with_nothing_to_review_when_read_then_the_last_plan_is_the_one_that_moved_mail(
    api: Api, owner: asyncpg.Connection
) -> None:
    request = await seed_request(owner)
    applied = await seed_part(owner, request, state="applied", checked=5, reason="budget")
    await owner.execute("update categories.plan set terminal_at = now() - interval '1 day' where id = $1", applied)
    await _replaced_when_closed(owner, "review", request, shown_first=False)
    await _replaced_when_closed(owner, "auto", request, shown_first=False)

    last = (await call(api, "GET", "/api/plan")).json()["lastPlan"]

    assert (last["id"], last["state"]) == (str(applied), "applied")


async def test_given_a_review_that_was_shown_when_it_is_replaced_then_it_is_the_last_plan(
    api: Api, owner: asyncpg.Connection
) -> None:
    await _replaced_when_closed(owner, "review", await seed_request(owner), shown_first=True)

    assert (await call(api, "GET", "/api/plan")).json()["lastPlan"]["state"] == "replaced"
