"""The stored daily count of model calls (INT-011, U-daily-budget-partial-plan-02, ADR-0062).

Expand only: nothing that exists changes meaning, so the running agent keeps working until it uses the new function.
Number 0031 stays reserved for the contract migration of INT-010.

- ``model_budget_ledger(mailbox_id, day, purpose new_mail|plan|catch_up, calls)``: one row per mailbox, UTC day and
  purpose. A trigger refuses a lower count and a row that moves to another mailbox, day or purpose.
- ``utc_now()``: the one clock of the budget, ``now()`` of the database. The clock of the agent is never used (SAC-1);
  a test replaces the function as superuser to move the time.
- ``spend_model_calls(mailbox, purpose, calls, limit, floor)`` (the agent; ``SECURITY DEFINER``): counts the calls and
  returns true when the day's total of every purpose stays at or under ``limit - floor``, else changes nothing and
  returns false. It locks the mailbox row first, so two sessions spend one after the other (SAC-2). ``FOR NO KEY
  UPDATE`` leaves inserts that refer to the mailbox free. A transaction with an old snapshot would not see the spend it
  waited for, so any isolation level but read committed is refused. A value outside the contract raises 22023.
- ``purge_expired()`` also removes ledger rows older than 90 days.

Revision ID: 0032
Revises: 0030
"""
# ruff: noqa: S608  # fixed DDL text, no outside value

import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0030"
branch_labels = None
depends_on = None

_SCHEMA = "categories"
_TABLE = "model_budget_ledger"
_PURPOSES = "('new_mail', 'plan', 'catch_up')"
_PURGE = "categories.purge_expired()"

_UTC_NOW = """
CREATE FUNCTION categories.utc_now() RETURNS timestamptz
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT pg_catalog.now() $$
"""

_GUARD = """
CREATE FUNCTION categories.model_budget_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NEW.calls < OLD.calls
       OR (NEW.mailbox_id, NEW.day, NEW.purpose) IS DISTINCT FROM (OLD.mailbox_id, OLD.day, OLD.purpose) THEN
        RAISE EXCEPTION 'a count of model calls never goes down and never moves' USING ERRCODE = 'MC409';
    END IF;
    RETURN NEW;
END
$$
"""

_SPEND = f"""
CREATE FUNCTION categories.spend_model_calls(
    p_mailbox text, p_purpose text, p_calls integer, p_limit integer, p_floor integer
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    today date;
    spent bigint;
BEGIN
    IF p_calls IS NULL OR p_calls < 1 OR p_limit IS NULL OR p_floor IS NULL OR p_floor < 0
       OR p_purpose IS NULL OR p_purpose NOT IN {_PURPOSES} THEN
        RAISE EXCEPTION 'not a valid spend of model calls' USING ERRCODE = '22023';
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'model calls are spent in a read committed transaction' USING ERRCODE = '22023';
    END IF;

    PERFORM 1 FROM categories.mailbox m WHERE m.id = p_mailbox FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown mailbox' USING ERRCODE = '22023';
    END IF;

    today := (categories.utc_now() AT TIME ZONE 'UTC')::date;
    SELECT coalesce(sum(l.calls), 0) INTO spent
      FROM categories.{_TABLE} l WHERE l.mailbox_id = p_mailbox AND l.day = today;
    IF spent + p_calls > p_limit::bigint - p_floor THEN
        RETURN false;
    END IF;

    INSERT INTO categories.{_TABLE} AS l (mailbox_id, day, purpose, calls)
    VALUES (p_mailbox, today, p_purpose, p_calls)
    ON CONFLICT (mailbox_id, day, purpose) DO UPDATE SET calls = l.calls + excluded.calls;
    RETURN true;
END
$$
"""

_FUNCTIONS = (
    "categories.utc_now()",
    "categories.model_budget_guard()",
    "categories.spend_model_calls(text, text, integer, integer, integer)",
)

_PURGE_PART = f"""    DELETE FROM categories.{_TABLE} l
     WHERE l.day < (categories.utc_now() AT TIME ZONE 'UTC')::date - 90;
    GET DIAGNOSTICS n = ROW_COUNT;
    removed := removed || jsonb_build_object('{_TABLE}', n);
"""
_PURGE_MARK = "    -- A rejection lives until the list changes again.\n"


def _current_purge() -> str:
    """The definition in the database now, so this revision builds on whatever the chain made of it."""
    statement = sa.text("SELECT pg_get_functiondef(CAST(:name AS regprocedure))")
    return str(op.get_bind().execute(statement, {"name": _PURGE}).scalar_one())


def _replace_purge(sql: str) -> None:
    # Only the owner of a function may replace it: take it back for the statement, then hand it over again.
    op.execute(f"ALTER FUNCTION {_PURGE} OWNER TO current_user")
    op.execute(sql)
    op.execute(f"ALTER FUNCTION {_PURGE} OWNER TO categories_definer")


def upgrade() -> None:
    """Create the ledger, its clock, guard and spend function, then add the ledger to the retention purge."""
    op.create_table(
        _TABLE,
        sa.Column("mailbox_id", sa.String(64), sa.ForeignKey("categories.mailbox.id"), nullable=False),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("calls", sa.Integer, nullable=False),
        sa.PrimaryKeyConstraint("mailbox_id", "day", "purpose", name="pk_model_budget_ledger"),
        sa.CheckConstraint(f"purpose IN {_PURPOSES}", name="ck_model_budget_ledger_purpose"),
        sa.CheckConstraint("calls > 0", name="ck_model_budget_ledger_calls"),
        schema=_SCHEMA,
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON categories.{_TABLE} TO categories_definer")
    for function_sql in (_UTC_NOW, _GUARD, _SPEND):
        op.execute(function_sql)
    op.execute(
        f"CREATE TRIGGER model_budget_guard BEFORE UPDATE ON categories.{_TABLE} "
        "FOR EACH ROW EXECUTE FUNCTION categories.model_budget_guard()"
    )
    for function in _FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC")
        op.execute(f"ALTER FUNCTION {function} OWNER TO categories_definer")
    body = _current_purge()
    if body.count(_PURGE_MARK) != 1:
        raise RuntimeError("the purge function has changed shape")
    _replace_purge(body.replace(_PURGE_MARK, _PURGE_PART + _PURGE_MARK, 1))


def downgrade() -> None:
    """Remove what upgrade made; the stored counts go with the table."""
    body = _current_purge()
    if _PURGE_PART not in body:
        raise RuntimeError("the purge function does not hold the part of revision 0032")
    _replace_purge(body.replace(_PURGE_PART, "", 1))
    op.drop_table(_TABLE, schema=_SCHEMA)
    for function in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION {function}")
