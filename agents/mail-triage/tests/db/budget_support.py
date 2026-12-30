"""The clock of the budget in a test database: only its superuser can move it (SAC-1)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime


def clock_sql(moment: datetime) -> str:
    """The statement that makes ``categories.utc_now()`` answer ``moment``."""
    return (
        "create or replace function categories.utc_now() returns timestamptz language sql stable "
        f"set search_path = pg_catalog, pg_temp as $$ select timestamptz '{moment.isoformat()}' $$"
    )
