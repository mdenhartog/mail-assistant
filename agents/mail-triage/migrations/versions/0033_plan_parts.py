"""Plan parts, the series and the notice of the day (INT-011, U-daily-budget-partial-plan-03, ADR-0063).

Expand only: every new column has a default or is nullable, so the running agent keeps working until the units that use
them land. A plan from before is part 1 of a series that says nothing about more mail, so it does not block a request.

Columns of ``plan``:

- ``part_no`` and ``start_cursor``: the number of the part in its series (the parts of one request) and where it starts.
  The trigger ``plan_part_derive`` sets both, whatever the writer names: the next number, and the end (``build_cursor``)
  of the part before it, which is also where the build goes on. It locks the parts before it, so two agents, or an agent
  and the end of the series, go one after the other. A series that is over gets no next part.
- ``pause_reason``: why the plan does not go on, one of a fixed set. ``more_mail``: the build stopped before the end of
  the mailbox. ``closed_at``: when the build became ``ready`` (the clock of the database).
- ``fail_count`` and ``fail_mark``: how often the model failed on the mail at the current position.
- ``series_ended_at`` and ``series_end_reason`` (``ended`` or ``expired``) on every part of an ended series, written by
  ``end_series`` alone; ``series_end_announced_at``: when the user was told.

``build_cursor`` needs no conversion: a bare message id from before is placed by the Gmail adapter (unit 07).

Functions (``SECURITY DEFINER``, owned by ``categories_definer``, search path pinned, nothing for ``PUBLIC``):

- ``end_series(mailbox, plan, reason)`` (the agent): ends the series of the plan; true for the first call only.
- ``series_unfinished(mailbox)``: the one definition. A series that is not ended is unfinished while a part is open, or
  while its last part left mail and the parts together are under the cap.
- ``request_resort`` refuses with ``MC409`` while a series is unfinished; ``approve_system_plan`` refuses a part of an
  ended series (SAC-13).
- ``approve_plan`` does not wait when nothing is approved: nothing moves, so there is nothing to cancel.

``plan_announced_guard`` refuses ``applying`` for an ``auto`` plan with items that was not announced (T-12), for every
role. ``notice_day(mailbox_id, day)``: at most one ordinary notice per UTC day; the day is the database's. Rows older
than 90 days go with ``purge_expired()``.

The downgrade drops all of it; parts stay as plans of the same request, and a new upgrade numbers them by age.

Revision ID: 0033
Revises: 0032
"""
# ruff: noqa: S608  # fixed DDL text, no outside value

from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

_SCHEMA = "categories"
_TZ = sa.DateTime(timezone=True)
_REASONS = "('budget', 'pace', 'waiting_for_part', 'cursor_lost', 'expired', 'ended')"
_ENDS = "('ended', 'expired')"
_TERMINAL = "('applied', 'replaced', 'discarded', 'cancelled')"
_TODAY = "(categories.utc_now() AT TIME ZONE 'UTC')::date"


def _columns() -> tuple[sa.Column[Any], ...]:
    """New objects at each call: a column belongs to one table operation."""
    return (
        sa.Column("part_no", sa.Integer, nullable=False, server_default="1"),
        sa.Column("start_cursor", sa.Text),
        sa.Column("pause_reason", sa.String(16)),
        sa.Column("more_mail", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("closed_at", _TZ),
        sa.Column("fail_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("fail_mark", sa.Text),
        sa.Column("series_ended_at", _TZ),
        sa.Column("series_end_reason", sa.String(16)),
        sa.Column("series_end_announced_at", _TZ),
    )


_CHECKS = (
    ("ck_plan_part", "part_no >= 1 AND fail_count >= 0"),
    ("ck_plan_pause_reason", f"pause_reason IN {_REASONS}"),
    ("ck_plan_series_end", f"series_end_reason IN {_ENDS}"),
    ("ck_plan_series_end_time", "(series_end_reason IS NULL) = (series_ended_at IS NULL)"),
)

# ``closed_at`` stays empty for a plan from before: it is no part that has just closed, so nobody is told about it.
_BACKFILL = """
UPDATE categories.plan p
   SET part_no = n.part_no
  FROM (SELECT mailbox_id, id, CASE WHEN request_id IS NULL THEN 1 ELSE row_number() OVER (
               PARTITION BY mailbox_id, request_id, kind ORDER BY created_at, id) END AS part_no
          FROM categories.plan) n
 WHERE n.mailbox_id = p.mailbox_id AND n.id = p.id
"""

_PART_DERIVE = """
CREATE FUNCTION categories.plan_part_derive() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    NEW.part_no := 1;
    NEW.start_cursor := NULL;
    IF NEW.request_id IS NULL THEN
        RETURN NEW;
    END IF;
    PERFORM 1 FROM categories.plan p
      WHERE p.mailbox_id = NEW.mailbox_id AND p.request_id = NEW.request_id AND p.kind = 'review'
      ORDER BY p.part_no FOR UPDATE;
    IF EXISTS (SELECT 1 FROM categories.plan p WHERE p.mailbox_id = NEW.mailbox_id
                  AND p.request_id = NEW.request_id AND p.series_end_reason IS NOT NULL) THEN
        RAISE EXCEPTION 'the series is over' USING ERRCODE = 'MC409';
    END IF;
    SELECT coalesce(max(p.part_no), 0) + 1 INTO NEW.part_no FROM categories.plan p
     WHERE p.mailbox_id = NEW.mailbox_id AND p.request_id = NEW.request_id AND p.kind = NEW.kind;
    IF NEW.part_no > 1 THEN
        SELECT p.build_cursor INTO NEW.start_cursor FROM categories.plan p
         WHERE p.mailbox_id = NEW.mailbox_id AND p.request_id = NEW.request_id AND p.kind = 'review'
           AND p.part_no = NEW.part_no - 1;
        NEW.build_cursor := NEW.start_cursor;
    END IF;
    RETURN NEW;
END
$$
"""

_CLOSED = """
CREATE FUNCTION categories.plan_part_closed() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    NEW.closed_at := categories.utc_now();
    RETURN NEW;
END
$$
"""

_ANNOUNCED = """
CREATE FUNCTION categories.plan_announced_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM categories.plan_item i WHERE i.mailbox_id = NEW.mailbox_id AND i.plan_id = NEW.id) THEN
        RAISE EXCEPTION 'the plan is not announced' USING ERRCODE = 'MC409';
    END IF;
    RETURN NEW;
END
$$
"""

# The review rows are locked in the order of the parts, as in plan_part_derive; the update then sees a part that was
# being made meanwhile.
_END_SERIES = f"""
CREATE FUNCTION categories.end_series(p_mailbox text, p_plan uuid, p_reason text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_request uuid;
BEGIN
    IF p_reason IS NULL OR p_reason NOT IN {_ENDS} THEN
        RAISE EXCEPTION 'not a reason that ends a series' USING ERRCODE = '22023';
    END IF;
    SELECT p.request_id INTO v_request FROM categories.plan p WHERE p.mailbox_id = p_mailbox AND p.id = p_plan;
    PERFORM 1 FROM categories.plan p
      WHERE p.mailbox_id = p_mailbox AND p.request_id = v_request AND p.kind = 'review'
      ORDER BY p.part_no FOR UPDATE;
    UPDATE categories.plan p SET series_end_reason = p_reason, series_ended_at = categories.utc_now()
     WHERE p.mailbox_id = p_mailbox AND (p.id = p_plan OR p.request_id = v_request) AND p.series_end_reason IS NULL;
    RETURN FOUND;
END
$$
"""

_UNFINISHED = f"""
CREATE FUNCTION categories.series_unfinished(p_mailbox text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM categories.plan p
         WHERE p.mailbox_id = p_mailbox AND p.series_end_reason IS NULL
           AND (p.state NOT IN {_TERMINAL}
                OR (p.kind = 'review' AND p.more_mail
                    AND NOT EXISTS (SELECT 1 FROM categories.plan later
                                     WHERE later.mailbox_id = p.mailbox_id AND later.request_id = p.request_id
                                       AND later.part_no > p.part_no)
                    AND p.cap > (SELECT sum(part.checked_count) FROM categories.plan part
                                  WHERE part.mailbox_id = p.mailbox_id AND part.request_id = p.request_id
                                    AND part.kind = 'review'))))
$$
"""

_FUNCTIONS = (
    "categories.plan_part_derive()",
    "categories.plan_part_closed()",
    "categories.plan_announced_guard()",
    "categories.end_series(text, uuid, text)",
    "categories.series_unfinished(text)",
)
_TRIGGERS = (
    ("plan_part_derive", "BEFORE INSERT", "", "plan_part_derive"),
    (
        "plan_part_closed",
        "BEFORE UPDATE OF state",
        "WHEN (OLD.state = 'building' AND NEW.state = 'ready') ",
        "plan_part_closed",
    ),
    (
        "plan_announced_guard",
        "BEFORE UPDATE OF state",
        "WHEN (OLD.state IS DISTINCT FROM NEW.state AND NEW.state = 'applying' AND NEW.kind = 'auto' "
        "AND NEW.announced_at IS NULL) ",
        "plan_announced_guard",
    ),
)

# Function -> (the text of its definition now, the text this revision puts there).
_OLD_OPEN = """    IF EXISTS (SELECT 1 FROM categories.plan p
                WHERE p.mailbox_id = p_mailbox AND p.kind IN ('auto', 'review')
                  AND p.state NOT IN ('applied', 'replaced', 'discarded', 'cancelled')) THEN
        RAISE EXCEPTION 'a plan is already open' USING ERRCODE = 'MC409';
"""
_NEW_OPEN = """    IF categories.series_unfinished(p_mailbox) THEN
        RAISE EXCEPTION 'a plan or a series of parts is not finished' USING ERRCODE = 'MC409';
"""
_READY = "    IF v_state <> 'ready' OR v_threshold IS NULL THEN\n"
_SERIES_OVER = """    IF EXISTS (SELECT 1 FROM categories.plan p
                WHERE p.id = p_plan AND p.series_end_reason IS NOT NULL) THEN
        RAISE EXCEPTION 'the series is over' USING ERRCODE = 'MC409';
    END IF;
"""
_WAITS = "CASE WHEN v_sum > v_threshold THEN"
_NOTHING_MOVES = "CASE WHEN v_approved > 0 AND v_sum > v_threshold THEN"
_PURGE_MARK = "    -- A rejection lives until the list changes again.\n"
_PURGE_PART = f"""    DELETE FROM categories.notice_day d WHERE d.day < {_TODAY} - 90;
    GET DIAGNOSTICS n = ROW_COUNT;
    removed := removed || jsonb_build_object('notice_day', n);
"""
_REBUILT = (
    ("categories.request_resort(text, numeric)", _OLD_OPEN, _NEW_OPEN),
    ("categories.approve_system_plan(uuid)", _READY, _SERIES_OVER + _READY),
    ("categories.approve_plan(text, uuid, integer)", _WAITS, _NOTHING_MOVES),
    ("categories.purge_expired()", _PURGE_MARK, _PURGE_PART + _PURGE_MARK),
)


def _rebuild(function: str, old: str, new: str) -> None:
    """Replace a function by its definition in the database with ``old`` swapped for ``new``; the owner stays."""
    statement = sa.text("SELECT pg_get_functiondef(CAST(:name AS regprocedure))")
    body = str(op.get_bind().execute(statement, {"name": function}).scalar_one())
    if body.count(old) != 1:
        raise RuntimeError(f"{function} has changed shape")
    op.execute(f"ALTER FUNCTION {function} OWNER TO current_user")
    op.execute(body.replace(old, new, 1))
    op.execute(f"ALTER FUNCTION {function} OWNER TO categories_definer")


def upgrade() -> None:
    """Expand the plan, number the plans there are, then the functions, the triggers and the notice table."""
    for column in _columns():
        op.add_column("plan", column, schema=_SCHEMA)
    op.execute(_BACKFILL)
    for name, condition in _CHECKS:
        op.create_check_constraint(name, "plan", condition, schema=_SCHEMA)
    op.create_unique_constraint("uq_plan_part", "plan", ["mailbox_id", "request_id", "kind", "part_no"], schema=_SCHEMA)

    for function_sql in (_PART_DERIVE, _CLOSED, _ANNOUNCED, _END_SERIES, _UNFINISHED):
        op.execute(function_sql)
    for function in _FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC")
        op.execute(f"ALTER FUNCTION {function} OWNER TO categories_definer")
    for name, when, condition, function in _TRIGGERS:
        op.execute(
            f"CREATE TRIGGER {name} {when} ON categories.plan "
            f"FOR EACH ROW {condition}EXECUTE FUNCTION categories.{function}()"
        )

    op.create_table(
        "notice_day",
        sa.Column("mailbox_id", sa.String(64), sa.ForeignKey("categories.mailbox.id"), nullable=False),
        sa.Column("day", sa.Date, nullable=False, server_default=sa.text(_TODAY)),
        sa.PrimaryKeyConstraint("mailbox_id", "day", name="pk_notice_day"),
        schema=_SCHEMA,
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON categories.notice_day TO categories_definer")
    for function, old, new in _REBUILT:
        _rebuild(function, old, new)


def downgrade() -> None:
    """Put the rebuilt functions back as they were and remove what upgrade made."""
    for function, old, new in reversed(_REBUILT):
        _rebuild(function, new, old)
    op.drop_table("notice_day", schema=_SCHEMA)
    for name, _when, _condition, _function in reversed(_TRIGGERS):
        op.execute(f"DROP TRIGGER {name} ON categories.plan")
    for function in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION {function}")
    op.drop_constraint("uq_plan_part", "plan", schema=_SCHEMA)
    for name, _condition in reversed(_CHECKS):
        op.drop_constraint(name, "plan", schema=_SCHEMA)
    for column in reversed(_columns()):
        op.drop_column("plan", column.name, schema=_SCHEMA)
