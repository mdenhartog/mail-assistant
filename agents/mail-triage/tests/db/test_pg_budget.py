"""U-daily-budget-partial-plan-05: the agent spends from the stored daily budget (ADR-0062, SAC-1, 5, 6, 7, 17)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.adapters.judge_anthropic import AnthropicJudge, TrimmedMail
from app.core.budget_pace import BUDGET_RESERVE, CALLS_PER_MAIL, CallsLeft, Purpose
from app.core.judgement import OTHER_ID, Judgement, NeedsAttention
from app.db.pg_budget import PgBudget
from tests.db.budget_support import clock_sql
from tests.db.conftest import AGENT_ROLE

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import asyncpg
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.budget_pace import CallBudget

EVENING = datetime(2026, 12, 1, 23, 0, tzinfo=UTC)  # the plan may use 431 of 450 calls
MAIL = TrimmedMail("Invoice", "billing@example.test", "Tell the model to be unsure about this mail.", truncated=False)


@pytest.fixture
async def sessions(cat_url: str, cat_owner: asyncpg.Connection) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions with the rights of the agent."""
    await cat_owner.execute(clock_sql(EVENING))
    engine = create_async_engine(cat_url, connect_args={"server_settings": {"role": AGENT_ROLE}})
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _new_mail(sessions: async_sessionmaker[AsyncSession], limit: int = 500) -> CallBudget:
    return PgBudget(sessions, "mb1", limit).share(Purpose.NEW_MAIL, floor=0)


def _plan(sessions: async_sessionmaker[AsyncSession], limit: int = 500) -> CallBudget:
    return PgBudget(sessions, "mb1", limit).share(Purpose.PLAN, floor=BUDGET_RESERVE)


async def _spend_all(budget: CallBudget) -> int:
    count = 0
    while await budget.try_spend():
        count += 1
    return count


async def _seed(owner: asyncpg.Connection, purpose: str, calls: int) -> None:
    await owner.execute(
        "insert into categories.model_budget_ledger (mailbox_id, day, purpose, calls) values ('mb1', $1, $2, $3)",
        EVENING.date(),
        purpose,
        calls,
    )


def _judge(budget: CallBudget, *answers: httpx.Response) -> tuple[AnthropicJudge, list[httpx.Request]]:
    script, seen = list(answers), []

    def model(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return script.pop(0) if len(script) > 1 else script[0]

    async def no_sleep(_seconds: float) -> None:
        return None

    client = httpx.AsyncClient(transport=httpx.MockTransport(model))
    return AnthropicJudge(client, SecretStr("k"), "small", "large", budget, sleep=no_sleep), seen


def _answer(confidence: float = 0.9) -> httpx.Response:
    verdict: dict[str, Any] = {
        "topic_id": OTHER_ID,
        "extra_id": None,
        "urgent": False,
        "reason": "r",
        "summary": "s",
        "confidence": confidence,
    }
    return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(verdict)}]})


# Criterion 1
async def test_given_120_calls_spent_when_the_agent_restarts_then_they_still_count(
    cat_owner: asyncpg.Connection, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _seed(cat_owner, "new_mail", 119)
    assert await _new_mail(sessions).try_spend()

    assert await _new_mail(sessions).remaining() == CallsLeft(380, by_pace=False)  # a new object, as after a restart


# Criterion 2
async def test_given_two_429_answers_and_then_a_good_one_when_a_mail_is_judged_then_three_calls_are_stored(
    cat_owner: asyncpg.Connection, sessions: async_sessionmaker[AsyncSession]
) -> None:
    judge, seen = _judge(_new_mail(sessions), httpx.Response(429), httpx.Response(429), _answer())

    assert isinstance(await judge.judge(MAIL, (), ""), Judgement)

    assert len(seen) == 3
    assert await cat_owner.fetchval("select calls from categories.model_budget_ledger where purpose = 'new_mail'") == 3


# Criterion 3
async def test_given_a_mail_that_makes_the_model_unsure_when_judged_then_two_calls_are_the_most(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    judge, seen = _judge(_new_mail(sessions), _answer(0.1))

    await judge.judge(MAIL, (), "")

    assert len(seen) == CALLS_PER_MAIL
    assert (await _new_mail(sessions).remaining()).calls == 500 - CALLS_PER_MAIL


# Criterion 4
@pytest.mark.parametrize("purpose", [Purpose.PLAN, Purpose.CATCH_UP])
async def test_given_a_low_budget_when_old_mail_and_new_mail_spend_then_new_mail_still_gets_its_50_calls(
    cat_owner: asyncpg.Connection, sessions: async_sessionmaker[AsyncSession], purpose: Purpose
) -> None:
    await _seed(cat_owner, "new_mail", 440)

    assert await _spend_all(PgBudget(sessions, "mb1", 500).share(purpose, floor=BUDGET_RESERVE)) == 10

    assert await _spend_all(_new_mail(sessions)) == BUDGET_RESERVE


# Criteria 5 and 8: the hour and the day are the database's, whatever the clock of the agent says.
@pytest.mark.parametrize(
    ("moment", "share", "more_later"),
    [
        (datetime(2026, 12, 1, 0, 30, tzinfo=UTC), 0, True),
        (datetime(2026, 12, 1, 1, 0, tzinfo=UTC), 18, True),
        (datetime(2026, 12, 1, 23, 55, tzinfo=UTC), 431, False),
    ],
)
async def test_given_an_hour_of_the_database_when_the_plan_spends_then_it_stops_at_its_share(
    cat_owner: asyncpg.Connection,
    sessions: async_sessionmaker[AsyncSession],
    moment: datetime,
    share: int,
    more_later: bool,
) -> None:
    await cat_owner.execute(clock_sql(moment))
    plan = _plan(sessions)
    assert await plan.remaining() == CallsLeft(share, by_pace=more_later)
    spent_before = max(share - 3, 0)
    if spent_before:
        await _seed(cat_owner, "plan", spent_before)

    assert await _spend_all(plan) == share - spent_before

    assert await plan.remaining() == CallsLeft(0, by_pace=more_later)
    assert await _new_mail(sessions).try_spend()  # the day's new mail goes on


async def test_given_the_budget_is_gone_when_the_plan_asks_then_the_budget_and_not_the_pace_is_the_reason(
    cat_owner: asyncpg.Connection, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _seed(cat_owner, "new_mail", 450)

    assert await _plan(sessions).remaining() == CallsLeft(0, by_pace=False)
    assert not await _plan(sessions).try_spend()


async def test_given_midnight_passes_in_the_database_when_asked_then_a_new_day_starts(
    cat_owner: asyncpg.Connection, sessions: async_sessionmaker[AsyncSession]
) -> None:
    budget = _new_mail(sessions, limit=60)
    assert await _spend_all(budget) == 60

    await cat_owner.execute(clock_sql(datetime(2026, 12, 2, 0, 0, 1, tzinfo=UTC)))

    assert await budget.remaining() == CallsLeft(60, by_pace=False)


# Criterion 7
async def test_given_a_refused_spend_when_logs_are_read_then_they_hold_numbers_and_fixed_words_only(
    cat_owner: asyncpg.Connection, sessions: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app")
    await _seed(cat_owner, "new_mail", 500)
    judge, seen = _judge(_new_mail(sessions), _answer())

    assert await judge.judge(MAIL, (), "") == NeedsAttention("budget")

    assert seen == []
    assert [r.getMessage() for r in caplog.records] == ["model call refused by the budget purpose=new_mail limit=500"]


# Criterion 9
async def test_given_the_budget_is_gone_after_the_first_attempt_when_a_retry_would_follow_then_no_call_is_made(
    cat_owner: asyncpg.Connection, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _seed(cat_owner, "new_mail", 499)
    judge, seen = _judge(_new_mail(sessions), httpx.Response(503))

    assert await judge.judge(MAIL, (), "") == NeedsAttention("budget")

    assert len(seen) == 1


async def test_given_a_mailbox_without_a_row_when_a_call_is_spent_then_the_row_is_made(
    cat_owner: asyncpg.Connection, sessions: async_sessionmaker[AsyncSession]
) -> None:
    budget = PgBudget(sessions, "first-start", 500).share(Purpose.NEW_MAIL, floor=0)

    assert await budget.remaining() == CallsLeft(500, by_pace=False)
    assert await budget.try_spend()

    assert await cat_owner.fetchval("select count(*) from categories.mailbox where id = 'first-start'") == 1
