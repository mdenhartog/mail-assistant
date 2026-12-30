"""The database tests leave no database behind (U-integration-health-06).

A run that kept every database made Docker need more than its 60 seconds to remove the container, so the nightly run
failed on about half of the nights after every test had passed.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from tests.db.conftest import plain_url, temporary_database

if TYPE_CHECKING:
    from testcontainers.community.postgres import PostgresContainer


def exists(server: PostgresContainer, name: str | None) -> bool:
    async def look() -> bool:
        connection = await asyncpg.connect(plain_url(server.get_connection_url()))
        try:
            return bool(await connection.fetchval("select exists (select from pg_database where datname = $1)", name))
        finally:
            await connection.close()

    return asyncio.run(look())


def test_given_a_temporary_database_when_the_test_ends_then_it_is_dropped(pg_server: PostgresContainer):
    with temporary_database(pg_server) as url:
        name = make_url(url).database
        assert exists(pg_server, name)

    assert not exists(pg_server, name)


def test_given_a_test_that_fails_when_it_ends_then_the_database_is_dropped_too(pg_server: PostgresContainer):
    names: list[str | None] = []

    def failing_test() -> None:
        with temporary_database(pg_server) as url:
            names.append(make_url(url).database)
            raise RuntimeError

    with pytest.raises(RuntimeError):
        failing_test()

    assert not exists(pg_server, names[0])
